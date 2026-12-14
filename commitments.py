"""
Detekcija "obećanja" (Claude Duet, 14.12.2026) — ISTI fajl postoji u lv-tg i lv-clean.

Ideja: neko traži nešto od Vuka (DM, Telegram grupa, Discord), Vuk odgovori pristankom
("ok", "aj", "važi", "može", "evo sad", "uradiću", "on it"...), a kasnije u tom razgovoru
NE napiše potvrdu ("urađeno", "done", "poslato", "bumpovano", "✅"...). Takve stavke ostaju
otvorene dok Vuk ne potvrdi u istom razgovoru ili dok ih Duet ne zatvori preko ack.

Bolje prijaviti previše nego propustiti: DM pristanak se uvek računa; u grupama/Discordu samo
kad Vuk odgovara (reply) na poruku, kad je poruka pre njegove tagovala/odgovarala njemu, ili
kad liči na zahtev. Svaka stavka ima confidence (high/medium/low) da Claude može da proceni.

Čista logika, bez baze: detect(msgs, kind) prima listu poruka JEDNOG razgovora sortiranu po vremenu.
Poruka = dict: key, msg_id, reply_to, from_id, from, is_vuk, is_bot, text, media, link, ts, mentions_vuk
"""
import re
import unicodedata

_TR = str.maketrans({"đ": "dj", "Đ": "dj"})


def norm(t):
    t = (t or "").translate(_TR).lower()
    t = unicodedata.normalize("NFKD", t)
    return "".join(ch for ch in t if not unicodedata.combining(ch))


def is_command(t):
    return (t or "").strip().startswith(("!", "/"))


_CONFIRM_RE = re.compile(
    r"\b(uradjen\w*|uradio|uradila|uradili|odradjen\w*|odradio|odradila|zavrsen\w*|zavrsio|zavrsila|"
    r"gotov[oa]?|poslat\w*|poslao|poslala|poslali|bumpovan\w*|bumpova[ol]\w*|bumpn\w*|bumped|bumpano|"
    r"sredjen\w*|sredio|sredila|resen\w*|resio|resila|zakazan\w*|zakazao|namesten\w*|namestio|ispravio|"
    r"ispravljen\w*|prebacen\w*|ubacen\w*|dodat[oa]?|"
    r"done|did it|(alr|already|just|i) did|fixed|sent|posted|completed|finished|handled|resolved|bumped it|all set)\b"
    r"|\b(stavio|stavila|dodao|dodala|ubacio|ubacila|prebacio|prebacila|javio|javila|rekao|rekla|pitao|pitala)\s+sam\b"
    r"|\bsam\s+(stavio|dodao|ubacio|prebacio|javio|rekao|pitao|uradio|poslao|sredio|resio|bumpovao|zakazao)\b"
    r"|[✅✔☑]")
_NEG_RE = re.compile(r"\b(nisam|nije|nisu|jos ne|not|didn'?t|haven'?t|isn'?t|nemoj|ne mogu|cant|can'?t)\b")

_AGREE_TOK = {"ok", "okej", "oke", "okay", "okk", "okii", "oki", "k", "kk", "aj", "ajd", "ajde", "ajmo", "vazi", "vaziii",
              "moze", "mozee", "evo", "sad", "odmah", "sure", "yes", "yep", "yeah", "ye", "yup", "da", "daa", "naravno",
              "np", "bet", "gotcha", "roger", "sigurno", "jasno", "razumem", "primljeno", "got", "alright", "aight",
              "👍", "👌", "🫡", "🙏", "💪", "👍🏻", "👍🏼", "👍🏽"}
_PROMISE_RE = re.compile(
    r"\b\w{3,}(icu|acu|ecu)\b|\b(cu|cemo)\b|\bevo sad\b|\bodmah\b|\bu toku\b|\bsad cu\b|\bsredicu\b|"
    r"\bi'?ll\b|\bill do\b|\bwill do\b|\bwill (check|send|do|fix|bump|look|handle|ask|tell|add|post)\b|"
    r"\bon it\b|\blet me\b|\bgonna\b|\bdoing it\b|\bi will\b|\bon my way\b|\bchecking\b|\bwill check\b|"
    r"\bsec\b|\bsek\b|\bsekund\w*|\bmomenat\b|\bmoment\b|\bone min\b|\b1 min\b|\bgimme\b|\bpogledam\b|\bproverim\b|\bposaljem\b|\buradim\b|\bjavim\b|\bsredim\b|\bbumpujem\b|\bbumpam\b")
