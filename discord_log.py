"""
Discord log za Claude Duet (14.12.2026): bot beleži SVE poruke sa servera (svi tekstualni kanali i threadovi
koje bot vidi), ne samo tagove — da nijedna žalba bez taga ne promakne.

- on_message / on_raw_message_edit listeneri (ne diraju postojeći @bot.event on_message)
- na svaki on_ready dopuni rupe iz istorije (do 48h unazad), pa restart/deploy ne gubi poruke
- Vuk tagovi (@vuk, supervisor rola, reply na Vukovu poruku) → dc_tag stavke u get_open/get_digest;
  zatvaraju se kad Vuk napiše bilo šta u istom kanalu posle taga, ili preko ack (id "dc-<msg_id>")
- MCP alati: discord_channels, discord_activity (registruju se u attention_relay)
"""
import os
import re
import time
import asyncio
import sqlite3
from datetime import datetime, timezone

import discord

import attention_relay as ar
import commitments as cm

KEEP_DAYS = 7
BACKFILL_H = 48
MAX_HOURS = 72

_cfg = {"bot": None, "guild_id": None, "vuk_id": None, "role_id": None, "db": "discord_log.db"}
_backfill_state = {"running": False, "last_done": None, "channels": 0, "inserted": 0, "no_access": []}
_inserts = 0


# ---------------------------------------------------------------- baza
def _conn():
    c = sqlite3.connect(_cfg["db"], timeout=15)
    if c.execute("PRAGMA user_version").fetchone()[0] < 2:
        # v2: rola i direktan tag razdvojeni → stari log se briše, backfill ga puni ponovo (48h)
        c.execute("DROP TABLE IF EXISTS dc_log")
        c.execute("PRAGMA user_version=2")
        c.commit()
    c.execute("CREATE TABLE IF NOT EXISTS dc_log (msg_id INTEGER PRIMARY KEY, channel_id INTEGER, channel TEXT, "
              "author_id INTEGER, author TEXT, is_vuk INTEGER, is_bot INTEGER, text TEXT, media TEXT, "
              "reply_to INTEGER, tags_vuk INTEGER DEFAULT 0, ts REAL, link TEXT, edited INTEGER DEFAULT 0, "
              "tag_role INTEGER DEFAULT 0)")
    c.execute("CREATE INDEX IF NOT EXISTS dc_log_ch_ts ON dc_log(channel_id, ts)")
    c.execute("CREATE INDEX IF NOT EXISTS dc_log_ts ON dc_log(ts)")
    c.execute("CREATE TABLE IF NOT EXISTS dc_acks (msg_id INTEGER PRIMARY KEY, ts REAL)")
    c.execute("CREATE TABLE IF NOT EXISTS dc_commit_acks (cid TEXT PRIMARY KEY, ts REAL)")
    return c


def _chan_name(ch):
    if isinstance(ch, discord.Thread) and ch.parent is not None:
        return f"#{ch.parent.name} › {ch.name}"
    return "#" + (getattr(ch, "name", None) or str(getattr(ch, "id", "?")))


def _media(m):
    if not m.attachments:
        return None
    kinds = []
    for a in m.attachments:
        ct = (a.content_type or "").lower()
        kinds.append("screenshot/slika" if ct.startswith("image") else ("video" if ct.startswith("video") else "fajl"))
    return ", ".join(sorted(set(kinds)))


def _row(m: discord.Message, reply_author=None):
    vuk, role = _cfg["vuk_id"], _cfg["role_id"]
    ref = m.reference.message_id if m.reference and m.reference.channel_id == m.channel.id else None
    if reply_author is None and m.reference and isinstance(m.reference.resolved, discord.Message):
        reply_author = m.reference.resolved.author.id
    tagged = any(u.id == vuk for u in m.mentions) or (reply_author == vuk)
    role_tag = any(r.id == role for r in m.role_mentions)
    human = m.author.id != vuk and not m.author.bot
    return (m.id, m.channel.id, _chan_name(m.channel), m.author.id, m.author.display_name,
            1 if m.author.id == vuk else 0, 1 if m.author.bot else 0,
            (m.clean_content or "")[:1500], _media(m), ref,
            1 if (tagged and human) else 0,
            m.created_at.timestamp(), m.jump_url, 1 if m.edited_at else 0, 1 if (role_tag and human) else 0)


