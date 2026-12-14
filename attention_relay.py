"""
Relay za Claude Duet: lv-tg (Render Background Worker, nema javni URL) na svakih ~60s
šalje snapshot liste "šta čeka na Vuka" na POST /attention/push. Ovaj servis (Web Service,
ima javni URL) to servira kao read-only MCP server na /mcp/<MCP_TOKEN>.
ack sa Duet strane se odmah sakrije ovde i vrati lv-tg-u u odgovoru na sledeći push.

ENV: MCP_TOKEN (obavezno za /mcp), BRIDGE_TOKEN (već postoji — za /attention/push)
"""
import os
import json
import hmac
import time
from datetime import datetime, UTC

import commitments as cm

try:
    from zoneinfo import ZoneInfo
    _BG = ZoneInfo("Europe/Belgrade")
except Exception:  # pragma: no cover
    _BG = None

MCP_TOKEN = os.getenv("MCP_TOKEN", "").strip()

_state = {"generated": None, "received": None, "items": [], "tasks": [], "work_hours": None, "commitments": []}
_pending_acks = set()
_pending_cacks = set()   # ack-ovi obećanja iz Telegrama (cdm-/cg-/cat-) dok ih lv-tg ne primeni
_groups = {}          # group_log.id -> poruka (od lv-tg); čuva se GROUP_KEEP_H
GROUP_KEEP_H = 48
# Discord log (discord_log.py, isti proces): dc_tag stavke + dodatni alati
_dc = {"open": None, "digest": None, "ack": None, "commits": None, "commit_ack": None}


def add_discord(tools, open_fn, digest_fn, ack_fn, commits_fn=None, commit_ack_fn=None):
    _dc.update(open=open_fn, digest=digest_fn, ack=ack_fn, commits=commits_fn, commit_ack=commit_ack_fn)
    for t in tools:
        if t["name"] not in _BY_NAME:
            TOOLS.insert(len(TOOLS) - 1, t)   # pre ack
            _BY_NAME[t["name"]] = t


def _dc_safe(fn, *a):
    try:
        return fn(*a) if fn else []
    except Exception as e:
        print("[ATTN] discord_log fail:", e, flush=True)
        return []
ACK_WORDS = ("forward", "fwd", "let the chatters know", "let them know", "noted", "on it", "done", "fixed",
             "handled", "resolved", "taking care", "checking", "will check", "sent to", "passed",
             "prosleđ", "prosled", "rešeno", "reseno", "sređeno", "sredjeno", "radim", "proveravam", "javljam")


def _fmt(ts):
    if not ts:
        return None
    d = datetime.fromtimestamp(ts, UTC)
    return (d.astimezone(_BG) if _BG else d).strftime("%Y-%m-%d %H:%M")