_IMP = ("posalji|uradi|proveri|pogledaj|stavi|dodaj|prebaci|javi|sredi|resi|napravi|zakazi|ubaci|skini|obrisi|"
        "promeni|pitaj|izbaci|vrati|resetuj|pusti|odobri|cimni|cimaj|zavrsi|spici|pingaj|pinguj|unsenduj|reassignuj|"
        "ugasi|upali|namesti|ispravi|pogledajte|proverite|posaljite|uradite|stavite|dodajte")
# zapovedni oblici (uradi / uradite), ne infinitiv (uraditi) — "napraviti up sale" nije zahtev
_REQ_RE = re.compile(
    r"\b(" + _IMP + r")(te|j|jte)?\b|\bbump\w*|\breci\b|\brecite\b|\btreba(s|te|mo|lo bi)?\b|\bmoze\w* li\b|\bmozes\b|\bmolim\b|"
    r"\bhitno\b|\basap\b|\bpls\b|\bplz\b|\bplease\b|\bcan you\b|\bcould you\b|\bwould you\b|\bneed\w*\b|"
    r"\b(check|send|fix|add|remove|change|tell|ask|look at|unsend|reassign|assign|approve|update)\b")
_EMOJI_ONLY_RE = re.compile(r"^[\W_]+$")


def is_confirm(t):
    n = norm(t)
    if not n.strip() or n.strip().endswith("?"):
        return False
    if not _CONFIRM_RE.search(n) and not _CONFIRM_RE.search(t or ""):
        return False
    return not _NEG_RE.search(n)


def agree_kind(t):
    """None | 'promise' (sam obećava: uradiću, evo sad, on it) | 'ok' (kratak pristanak)."""
    raw = (t or "").strip()
    n = norm(raw)
    if not n.strip():
        return None
    if _NEG_RE.search(n):
        return None
    if _PROMISE_RE.search(n):
        return "promise"
    words = re.findall(r"[\w']+|[^\w\s]", n)
    if words and words[0] in ("da", "daa") and len(n) > 12:
        return None   # "da, da ni slucajno..." = slaganje u razgovoru, ne pristanak na zadatak
    if len(n) <= 40 and words and (words[0] in _AGREE_TOK or raw.split()[0] in _AGREE_TOK
                                   or any(w in _AGREE_TOK for w in n.split()[:3])):
        return "ok"
    if len(raw) <= 6 and _EMOJI_ONLY_RE.match(raw) and any(e in raw for e in ("👍", "👌", "🫡", "💪", "🙏")):
        return "ok"
    return None


def request_like(t):
    return bool(_REQ_RE.search(norm(t)))


def _cut(t, n=220):
    t = " ".join((t or "").split())
    return t if len(t) <= n else t[:n - 1] + "…"


def _txt(m):
    t = m.get("text") or ""
    if m.get("media"):
        t = (t + f" [{m['media']}]").strip()
    return t or "[media]"


