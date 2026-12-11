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

try:
    from zoneinfo import ZoneInfo
    _BG = ZoneInfo("Europe/Belgrade")
except Exception:  # pragma: no cover
    _BG = None

MCP_TOKEN = os.getenv("MCP_TOKEN", "").strip()

_state = {"generated": None, "received": None, "items": [], "tasks": [], "work_hours": None}
_pending_acks = set()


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
    items = [_public(i, now) for i in _state["items"] if i.get("status") == "open" and i.get("id") not in _pending_acks]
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
    rows = [i for i in _state["items"] if (i.get("first_epoch") or 0) >= since or i.get("status") == "open"]
    opened = [_public(i, now) for i in rows if i.get("status") == "open" and i.get("id") not in _pending_acks]
    closed = [_public(i, now) for i in rows if i.get("status") != "open" or i.get("id") in _pending_acks]
    tasks = [_public_task(t, now) for t in _state["tasks"]]
    return {**_meta(now), "since": _fmt(since),
            "counts": {"open": len(opened), "closed": len(closed), "uradi_open": len(tasks)},
            "open": opened, "closed": closed, "uradi_tasks": tasks}


def tool_ack(args):
    ids = args.get("ids") or ([args["id"]] if "id" in args else [])
    open_ids = {i.get("id") for i in _state["items"] if i.get("status") == "open"}
    done, skipped = [], []
    for raw in ids:
        s = str(raw)
        if s.startswith("uradi-"):
            skipped.append({"id": s, "why": "uradi zadatak — zatvara se dugmetom ✅ u botu"})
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
                    "u grupama i otvoreni !uradi zadaci. waiting_min = koliko dugo čeka.",
     "inputSchema": {"type": "object", "properties": {
         "min_age_min": {"type": "number", "description": "Samo stavke koje čekaju bar ovoliko minuta."},
         "source": {"type": "string", "enum": ["tg_dm", "tg_tag", "dc_tag", "uradi"]}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_open},
    {"name": "get_digest",
     "description": "Pregled za period: šta je stiglo, šta je zatvoreno, šta je i dalje otvoreno, plus !uradi zadaci.",
     "inputSchema": {"type": "object", "properties": {
         "since_hours": {"type": "number", "description": "Koliko sati unazad (default 12, max 48)."}}},
     "annotations": {"readOnlyHint": True}, "fn": tool_get_digest},
    {"name": "ack",
     "description": "Zatvori stavke (kad Vuk kaže da je rešeno ili da se ignoriše). Ne šalje nikakvu poruku. "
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
        _state.update(generated=data.get("generated"), received=time.time(),
                      items=data.get("items") or [], tasks=data.get("tasks") or [],
                      work_hours=data.get("work_hours"))
        return web.json_response({"ok": True, "acks": sorted(_pending_acks)})

    app.router.add_route("*", "/mcp/{token}", mcp)
    app.router.add_route("*", "/mcp", mcp)
    app.router.add_post("/attention/push", push)