def _public(i, now):
    out = {k: v for k, v in i.items() if not k.endswith("_epoch")}
    if i.get("first_epoch") and i.get("status") == "open":
        out["waiting_min"] = int((now - i["first_epoch"]) // 60)
    return out


def _public_task(t, now):
    out = {k: v for k, v in t.items() if not k.endswith("_epoch")}
    if t.get("created_epoch"):
        out["open_min"] = int((now - t["created_epoch"]) // 60)
    return out


def _meta(now):
    age = int(now - _state["received"]) if _state["received"] else None
    m = {"now": _fmt(now), "work_hours": _state["work_hours"], "data_age_sec": age}
    if age is None:
        m["warning"] = "lv-tg još nije poslao podatke (posle restarta stiže za ~1 min)."
    elif age > 300:
        m["warning"] = f"podaci su stari {age // 60} min — lv-tg možda ne radi."
    return m


def tool_get_open(args):
    now = time.time()
    min_age = float(args.get("min_age_min") or 0)
    src = args.get("source")
    items = [_public(i, now) for i in _state["items"] if i.get("status") == "open" and i.get("id") not in _pending_acks
             and i.get("source") != "dc_tag"]
    items += [_public(i, now) for i in _dc_safe(_dc["open"])]
    items = [i for i in items if (i.get("waiting_min") or 0) >= min_age]
    tasks = [_public_task(t, now) for t in _state["tasks"]]
    if src:
        items = [i for i in items if i.get("source") == src]
        tasks = tasks if src == "uradi" else []
    return {**_meta(now), "waiting": items, "uradi_tasks": tasks,
            "note": "uradi zadaci se zatvaraju samo dugmetom ✅ u botu (imaju svoje alarme)."}


def tool_get_digest(args):
    now = time.time()
    since = now - float(args.get("since_hours") or 12) * 3600
    rows = [i for i in _state["items"] if ((i.get("first_epoch") or 0) >= since or i.get("status") == "open")
            and i.get("source") != "dc_tag"]
    rows += [i for i in _dc_safe(_dc["digest"], 0) if (i.get("first_epoch") or 0) >= since or i.get("status") == "open"]
    opened = [_public(i, now) for i in rows if i.get("status") == "open" and i.get("id") not in _pending_acks]
    closed = [_public(i, now) for i in rows if i.get("status") != "open" or i.get("id") in _pending_acks]
    tasks = [_public_task(t, now) for t in _state["tasks"]]
    return {**_meta(now), "since": _fmt(since),
            "counts": {"open": len(opened), "closed": len(closed), "uradi_open": len(tasks)},
            "open": opened, "closed": closed, "uradi_tasks": tasks}


def _prune_groups(now):
    cut = now - GROUP_KEEP_H * 3600
    for k in [k for k, v in _groups.items() if (v.get("ts") or 0) < cut]:
        _groups.pop(k, None)


def tool_list_groups(args):
    now = time.time()
    hours = float(args.get("since_hours") or 24)
    cut = now - hours * 3600
    agg = {}
    for v in _groups.values():
        if (v.get("ts") or 0) < cut:
            continue
        g = agg.setdefault(v["chat_id"], {"chat_id": v["chat_id"], "chat": v.get("chat"), "messages": 0,
                                          "vuk_messages": 0, "media": 0, "last": 0})
        g["messages"] += 1
        g["vuk_messages"] += v.get("is_vuk") or 0
        g["media"] += 1 if v.get("media") else 0
        g["last"] = max(g["last"], v.get("ts") or 0)
    out = sorted(agg.values(), key=lambda g: -g["last"])
    for g in out:
        g["last_message"] = _fmt(g.pop("last"))
    return {**_meta(now), "since_hours": hours, "groups": out,
            "note": "Vidi se samo ono iz grupa u kojima je bot član, poslednjih %dh." % GROUP_KEEP_H}


def tool_get_group_activity(args):
    """Poruke iz grupa sa oznakama: ko je odgovorio, ima li potvrde (forwarded/noted...), koliko dugo stoji."""
    now = time.time()
    hours = min(float(args.get("since_hours") or 6), GROUP_KEEP_H)
    cut = now - hours * 3600
    chat = str(args.get("chat") or "").strip().lower()
    only_open = bool(args.get("only_unanswered"))
    limit = int(args.get("limit") or 300)
    msgs = sorted((v for v in _groups.values() if (v.get("ts") or 0) >= cut), key=lambda v: v["id"])
    if chat:
        msgs = [m for m in msgs if chat in (m.get("chat") or "").lower() or chat == str(m.get("chat_id"))]
    by_chat = {}
    for m in msgs:
        by_chat.setdefault(m["chat_id"], []).append(m)
    out = []
    for cid, lst in by_chat.items():
        replies = {}
        for m in lst:
            if m.get("reply_to"):
                replies.setdefault(m["reply_to"], []).append(m)
        for i, m in enumerate(lst):
            rs = [r for r in replies.get(m["msg_id"], []) if r.get("from_id") != m.get("from_id")]
            # kasnije poruke drugih (u roku od 60 min) koje NISU odgovor na neku drugu poruku
            later = [x for x in lst[i + 1:i + 30] if x.get("from_id") != m.get("from_id")
                     and (x.get("ts") or 0) - (m.get("ts") or 0) <= 3600
                     and (not x.get("reply_to") or x.get("reply_to") == m.get("msg_id"))]
            ack_txt = [r for r in rs + later if any(w in (r.get("text") or "").lower() for w in ACK_WORDS)]
            item = {
                "id": m["id"], "chat": m.get("chat"), "from": m.get("from"),
                "is_vuk": bool(m.get("is_vuk")), "is_bot": bool(m.get("is_bot")),
                "time": _fmt(m.get("ts")), "age_min": int((now - (m.get("ts") or now)) // 60),
                "text": m.get("text"), "media": m.get("media"), "link": m.get("link"),
                "reply_to_msg": m.get("reply_to"),
                "direct_replies": [{"from": r.get("from"), "text": (r.get("text") or "")[:150], "is_vuk": bool(r.get("is_vuk"))} for r in rs[:5]],
                "vuk_replied": any(r.get("is_vuk") for r in rs),
                "ack_found": bool(ack_txt),
                "ack_by": ack_txt[0].get("from") if ack_txt else None,
                "others_wrote_after_60min": len(later),
            }
            is_ack_itself = any(w in (m.get("text") or "").lower() for w in ACK_WORDS)
            item["no_response"] = not rs and not ack_txt and not is_ack_itself
            if only_open and not (item["no_response"] and not item["is_vuk"] and not item["is_bot"]):
                continue
            out.append(item)
    out.sort(key=lambda x: x["id"])
    truncated = len(out) > limit
    return {**_meta(now), "since_hours": hours, "count": len(out), "truncated": truncated,
            "messages": out[-limit:],
            "how_to_read": "no_response=true: niko nije odgovorio (reply) niti napisao potvrdu tipa forwarded/noted/"
                           "let the chatters know u sat posle. media='screenshot/slika' = poslat screenshot (sadržaj slike "
                           "se ne vidi, samo caption). Procenu da li je nesporazum rešen donosi Claude iz konteksta."}


def tool_get_commitments(args):
    now = time.time()
    hours = min(float(args.get("since_hours") or 168), 168)
    cut = now - hours * 3600
    status = (args.get("status") or "open").lower()
    src = args.get("source")
    min_age = float(args.get("min_age_min") or 0)
    tg = [dict(i) for i in (_state.get("commitments") or [])]
    for i in tg:
        if i.get("id") in _pending_cacks and i.get("status") == "open":
            i["status"] = "acked"
    items = tg + [dict(i) for i in _dc_safe(_dc["commits"])]
    items = [i for i in items if (i.get("vuk_ts_epoch") or 0) >= cut]
    for i in items:
        if i.get("status") == "open":
            i["unconfirmed_min"] = int((now - (i.get("vuk_ts_epoch") or now)) // 60)
    if status != "all":
        items = [i for i in items if i.get("status") == status]
    if src:
        items = [i for i in items if i.get("source") == src]
    items = [i for i in items if status != "open" or (i.get("unconfirmed_min") or 0) >= min_age]
    items.sort(key=lambda i: i.get("vuk_ts_epoch") or 0)
    for i in items:
        i.pop("vuk_ts_epoch", None)
    meta = _meta(now)
    if _state.get("commitments") is None:
        meta["warning"] = (meta.get("warning") or "") + " lv-tg nije poslao obećanja (greška u računanju ili stara verzija)."
    return {**meta, "since_hours": hours, "status": status, "count": len(items), "commitments": items,
            "how_to_read": "Svaka stavka: neko je tražio nešto od Vuka (who/request), Vuk je odgovorio pristankom "
                           "(vuk_reply: ok/aj/važi/evo sad/uradiću/on it...) a POSLE toga u istom razgovoru nije napisao "
                           "potvrdu (urađeno/done/poslato/bumpovano/✅...). unconfirmed_min = koliko stoji od Vukovog "
                           "odgovora. confidence: high = reply na zahtev ili DM; medium = zahtev u grupi pre Vukove poruke; "
                           "low = Vuk sam obećao bez jasnog zahteva, ili tekst Vukovog odgovora nije sačuvan. after = "
                           "poruke posle (da li je druga strana rekla hvala, pitala ponovo...). Zatvara se Vukovom "
                           "potvrdom u istom razgovoru ili ack(id) kad Vuk kaže da je urađeno/ignoriši. "
                           "Bolje prijaviti previše: Vuk sam skida stavke."}


def tool_ack(args):
    ids = args.get("ids") or ([args["id"]] if "id" in args else [])
    open_ids = {i.get("id") for i in _state["items"] if i.get("status") == "open"}
    done, skipped = [], []
    for raw in ids:
        s = str(raw)
        if s.startswith("dc-"):
            if _dc_safe(_dc["ack"], [s]):
                done.append(s)
            else:
                skipped.append({"id": s, "why": "nije Discord tag"})
            continue
        if s.startswith("uradi-"):
            skipped.append({"id": s, "why": "uradi zadatak — zatvara se dugmetom ✅ u botu"})
            continue
        if s.startswith("cdc-"):
            if _dc_safe(_dc["commit_ack"], [s]):
                done.append(s)
            else:
                skipped.append({"id": s, "why": "Discord obećanje nije zatvoreno"})
            continue
        if s.startswith(("cdm-", "cg-", "cat-")):
            known = {i.get("id") for i in (_state.get("commitments") or [])}
            if s in known:
                _pending_cacks.add(s)
                done.append(s)
            else:
                skipped.append({"id": s, "why": "nepoznato obećanje"})
            continue
        try:
            n = int(s)
        except ValueError:
            skipped.append({"id": s, "why": "nepoznat id"})
            continue
        if n in open_ids and n not in _pending_acks:
            _pending_acks.add(n)
            done.append(n)
        else:
            skipped.append({"id": n, "why": "nije otvoreno"})
    return {"closed": done, "skipped": skipped}


TOOLS = [
    {"name": "get_open",
     "description": "Sve što trenutno čeka na Vuka: neodgovoreni DM-ovi (Telegram Business), tagovi/reply-jevi "
                    "u Telegram grupama, Discord tagovi (dc_tag: @vuk, supervisor rola ili reply na Vukovu poruku — "
                    "zatvara se kad Vuk napiše u tom kanalu) i otvoreni !uradi zadaci. waiting_min = koliko dugo čeka.",
     "inputSchema": {"type": "object", "properties": {
         "min_age_min": {"type": "number", "description": "Samo stavke koje čekaju bar ovoliko minuta."},
         "source": {"type": "string", "enum": ["tg_dm", "tg_tag", "dc_tag", "uradi"]}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_open},
    {"name": "get_digest",
     "description": "Pregled za period: šta je stiglo, šta je zatvoreno, šta je i dalje otvoreno, plus !uradi zadaci.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Koliko sati unazad (default 12, max 48)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_digest},
    {"name": "list_groups",
     "description": "Spisak Telegram grupa u kojima je bot član, sa brojem poruka i poslednjom aktivnošću. "
                    "Za Discord kanale: discord_channels.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Period (default 24, max 48)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_list_groups},
    {"name": "get_group_activity",
     "description": "Poruke iz grupa (ceo tok, ne samo tagovi) sa oznakama: direktni odgovori, da li je Vuk odgovorio, "
                    "da li postoji potvrda (forwarded / noted / let the chatters know...), screenshot, koliko dugo stoji. "
                    "Koristi za nalaženje nesporazuma i problema na koje niko nije reagovao. Samo Telegram — za Discord: discord_activity.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Koliko sati unazad (default 6, max 48)."},
         "chat": {"type": "string", "description": "Deo imena grupe ili chat_id (opciono)."},
         "only_unanswered": {"type": "boolean", "description": "Samo poruke drugih ljudi bez ikakvog odgovora/potvrde."},
         "limit": {"type": "integer", "description": "Max poruka (default 300, najnovije)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_group_activity},
    {"name": "get_commitments",
     "description": "Obećanja bez potvrde: neko je tražio nešto od Vuka (Telegram DM, Telegram grupa ili Discord), "
                    "Vuk je pristao (ok / aj / važi / može / evo sad / uradiću / on it...), a kasnije u tom razgovoru "
                    "NIJE napisao da je urađeno (urađeno / done / poslato / bumpovano / ✅...). Za 'nisam siguran da si "
                    "uradio X'. Zatvaranje: Vukova potvrda u istom razgovoru ili ack sa id-jem stavke.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Koliko sati unazad po Vukovom odgovoru (default 168 = 7 dana, max 168)."},
         "status": {"type": "string", "enum": ["open", "confirmed", "acked", "all"],
                    "description": "open (default) = nepotvrđeno; confirmed = Vuk potvrdio; acked = zatvoreno preko ack."},
         "source": {"type": "string", "enum": ["tg_dm", "tg_group", "discord"]},
         "min_age_min": {"type": "number", "description": "Samo otvorena koja stoje bar ovoliko minuta."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_commitments},
    {"name": "ack",
     "description": "Zatvori stavke (kad Vuk kaže da je rešeno ili da se ignoriše). Ne šalje nikakvu poruku. "
                    "Discord tagovi imaju id oblika dc-<broj>; obećanja iz get_commitments: cdm-/cg-/cat-/cdc-<broj>. "
                    "!uradi zadaci se ovde ne zatvaraju.",
     "inputSchema": {"type": "object", "properties": {
         "ids": {"type": "array", "items": {"type": ["integer", "string"]}},
         "note": {"type": "string"}}, "required": ["ids"]},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}, "fn": tool_ack},
]
_BY_NAME = {t["name"]: t for t in TOOLS}


def _rpc(id_, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": id_}
    out["error" if error is not None else "result"] = error if error is not None else result
    return out


def handle_rpc(msg):
    method, id_ = msg.get("method"), msg.get("id")
    if id_ is None:
        return None
    if method == "initialize":
        return _rpc(id_, {
            "protocolVersion": (msg.get("params") or {}).get("protocolVersion") or "2025-06-18",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "lv-handler-attention", "version": "1.0.0"},
            "instructions": "Read-only pregled onoga što čeka na Vuka na Telegramu/Discordu. "
                            "Radno vreme 10–14h i 17–23h (Beograd). Ne prepričavaj NDA detalje.",
        })
    if method == "ping":
        return _rpc(id_, {})
    if method == "tools/list":
        return _rpc(id_, {"tools": [{k: v for k, v in t.items() if k != "fn"} for t in TOOLS]})
    if method == "tools/call":
        p = msg.get("params") or {}
        tool = _BY_NAME.get(p.get("name"))
        if not tool:
            return _rpc(id_, error={"code": -32602, "message": f"unknown tool {p.get('name')}"})
        try:
            data = tool["fn"](p.get("arguments") or {})
            return _rpc(id_, {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                              "structuredContent": data, "isError": False})
        except Exception as e:
            return _rpc(id_, {"content": [{"type": "text", "text": f"greška: {e}"}], "isError": True})
    return _rpc(id_, error={"code": -32601, "message": f"method not found: {method}"})


def register(app, web, bridge_token_ok):
    """Dodaje rute na postojeći aiohttp app. bridge_token_ok(request, data) -> bool."""

    def _mcp_ok(request):
        if not MCP_TOKEN:
            return False
        tok = request.match_info.get("token") or ""
        if not tok:
            h = request.headers.get("Authorization", "")
            tok = h[7:] if h.lower().startswith("bearer ") else ""
        return hmac.compare_digest(tok.encode(), MCP_TOKEN.encode())

    async def mcp(request):
        if not _mcp_ok(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        if request.method == "GET":
            return web.Response(status=405, headers={"Allow": "POST"})
        if request.method == "DELETE":
            return web.Response(status=204)
        try:
            body = await request.json()
        except Exception:
            return web.json_response(_rpc(None, error={"code": -32700, "message": "parse error"}), status=400)
        if isinstance(body, list):
            out = [r for r in (handle_rpc(m) for m in body) if r is not None]
            return web.json_response(out) if out else web.Response(status=202)
        r = handle_rpc(body)
        return web.json_response(r) if r is not None else web.Response(status=202)

    async def push(request):
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not bridge_token_ok(request, data):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        # acks koje lv-tg potvrdi da je primenio sklanjamo iz reda
        for n in data.get("applied_acks") or []:
            _pending_acks.discard(n)
        for n in data.get("applied_commit_acks") or []:
            _pending_cacks.discard(n)
        for g in data.get("group_msgs") or []:
            if isinstance(g, dict) and g.get("id") is not None:
                _groups[int(g["id"])] = g
        _prune_groups(time.time())
        _state.update(generated=data.get("generated"), received=time.time(),
                      items=data.get("items") or [], tasks=data.get("tasks") or [],
                      work_hours=data.get("work_hours"), commitments=data.get("commitments"))
        return web.json_response({"ok": True, "acks": sorted(_pending_acks), "commit_acks": sorted(_pending_cacks),
                                  "group_cursor": max(_groups) if _groups else 0})

    app.router.add_route("*", "/mcp/{token}", mcp)
    app.router.add_route("*", "/mcp", mcp)
    app.router.add_post("/attention/push", push)