def detect(msgs, kind, chat, id_prefix, fmt, window_s=900):
    """kind: 'dm' | 'group'. Vraća listu obećanja (open/confirmed) za ovaj razgovor."""
    by_mid = {m.get("msg_id"): m for m in msgs if m.get("msg_id") is not None}
    out = []
    last_vuk = -1
    for i, m in enumerate(msgs):
        if m.get("is_bot") or not m.get("is_vuk"):
            continue
        t = m.get("text") or ""
        if is_command(t):
            last_vuk = i
            continue
        if is_confirm(t):
            _close(out, m, kind, fmt)
            last_vuk = i
            continue
        ak = agree_kind(t)
        if not ak:
            last_vuk = i
            continue
        reqs, conf = [], None
        rt = by_mid.get(m.get("reply_to")) if m.get("reply_to") is not None else None
        if rt is not None:
            if not rt.get("is_vuk") and not rt.get("is_bot"):
                reqs, conf = [rt], "high"
            elif rt.get("is_vuk"):
                # Vuk odgovara na svoju poruku — vezuj za postojeće obećanje ako ga ima
                prev = next((c for c in reversed(out) if c["_vuk_mid"] == rt.get("msg_id")), None)
                if prev:
                    prev["vuk_reply"] = _cut(prev["vuk_reply"] + " / " + t)
                    last_vuk = i
                    continue
        if not reqs and kind == "dm":
            others = [x for x in msgs[last_vuk + 1:i] if not x.get("is_vuk") and not x.get("is_bot")
                      and m["ts"] - x["ts"] <= 24 * 3600]
            if others:
                reqs = others[-3:]
                if not request_like(" ".join(_txt(x) for x in reqs)) and ak != "promise":
                    # "da"/"ok" na običan razgovor (bez zahteva) nije obećanje
                    last_vuk = i
                    continue
                conf = "high"
        if not reqs and kind == "group":
            cand = None
            for x in reversed(msgs[max(0, i - 25):i]):
                if m["ts"] - x["ts"] > window_s:
                    break
                if x.get("is_vuk") or x.get("is_bot"):
                    continue
                to_vuk = x.get("mentions_vuk") or (by_mid.get(x.get("reply_to")) or {}).get("is_vuk")
                if to_vuk:
                    cand, conf = x, "high"
                    break
                if cand is None and request_like(_txt(x)):
                    cand, conf = x, "medium"
            if cand is not None:
                reqs = [cand]
        if not reqs and ak != "promise":
            last_vuk = i
            continue
        if not reqs:
            conf = "low"
        if reqs and conf == "medium" and kind == "group" and ak == "ok" and not request_like(_txt(reqs[-1])):
            last_vuk = i
            continue
        # isti zahtev već ima obećanje → samo dopiši Vukov odgovor
        rkeys = {r.get("key") for r in reqs}
        prev = next((c for c in reversed(out) if c["_req_keys"] & rkeys and c["status"] == "open"), None) if reqs else None
        if prev is None and not reqs:
            prev = next((c for c in reversed(out) if c["status"] == "open" and m["ts"] - c["_vuk_ts"] <= 300), None)
        if prev:
            prev["vuk_reply"] = _cut(prev["vuk_reply"] + " / " + t)
            last_vuk = i
            continue
        r0 = reqs[-1] if reqs else None
        out.append({
            "id": f"{id_prefix}{m['key']}",
            "chat": chat, "kind": kind,
            "who": r0.get("from") if r0 else None,
            "request": _cut(" / ".join(_txt(r) for r in reqs)) if reqs else None,
            "request_time": fmt(reqs[0]["ts"]) if reqs else None,
            "request_link": r0.get("link") if r0 else None,
            "vuk_reply": _cut(t), "vuk_reply_time": fmt(m["ts"]), "vuk_link": m.get("link"),
            "confidence": conf,
            "status": "open", "confirmed_text": None, "confirmed_time": None,
            "_vuk_ts": m["ts"], "_vuk_mid": m.get("msg_id"), "_req_keys": rkeys, "_idx": i,
            "_req_mids": {r.get("msg_id") for r in reqs},
        })
        last_vuk = i
    # šta se pisalo posle (kontekst za Claude-a: da li je druga strana rekla hvala, pitala ponovo...)
    for c in out:
        later = [x for x in msgs[c["_idx"] + 1:] if not x.get("is_bot")][:4]
        c["after"] = [{"from": ("Vuk" if x.get("is_vuk") else x.get("from")), "time": fmt(x["ts"]),
                       "text": _cut(_txt(x), 140)} for x in later]
    return out


def _close(out, m, kind, fmt):
    opened = [c for c in out if c["status"] == "open"]
    if not opened:
        return
    rt = m.get("reply_to")
    hit = [c for c in opened if rt is not None and (rt == c["_vuk_mid"] or rt in c["_req_mids"])]
    if not hit:
        if kind == "dm":
            hit = opened
        else:
            hit = [c for c in opened if m["ts"] - c["_vuk_ts"] <= 24 * 3600][-1:]
    for c in hit:
        c.update(status="confirmed", confirmed_text=_cut(m.get("text"), 140), confirmed_time=fmt(m["ts"]),
                 confirmed_link=m.get("link"))


def public(c, now):
    o = {k: v for k, v in c.items() if not k.startswith("_")}
    o["unconfirmed_min"] = int((now - c["_vuk_ts"]) // 60) if c["status"] == "open" else None
    o["vuk_ts_epoch"] = c["_vuk_ts"]
    return o