def _insert(rows):
    global _inserts
    if not rows:
        return 0
    c = _conn()
    before = c.total_changes
    c.executemany("INSERT OR IGNORE INTO dc_log VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    n = c.total_changes - before
    _inserts += n
    if _inserts > 2000:
        c.execute("DELETE FROM dc_log WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))
        c.execute("DELETE FROM dc_acks WHERE ts < ?", (time.time() - KEEP_DAYS * 86400,))
        _inserts = 0
    c.commit()
    c.close()
    return n


def _reply_author_from_db(ref_id):
    if not ref_id:
        return None
    c = _conn()
    r = c.execute("SELECT author_id FROM dc_log WHERE msg_id=?", (ref_id,)).fetchone()
    c.close()
    return r[0] if r else None


# ---------------------------------------------------------------- listeneri
def _guild_ok(m):
    gid = _cfg["guild_id"]
    return m.guild is not None and (not gid or m.guild.id == gid)


async def _on_message(m: discord.Message):
    try:
        if not _guild_ok(m):
            return
        ra = None
        if m.reference and m.reference.message_id and not isinstance(m.reference.resolved, discord.Message):
            ra = await asyncio.to_thread(_reply_author_from_db, m.reference.message_id)
        await asyncio.to_thread(_insert, [_row(m, ra)])
    except Exception as e:
        print("[DCLOG] insert fail:", e, flush=True)


_MENTION_RE = re.compile(r"<@!?(\d+)>")


async def _on_raw_edit(p: discord.RawMessageUpdateEvent):
    try:
        content = (p.data or {}).get("content")
        if content is None:
            return
        g = _cfg["bot"].get_guild(_cfg["guild_id"]) if _cfg["guild_id"] else None

        def _nm(mm):
            mem = g.get_member(int(mm.group(1))) if g else None
            return "@" + mem.display_name if mem else mm.group(0)

        txt = _MENTION_RE.sub(_nm, content)[:1500]

        def _upd():
            c = _conn()
            c.execute("UPDATE dc_log SET text=?, edited=1 WHERE msg_id=?", (txt, p.message_id))
            c.commit()
            c.close()
        await asyncio.to_thread(_upd)
    except Exception as e:
        print("[DCLOG] edit fail:", e, flush=True)


def _readable(ch, me):
    try:
        perms = ch.permissions_for(me)
        return perms.read_messages and perms.read_message_history
    except Exception:
        return False


async def _all_channels(guild):
    chans = [c for c in guild.text_channels]
    chans += [c for c in getattr(guild, "voice_channels", [])]  # text-in-voice
    threads = {t.id: t for t in guild.threads}
    try:
        for t in await guild.active_threads():
            threads[t.id] = t
    except Exception as e:
        print("[DCLOG] active_threads fail:", e, flush=True)
    return chans + list(threads.values())


async def _backfill():
    if _backfill_state["running"]:
        return
    _backfill_state["running"] = True
    try:
        bot = _cfg["bot"]
        guild = bot.get_guild(_cfg["guild_id"]) if _cfg["guild_id"] else (bot.guilds[0] if bot.guilds else None)
        if guild is None:
            return
        if not _cfg["guild_id"]:
            _cfg["guild_id"] = guild.id
        now = time.time()

        def _last_ts():
            c = _conn()
            r = dict(c.execute("SELECT channel_id, MAX(ts) FROM dc_log GROUP BY channel_id").fetchall())
            c.close()
            return r
        last = await asyncio.to_thread(_last_ts)
        total, no_access, n_ch = 0, [], 0
        for ch in await _all_channels(guild):
            if not _readable(ch, guild.me):
                no_access.append(_chan_name(ch))
                continue
            n_ch += 1
            start = max(now - BACKFILL_H * 3600, (last.get(ch.id) or 0) - 60)
            after = datetime.fromtimestamp(start, tz=timezone.utc)
            rows = []
            try:
                async for m in ch.history(limit=2000, after=after, oldest_first=True):
                    rows.append(m)
            except discord.Forbidden:
                no_access.append(_chan_name(ch))
                continue
            except Exception as e:
                print(f"[DCLOG] history fail {_chan_name(ch)}:", e, flush=True)
                continue
            if rows:
                by_id = {m.id: m.author.id for m in rows}

                def _ins(rows=rows, by_id=by_id):
                    out = []
                    for m in rows:
                        ra = None
                        if m.reference and m.reference.message_id and not isinstance(m.reference.resolved, discord.Message):
                            ra = by_id.get(m.reference.message_id) or _reply_author_from_db(m.reference.message_id)
                        out.append(_row(m, ra))
                    return _insert(out)
                total += await asyncio.to_thread(_ins)
            await asyncio.sleep(0.2)
        _backfill_state.update(last_done=time.time(), channels=n_ch, inserted=total, no_access=sorted(set(no_access)))
        print(f"[DCLOG] backfill: {n_ch} kanala, +{total} poruka, bez pristupa: {len(no_access)}", flush=True)
        try:
            await asyncio.to_thread(commitments)
        except Exception as e:
            print("[DCLOG] obećanja fail:", repr(e), flush=True)
    except Exception as e:
        print("[DCLOG] backfill fail:", e, flush=True)
    finally:
        _backfill_state["running"] = False


async def _on_ready():
    asyncio.create_task(_backfill())


# ---------------------------------------------------------------- tagovi → get_open / get_digest / ack
def _tags(since_ts=None):
    c = _conn()
    q = ("SELECT t.msg_id, t.channel_id, t.channel, t.author, t.text, t.media, t.link, t.ts, "
         "(SELECT MIN(v.ts) FROM dc_log v WHERE v.channel_id=t.channel_id AND v.is_vuk=1 AND v.ts>t.ts), "
         "(SELECT a.ts FROM dc_acks a WHERE a.msg_id=t.msg_id) "
         "FROM dc_log t WHERE t.tags_vuk=1 AND t.ts>=? ORDER BY t.ts")
    rows = c.execute(q, (since_ts or (time.time() - KEEP_DAYS * 86400),)).fetchall()
    c.close()
    now = time.time()
    out = []
    for mid, cid, ch, author, text, media, link, ts, vuk_ts, ack_ts in rows:
        closed_ts, by = (vuk_ts, "reply") if vuk_ts else ((ack_ts, "duet") if ack_ts else (None, None))
        ex = (text or "") + (f" [{media}]" if media else "")
        out.append({
            "id": f"dc-{mid}", "source": "dc_tag", "chat": ch, "from": author, "excerpt": ex[:300], "link": link,
            "waiting_since": ar._fmt(ts), "last_message": ar._fmt(ts),
            "status": "open" if not closed_ts else "done", "closed": ar._fmt(closed_ts), "closed_by": by,
            "first_epoch": ts,
        })
    return out


def open_items():
    return [i for i in _tags() if i["status"] == "open"]


def digest_items(since_ts):
    return _tags(since_ts)


def ack(ids):
    done = []
    c = _conn()
    for s in ids:
        try:
            n = int(str(s)[3:])
        except ValueError:
            continue
        if c.execute("SELECT 1 FROM dc_log WHERE msg_id=? AND tags_vuk=1", (n,)).fetchone():
            c.execute("INSERT OR IGNORE INTO dc_acks VALUES (?,?)", (n, time.time()))
            done.append(f"dc-{n}")
    c.commit()
    c.close()
    return done


# ---------------------------------------------------------------- obećanja (Vuk: "ok/on it" bez potvrde)
_commit_cache = {"ts": 0, "items": []}


def commitments():
    now = time.time()
    if now - _commit_cache["ts"] < 90:
        return _commit_cache["items"]
    cut = now - KEEP_DAYS * 86400
    c = _conn()
    chans = [r[0] for r in c.execute("SELECT DISTINCT channel_id FROM dc_log WHERE is_vuk=1 AND ts>=?", (cut,))]
    acks = {r[0]: r[1] for r in c.execute("SELECT cid, ts FROM dc_commit_acks")}
    items = []
    for cid in chans:
        rows = c.execute("SELECT msg_id, channel, author, is_vuk, is_bot, text, media, reply_to, tags_vuk, tag_role, ts, link "
                         "FROM dc_log WHERE channel_id=? AND ts>=? ORDER BY ts, msg_id", (cid, cut - 86400)).fetchall()
        msgs = [{"key": r[0], "msg_id": r[0], "from": r[2], "is_vuk": r[3], "is_bot": r[4], "text": r[5], "media": r[6],
                 "reply_to": r[7], "mentions_vuk": bool(r[8] or r[9]), "ts": r[10], "link": r[11]} for r in rows]
        name = rows[-1][1] if rows else str(cid)
        for it in cm.detect(msgs, "group", name, "cdc-", ar._fmt):
            it["source"] = "discord"
            if it["id"] in acks and it["status"] == "open":
                it["status"] = "acked"
                it["acked_time"] = ar._fmt(acks[it["id"]])
            items.append(cm.public(it, now))
    c.close()
    _commit_cache.update(ts=now, items=items)
    sig = tuple((x["id"], x["status"]) for x in items)
    if sig != _commit_cache.get("sig"):
        _commit_cache["sig"] = sig
        op = [x for x in items if x["status"] == "open"]
        print(f"[DCLOG] obećanja: {len(op)} otvoreno / {len(items)} ukupno — "
              + ", ".join(f"{x['id']}@{x['chat']}({x['confidence']})" for x in op[-15:]), flush=True)
    return items


def commit_ack(ids):
    done = []
    c = _conn()
    for s in ids:
        s = str(s)
        if s.startswith("cdc-"):
            c.execute("INSERT OR IGNORE INTO dc_commit_acks VALUES (?,?)", (s, time.time()))
            done.append(s)
    c.commit()
    c.close()
    if done:
        _commit_cache["ts"] = 0
    return done


# ---------------------------------------------------------------- MCP alati
def _meta():
    b = _backfill_state
    m = {"now": ar._fmt(time.time()), "discord_connected": bool(_cfg["bot"] and _cfg["bot"].is_ready()),
         "backfill_done": ar._fmt(b["last_done"]) if b["last_done"] else None}
    if not m["discord_connected"]:
        m["warning"] = "Discord bot trenutno nije povezan — nove poruke ne stižu dok se ne poveže."
    elif not b["last_done"]:
        m["warning"] = "Dopuna istorije posle restarta još traje (par minuta) — moguće je da fale starije poruke."
    return m


def tool_discord_channels(args):
    hours = min(float(args.get("since_hours") or 24), MAX_HOURS)
    cut = time.time() - hours * 3600
    c = _conn()
    stats = {r[0]: r[1:] for r in c.execute(
        "SELECT channel_id, channel, COUNT(*), SUM(is_vuk), SUM(CASE WHEN media IS NOT NULL THEN 1 ELSE 0 END), "
        "SUM(tags_vuk), MAX(ts) FROM dc_log WHERE ts>=? GROUP BY channel_id", (cut,)).fetchall()}
    c.close()
    out = []
    for cid, (ch, n, nv, nm, nt, last) in stats.items():
        out.append({"channel_id": str(cid), "channel": ch, "messages": n, "vuk_messages": nv or 0,
                    "media": nm or 0, "vuk_tags": nt or 0, "last_message": ar._fmt(last), "_last": last})
    out.sort(key=lambda x: -x.pop("_last"))
    return {**_meta(), "since_hours": hours, "channels": out,
            "bot_cannot_read": _backfill_state["no_access"],
            "note": "Kanali sa porukama u periodu. bot_cannot_read = kanali koje bot ne vidi (treba mu View Channel + "
                    "Read Message History) — odatle ništa ne stiže."}


def tool_discord_activity(args):
    now = time.time()
    hours = min(float(args.get("since_hours") or 6), MAX_HOURS)
    cut = now - hours * 3600
    chat = str(args.get("channel") or "").strip().lower().lstrip("#")
    only_open = bool(args.get("only_unanswered"))
    only_tags = bool(args.get("only_vuk_tags"))
    limit = int(args.get("limit") or 300)
    c = _conn()
    # 2h ranije da bi se videli i odgovori na poruke sa početka perioda
    rows = c.execute("SELECT msg_id, channel_id, channel, author_id, author, is_vuk, is_bot, text, media, reply_to, "
                     "tags_vuk, ts, link, edited, tag_role FROM dc_log WHERE ts>=? ORDER BY ts, msg_id", (cut - 7200,)).fetchall()
    c.close()
    keys = ("msg_id", "channel_id", "channel", "from_id", "from", "is_vuk", "is_bot", "text", "media", "reply_to",
            "tags_vuk", "ts", "link", "edited", "tag_role")
    msgs = [dict(zip(keys, r)) for r in rows]
    by_chat = {}
    for m in msgs:
        by_chat.setdefault(m["channel_id"], []).append(m)
    out = []
    for cid, lst in by_chat.items():
        if chat and chat not in (lst[-1]["channel"] or "").lower() and chat != str(cid):
            continue
        replies = {}
        for m in lst:
            if m["reply_to"]:
                replies.setdefault(m["reply_to"], []).append(m)
        for i, m in enumerate(lst):
            if m["ts"] < cut:
                continue
            rs = [r for r in replies.get(m["msg_id"], []) if r["from_id"] != m["from_id"] and not r["is_bot"]]
            later = [x for x in lst[i + 1:i + 40] if x["from_id"] != m["from_id"] and not x["is_bot"]
                     and x["ts"] - m["ts"] <= 3600
                     and (not x["reply_to"] or x["reply_to"] == m["msg_id"])]
            ack_txt = [r for r in rs + later if any(w in (r["text"] or "").lower() for w in ar.ACK_WORDS)]
            vuk_after = any(x["is_vuk"] and x["ts"] > m["ts"] for x in lst[i + 1:])
            item = {
                "id": f"dc-{m['msg_id']}", "channel": m["channel"], "from": m["from"],
                "is_vuk": bool(m["is_vuk"]), "is_bot": bool(m["is_bot"]), "tags_vuk": bool(m["tags_vuk"]),
                "tags_supervisor_role": bool(m["tag_role"]),
                "time": ar._fmt(m["ts"]), "age_min": int((now - m["ts"]) // 60),
                "text": m["text"], "media": m["media"], "edited": bool(m["edited"]), "link": m["link"],
                "reply_to_msg": f"dc-{m['reply_to']}" if m["reply_to"] else None,
                "direct_replies": [{"from": r["from"], "text": (r["text"] or "")[:150], "is_vuk": bool(r["is_vuk"])} for r in rs[:5]],
                "vuk_replied": any(r["is_vuk"] for r in rs),
                "vuk_wrote_after_in_channel": vuk_after,
                "ack_found": bool(ack_txt),
                "ack_by": ack_txt[0]["from"] if ack_txt else None,
                "others_wrote_after_60min": len(later),
            }
            is_ack_itself = any(w in (m["text"] or "").lower() for w in ar.ACK_WORDS)
            item["no_response"] = not rs and not ack_txt and not is_ack_itself
            if only_tags and not (item["tags_vuk"] or item["tags_supervisor_role"]):
                continue
            if only_open and not (item["no_response"] and not item["is_vuk"] and not item["is_bot"]):
                continue
            out.append((m["ts"], item))
    out.sort(key=lambda x: x[0])
    items = [x[1] for x in out]
    return {**_meta(), "since_hours": hours, "count": len(items), "truncated": len(items) > limit,
            "messages": items[-limit:],
            "how_to_read": "Sve poruke sa Discord servera (svi kanali i threadovi koje bot vidi), i bez taga. "
                           "tags_vuk=true: lično tagovan Vuk ili reply na njegovu poruku (to ide i u get_open kao dc_tag); "
                           "tags_supervisor_role=true: tag supervisor role (te ide i postojeći role-ping na Telegram). no_response=true: niko "
                           "nije odgovorio (reply) niti napisao potvrdu (forwarded/noted/let the chatters know...) u sat posle. "
                           "vuk_wrote_after_in_channel: Vuk je kasnije pisao u tom kanalu. Sadržaj slika se ne vidi. "
                           "Procenu da li je nešto žalba ili rešeno donosi Claude iz konteksta."}


TOOLS = [
    {"name": "discord_channels",
     "description": "Spisak Discord kanala/threadova sa porukama u periodu (broj poruka, Vukove poruke, tagovi, "
                    "poslednja aktivnost) + kanali koje bot ne može da čita.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Period (default 24, max 72)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_discord_channels},
    {"name": "discord_activity",
     "description": "Poruke sa CELOG Discord servera (svi kanali i threadovi, ne samo tagovi) sa oznakama: tagovan Vuk, "
                    "direktni odgovori, da li je Vuk odgovorio/pisao posle, potvrda (forwarded / noted / let the chatters "
                    "know...), screenshot, koliko dugo stoji. Za žalbe i probleme na koje niko nije reagovao.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Koliko sati unazad (default 6, max 72)."},
         "channel": {"type": "string", "description": "Deo imena kanala ili channel_id (opciono)."},
         "only_unanswered": {"type": "boolean", "description": "Samo poruke drugih ljudi bez ikakvog odgovora/potvrde."},
         "only_vuk_tags": {"type": "boolean", "description": "Samo poruke gde je Vuk tagovan, reply na njega ili tag supervisor role."},
         "limit": {"type": "integer", "description": "Max poruka (default 300, najnovije)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_discord_activity},
]


def setup(bot, guild_id, db_path, vuk_id, role_id):
    _cfg.update(bot=bot, guild_id=int(guild_id) if guild_id else None, vuk_id=vuk_id, role_id=role_id, db=db_path)
    _conn().close()
    bot.add_listener(_on_message, "on_message")
    bot.add_listener(_on_raw_edit, "on_raw_message_edit")
    bot.add_listener(_on_ready, "on_ready")
    ar.add_discord(TOOLS, open_items, digest_items, ack, commitments, commit_ack)
    print(f"[DCLOG] Discord log aktivan → {db_path}", flush=True)
