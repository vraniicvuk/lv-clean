# main.py — lv-clean
# Role/channel management + ticket sistem + farm/ratio/qc + !mm AI/FU + off days
import os
import io
import re
import json
import sqlite3
import time
import asyncio
import random
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ui import Modal, TextInput
from discord import TextStyle
from dotenv import load_dotenv
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from openai import OpenAI
from aiohttp import web
import requests
from collections import defaultdict

# --- env first ---
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
USE_AI_FU = os.getenv("USE_AI_FU", "false").lower() in ("1", "true", "yes", "on")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
# bridge (telegram -> discord)
BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "")
BRIDGE_PORT = int(os.getenv("PORT", os.getenv("BRIDGE_PORT", "8080")))
AS_CHECK_CHANNEL_ID = os.getenv("AS_CHECK_CHANNEL_ID", "")
# notion (za /reassign dropdown modela)
NOTION_TOKEN = os.getenv("NOTION_TOKEN", "")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID", "a397b3af-356c-4024-8229-2e81ffc11654")
# build client only after env is loaded
client = OpenAI(api_key=OPENAI_API_KEY) if (USE_AI_FU and OPENAI_API_KEY) else None
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN nije setovan u .env")
# ---------- TUNABLES ----------
SLEEP_BETWEEN_CALLS = 0.35
CHUNK_SIZE = 24
RETRIES = 5
RETRY_BASE_SLEEP = 0.8
PROGRESS_EVERY_N = 5

# QC statistika za /qcurrent
qc_history = defaultdict(list)   # (year, month, user_id) -> list of {'date': day, 'count': num_chattera}

# ---------- BOT ----------
INTENTS = discord.Intents.default()
INTENTS.members = True
INTENTS.message_content = True  # za !mm detekciju
bot = commands.Bot(command_prefix="!", intents=INTENTS)
tree = bot.tree
GUILD_OBJ = discord.Object(id=int(GUILD_ID)) if GUILD_ID else None
# ==== OFF DAYS ====
OFF_DAY_CHANNEL_ID = 1539560126061478049
OFF_CANCEL_ROLE_ID = 1410958063824801802
off_cancel_requests = {}  # cancel_msg_id -> {"off_message_id": int, "user_id": int}
OFF_DAYS_FILE = "off_days.json"   # legacy (migrira se jednom u bazu)
OFF_DAYS_DB = os.getenv("OFF_DAYS_DB", "off_days.db")

SHIFT_ROLES = {
    "afternoon": 1410962344124612710,
    "graveyard": 1410962300554313870,
    "main": 1410962407454675047,
}

# raspored kanala po smeni (koristi /cic)
SCHEDULE_CHANNEL = {
    "grave": 1364850505234518067,
    "after": 1364850574205648967,
    "main": 1364850795215982634,
}

SR_WEEKDAYS = ["ponedeljak", "utorak", "sreda", "četvrtak", "petak", "subota", "nedelja"]

# kome se taguje podsetnik za off dan
REMINDER_TARGET_USER_ID = 923657835164889119

off_days = []


def _db():
    parent = os.path.dirname(OFF_DAYS_DB)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(OFF_DAYS_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS off_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            date TEXT NOT NULL,
            shift TEXT,
            message_id INTEGER,
            confirmed INTEGER DEFAULT 0,
            group_id TEXT,
            channel_id INTEGER,
            UNIQUE(user_id, date)
        )
        """
    )
    try:
        conn.execute("ALTER TABLE off_days ADD COLUMN channel_id INTEGER")
    except sqlite3.OperationalError:
        pass
    for col in ["approved_by INTEGER", "needs_cover INTEGER DEFAULT 0", "cover_reminder_due TEXT"]:
        try:
            conn.execute(f"ALTER TABLE off_days ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reassigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT,
            date TEXT,
            chatter TEXT,
            fans TEXT,
            created_at TEXT,
            done INTEGER DEFAULT 0,
            channel_id INTEGER,
            user_id INTEGER,
            ticket_msg_id INTEGER,
            overview_msg_id INTEGER
        )
        """
    )
    for col in ["done INTEGER DEFAULT 0", "channel_id INTEGER", "user_id INTEGER", "ticket_msg_id INTEGER", "overview_msg_id INTEGER", "kind TEXT DEFAULT 'sale'"]:
        try:
            conn.execute(f"ALTER TABLE reassigns ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    conn.close()


def migrate_from_json():
    if not os.path.exists(OFF_DAYS_FILE):
        return
    try:
        with open(OFF_DAYS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            data = []
    except Exception as e:
        print("[DB] čitanje off_days.json nije uspelo:", e)
        return
    conn = _db()
    inserted = 0
    for e in data:
        if not e.get("date"):
            continue
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO off_days (user_id, username, date, shift, message_id, confirmed, group_id) VALUES (?,?,?,?,?,?,?)",
                (
                    e.get("user_id"),
                    e.get("username"),
                    e.get("date"),
                    e.get("shift"),
                    e.get("message_id"),
                    1 if e.get("confirmed") else 0,
                    None,
                ),
            )
            if cur.rowcount:
                inserted += 1
        except Exception:
            continue
    conn.commit()
    conn.close()
    try:
        os.rename(OFF_DAYS_FILE, OFF_DAYS_FILE + ".migrated")
    except Exception:
        pass
    if inserted:
        print(f"[DB] migrirano {inserted} off dana iz off_days.json u bazu")


def clear_reassigns_once():
    """Jednokratno: označi sve postojeće reassignove kao done."""
    conn = _db()
    row = conn.execute("SELECT value FROM state WHERE key='reassigns_cleared_2026_09'").fetchone()
    if row:
        conn.close()
        return
    cur = conn.execute("UPDATE reassigns SET done=1 WHERE done=0")
    conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('reassigns_cleared_2026_09', '1')")
    conn.commit()
    conn.close()
    print(f"[DB] reassign cleanup: {cur.rowcount} označeno kao done")


def load_off_days():
    global off_days
    init_db()
    migrate_from_json()
    clear_reassigns_once()
    conn = _db()
    rows = conn.execute(
        "SELECT user_id, username, date, shift, message_id, confirmed, group_id, channel_id, approved_by, needs_cover, cover_reminder_due FROM off_days ORDER BY date"
    ).fetchall()
    conn.close()
    off_days = [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "date": r["date"],
            "shift": r["shift"],
            "message_id": r["message_id"],
            "confirmed": bool(r["confirmed"]),
            "group_id": r["group_id"],
            "channel_id": r["channel_id"],
            "approved_by": r["approved_by"],
            "needs_cover": r["needs_cover"] or 0,
            "cover_reminder_due": r["cover_reminder_due"],
        }
        for r in rows
    ]


def save_off_days():
    conn = _db()
    conn.execute("DELETE FROM off_days")
    for e in off_days:
        conn.execute(
            "INSERT INTO off_days (user_id, username, date, shift, message_id, confirmed, group_id, channel_id, approved_by, needs_cover, cover_reminder_due) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                e.get("user_id"),
                e.get("username"),
                e.get("date"),
                e.get("shift"),
                e.get("message_id"),
                1 if e.get("confirmed") else 0,
                e.get("group_id"),
                e.get("channel_id"),
                e.get("approved_by"),
                1 if e.get("needs_cover") else 0,
                e.get("cover_reminder_due"),
            ),
        )
    conn.commit()
    conn.close()


def get_state(key):
    conn = _db()
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None


def set_state(key, value):
    conn = _db()
    conn.execute(
        "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value)
    )
    conn.commit()
    conn.close()


def get_user_shift(member):
    found = [name for name, rid in SHIFT_ROLES.items() if any(r.id == rid for r in member.roles)]
    if len(found) == 1:
        return found[0]
    if len(found) == 0:
        return None
    return "multiple"


# Praznici: neograničen broj ljudi može biti off (dan se nikad ne vodi kao "zauzet")
HOLIDAY_DATES = {"2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04", "2027-01-07"}
HOLIDAY_COUNT_IN_LIMIT = True    # praznični off SE RAČUNA u MAX_OFF_PER_MONTH (4)
HOLIDAY_EXCLUSIVE = [("2027-01-01", "2027-01-07")]  # ista osoba ne može oba


def holiday_conflict(user_id, new_isos):
    """Vrati poruku greške ako bi osoba imala oba datuma iz nekog HOLIDAY_EXCLUSIVE para."""
    have = {e.get("date") for e in off_days if e.get("user_id") == user_id} | set(new_isos)
    for a, b in HOLIDAY_EXCLUSIVE:
        if a in have and b in have:
            fa = datetime.strptime(a, "%Y-%m-%d").strftime("%d.%m.")
            fb = datetime.strptime(b, "%Y-%m-%d").strftime("%d.%m.")
            return f"❌ Ne možeš uzeti off i {fa} i {fb} — za praznike možeš samo jedan od ta dva dana."
    return None


MAX_OFF_PER_SHIFT_DAY = 2  # koliko ljudi iz iste smene sme biti off istog dana


def taken_dates_for_shift(shift):
    """Dan je 'zauzet' tek kad je već MAX_OFF_PER_SHIFT_DAY različitih ljudi iz te smene off."""
    out = set()
    if shift == "staff":
        return out  # staff off ne blokiraju ni chatterski ni međusobni dani
    today = _local_now().date()
    per_day = {}
    for e in off_days:
        if e.get("shift") == shift and e.get("date") not in HOLIDAY_DATES:
            try:
                d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                if d >= today:
                    per_day.setdefault(d, set()).add(e.get("user_id"))
            except Exception:
                pass
    for d, users in per_day.items():
        if len(users) >= MAX_OFF_PER_SHIFT_DAY:
            out.add(d)
    return out


MAX_OFF_PER_MONTH = 4


def count_month_off_days(user_id, month=None):
    """Broj off dana korisnika u datom mesecu (YYYY-MM); podrazumevano tekući mesec."""
    month = month or _local_now().strftime("%Y-%m")
    return len(month_off_dates(user_id, month))


def month_off_dates(user_id, month):
    """Jedinstveni off datumi korisnika u mesecu (duplikati se ne broje dvaput)."""
    return sorted({
        e.get("date") for e in off_days
        if e.get("user_id") == user_id and (e.get("date") or "").startswith(month)
        and (HOLIDAY_COUNT_IN_LIMIT or e.get("date") not in HOLIDAY_DATES)
    })


def build_date_range():
    today = _local_now().date()
    start = today + timedelta(days=2)  # prvi dostupan dan = prekosutra
    return [start + timedelta(days=i) for i in range(60)]  # narednih 60 dana


load_off_days()

# ==== anti-spam za AI pozive ====
AI_BLOCKED_UNTIL = None


def ai_available():
    return (AI_BLOCKED_UNTIL is None) or (datetime.utcnow() >= AI_BLOCKED_UNTIL)


def backoff_ai(minutes=30):
    global AI_BLOCKED_UNTIL
    AI_BLOCKED_UNTIL = datetime.utcnow() + timedelta(minutes=minutes)


async def safe_generate_fus(mm_line: str, channel_id: int) -> list[str]:
    """Proba AI, ako ne moze ili nema AI, pada na offline, bez rate limita."""
    # ako nema AI ili smo u backoff stanju → offline
    if (not USE_AI_FU) or (not client) or (not ai_available()):
        fus = await generate_fus_offline(mm_line)
        print(f"[AI_FU] offline only, got {len(fus)} fus")
        return fus
    try:
        fus = await generate_fus(mm_line)
        if fus:
            print(f"[AI_FU] ai ok, got {len(fus)} fus")
            return fus
        print("[AI_FU] ai returned empty, using offline fallback")
        return await generate_fus_offline(mm_line)
    except Exception as e:
        text = str(e).lower()
        if "insufficient_quota" in text or "error code: 429" in text or "quota" in text:
            backoff_ai(60)
            print("[AI_FU] quota hit, switching to offline for 60 minutes")
        else:
            print("[AI_FU] fail, offline fallback:", e)
        return await generate_fus_offline(mm_line)


async def generate_fus_offline(mm_line: str) -> list[str]:
    txt = await gen_fu_offline(mm_line)
    lines = [ln for ln in txt.splitlines() if ln.strip().startswith("fu")]
    return lines[:4]





def _local_now():
    """Tačno vreme za Beograd (automatski CET/CEST)"""
    return datetime.now(ZoneInfo("Europe/Belgrade"))









async def sort_team_categories(guild):
    categories = guild.categories
    non_team = [c for c in categories if not c.name.upper().startswith("TEAM ")]
    team = [c for c in categories if c.name.upper().startswith("TEAM ")]
    team_sorted = sorted(team, key=lambda c: c.name.lower())
    start_pos = max(c.position for c in non_team)
    pos = start_pos + 1
    for cat in team_sorted:
        await cat.edit(position=pos)
        pos += 1
        await asyncio.sleep(0.35)
    print("TEAM categories sorted")



# ====== AI/FU HELPERI ======
def _sanitize_mm_text(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[\U00010000-\U0010ffff]", "", s)  # skini emojije (van BMP)
    s = s.replace("—", " ").replace("-", " ")  # zabrana crtica i duge crte
    s = re.sub(r"\s+", " ", s)
    return s


async def gen_fu_offline(question: str) -> str:
    q = _sanitize_mm_text(question)
    if any(k in q for k in ["bath", "shower", "tub"]):
        fu1 = "fu1: you like it hot or just steamy"
        fu2 = "fu2: i’ll sit on the edge and make the water useless"
        fu3 = "fu3: which part do you soap first when i step in"
    elif any(k in q for k in ["bed", "couch", "sofa", "ride"]):
        fu1 = "fu1: on your lap or on my face"
        fu2 = "fu2: i bounce till your legs shake"
        fu3 = "fu3: how long till you beg me to slow down"
    elif any(k in q for k in ["minute", "last", "control", "tease"]):
        fu1 = "fu1: bite or kiss first"
        fu2 = "fu2: i keep you on the edge till you whine"
        fu3 = "fu3: where do you lose control the fastest"
    else:
        banks = [
            (
                "fu1: taster or toucher",
                "fu2: i’ll keep it just out of reach till you ask nice",
                "fu3: where do you want me first",
            ),
            (
                "fu1: slow or rough tonight",
                "fu2: i set the pace you just try to keep up",
                "fu3: what safe word are you not going to use",
            ),
            (
                "fu1: hands behind your back or on my hips",
                "fu2: i make you work for every inch",
                "fu3: what do you want me to say when you break",
            ),
        ]
        fu1, fu2, fu3 = random.choice(banks)
    return f"!mma\n{q}\n\n{fu1}\n{fu2}\n{fu3}"


AI_FU_SYSTEM = (
    "from now on you write engaging follow ups.\n"
    "format and rules:\n"
    "!mma\n"
    "<short simple question already written by the user>\n\n"
    "you never write the question yourself.\n"
    "you only write follow ups for an existing !mma line.\n\n"
    "critical logic:\n"
    "- before writing follow ups you must silently infer the most likely fan reply to the !mma question.\n"
    "- the inferred reply is never shown.\n"
    "- do not answer the !mma question.\n"
    "- do not react directly to the !mma question.\n"
    "- always assume the fan has already replied.\n"
    "- fu1 must react to the inferred fan reply.\n"
    "- for vague questions assume the fan replied with curiosity confusion surprise or a request for clarification.\n"
    "- write follow ups that work for the most likely category of replies rather than one exact reply.\n\n"
    "fu1: response to the inferred fan reply. statement only. no question.\n"
    "fu1.5: open ended question related to fu1.\n"
    "fu2: statement that deepens the conversation.\n"
    "fu2.5: open ended question related to fu2.\n"
    "fu3: final engaging statement.\n"
    "fu3.5: one more open ended question.\n\n"
    "hard style rules:\n"
    "- everything must be in lowercase.\n"
    "- no bold no emojis.\n"
    "- no commas no dashes. only periods and spaces.\n"
    "- vary structure and wording every time.\n"
    "- never repeat lines.\n"
    "- fu1.5 fu2.5 and fu3.5 cannot be answered with yes or no.\n"
    "- never use the phrase either way.\n"
    "- never start with soft intros like ever wondered or what if.\n\n"
    "output rules:\n"
    "- output only fu lines.\n"
    "- never output !mma.\n"
    "- never output the question.\n"
    "- output only lines starting with: fu1: fu1.5: fu2: fu2.5: fu3: fu3.5:\n"
)


def _fu_prompt(mm_line: str) -> str:
    return (
        "user mm line:\n"
        f"!mma {mm_line}\n\n"
        "generate fus for this mm.\n"
        "follow all system rules.\n"
        "do not rewrite the question.\n"
        "do not add anything except fu1 fu1.5 fu2 fu2.5 fu3 fu3.5 lines.\n"
    )


async def generate_fus(mm_line: str) -> list[str]:
    if not client:
        return []
    prompt = _fu_prompt(mm_line)
    # OpenAI python lib je sync; izvrši u thread-u da ne blokira event loop
    def _call():
        rsp = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": AI_FU_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0.9,
            max_tokens=120,
        )
        return rsp.choices[0].message.content.strip()

    text = await asyncio.to_thread(_call)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    labeled, i = [], 1
    for ln in lines:
        if ":" in ln[:8].lower():
            labeled.append(ln)
        else:
            key = (
                "fu1:"
                if i == 1
                else ("fu1.5:" if i == 2 else ("fu2:" if i == 3 else "fu2.5:"))
            )
            labeled.append(f"{key} {ln.lower()}")
        i += 1
    return labeled[:4]


# ---------- ROLE LOOKUP ----------
def norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", (s or "").upper())


def parse_roles_from_text(guild: discord.Guild, text: str) -> list[discord.Role]:
    ids = re.findall(r"<@&(\d+)>", text or "")
    return [guild.get_role(int(x)) for x in ids if guild.get_role(int(x))]


def parse_user_ids(text: str) -> list[int]:
    return [int(x) for x in re.findall(r"<@!?(\d+)>", text or "")]


async def ensure_member(guild: discord.Guild, user_id: int):
    m = guild.get_member(user_id)
    if m:
        return m
    try:
        return await guild.fetch_member(user_id)
    except:
        return None


def member_from_token(guild: discord.Guild, token: str):
    ids = parse_user_ids(token)
    if ids:
        return guild.get_member(ids[0]) or None
    cleaned = token.replace("@", "").strip()
    if not cleaned:
        return None
    for m in guild.members:
        if m.display_name.lower() == cleaned.lower() or (
            m.name and m.name.lower() == cleaned.lower()
        ):
            return m
    target = norm(cleaned)
    for m in guild.members:
        if norm(m.display_name) == target or norm(m.name) == target:
            return m
    return None


def can_touch_role(bot_member: discord.Member, role: discord.Role) -> bool:
    if role is None:
        return False
    if role.is_default():
        return False
    if role.managed:
        return False
    return bot_member.guild_permissions.manage_roles and bot_member.top_role > role


def why_blocked(bot_member: discord.Member, role: discord.Role):
    r = []
    if role.is_default():
        r.append("everyone")
    if role.managed:
        r.append("managed")
    if not bot_member.guild_permissions.manage_roles:
        r.append("no Manage Roles")
    if bot_member.top_role <= role:
        r.append("bot below role")
    return r or ["ok"]


# ==================== PERMISSION CHECKS ====================
SUPER_ROLE_ID = 1410962105749995591  # supervisor — sme sve što i admin/manager


def _is_super(member):
    return any(r.id == SUPER_ROLE_ID for r in getattr(member, "roles", []))


def need_manage_roles():
    def predicate(interaction: discord.Interaction):
        gp = interaction.user.guild_permissions
        if gp.manage_roles or gp.administrator or _is_super(interaction.user):
            return True
        raise app_commands.CheckFailure("treba ti Manage Roles.")

    return app_commands.check(predicate)


def need_off_manager():
    async def predicate(interaction: discord.Interaction):
        if any(r.id == OFF_CANCEL_ROLE_ID for r in interaction.user.roles) or _is_super(interaction.user):
            return True
        await interaction.response.send_message("Samo manager rola može ovo.", ephemeral=True)
        return False

    return app_commands.check(predicate)


def need_manage_channels():
    async def predicate(interaction: discord.Interaction):
        if not (interaction.user.guild_permissions.manage_channels or _is_super(interaction.user)):
            await interaction.response.send_message(
                "Nemaš Manage Channels permisiju.", ephemeral=True
            )
            return False
        return True

    return app_commands.check(predicate)




async def safe_add_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
):
    added = []
    for i in range(0, len(roles), CHUNK_SIZE):
        chunk = roles[i : i + CHUNK_SIZE]
        for attempt in range(1, RETRIES + 1):
            try:
                if chunk:
                    await member.add_roles(*chunk, reason=reason)
                    added.extend(chunk)
                await asyncio.sleep(SLEEP_BETWEEN_CALLS)
                break
            except discord.Forbidden:
                raise
            except Exception:
                if attempt >= RETRIES:
                    raise
                await asyncio.sleep(RETRY_BASE_SLEEP * attempt)
    return added


async def safe_remove_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
):
    removed = []
    for i in range(0, len(roles), CHUNK_SIZE):
        chunk = roles[i : i + CHUNK_SIZE]
        for attempt in range(1, RETRIES + 1):
            try:
                if chunk:
                    await member.remove_roles(*chunk, reason=reason)
                    removed.extend(chunk)
                await asyncio.sleep(SLEEP_BETWEEN_CALLS)
                break
            except discord.Forbidden:
                raise
            except Exception:
                if attempt >= RETRIES:
                    raise
                await asyncio.sleep(RETRY_BASE_SLEEP * attempt)
    return removed


@tree.command(description="dodeli više rola jednom useru", guild=GUILD_OBJ)
@need_manage_roles()
async def assign(interaction: discord.Interaction, user: discord.Member, roles: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    role_objs = parse_roles_from_text(guild, roles)
    if not role_objs:
        return await interaction.followup.send(
            "pinguj role: @Role1 @Role2", ephemeral=True
        )
    ok = [r for r in role_objs if can_touch_role(bot_member, r)]
    bad = [r for r in role_objs if r not in ok]
    try:
        added = await safe_add_roles(user, ok, reason=f"by {interaction.user}")
        msg = [
            f"dodato {user.display_name}: {', '.join(r.name for r in added) or 'ništa'}"
        ]
        for r in bad:
            msg.append(f"preskočeno {r.name}: {' / '.join(why_blocked(bot_member, r))}")
        await interaction.followup.send(
            "```\n" + "\n".join(msg) + "\n```", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"fail: {e}", ephemeral=True)

# ========== /d - Brisanje trenutnog kanala (bez potvrde) ==========
@tree.command(
    name="d",
    description="Briše trenutni kanal u kojem se komanda koristi",
    guild=GUILD_OBJ
)
@need_manage_channels()
async def delete_channel(interaction: discord.Interaction):
    channel = interaction.channel

    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("❌ Ova komanda radi samo u tekstualnim kanalima.", ephemeral=True)
        return

    channel_name = channel.name

    try:
        # Prvo odgovori, pa onda obriši
        await interaction.response.send_message(
            f"🗑 Brišem kanal `{channel_name}`...",
            ephemeral=True
        )
        await asyncio.sleep(0.8)  # malo vremena da se poruka pošalje
        await channel.delete(reason=f"/d by {interaction.user}")
    except discord.Forbidden:
        await interaction.followup.send("❌ Nemam dozvolu da obrišem ovaj kanal.", ephemeral=True)
    except Exception as e:
        try:
            await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)
        except:
            pass

# ========== /dcat - BRISANJE KANALA + KATEGORIJE ==========
@tree.command(
    name="dcat",
    description="Briše trenutni kanal + celu kategoriju u kojoj se nalazi (OPREZNO!)",
    guild=GUILD_OBJ
)
@need_manage_channels()  # ili @need_admin() ako imaš tu dekorator
async def dcat(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    channel = interaction.channel
    if not channel:
        await interaction.followup.send("❌ Nije moguće dohvatiti kanal.", ephemeral=True)
        return

    category = channel.category
    if not category:
        await interaction.followup.send("❌ Ovaj kanal nije u kategoriji.", ephemeral=True)
        return

    channel_name = channel.name
    category_name = category.name
    channel_count = len(category.channels)

    try:
        # Prvo šaljemo potvrdu
        await interaction.followup.send(
            f"🗑 **Brišem kanal** `{channel_name}`\n"
            f"📁 **I kategoriju** `{category_name}` (ima {channel_count} kanala)\n\n"
            f"**Ovo se ne može vratiti!** Potvrdi sa `da` ako si siguran.",
            ephemeral=True
        )

        # Čekamo potvrdu od korisnika (30 sekundi)
        def check(msg):
            return msg.author == interaction.user and msg.channel == interaction.channel and msg.content.lower() in ["da", "yes", "ok"]

        try:
            msg = await bot.wait_for('message', check=check, timeout=30.0)
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Vreme je isteklo. Ništa nije obrisano.", ephemeral=True)
            return

        # Brisanje
        await channel.delete(reason=f"dcat by {interaction.user}")
        await asyncio.sleep(1)  # malo pauze

        await category.delete(reason=f"dcat by {interaction.user}")

        await interaction.followup.send(
            f"✅ **Uspešno obrisano!**\n"
            f"Kanal: `{channel_name}`\n"
            f"Kategorija: `{category_name}`",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.followup.send("❌ Nemam dozvolu da brišem kanale/kategorije.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)

@tree.command(description="skini konkretne role sa usera", guild=GUILD_OBJ)
@need_manage_roles()
async def deassign(interaction: discord.Interaction, user: discord.Member, roles: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    role_objs = parse_roles_from_text(guild, roles)
    if not role_objs:
        return await interaction.followup.send(
            "pinguj role: @Role1 @Role2", ephemeral=True
        )
    ok = [r for r in role_objs if can_touch_role(bot_member, r)]
    bad = [r for r in role_objs if r not in ok]
    try:
        removed = await safe_remove_roles(user, ok, reason=f"by {interaction.user}")
        msg = [
            f"skinuto {user.display_name}: {', '.join(r.name for r in removed) or 'ništa'}"
        ]
        for r in bad:
            msg.append(f"preskočeno {r.name}: {' / '.join(why_blocked(bot_member, r))}")
        await interaction.followup.send(
            "```\n" + "\n".join(msg) + "\n```", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"fail: {e}", ephemeral=True)


@tree.command(description="skini sve role koje bot sme (jedan user)", guild=GUILD_OBJ)
@need_manage_roles()
async def clean(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    removable = [r for r in user.roles if can_touch_role(bot_member, r)]
    blocked = [r for r in user.roles if r not in removable and not r.is_default()]
    if not removable:
        return await interaction.followup.send(
            f"nema šta da skidam sa {user.display_name}", ephemeral=True
        )
    removed = await safe_remove_roles(user, removable, reason=f"by {interaction.user}")
    msg = [
        f"obrisano {user.display_name}: {', '.join(r.name for r in removed) or 'ništa'}"
    ]
    if blocked:
        msg.append("preskočeno:")
        for r in blocked:
            msg.append(f"- {r.name}: {' / '.join(why_blocked(bot_member, r))}")
    await interaction.followup.send("```\n" + "\n".join(msg) + "\n```", ephemeral=True)

# ========== /migrateprefix - Zamena TEAM → > prefix ==========
@tree.command(
    name="migrateprefix",
    description="Jednokratno: menja sve TEAM role u > prefix",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def migrate_prefix(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    bot_member = guild.me

    # Pronalazimo sve TEAM role
    team_roles = [
        r for r in guild.roles 
        if r.name.upper().startswith("TEAM ") 
        and r < bot_member.top_role 
        and not r.managed
    ]

    if not team_roles:
        return await interaction.followup.send("❌ Nisam pronašao nijednu TEAM rolu.", ephemeral=True)

    await interaction.followup.send(
        f"🔄 Počinjem migraciju **{len(team_roles)}** rola...\n"
        "Ovo može potrajati. Ne zatvaraj Discord.",
        ephemeral=True
    )

    success = 0
    errors = []

    for role in team_roles:
        try:
            old_name = role.name
            new_name = ">" + old_name[5:].strip()  # TEAM XXX → >XXX

            if new_name == old_name:
                continue

            await role.edit(name=new_name, reason=f"Migrate prefix by {interaction.user}")
            success += 1
            print(f"✅ {old_name} → {new_name}")
            await asyncio.sleep(1.2)  # da ne bi rate limit

        except discord.Forbidden:
            errors.append(f"❌ Nema permisiju za: {role.name}")
        except Exception as e:
            errors.append(f"❌ Greška kod {role.name}: {e}")

    # Završni izveštaj
    embed = discord.Embed(
        title="✅ Migracija prefixa završena",
        color=0x00ff88
    )
    embed.add_field(name="Uspešno promenjeno", value=f"{success}/{len(team_roles)} rola", inline=False)

    if errors:
        embed.add_field(name="Greške", value="\n".join(errors[:15]), inline=False)  # max 15 grešaka

    embed.set_footer(text=f"Izvršio: {interaction.user}")

    await interaction.followup.send(embed=embed)

@tree.command(
    name="a", description="batch assign: @u1 @r1 @r2 ; @u2 @r3 ...", guild=GUILD_OBJ
)
@need_manage_roles()
async def a_batch(interaction: discord.Interaction, payload: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    text = payload.replace(";", " ")
    tokens = re.findall(r"<@!?(\d+)>|<@&(\d+)>", text)
    batches, current_uid, current_roles = [], None, []
    for uid, rid in tokens:
        if uid:
            if current_uid and current_roles:
                batches.append((current_uid, current_roles))
                current_roles = []
            current_uid = int(uid)
        else:
            role = guild.get_role(int(rid))
            if current_uid:
                current_roles.append(role)
    if current_uid and current_roles:
        batches.append((current_uid, current_roles))
    if not batches:
        return await interaction.followup.send(
            "nisam našao user+role kombinacije", ephemeral=True
        )
    lines = []
    for idx, (uid, roles) in enumerate(batches, start=1):
        member = await ensure_member(guild, uid)
        if not member:
            lines.append(f"[{idx}] user nije nađen")
            continue
        ok = [r for r in roles if can_touch_role(bot_member, r)]
        try:
            added = await safe_add_roles(
                member, ok, reason=f"batch by {interaction.user}"
            )
            lines.append(
                f"[{idx}] {member.display_name} dodato: {', '.join(r.name for r in added) or 'ništa'}"
            )
        except Exception as e:
            lines.append(f"[{idx}] {member.display_name} FAIL: {e}")
        if idx % PROGRESS_EVERY_N == 0:
            await interaction.followup.send(
                f"napredak: {idx}/{len(batches)} gotovih…", ephemeral=True
            )
    msg = "rezime:\n" + "\n".join(lines)
    for i in range(0, len(msg), 1800):
        await interaction.followup.send(f"```\n{msg[i:i+1800]}\n```", ephemeral=True)


@tree.command(
    name="cleanmulti",
    description="clean više usera; zadrži navedene role (keep)",
    guild=GUILD_OBJ,
)
@need_manage_roles()
async def clean_multi(interaction: discord.Interaction, users: str, keep: str = ""):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    user_ids = parse_user_ids(users)
    keep_roles = parse_roles_from_text(guild, keep or "")
    keep_ids = {r.id for r in keep_roles}
    if not user_ids:
        return await interaction.followup.send("nisi tagovao korisnike", ephemeral=True)
    lines = []
    for idx, uid in enumerate(user_ids, start=1):
        member = await ensure_member(guild, uid)
        if not member:
            lines.append(f"[{idx}] user nije nađen")
            continue
        removable = [
            r
            for r in member.roles
            if can_touch_role(bot_member, r) and r.id not in keep_ids
        ]
        blocked = [
            r
            for r in member.roles
            if (r.id in keep_ids)
            or (not can_touch_role(bot_member, r) and not r.is_default())
        ]
        try:
            removed = await safe_remove_roles(
                member, removable, reason=f"cleanmulti by {interaction.user}"
            )
            ok_names = ", ".join(r.name for r in removed) if removed else "ništa"
            if blocked:
                why = "; ".join(
                    f"{r.name} [{' / '.join(['KEEP'] if r.id in keep_ids else why_blocked(bot_member, r))}]"
                    for r in blocked
                    if r
                )
                lines.append(
                    f"[{idx}] {member.display_name} obrisano: {ok_names} preskočeno: {why}"
                )
            else:
                lines.append(f"[{idx}] {member.display_name} obrisano: {ok_names}")
        except Exception as e:
            lines.append(f"[{idx}] {member.display_name} FAIL: {e}")
        if idx % PROGRESS_EVERY_N == 0:
            await interaction.followup.send(
                f"napredak: {idx}/{len(user_ids)} gotovih…", ephemeral=True
            )
    msg = "rezime /cleanmulti:\n" + "\n".join(lines)
    for i in range(0, len(msg), 1800):
        await interaction.followup.send(f"```\n{msg[i:i+1800]}\n```", ephemeral=True)


# ---------- /farm (modal forma) ----------
# Maksimalan broj podsetnika sa tagom (off day potvrda i farm potvrda)
MAX_TAG_REMINDERS = 6
FARM_REMINDER_TIMES = [3600, 7200, 10800, 14400, 18000, 21600][:MAX_TAG_REMINDERS]  # 1h..6h
farm_reminders = {}  # message_id -> {"user_id", "channel_id", "created_at", "sent":[b,b,b], "done": bool}


class FarmModal(Modal, title="Farm unos"):
    def __init__(self, opener: discord.Member):
        super().__init__(timeout=None)
        self.opener = opener
        self.amount = TextInput(
            label="Iznos", placeholder="npr. 25 ili $25", required=True, max_length=32
        )
        self.model_name = TextInput(
            label="Ime modela",
            placeholder="npr. cami / haley / ...",
            required=True,
            max_length=100,
        )
        self.fan_username = TextInput(
            label="Username fana",
            placeholder="npr. @fan123 ili fan#0001",
            required=True,
            max_length=100,
        )
        self.more_details = TextInput(
            label="Više detalja",
            style=TextStyle.paragraph,
            placeholder="optionalno: linkovi, napomena…",
            required=False,
            max_length=1000,
        )
        self.add_item(self.amount)
        self.add_item(self.model_name)
        self.add_item(self.fan_username)
        self.add_item(self.more_details)

    async def on_submit(self, interaction: discord.Interaction):
        farm_roles = " ".join(
            f"<@&{rid}>" for rid in [1410958063824801802, 1410962105749995591, 1474070997274464379]
        )
        lines = [
            f"**Novi farm unos** (by {self.opener.mention}):",
            f"- Iznos: `{self.amount.value.strip()}`",
            f"- Model: `{self.model_name.value.strip()}`",
            f"- Fan: `{self.fan_username.value.strip()}`",
        ]
        extra = self.more_details.value.strip() if self.more_details.value else ""
        if extra:
            lines.append(f"- Detalji: {extra}")

        # 1) forma (bez pitanja)
        await interaction.response.send_message("\n".join(lines))
        msg = await interaction.original_response()
        try:
            await msg.add_reaction("✅")
            await msg.add_reaction("🚫")
        except:
            pass

        # 2) pitanje + tag onog ko je poslao + ✅ react + reminder tracking
        try:
            q_msg = await interaction.channel.send(
                f"**Pitanje:** da li je fan dodat na odgovarajuće liste i da li su ažurirane beleške o istom?\n{self.opener.mention}"
            )
            await q_msg.add_reaction("✅")
            farm_reminders[q_msg.id] = {
                "user_id": self.opener.id,
                "channel_id": interaction.channel.id,
                "created_at": time.time(),
                "sent": [False] * len(FARM_REMINDER_TIMES),
                "done": False,
            }
        except Exception as e:
            print("[FARM] question send fail:", e)

        # 3) zasebna poruka sa tagom rola
        try:
            await interaction.channel.send(farm_roles)
        except Exception as e:
            print("[FARM] role ping fail:", e)


@tree.command(name="farm", description="Otvori formu za farm unos", guild=GUILD_OBJ)
async def farm(interaction: discord.Interaction):
    await interaction.response.send_modal(FarmModal(opener=interaction.user))


# ========== QC - JEDNOSTAVNA VERZIJA SA ČUVANJEM PODATAKA ==========
@tree.command(name="dailyqc", description="Pošalji Daily QC listu chattera", guild=GUILD_OBJ)
async def qc(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Daily QC - Unos chattera**\n\n"
        "Pošalji listu chattera (jedno ime po liniji):",
        ephemeral=True
    )

    def check(m):
        return m.author.id == interaction.user.id and m.channel.id == interaction.channel.id

    try:
        msg = await bot.wait_for('message', check=check, timeout=300)
        
        chatters = [line.strip() for line in msg.content.strip().split("\n") if line.strip()]
        
        if not chatters:
            return await interaction.followup.send("❌ Nisi uneo nijednog chattera.", ephemeral=True)

        now = datetime.now()

        # === ČUVANJE ZA /QCURRENT ===
        month_key = (now.year, now.month, interaction.user.id)
        qc_history[month_key].append({
            'date': now.day,
            'count': len(chatters),
            'timestamp': now
        })

        # Broj QC-a ovog meseca
        monthly_count = len(qc_history[month_key])

        # Pravljenje reporta
        report = f"**qc broj {monthly_count} ovog meseca**\n"
        report += f"**Datum i vreme:** {now.strftime('%d.%m.%Y %H:%M')}\n"
        report += f"**Broj chattera:** {len(chatters)}\n"
        report += f"**Popunio:** {interaction.user.mention}\n\n"
        report += "**Chatteri:**\n"
        
        for i, chatter in enumerate(chatters, 1):
            report += f"{i}. {chatter}\n"

        qc_channel = interaction.guild.get_channel(1493996105380266114)
        if qc_channel:
            await qc_channel.send(report)
            await qc_channel.send(
                f"<@{923657835164889119}> <@{886983698321391667}> "
                f"**Daily QC je poslat (broj {monthly_count} ovog meseca).**"
            )

        await interaction.followup.send(
            f"✅ QC uspešno poslat (ovo je tvoj **{monthly_count}.** QC ovog meseca).", 
            ephemeral=True
        )

    except asyncio.TimeoutError:
        await interaction.followup.send("Vreme za unos liste je isteklo.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)



# ========== /qc — QC REPORT (editor: svaka sekcija posebno, napred/nazad, slike po sekciji) ==========
QC_FOOTER = "NAKON SVAKOG POSLATOG QC REPORTA NEOPHODNO JE DA REAGUJES NA PORUKU I DA DAS SVOJ FEEDBACK NA POSLAT QC REPORT"
QC_SECTIONS = [
    ("mms", "MMS:"),
    ("mmppv", "MMPPVS:"),
    ("bads", "BADs"),
    ("goods", "GOODs"),
    ("fixed", "ISPRAVLJENO OD PROSLOG QC-A:"),
    ("repeat", "PONAVLJA SE:"),
    ("concl", "ZAKLJUCAK"),
]
QC_LABELS = dict(QC_SECTIONS)
_qc_drafts = {}  # user_id -> {chatter, datum, text{}, imgs{}, editor}


async def qc_date_autocomplete(interaction: discord.Interaction, current: str):
    today = _local_now().date()
    out = []
    for i in range(0, 8):
        d = today - timedelta(days=i)
        lab = "DANAS" if i == 0 else ("JUČE" if i == 1 else SR_WEEKDAYS[d.weekday()])
        out.append(app_commands.Choice(name=f"{d.strftime('%d.%m.%Y')} — {lab}", value=d.strftime("%d.%m.%Y")))
    return out


def _qc_render(d):
    lines = [f"📝 **QC ZA: {d['chatter']} {d['datum']}**", "Klikni sekciju da je upišeš ili izmeniš (možeš da se vraćaš koliko hoćeš).", ""]
    for key, label in QC_SECTIONS:
        val = (d["text"].get(key) or "").strip()
        n = len(d["imgs"].get(key, []))
        mark = "✅" if val or n else "⬜"
        prev = (val[:70] + "…") if len(val) > 70 else val
        lines.append(f"{mark} **{label}** {('📎' + str(n)) if n else ''} {('— ' + prev) if prev else ''}")
    lines += ["", "📎 Slike: samo ih pošalji u ovaj kanal (Add photo → izaberi iz foldera, može više odjednom) — bot ih sam ubacuje u BADs i briše tvoju poruku."]
    return "\n".join(lines)


async def _qc_refresh(d):
    try:
        await d["editor"].edit_original_response(content=_qc_render(d), view=QCEditorView(d["uid"]))
    except Exception:
        pass


class QCSectionModal(discord.ui.Modal):
    def __init__(self, uid, key):
        super().__init__(title=QC_LABELS[key][:45], timeout=1800)
        self.uid, self.key = uid, key
        cur = _qc_drafts.get(uid, {}).get("text", {}).get(key, "")
        self.field = discord.ui.TextInput(
            label=QC_LABELS[key][:45], style=discord.TextStyle.paragraph, required=False,
            max_length=3500, default=cur or None,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        d = _qc_drafts.get(self.uid)
        if not d:
            return await interaction.response.send_message("❌ Draft je istekao — pokreni /qc ponovo.", ephemeral=True)
        d["text"][self.key] = self.field.value
        await interaction.response.edit_message(content=_qc_render(d), view=QCEditorView(self.uid))


class _QCSecButton(discord.ui.Button):
    def __init__(self, uid, key, row):
        super().__init__(label=QC_LABELS[key].rstrip(":")[:30], style=discord.ButtonStyle.secondary, row=row)
        self.uid, self.key = uid, key

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            return await interaction.response.send_message("❌ Nije tvoj QC.", ephemeral=True)
        await interaction.response.send_modal(QCSectionModal(self.uid, self.key))


QC_IMG_SECTION = "bads"


async def qc_capture_images(message):
    """Dok je /qc otvoren: svaka slika koju autor pošalje u isti kanal ide u BADs (poruka se briše)."""
    d = _qc_drafts.get(message.author.id)
    if not d or not message.attachments or message.channel.id != d.get("channel_id"):
        return False
    got = 0
    for att in message.attachments:
        if (att.content_type or "").startswith("image") or att.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            try:
                d["imgs"].setdefault(QC_IMG_SECTION, []).append((att.filename, await att.read()))
                got += 1
            except Exception as e:
                print("[QC] img read fail:", e, flush=True)
    if not got:
        return False
    try:
        await message.delete()
    except Exception:
        pass
    await _qc_refresh(d)
    return True


class QCEditorView(discord.ui.View):
    def __init__(self, uid):
        super().__init__(timeout=3600)
        self.uid = uid
        for i, (key, _) in enumerate(QC_SECTIONS):
            self.add_item(_QCSecButton(uid, key, row=0 if i < 4 else 1))

    def _mine(self, interaction):
        return interaction.user.id == self.uid and self.uid in _qc_drafts

    @discord.ui.button(label="Obriši slike", emoji="🗑", style=discord.ButtonStyle.secondary, row=2)
    async def clear_imgs(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._mine(interaction):
            return await interaction.response.send_message("❌ Nema aktivnog QC-a.", ephemeral=True)
        d = _qc_drafts[self.uid]
        d["imgs"] = {}
        await interaction.response.edit_message(content=_qc_render(d), view=QCEditorView(self.uid))

    @discord.ui.button(label="Pošalji", emoji="✅", style=discord.ButtonStyle.success, row=2)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._mine(interaction):
            return await interaction.response.send_message("❌ Nema aktivnog QC-a.", ephemeral=True)
        d = _qc_drafts[self.uid]
        if not (d["text"].get("concl") or "").strip():
            return await interaction.response.send_message("❌ Popuni ZAKLJUCAK pre slanja.", ephemeral=True)
        _qc_drafts.pop(self.uid, None)
        await interaction.response.edit_message(content="✅ QC report poslat.", view=None)
        import io
        ch = interaction.channel
        buf = f"QC ZA: {d['chatter']} {d['datum']}\n\n"

        async def flush(text):
            for i in range(0, len(text), 1900):
                part = text[i:i + 1900]
                if part.strip():
                    await ch.send(part, allowed_mentions=discord.AllowedMentions.none())

        for key, label in QC_SECTIONS:
            buf += f"{label}\n\n{(d['text'].get(key) or '').strip() or '-'}\n\n"
            imgs = d["imgs"].get(key) or []
            if imgs:
                await flush(buf)
                buf = ""
                for j in range(0, len(imgs), 10):
                    files = [discord.File(io.BytesIO(b), filename=fn) for fn, b in imgs[j:j + 10]]
                    await ch.send(files=files)
        buf += QC_FOOTER
        await flush(buf)
        try:
            await asyncio.to_thread(qc_log_insert, self.uid, d['chatter'], d['datum'], ch.id, getattr(ch, 'name', ''))
        except Exception as e:
            print('[QC] log fail:', e, flush=True)

    @discord.ui.button(label="Otkaži", emoji="❌", style=discord.ButtonStyle.danger, row=2)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.uid:
            return await interaction.response.send_message("❌ Nije tvoj QC.", ephemeral=True)
        _qc_drafts.pop(self.uid, None)
        await interaction.response.edit_message(content="❌ QC otkazan.", view=None)


# ========== QC COMPLIANCE: svaki radni dan bar jedan /qc report (bilo koji kanal) ==========
QC_PEOPLE = {
    424921277212393472: "ticket-rema",
    # 410482844469821470: "ticket-razor",   # od 04.12.2026 ne radi QC
    # 198739070665359361: "ticket-ikachu",  # od 04.12.2026 ne radi QC
}
QC_MIN_PER_DAY = 1
QC_PERIOD_DAYS = 2  # provera na svaka 2 dana (period = 2 radna dana)
QC_PERIOD_ANCHOR = "2026-12-06"  # prvi 2-dnevni period: 06.12 + 07.12
QC_MIN_PER_PERIOD = 1  # min. broj /qc za period (ispod = opomena/penal)
QC_CHECK_HOUR = 10  # u 10h dan posle kraja perioda (Beograd)
QC_TRACK_FROM = "2026-11-23"  # brojanje kreće od ovog dana (pre toga nije bilo loga)
QC_DAY_CUTOFF_H = 3  # radni dan traje do 03:00 sledećeg dana (after smena se završava u 02:00)


def _qc_log_db():
    conn = _db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qc_log (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chatter TEXT, "
        "report_date TEXT, sent_day TEXT, sent_at TEXT, channel_id INTEGER, channel_name TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qc_miss (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, day TEXT, "
        "kind TEXT, n_in_month INTEGER, created_at TEXT, UNIQUE(user_id, day))"
    )
    return conn


def qc_log_insert(user_id, chatter, report_date, channel_id, channel_name):
    now = _local_now()
    conn = _qc_log_db()
    conn.execute(
        "INSERT INTO qc_log (user_id, chatter, report_date, sent_day, sent_at, channel_id, channel_name) VALUES (?,?,?,?,?,?,?)",
        (user_id, chatter, report_date, now.date().isoformat(), now.isoformat(), channel_id, channel_name),
    )
    conn.commit()
    conn.close()


def _qc_count(user_id, day_iso):
    """Broj /qc reporta tog QC-a za radni dan day_iso (od 03:00 tog dana do 03:00 sledećeg), u BILO KOM kanalu."""
    start = datetime.strptime(day_iso, "%Y-%m-%d") + timedelta(hours=QC_DAY_CUTOFF_H)
    end = start + timedelta(days=1)
    conn = _qc_log_db()
    rows = conn.execute("SELECT sent_at FROM qc_log WHERE user_id=? AND sent_day IN (?, ?)",
                        (user_id, day_iso, end.date().isoformat())).fetchall()
    conn.close()
    n = 0
    for r in rows:
        try:
            t = datetime.fromisoformat(r["sent_at"]).replace(tzinfo=None)
        except Exception:
            continue
        if start <= t < end:
            n += 1
    return n


async def qc_recheck_misses():
    """Jednokratno posle izmene pravila: povuci opomene/penale za dane koji po novom pravilu imaju report."""
    if get_state("qc_recheck_v2") == "done":
        return
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    conn = _qc_log_db()
    misses = conn.execute("SELECT id, user_id, day, kind FROM qc_miss").fetchall()
    conn.close()
    for m in misses:
        cnt = await asyncio.to_thread(_qc_count, m["user_id"], m["day"])
        if cnt < QC_MIN_PER_DAY:
            continue
        c2 = _qc_log_db()
        c2.execute("DELETE FROM qc_miss WHERE id=?", (m["id"],))
        c2.commit()
        c2.close()
        ch = _qc_ticket(guild, m["user_id"])
        d_txt = datetime.strptime(m["day"], "%Y-%m-%d").strftime("%d.%m.%Y")
        if ch:
            try:
                await ch.send(f"✅ <@{m['user_id']}> — {m['kind']} za **{d_txt}** je **povučen/a**. "
                              f"Report se sada računa u bilo kom kanalu, a radni dan traje do {QC_DAY_CUTOFF_H}:00 sledećeg dana.",
                              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception as e:
                print("[QC] recheck send fail:", e, flush=True)
        print(f"[QC] recheck: povučen {m['kind']} {m['user_id']} {m['day']}", flush=True)
    set_state("qc_recheck_v2", "done")


def _qc_period_chatters(user_id, first_iso, last_iso):
    """Chatteri za koje je poslat /qc u periodu (po sent_day, uklj. jutro posle zbog 03:00 cutoff-a)."""
    end_iso = (datetime.strptime(last_iso, "%Y-%m-%d") + timedelta(days=1)).date().isoformat()
    conn = _qc_log_db()
    rows = conn.execute("SELECT chatter, sent_at FROM qc_log WHERE user_id=? AND sent_day BETWEEN ? AND ? ORDER BY sent_at",
                        (user_id, first_iso, end_iso)).fetchall()
    conn.close()
    start = datetime.strptime(first_iso, "%Y-%m-%d") + timedelta(hours=QC_DAY_CUTOFF_H)
    end = datetime.strptime(end_iso, "%Y-%m-%d") + timedelta(hours=QC_DAY_CUTOFF_H)
    out = []
    for r in rows:
        try:
            t = datetime.fromisoformat(r["sent_at"]).replace(tzinfo=None)
        except Exception:
            continue
        if start <= t < end:
            out.append(str(r["chatter"] or "?"))
    return out


def _qc_is_off(user_id, day_iso):
    return any(e.get("user_id") == user_id and e.get("date") == day_iso for e in off_days)


def _qc_ticket(guild, user_id):
    want = QC_PEOPLE.get(user_id, "").lower()
    return discord.utils.find(lambda c: c.name.lower() == want, guild.text_channels) if guild else None


@tasks.loop(minutes=5)
async def qc_compliance_loop():
    now = _local_now()
    try:
        await qc_recheck_misses()
    except Exception as e:
        print("[QC] recheck fail:", e, flush=True)
    if now.hour < QC_CHECK_HOUR:
        return
    last_day = now.date() - timedelta(days=1)  # poslednji dan perioda koji je upravo završen
    anchor = datetime.strptime(QC_PERIOD_ANCHOR, "%Y-%m-%d").date()
    if last_day < anchor or ((last_day - anchor).days + 1) % QC_PERIOD_DAYS != 0:
        return
    first_day = last_day - timedelta(days=QC_PERIOD_DAYS - 1)
    period_days = [(first_day + timedelta(days=i)).isoformat() for i in range(QC_PERIOD_DAYS)]
    day = first_day.isoformat()  # qc_miss ključ = prvi dan perioda
    if get_state("qc_compliance_last") == day:
        return
    set_state("qc_compliance_last", day)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    d_txt = f"{first_day.strftime('%d.%m')} – {last_day.strftime('%d.%m.%Y')}"
    for uid in QC_PEOPLE:
        work_days = [d for d in period_days if not _qc_is_off(uid, d)]
        if not work_days:
            continue
        cnt = 0
        for d in work_days:
            cnt += await asyncio.to_thread(_qc_count, uid, d)
        chatters = await asyncio.to_thread(_qc_period_chatters, uid, period_days[0], period_days[-1])
        ch = _qc_ticket(guild, uid)
        summary = (f"📋 QC period **{d_txt}** — <@{uid}> poslao **{cnt}** /qc report(a)"
                   + (f": {', '.join(chatters)}" if chatters else "") + ".")
        if cnt >= QC_MIN_PER_PERIOD:
            if ch:
                try:
                    await ch.send(summary + " ✅", allowed_mentions=discord.AllowedMentions.none())
                except Exception as e:
                    print("[QC] summary send fail:", e, flush=True)
            continue
        month = day[:7]

        def _miss():
            conn = _qc_log_db()
            n = conn.execute("SELECT COUNT(*) AS c FROM qc_miss WHERE user_id=? AND substr(day,1,7)=?", (uid, month)).fetchone()["c"] + 1
            kind = "opomena" if n == 1 else "penal"
            conn.execute("INSERT OR IGNORE INTO qc_miss (user_id, day, kind, n_in_month, created_at) VALUES (?,?,?,?,?)",
                         (uid, day, kind, n, now.isoformat()))
            conn.commit()
            conn.close()
            return n, kind

        n, kind = await asyncio.to_thread(_miss)
        ch = _qc_ticket(guild, uid)
        txt = (
            f"{'⚠️ OPOMENA' if kind == 'opomena' else '💸 PENAL'} — <@{uid}> poslato **{cnt}** /qc reporta za period **{d_txt}** "
            f"(min {QC_MIN_PER_PERIOD}, radni dan do {QC_DAY_CUTOFF_H}:00 sledećeg dana) (propust #{n} ovog meseca).\n"
            + ("Sledeći propušten period ide penal." if kind == "opomena" else "Svaki sledeći propušten period je novi penal.")
        )
        if ch:
            try:
                await ch.send(txt, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception as e:
                print("[QC] miss send fail:", e, flush=True)
        print(f"[QC] miss {uid} {day} {kind} #{n}", flush=True)


@qc_compliance_loop.before_loop
async def _before_qc_compliance():
    await bot.wait_until_ready()


@tree.command(name="qcstat", description="QC: koliko je ko poslao reporta i propusta ovog meseca", guild=GUILD_OBJ)
@need_off_manager()
async def qcstat(interaction: discord.Interaction):
    today = _local_now().date()
    month = today.strftime("%Y-%m")
    conn = _qc_log_db()
    lines = [f"📊 **QC — {today.strftime('%m.%Y')}**", ""]
    for uid, ticket in QC_PEOPLE.items():
        sent = conn.execute("SELECT COUNT(*) AS c FROM qc_log WHERE user_id=? AND substr(sent_day,1,7)=? AND ?<>''", (uid, month, ticket)).fetchone()["c"]
        days = conn.execute("SELECT COUNT(DISTINCT sent_day) AS c FROM qc_log WHERE user_id=? AND substr(sent_day,1,7)=? AND ?<>''", (uid, month, ticket)).fetchone()["c"]
        miss = conn.execute("SELECT day, kind FROM qc_miss WHERE user_id=? AND substr(day,1,7)=? ORDER BY day", (uid, month)).fetchall()
        today_cnt = conn.execute("SELECT COUNT(*) AS c FROM qc_log WHERE user_id=? AND sent_day=? AND ?<>''", (uid, today.isoformat(), ticket)).fetchone()["c"]
        _anc = datetime.strptime(QC_PERIOD_ANCHOR, "%Y-%m-%d").date()
        _ps = _anc + timedelta(days=((today - _anc).days // QC_PERIOD_DAYS) * QC_PERIOD_DAYS) if today >= _anc else today
        per_cnt = sum(_qc_count(uid, (_ps + timedelta(days=i)).isoformat()) for i in range(QC_PERIOD_DAYS))
        miss_txt = ", ".join(f"{datetime.strptime(m['day'], '%Y-%m-%d').strftime('%d.%m')} ({m['kind']})" for m in miss) or "nema"
        lines.append(f"<@{uid}> ({ticket}) — danas: {today_cnt} · period {_ps.strftime('%d.%m')}+: {per_cnt} {'✅' if per_cnt >= QC_MIN_PER_PERIOD else '⏳'} · mesec: {sent} reporta u {days} dana · propusti: {miss_txt}")
    conn.close()
    await interaction.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="qc", description="QC report template (chatter + datum, sekcije, slike)", guild=GUILD_OBJ)
@app_commands.describe(chatter="Ime chattera (slovima)", datum="Datum QC-a (danas ili do 7 dana unazad)")
@app_commands.autocomplete(datum=qc_date_autocomplete)
async def qc_report(interaction: discord.Interaction, chatter: str, datum: str):
    d = {"uid": interaction.user.id, "chatter": chatter.strip(), "datum": datum.strip(), "text": {}, "imgs": {}}
    d["editor"] = interaction
    d["channel_id"] = interaction.channel.id
    _qc_drafts[interaction.user.id] = d
    await interaction.response.send_message(_qc_render(d), view=QCEditorView(interaction.user.id), ephemeral=True)


@tree.command(name="qcurrent", description="Pregled QC reporta za trenutni mesec", guild=GUILD_OBJ)
@need_manage_roles()
async def qcurrent(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    now = datetime.now()
    current_month = (now.year, now.month)

    user_stats = defaultdict(list)

    for key, entries in qc_history.items():
        year, month, user_id = key
        if (year, month) == current_month:
            user = interaction.guild.get_member(user_id)
            username = user.display_name if user else f"@{user_id}"
            for entry in entries:
                user_stats[username].append((entry['date'], entry['count']))

    if not user_stats:
        return await interaction.followup.send("Još nema QC reporta ovog meseca.", ephemeral=True)

    lines = []
    total_reports = 0

    for username, data in sorted(user_stats.items()):
        data = sorted(data)
        count = len(data)
        total_reports += count
        dates_str = ", ".join([f"{day}. ({num})" for day, num in data])
        lines.append(f"**{username}** - {count} qc reportova\n{dates_str}")

    response = f"**QC Report - {now.strftime('%B %Y')}**\n\n"
    response += "\n\n".join(lines)
    response += f"\n\n**Ukupno: {total_reports} QC reportova ovog meseca**"

    embed = discord.Embed(description=response, color=0x00ff88)
    embed.set_footer(text=f"Generisano: {now.strftime('%d.%m.%Y %H:%M')}")

    await interaction.followup.send(embed=embed, ephemeral=True)

# ========== /ratio - RATIO REPORT (sa 20% odbitkom + ko je poslao) ==========
class RatioModal(Modal, title="Ratio Report"):
    def __init__(self):
        super().__init__(timeout=None)

        self.model = TextInput(
            label="Ime modela",
            placeholder="npr. Celeste ili Kara",
            required=True,
            max_length=100
        )
        self.shift = TextInput(
            label="Shift",
            placeholder="GRAVEYARD / AFTERNOON / MAIN",
            required=True,
            max_length=50
        )
        self.gross_made = TextInput(
            label="Gross Made ($)",
            placeholder="npr. 1550",
            required=True,
            max_length=20
        )
        self.new_subs = TextInput(
            label="New Subs",
            placeholder="npr. 45",
            required=True,
            max_length=10
        )
        self.avg_sub_price = TextInput(
            label="Avg Sub Price ($)",
            placeholder="npr. 8.5",
            required=True,
            max_length=10
        )

        self.add_item(self.model)
        self.add_item(self.shift)
        self.add_item(self.gross_made)
        self.add_item(self.new_subs)
        self.add_item(self.avg_sub_price)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            model_name = self.model.value.strip()
            shift_name = self.shift.value.strip().upper()
            gross_made = float(self.gross_made.value.replace(',', '.').strip())
            new_subs = int(self.new_subs.value.strip())
            avg_sub_price = float(self.avg_sub_price.value.replace(',', '.').strip())

            if new_subs <= 0:
                ratio_formatted = "N/A (0 subs)"
            else:
                net_made = gross_made * 0.8
                effective_sub_price = avg_sub_price * 0.8
                expected = new_subs * effective_sub_price
                ratio_value = net_made / expected

                if ratio_value >= 1:
                    ratio_formatted = f"1:{ratio_value:.1f}"
                else:
                    ratio_formatted = f"{ratio_value:.1f}:1"

            now = _local_now()

            # === PUNA PORUKA U PRIVATNI KANAL (sa imenom chattera) ===
            full_report = (
                f"**Ratio Report**\n"
                f"**Poslao:** {interaction.user.mention} ({interaction.user.display_name})\n"
                f"**Datum i vreme:** {now.strftime('%d.%m.%Y %H:%M')}\n"
                f"**Model:** {model_name}\n"
                f"**Shift:** {shift_name}\n"
                f"**Gross Made:** ${gross_made:,.0f}\n"
                f"**Net Made (posle 20%):** ${net_made:,.0f}\n"
                f"**New Subs:** {new_subs}\n"
                f"**Avg Sub Price:** ${avg_sub_price:.2f}\n"
                f"**Effective Sub Price (posle 20%):** ${effective_sub_price:.2f}\n"
                f"**Ratio:** `{ratio_formatted}`"
            )

            private_channel = bot.get_channel(1496174722151354418)
            if private_channel:
                await private_channel.send(full_report)

            # === KRATKA POTVRDA U JAVNOM KANALU ===
            short_confirm = (
                f"✅ {interaction.user.mention} je uspešno poslao ratio za **{model_name}** "
                f"({now.strftime('%d.%m.%Y %H:%M')}, {shift_name} smena).\n"
            )
            await interaction.response.send_message(short_confirm, ephemeral=False)

        except ValueError:
            await interaction.response.send_message(
                "❌ Greška pri unosu brojeva. Proveri da li si uneo validne brojeve (Gross Made, New Subs, Avg Sub Price).",
                ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(f"❌ Neočekivana greška: {e}", ephemeral=True)


@tree.command(
    name="ratio",
    description="Popuni i pošalji Ratio Report (sa 20% odbitkom)",
    guild=GUILD_OBJ
)
async def ratio_command(interaction: discord.Interaction):
    await interaction.response.send_modal(RatioModal())


@tree.command(name="sortteamroles", description="Bulk sort TEAM roles", guild=GUILD_OBJ)
@need_manage_roles()
async def sortteamroles(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    bot_top = guild.me.top_role.position
    editable = [
        r
        for r in guild.roles
        if not r.managed and r != guild.default_role and r.position < bot_top
    ]
    team = sorted(
        [r for r in editable if r.name.startswith("TEAM ")],
        key=lambda r: r.name.lower(),
    )
    non_team = sorted(
        [r for r in editable if not r.name.startswith("TEAM ")],
        key=lambda r: r.position,
        reverse=True,  # da zadrži postojeći red gore
    )
    final_stack = non_team + team
    # 🔥 OVO JE KLJUČ
    final_stack.reverse()
    payload = {role: i + 1 for i, role in enumerate(final_stack)}
    await guild.edit_role_positions(payload)
    await interaction.followup.send(
        "Roles sorted: NON TEAM top → TEAM A-Z bottom", ephemeral=True
    )

@tree.command(
    name="sortteamcats",
    description="Sortira TEAM kategorije A-Z (od vrha ka dnu)",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def sortteamcats(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    
    try:
        await sort_team_categories(guild)
        await interaction.followup.send("✅ TEAM kategorije su uspešno sortirane (A-Z).", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška pri sortiranju kategorija: {e}", ephemeral=True)

# ========== /cic - Clock In Check + Blanko lista za copy ==========
@tree.command(
    name="cic",
    description="Clock In Check - pojedinačne poruke + blanko lista za copy",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def cic(interaction: discord.Interaction, shift: str = None):
    await interaction.response.defer(ephemeral=True)

    if shift is None:
        ch_name = interaction.channel.name.lower()
        if "grave" in ch_name: shift = "grave"
        elif "after" in ch_name or "afternoon" in ch_name: shift = "after"
        elif "main" in ch_name: shift = "main"
        else:
            return await interaction.followup.send("❌ Koristi: `/cic grave` / `after` / `main`", ephemeral=True)

    mgmt_channel = bot.get_channel(1498220907775262750)
    schedule_channel = bot.get_channel(SCHEDULE_CHANNEL.get(shift))

    if not mgmt_channel or not schedule_channel:
        return await interaction.followup.send("❌ Neki kanal nije pronađen.", ephemeral=True)

    # Pronalazak poslednjeg rasporeda
    messages = [msg async for msg in schedule_channel.history(limit=30)]
    schedule_msg = None
    for msg in messages:
        if "@" in msg.content and any(x in msg.content for x in [":", "/", ","]):
            schedule_msg = msg
            break

    if not schedule_msg:
        return await interaction.followup.send(f"❌ Nisam pronašao raspored u {shift.upper()} kanalu.", ephemeral=True)

    # Parsiranje chattera
    text = schedule_msg.content
    pattern = re.compile(r'(@[\.\w]+|<\@!?\d+>)(.*?)((?=@[\.\w]+|<\@!?\d+>)|$)', re.S)
    blocks = pattern.findall(text)

    chatter_names = []
    for first_user, content, _ in blocks:
        assignees = re.findall(r'(@[\.\w]+|<\@!?\d+>)', first_user + content)
        for token in assignees:
            member = member_from_token(interaction.guild, token)
            name = member.display_name if member else token
            chatter_names.append(name)

    unique_names = list(dict.fromkeys(chatter_names))  # uklanja duplikate

    # === 1. Header poruka ===
    await mgmt_channel.send(
        f"**🕒 {shift.upper()} CLOCK IN CHECK**\n"
        f"**Raspored:** {schedule_msg.jump_url}\n"
        f"**Ukupno:** {len(unique_names)} chattera\n"
        "────────────────────"
    )

    # === 2. Pojedinačne poruke sa ✅ ===
    for i, name in enumerate(unique_names, 1):
        msg = await mgmt_channel.send(f"`{i:2d}.` **{name}**")
        await msg.add_reaction("✅")

    # === 3. BLANKO PORUKA ZA COPY (ono što si tražio) ===
    blanko_lista = ", ".join(unique_names)
    await mgmt_channel.send(f"!check {blanko_lista}")

    await interaction.followup.send(
        f"✅ Gotovo! Poslao sam **{len(unique_names)}** chattera u management kanal.\n"
        "Na dnu je **blanko lista** koju možeš desni klik → Copy.", 
        ephemeral=True
    )

# ========== /vis - Dodeli vidljivost roli za sve TEAM kategorije ==========
@tree.command(
    name="vis",
    description="Dodeljuje @roli vidljivost na sve TEAM kategorije i kanale u njima",
    guild=GUILD_OBJ
)
@need_manage_channels()
async def vis(interaction: discord.Interaction, role: discord.Role):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    team_categories = [cat for cat in guild.categories if cat.name.upper().startswith("TEAM ")]

    if not team_categories:
        return await interaction.followup.send("❌ Nisam pronašao nijednu TEAM kategoriju.", ephemeral=True)

    success = 0
    errors = []

    await interaction.followup.send(f"🔄 Počinjem dodeljivanje vidljivosti roli **{role.name}** na {len(team_categories)} TEAM kategorija...", ephemeral=True)

    for category in team_categories:
        try:
            # 1. Dodeli permisiju na kategoriju
            await category.set_permissions(role, view_channel=True, reason=f"/vis by {interaction.user}")
            await asyncio.sleep(1.2)

            # 2. Dodeli permisiju na sve kanale unutar kategorije
            for channel in category.channels:
                if isinstance(channel, discord.TextChannel) or isinstance(channel, discord.VoiceChannel):
                    await channel.set_permissions(role, view_channel=True, reason=f"/vis by {interaction.user}")
                    await asyncio.sleep(1.0)

            success += 1
            print(f"[VIS] Uspešno za kategoriju: {category.name}")

        except discord.Forbidden:
            errors.append(f"❌ Nema permisiju za kategoriju {category.name}")
        except Exception as e:
            errors.append(f"❌ Greška kod {category.name}: {e}")

    # Završni izveštaj
    embed = discord.Embed(
        title="✅ /vis završeno",
        color=0x00ff88
    )
    embed.add_field(name="Uspešno obrađeno", value=f"{success}/{len(team_categories)} TEAM kategorija", inline=False)
    
    if errors:
        embed.add_field(name="Greške", value="\n".join(errors[:10]), inline=False)  # max 10 grešaka
    else:
        embed.add_field(name="Status", value="Sve TEAM kategorije i kanali su uspešno ažurirani.", inline=False)

    embed.set_footer(text=f"Izvršio: {interaction.user}")

    await interaction.followup.send(embed=embed)

# ========== /ticket - Uslovna vidljivost po shiftu ==========
TICKET_CATEGORY_ID = 1504735887307837513
TRANSCRIPT_CATEGORY_ID = 1504739040706953228

# Shift roles i njihovi supervizori
SHIFT_SUPERVISOR_MAP = {
    1410962300554313870: 1504564869569970196,   # Graveyard Shift → Graveyard Supervisor
    # Ako kasnije imaš i za Afternoon/Main, dodaj ovde:
    # 1410962344124612710: 1234567890,         # Afternoon Shift → Supervisor
    # 1410962407454675047: 9876543210,         # Main Shift → Supervisor
}

# ko sme da zatvori reassign reakcijom ✅ (popuni se odmah ispod)
REASSIGN_DONE_ROLE_IDS = set()

OTHER_SUPPORT_ROLES = [
    1410962105749995591,
    1410958063824801802,
    1474070997274464379,
    1504564869569970196
]

async def create_ticket_channel(guild, member, razlog):
    """Kreira ticket kanal za member-a (isto kao /ticket). Vraća kanal ili baca exception."""
    category = guild.get_channel(TICKET_CATEGORY_ID)
    ticket_name = f"ticket-{member.name}"

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True),
    }

    # Dodajemo ostale support role
    for role_id in OTHER_SUPPORT_ROLES:
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True)

    # === USLOVNA VIDLJIVOST ZA SUPERVIZORA ===
    supervisor_to_ping = None
    for shift_role_id, sup_role_id in SHIFT_SUPERVISOR_MAP.items():
        if any(r.id == shift_role_id for r in member.roles):
            supervisor_to_ping = sup_role_id
            break

    if supervisor_to_ping:
        sup_role = guild.get_role(supervisor_to_ping)
        if sup_role:
            overwrites[sup_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True)

    ticket_channel = await guild.create_text_channel(
        name=ticket_name,
        category=category,
        overwrites=overwrites,
        reason=f"Ticket by {member}"
    )

    # === Pingovi van embeda ===
    mentions = [f"<@{member.id}>"]
    if supervisor_to_ping:
        mentions.append(f"<@&{supervisor_to_ping}>")
    for rid in OTHER_SUPPORT_ROLES:
        mentions.append(f"<@&{rid}>")
    await ticket_channel.send(" ".join(mentions))

    # === Embed ===
    embed = discord.Embed(
        title="🎟️ Novi Ticket",
        description=f"**Korisnik:** {member.mention}\n**Razlog:** {razlog}",
        color=0x00b0f4,
        timestamp=discord.utils.utcnow()
    )
    embed.set_footer(text="Koristite /close za zatvaranje sa transcriptom\n/delete za brisanje bez transcripta")
    await ticket_channel.send(embed=embed)
    return ticket_channel


REASSIGN_DONE_ROLE_IDS = set(OTHER_SUPPORT_ROLES) | {OFF_CANCEL_ROLE_ID}


@tree.command(
    name="ticket",
    description="Otvori novi ticket",
    guild=GUILD_OBJ
)
@app_commands.describe(razlog="Razlog otvaranja ticketa")
async def ticket(interaction: discord.Interaction, razlog: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ticket_channel = await create_ticket_channel(interaction.guild, interaction.user, razlog)
        await interaction.followup.send(
            f"✅ Ticket je uspešno otvoren! → {ticket_channel.mention}",
            ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)


# ========== AUTO ONBOARDING (novi član na serveru) ==========
JOIN_ROLE_IDS = [1410962215770656768, 1438523502901592064]
JOIN_TICKET_RAZLOG = "Onboarding — novi član"

WELCOME_TEXT = """Hej, {mention}

drago nam je da si prosao test obuke i da uskoro kreces sa radom

Molimo te da budes strpljiv i da bez obzira da li imao ili nemao iskustva, pratis nase upute i radis kao sto si radio i na obukama

Prvo polazis od pregledavanja svih kanala na telegramu u folderu LV start: 

https://t.me/addlist/s2nHCQZUNXI0OTY0

i zatim ces odraditi 2 kratka testa koja se ticu osnovnih i tehnickih pitanja.

kratak rezime kanala:

U kanalu #pravilnik ces naci sve o pravilima, uslovima koji se ticu setup-a bez kojih ne mozes kretati u koliko nemas mogucnost za stabilnom internet konekcijom, pc racunarom ili laptopom (pozeljno oba) i slusalicama sa mikrofonom uz sve pratece hardverske komponente. vise o role-ama koje su zastupljene na discord serveru i pravila komunikacije,

Sekcija zabranjeno i zabranjeno primeri je prebitna i zato obrati paznju da predjes tu sekciju posle sekcije pravilno

Sekcija schedules gde jasno stoji sve oko rasporeda, kako sta, day-a off itd

Inspo je kanal gde saljemo ideje, iako smo sada presli na drugaciju taktiku tj da saljemo objasnjenja, ideje i primere za svaki segment u poseban kanal (sekcija IMPORTANT)

New features - kanal gde smo objedinili obavestenja za AI alate koje ce ti pomoci da vremenom pravis bolje rezultate ali i da imas neke od informacija na dohvat ruke. Pazljivo procitaj sve jer je jako bitno razumevanje bas svega sto je u kanalu

Announcements - kanal za obavestenja gde saljemo najbitnije stvari a ticu se performansi, upitnika za feedback, skretanje paznje na pojedinosti, greske koje se ponavljaju itd.

svaki od ostalih kanala koji je pod sekcijom LV start sluzi za smernice koje ti mogu pomoci u laksem snalazenju, hendlovanju vise trafika, pravilima u odredjenim situacijama, primerima, detaljnim review-ovima farmi itd. Posveti paznju ovoj sekciji jer sto vise stvari pohvatas, pravices vise love

Na discordu (vec sad u tiketu) mozes probati neke od komandi kako bi kasnije prilikom odgovaranja na pitanja iz testa, znao cemu sluze osnovne komande!

Obavezno predji sve sekcije jer pre pocetka rada ces imati jos jedan "mini test" gde ces na osnovu prikupljenog znanja odgovoriti na par pitanja cisto da budemo sigurni da si sve procitao.

Moze da zvuci dosadno, naporno itd ali znamo da neke od stvari su toliko detaljno objasnjene da ce ti ustedeli masu vremena i pomoci pri vecem broju prodaja pa samim tim i boljim prihodima.

Za sva pitanja slobodno pisi nadleznima za to pitanje 

Gore pomenuti mini test pokreces komandom /test kada si spreman da ga radis (traje 45 min i mora da se uradi odmah nakon komande)

Srecno!"""

# "#ime" u tekstu -> pravi link na kanal, ako kanal sa tim imenom postoji
WELCOME_CHANNEL_LINKS = {
    "#zabranjeno primeri": "zabranjeno-primeri",
    "#zabranjeno": "zabranjeno",
    "#pravilnik": "pravilnik",
}


def _welcome_chunks(guild, member, limit=1900):
    text = WELCOME_TEXT.replace("{mention}", member.mention)
    for token, ch_name in WELCOME_CHANNEL_LINKS.items():
        ch = discord.utils.find(lambda c: isinstance(c, discord.TextChannel) and c.name.lower() == ch_name, guild.channels)
        if ch:
            text = text.replace(token, ch.mention)
    # Discord limit 2000 znakova po poruci -> seci po pasusima
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        piece = para if not cur else "\n\n" + para
        if cur and len(cur) + len(piece) > limit:
            chunks.append(cur)
            cur = para
        else:
            cur += piece
    if cur:
        chunks.append(cur)
    return chunks


@bot.event
async def on_member_join(member: discord.Member):
    if member.bot:
        return
    guild = member.guild
    if GUILD_ID and guild.id != int(GUILD_ID):
        return

    # 1) role
    roles = [guild.get_role(rid) for rid in JOIN_ROLE_IDS]
    roles = [r for r in roles if r]
    if roles:
        try:
            await member.add_roles(*roles, reason="Auto role na ulasku")
        except Exception as e:
            print(f"[JOIN] add_roles fail za {member}: {e}", flush=True)

    # 2) ticket (preskoči ako već postoji, npr. rejoin)
    ticket_name = f"ticket-{member.name}".lower()
    existing = discord.utils.find(lambda c: isinstance(c, discord.TextChannel) and c.name == ticket_name, guild.channels)
    try:
        ch = existing or await create_ticket_channel(guild, member, JOIN_TICKET_RAZLOG)
    except Exception as e:
        print(f"[JOIN] ticket fail za {member}: {e}", flush=True)
        return

    # 3) welcome poruka
    try:
        for chunk in _welcome_chunks(guild, member):
            await ch.send(chunk, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        await ch.send(
            f"{member.mention} da li si spreman/na da uradiš test? Pokreni komandu **/test**",
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
    except Exception as e:
        print(f"[JOIN] welcome fail za {member}: {e}", flush=True)
    print(f"[JOIN] {member} → role={[r.name for r in roles]} ticket=#{ch.name}", flush=True)


# ========== /close - Zatvara ticket + čuva transcript ==========
@tree.command(
    name="close",
    description="Zatvori ticket i sačuva transcript",
    guild=GUILD_OBJ
)
async def close_ticket(interaction: discord.Interaction):
    if not interaction.channel.name.startswith("ticket-"):
        return await interaction.response.send_message(
            "❌ Ova komanda radi samo unutar ticketa.", 
            ephemeral=True
        )

    await interaction.response.send_message("**Zatvaram ticket i čuvam transcript...**", ephemeral=False)

    transcript_cat = interaction.guild.get_channel(TRANSCRIPT_CATEGORY_ID)
    saved_in = None
    try:
        messages = [msg async for msg in interaction.channel.history(limit=None, oldest_first=True)]
        lines = [
            f"Transcript ticketa: {interaction.channel.name}",
            f"Zatvorio: {interaction.user.display_name} ({interaction.user.id})",
            f"Vreme zatvaranja (UTC): {discord.utils.utcnow().strftime('%d.%m.%Y %H:%M')}",
            "=" * 60, "",
        ]
        for msg in messages:
            time_str = msg.created_at.strftime("%d.%m.%Y %H:%M")
            lines.append(f"[{time_str}] {msg.author.display_name}: {msg.content}")
            for e in msg.embeds:
                if e.title or e.description:
                    lines.append(f"   [embed] {e.title or ''} {e.description or ''}".rstrip())
            if msg.attachments:
                lines.append(f"   Prilozi: {', '.join(a.url for a in msg.attachments)}")
        txt = "\n".join(lines)
        fname = f"transcript-{interaction.channel.name}.txt"
        head = (f"📄 **Transcript:** {interaction.channel.name} · zatvorio {interaction.user.mention} · "
                f"{len(messages)} poruka")
        target = None
        if transcript_cat:
            try:
                target = await transcript_cat.create_text_channel(
                    name=f"transcript-{interaction.channel.name.replace('ticket-', '')}"[:95]
                )
            except Exception as e:
                print(f"[CLOSE] transcript kanal nije napravljen (kategorija puna?): {e}", flush=True)
        if target is None:
            raise RuntimeError("nema transcript kanala")
        await target.send(head, file=discord.File(io.BytesIO(txt.encode("utf-8")), filename=fname),
                          allowed_mentions=discord.AllowedMentions.none())
        saved_in = target
    except Exception as e:
        print(f"[CLOSE] Transcript error: {e}", flush=True)

    if not saved_in:
        # transcript nije sačuvan → NE briši tiket
        return await interaction.followup.send("❌ Transcript nije uspeo da se sačuva — tiket NIJE obrisan. Javi Vuku.")
    await interaction.followup.send(f"✅ Transcript sačuvan u {saved_in.mention}. Brišem tiket za 3s...")
    await asyncio.sleep(3)
    try:
        await interaction.channel.delete(reason=f"Closed with transcript by {interaction.user}")
    except Exception as e:
        print(f"[CLOSE] delete fail: {e}", flush=True)


# ========== /delete - Potpuno brisanje bez transcripta ==========
@tree.command(
    name="delete",
    description="Potpuno obriši ticket bez čuvanja transcripta",
    guild=GUILD_OBJ
)
async def delete_ticket(interaction: discord.Interaction):
    if not interaction.channel.name.startswith("ticket-"):
        return await interaction.response.send_message(
            "❌ Ova komanda radi samo unutar ticketa.", 
            ephemeral=True
        )

    await interaction.response.send_message("**Brišem ticket zauvek...**", ephemeral=False)
    await asyncio.sleep(2)
    
    try:
        await interaction.channel.delete(reason=f"Deleted by {interaction.user}")
    except Exception as e:
        await interaction.followup.send(f"❌ Greška pri brisanju: {e}", ephemeral=True)

# /newm
@tree.command(
    name="newm",
    description="Napravi novi model",
    guild=GUILD_OBJ
)
@need_manage_roles()
@need_manage_channels()
async def new_model(interaction: discord.Interaction, ime: str):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild

    model_name = ime.strip().upper()
    role_name = f"> {model_name}"
    category_name = f"TEAM {model_name}"

    try:
        print("START")

        # ROLE
        new_role = await guild.create_role(
            name=role_name,
            colour=discord.Colour(0x2b2d31),
            mentionable=True
        )
        print("ROLE CREATED")

        # CATEGORY
        new_category = await guild.create_category(
            name=category_name
        )
        
        team_categories = sorted(
            [c for c in guild.categories if c.name.startswith("TEAM ")],
            key=lambda c: c.name.upper()
        )
        
        for category in team_categories:
            if category == new_category:
                continue
        
            if category.name.upper() > new_category.name.upper():
                await new_category.edit(position=category.position)
                break
        
        print("CATEGORY CREATED")

        # CHANNELS
        general = await new_category.create_text_channel(
            "general"
        )
        print("GENERAL CREATED")

        whales = await new_category.create_text_channel(
            "whales"
        )
        print("WHALES CREATED")

        welcome_message = (
            "Ovo je kanal u koji se upisuju sve bitne stavke vezane za model, spendere, ostale fanove i slično.\n\n"
            "Ukoliko ste imali farmu, nju upisujete u kanalu **#whales** koristeći komandu `/farm` uz sve adekvatne podatke.\n\n"
            "Ako vam je potrebno više informacija od onih koje već imate o modelu, obavezno to napišite u grupnom chatu vaše smene na Telegramu.\n\n"
            "Što se tiče customa – ako nema dovoljno informacija, a fan je mali spender, možete odokativno napraviti pitch za nešto ekskluzivno za određenu sumu.\n\n"
            "Ne pitati za custome fanove koji su potrošili 0 ili su tek došli.\n\n"
            "Za sve lične podatke koji nisu navedeni u postojećim informacijama, dozvoljeno je odokativno improvizovati uz upisivanje u notes šta je izmišljeno."
        )

        await general.send(welcome_message)

        # PERMISSIONS
        await new_category.set_permissions(
            guild.default_role,
            view_channel=False
        )

        await new_category.set_permissions(
            new_role,
            view_channel=True
        )

        print("PERMISSIONS SET")

        await interaction.followup.send(
            f"✅ Napravljeno:\n"
            f"Role: {role_name}\n"
            f"Category: {category_name}",
            ephemeral=True
        )

    except Exception as e:
        import traceback

        traceback.print_exc()

        await interaction.followup.send(
            f"❌ {type(e).__name__}: {e}",
            ephemeral=True
        )




# ---------- /resync ----------
@tree.command(name="resync", description="force guild sync instant", guild=GUILD_OBJ)
@need_manage_roles()
async def resync(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if GUILD_OBJ is None:
            return await interaction.followup.send(
                "GUILD_ID nije setovan.", ephemeral=True
            )
        # FORCE COPY GLOBAL → GUILD
        tree.copy_global_to(guild=GUILD_OBJ)
        cmds = await tree.sync(guild=GUILD_OBJ)
        names = ", ".join(sorted(c.name for c in cmds))
        await interaction.followup.send(
            f"Guild sync OK. {len(cmds)} komandi → {names}", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"Resync FAIL: {e}", ephemeral=True)


# ---------- global error ----------
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(f"greška: {error}", ephemeral=True)
        else:
            await interaction.response.send_message(f"greška: {error}", ephemeral=True)
    except Exception:
        pass


# ---------- MM HOOKS ----------
def _mm_text_from_message(content: str) -> str:
    raw = (content or "").strip()
    if raw.lower().startswith("!mm"):
        return raw[3:].strip(": \n\t")
    return raw


# ===== TICKET AI (Bogy): forward poruka iz tiketa + /answer /post /members =====
TQ_URL = os.getenv("TICKET_AI_URL", "")        # njihov endpoint (poruke + klikovi)
TQ_TOKEN = os.getenv("TICKET_AI_TOKEN", "")    # njihov token (šaljemo njima)
TQ_CHATTER_ROLE = 1410962215770656768
TQ_FORWARD_ROLES = {TQ_CHATTER_ROLE, 1410958063824801802, 1410962105749995591}  # chatter, manager, supervisor
TQ_IN_TOKEN = os.getenv("TICKET_AI_IN_TOKEN", "")  # token kojim ONI zovu /answer /post /members


def _tq_in_ok(request, data=None):
    tok = request.headers.get("X-Bridge-Token") or request.query.get("token") or (data or {}).get("token")
    return bool(TQ_IN_TOKEN) and tok == TQ_IN_TOKEN


def _tq_is_ticket(channel):
    n = (getattr(channel, "name", "") or "").lower()
    return n.startswith("tiket") or n.startswith("ticket")


async def _tq_send(payload):
    if not TQ_URL:
        return
    import aiohttp
    payload = {"token": TQ_TOKEN, **payload}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(TQ_URL, json=payload, headers={"X-Bridge-Token": TQ_TOKEN}) as resp:
                if resp.status >= 300:
                    print("[TQ] forward HTTP", resp.status, flush=True)
    except Exception as e:
        print("[TQ] forward fail:", e, flush=True)


async def tq_forward_message(message):
    if not (message.guild and _tq_is_ticket(message.channel)):
        return
    role_ids = [r.id for r in getattr(message.author, "roles", [])]
    if not TQ_FORWARD_ROLES.intersection(role_ids):
        return
    asyncio.create_task(_tq_send({
        "type": "message",
        "text": message.content or "",
        "channel_id": str(message.channel.id),
        "channel_name": message.channel.name,
        "message_id": str(message.id),
        "author_id": str(message.author.id),
        "author_name": message.author.display_name,
        "role_ids": [str(x) for x in role_ids],
    }))


class TicketAnswerView(discord.ui.View):
    def __init__(self, take=False, answer=True, cancel=False):
        super().__init__(timeout=None)
        if cancel:
            self.add_item(_TQButton("Otkaži penal", "↩️", discord.ButtonStyle.danger, "tq:cancel"))
        if answer:
            self.add_item(_TQButton("Pomoglo", "✅", discord.ButtonStyle.success, "tq:ok"))
            self.add_item(_TQButton("Nije pomoglo", "❌", discord.ButtonStyle.danger, "tq:no"))
            self.add_item(_TQButton("Hitno", "🚨", discord.ButtonStyle.secondary, "tq:urgent"))
        if take:
            self.add_item(_TQButton("Preuzimam", "🙋", discord.ButtonStyle.primary, "tq:take"))


class _TQButton(discord.ui.Button):
    def __init__(self, label, emoji, style, cid):
        super().__init__(label=label, emoji=emoji, style=style, custom_id=cid)

    async def callback(self, interaction: discord.Interaction):
        btn = self.custom_id.split(":", 1)[1]
        u = interaction.user
        if btn == "cancel" and not {1410958063824801802, 1410962105749995591}.intersection(r.id for r in getattr(u, "roles", [])):
            await interaction.response.send_message("Penal mogu da otkažu samo supervizor i menadžer.", ephemeral=True)
            return
        if btn == "cancel":
            # odgovor odmah (Discord daje 3 s), pa tek onda javljanje support botu
            await interaction.response.send_message("Zabeleženo: otkazivanje penala.", ephemeral=True)
        await _tq_send({
            "type": "button",
            "button": btn,
            "user_id": str(u.id),
            "user_name": u.display_name,
            "role_ids": [str(r.id) for r in getattr(u, "roles", [])],
            "channel_id": str(interaction.channel.id),
            "channel_name": getattr(interaction.channel, "name", ""),
            "message_id": str(interaction.message.id),
        })
        if btn == "cancel":
            return
        labels = {"ok": "✅ Pomoglo", "no": "❌ Nije pomoglo", "urgent": "🚨 Hitno", "take": "🙋 Preuzimam"}
        if btn == "take":
            try:
                await interaction.response.send_message(f"🙋 {u.mention} je preuzeo/la.", allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                pass
            return
        await interaction.response.send_message(f"Zabeleženo: {labels.get(btn, btn)}", ephemeral=True)


class TicketAnswerFullView(TicketAnswerView):
    """Registracija svih custom_id-jeva za persistent dugmad posle restarta."""
    def __init__(self):
        super().__init__(take=True, answer=True, cancel=True)


async def _tq_json(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    return data


async def handle_tq_answer(request):
    """POST /answer {token, channel_id, reply_to?, text} → odgovor sa ✅ ❌ 🚨."""
    data = await _tq_json(request)
    if not _tq_in_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await _tq_post(data, answer=True, take=bool(data.get("take", False)))


async def handle_tq_post(request):
    """POST /post {token, channel_id, text, reply_to?, take?=true, cancel?=false} → objava (tagovi) sa dugmetom Preuzimam / Otkaži penal."""
    data = await _tq_json(request)
    if not _tq_in_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await _tq_post(data, answer=False, take=bool(data.get("take", True)), cancel=bool(data.get("cancel", False)))


async def _tq_post(data, answer, take, cancel=False):
    try:
        ch = bot.get_channel(int(data.get("channel_id"))) or await bot.fetch_channel(int(data.get("channel_id")))
    except Exception:
        return web.json_response({"ok": False, "error": "channel not found"}, status=404)
    if not _tq_is_ticket(ch):
        return web.json_response({"ok": False, "error": "dozvoljeno samo u tiket kanalima"}, status=403)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "text fali"}, status=400)
    ref = None
    if data.get("reply_to"):
        try:
            ref = discord.MessageReference(message_id=int(data["reply_to"]), channel_id=ch.id, fail_if_not_exists=False)
        except Exception:
            ref = None
    view = TicketAnswerView(take=take, answer=answer, cancel=cancel) if (take or answer or cancel) else None
    try:
        msgs = []
        chunks = [text[i:i + 1900] for i in range(0, len(text), 1900)]
        for idx, part in enumerate(chunks):
            last = idx == len(chunks) - 1
            m = await ch.send(
                part,
                view=view if last else None,
                reference=ref if idx == 0 else None,
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False, replied_user=False),
            )
            msgs.append(str(m.id))
    except Exception as e:
        return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500)
    return web.json_response({"ok": True, "message_id": msgs[-1], "message_ids": msgs, "cancel": cancel})


async def handle_tq_dayoffs(request):
    """GET /dayoffs?date=YYYY-MM-DD → off dani, odobreni coveri i zamene smena za taj dan (isto što /checkoff), kao JSON."""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    d = parse_date_str(request.query.get("date", "")) or _local_now().date()
    iso = d.isoformat()
    entries = []
    for e in sorted((x for x in off_days if x.get("date") == iso),
                    key=lambda x: (str(x.get("shift") or ""), str(x.get("username") or ""))):
        typ = "approved" if e.get("approved_by") else ("confirmed" if e.get("confirmed") else "pending")
        entries.append({
            "discord_id": str(e.get("user_id") or ""),
            "name": e.get("username") or "",
            "shift": e.get("shift") or "",
            "type": "off",
            "status": typ,  # confirmed = ✅, approved = 🛡 (manager), pending = ⏳
            "needs_cover": bool(e.get("needs_cover")),
        })
    for c in await asyncio.to_thread(approved_covers, iso, iso):
        entries.append({
            "discord_id": str(c.get("user_id") or ""),
            "name": c.get("username") or "",
            "shift": c.get("shift") or "",
            "type": "cover",
            "cover_type": c.get("cover_type"),  # late = kasniji ulazak, early = raniji izlazak
            "minutes": c.get("minutes"),
            "needs_cover": True,
        })
    for s in await asyncio.to_thread(approved_shiftchanges, iso):
        try:
            sc = json.loads(s.get("reason") or "{}")
        except Exception:
            sc = {}
        entries.append({
            "type": "shift_swap" if s.get("kind") == "shiftswap" else "shift_change",
            "discord_id": str(s.get("user_id") or ""),
            "name": s.get("username") or "",
            "from": (sc.get("my_shift") or "").lower(),
            "to": (sc.get("partner_shift") or "").lower(),
            "with": sc.get("partner_name") or "",
            "with_discord_id": str(sc.get("partner_id") or ""),
        })
    return web.json_response({"ok": True, "date": iso, "entries": entries})


async def handle_tq_channels(request):
    """GET /channels?token=... → [{id, name}] svih ticket-*/tiket-* kanala."""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    chans = [
        {"id": str(c.id), "name": c.name}
        for c in guild.text_channels
        if c.name.lower().startswith(("ticket-", "tiket-"))
    ]
    return web.json_response(chans)


async def handle_tq_members(request):
    """GET /members?role=<id>&token=... → [{id, name}]"""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    try:
        role = guild.get_role(int(request.query.get("role", "0")))
    except Exception:
        role = None
    if not role:
        return web.json_response({"ok": False, "error": "role not found"}, status=404)
    return web.json_response({
        "ok": True, "role": role.name,
        "members": [{"id": str(m.id), "name": m.display_name, "username": m.name} for m in role.members],
    })


# ===== ROLE PING -> Telegram (lv-tg povlači preko /role_pings) =====
ROLE_PING_ID = 1410962105749995591


def _role_ping_db():
    conn = _db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS role_pings (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER UNIQUE, "
        "channel_id INTEGER, channel_name TEXT, author TEXT, content TEXT, url TEXT, created_at TEXT, acked INTEGER DEFAULT 0)"
    )
    return conn


def _role_ping_insert(message):
    conn = _role_ping_db()
    conn.execute(
        "INSERT OR IGNORE INTO role_pings (message_id, channel_id, channel_name, author, content, url, created_at) VALUES (?,?,?,?,?,?,?)",
        (
            message.id, message.channel.id, getattr(message.channel, "name", "?"),
            message.author.display_name, (message.clean_content or "")[:500], message.jump_url,
            _local_now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


async def handle_role_pings(request):
    """GET /role_pings?token=... → nepreuzeti tagovi role (max 50)."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

    def _rows():
        conn = _role_ping_db()
        rows = conn.execute(
            "SELECT id, channel_name, author, content, url, created_at FROM role_pings WHERE acked=0 ORDER BY id LIMIT 50"
        ).fetchall()
        conn.close()
        return [dict(x) for x in rows]

    return web.json_response({"ok": True, "items": await asyncio.to_thread(_rows)})


async def handle_role_pings_ack(request):
    """POST /role_pings/ack {token, ids:[...]}"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    ids = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if ids:
        def _ack():
            conn = _role_ping_db()
            conn.execute(f"UPDATE role_pings SET acked=1 WHERE id IN ({','.join('?' * len(ids))})", ids)
            conn.commit()
            conn.close()
        await asyncio.to_thread(_ack)
    return web.json_response({"ok": True, "acked": len(ids)})


# ========== VUK VAN RADNOG VREMENA — auto-odgovor + podsetnik ==========
VUK_DISCORD_ID = 886983698321391667
VUK_SUPER_ROLE_ID = 1410962105749995591
VUK_WORK_HOURS = [(9, 14), (17, 22)]
VUK_AWAY_COOLDOWN_MIN = 30  # isti autor u istom kanalu ne dobija ponovo auto-odgovor 30 min
_vuk_away_last = {}


def _vuk_available(now=None):
    h = (now or _local_now()).hour
    return any(a <= h < b for a, b in VUK_WORK_HOURS)


def _vuk_next_start(now=None):
    now = now or _local_now()
    base = now.replace(minute=0, second=0, microsecond=0)
    for a, _b in VUK_WORK_HOURS:
        if now.hour < a:
            return base.replace(hour=a)
    return (base + timedelta(days=1)).replace(hour=VUK_WORK_HOURS[0][0])


def _va_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS vuk_away (bot_msg_id INTEGER PRIMARY KEY, channel_id INTEGER, src_msg_id INTEGER, "
                 "author_id INTEGER, excerpt TEXT, due TEXT, status TEXT DEFAULT 'asked', created_at TEXT)")
    return conn


class VukAwayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _get(self, interaction):
        conn = _va_db()
        row = conn.execute("SELECT * FROM vuk_away WHERE bot_msg_id=?", (interaction.message.id,)).fetchone()
        conn.close()
        if not row:
            await interaction.response.send_message("❌ Ne nalazim ovaj upit.", ephemeral=True)
            return None
        if interaction.user.id != row["author_id"]:
            await interaction.response.send_message("Ovo pitanje je za osobu koja je tagovala Vuka.", ephemeral=True)
            return None
        if row["status"] != "asked":
            await interaction.response.send_message("Već si odgovorio/la.", ephemeral=True)
            return None
        return row

    @discord.ui.button(label="Da", style=discord.ButtonStyle.success, custom_id="vukaway_yes")
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._get(interaction)
        if not row:
            return
        due = _vuk_next_start()
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='pending', due=? WHERE bot_msg_id=?", (due.isoformat(), row["bot_msg_id"]))
        conn.commit()
        conn.close()
        await interaction.response.edit_message(
            content=interaction.message.content + f"\n✅ Podsetiću ga u {due.strftime('%H:%M')}.",
            view=None,
        )

    @discord.ui.button(label="Ne", style=discord.ButtonStyle.secondary, custom_id="vukaway_no")
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._get(interaction)
        if not row:
            return
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='no' WHERE bot_msg_id=?", (row["bot_msg_id"],))
        conn.commit()
        conn.close()
        await interaction.response.edit_message(content=interaction.message.content + "\n👍 Ok.", view=None)


async def vuk_away_check(message):
    """Neko (ne bot) taguje Vuka ili supervisor rolu van radnog vremena → odgovor u njegovo ime + DA/NE."""
    if not message.guild or message.author.id == VUK_DISCORD_ID:
        return
    tagged = any(u.id == VUK_DISCORD_ID for u in message.mentions) or any(r.id == VUK_SUPER_ROLE_ID for r in message.role_mentions)
    if not tagged or _vuk_available():
        return
    k = (message.channel.id, message.author.id)
    now_ts = _local_now().timestamp()
    if now_ts - _vuk_away_last.get(k, 0) < VUK_AWAY_COOLDOWN_MIN * 60:
        return
    _vuk_away_last[k] = now_ts
    nxt = _vuk_next_start()
    day = "danas" if nxt.date() == _local_now().date() else "sutra"
    m = await message.reply(
        f"🌙 Vuk nije tu do {day} {nxt.strftime('%H:%M')}. Da ga podsetim?\n"
        f"Hitno → management u tiketu ili VA tim u grupi.",
        view=VukAwayView(),
        allowed_mentions=discord.AllowedMentions(users=[message.author], roles=False, everyone=False, replied_user=False),
    )
    conn = _va_db()
    conn.execute("INSERT OR REPLACE INTO vuk_away (bot_msg_id, channel_id, src_msg_id, author_id, excerpt, status, created_at) VALUES (?,?,?,?,?,?,?)",
                 (m.id, message.channel.id, message.id, message.author.id, (message.content or "")[:300], "asked", _local_now().isoformat()))
    conn.commit()
    conn.close()


@tasks.loop(minutes=1)
async def vuk_away_loop():
    if not _vuk_available():
        return
    now = _local_now()
    conn = _va_db()
    rows = conn.execute("SELECT * FROM vuk_away WHERE status='pending' AND due<=?", (now.isoformat(),)).fetchall()
    conn.close()
    for r in rows:
        ch = bot.get_channel(int(r["channel_id"]))
        try:
            if ch:
                ref = ch.get_partial_message(int(r["src_msg_id"]))
                await ch.send(
                    f"⏰ <@{VUK_DISCORD_ID}> — podsetnik: <@{r['author_id']}> te je tražio/la dok si bio van radnog vremena:\n> {r['excerpt'][:300]}",
                    reference=ref, mention_author=False,
                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(VUK_DISCORD_ID)], roles=False, everyone=False),
                )
        except Exception as e:
            print("[VUK-AWAY] remind fail:", e, flush=True)
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='done' WHERE bot_msg_id=?", (r["bot_msg_id"],))
        conn.commit()
        conn.close()


@vuk_away_loop.before_loop
async def _before_vuk_away():
    await bot.wait_until_ready()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    try:
        await vuk_away_check(message)
    except Exception as e:
        print("[VUK-AWAY] check fail:", e, flush=True)
    try:
        if _qc_drafts and await qc_capture_images(message):
            return
    except Exception as e:
        print("[QC] capture fail:", e, flush=True)
    try:
        await tq_forward_message(message)
    except Exception as e:
        print("[TQ] on_message fail:", e, flush=True)
    try:
        if message.guild and any(r.id == ROLE_PING_ID for r in message.role_mentions):
            await asyncio.to_thread(_role_ping_insert, message)
    except Exception as e:
        print("[ROLEPING] capture fail:", e, flush=True)
    content_raw = message.content or ""
    content = content_raw.strip().lower()
    if content.startswith("!mm"):
        mentions = " ".join(
            f"<@{uid}>" for uid in [886983698321391667, 1301678435776598107]
        )
        await message.channel.send(
            f"{mentions} {message.author.mention} je upravo poslao !mm."
        )
        # auto FU
        mm_line = _mm_text_from_message(message.content)
        if mm_line:
            fus = await safe_generate_fus(mm_line, message.channel.id)
            if fus:
                block = "```\n" + "\n".join(fus) + "\n```"
                await message.channel.send(block)
    await bot.process_commands(message)


# ========== AUTO SCHEDULE (/as) ==========
AS_CHANNELS = {
    "1": 1517504193735426148,
    "2": 1520415486725193768,
    "3": 1520415502458028032,
    "4": 1520415519679840417,
    "5": 1520415544304472134,
    "6": 1520415560519782482,
    "7": 1520415584171331604,
    "8": 1520415611522515055,
    "9": 1520415630296092682,
    "10": 1520415659089985566,
    "11": 1520415681802141847,
    "12": 1562218059349893221,
    "13": 1565756280730034387,
}
COVER_CATEGORY_ID = 1520385768214888530


def cover_channel_name(name):
    return "cover-team-" + re.sub(r"\s+", "-", (name or "").strip().lower())


async def find_cover_channel(guild, name):
    target = cover_channel_name(name)
    cat = guild.get_channel(COVER_CATEGORY_ID)
    if cat is not None:
        for ch in cat.channels:
            if isinstance(ch, discord.TextChannel) and ch.name.lower() == target:
                return ch
    for ch in guild.text_channels:
        if ch.name.lower() == target:
            return ch
    return None


def extract_chatters(chatter_str):
    out = []
    for p in re.split(r"[/,]", chatter_str or ""):
        p = p.strip()
        if p and p.lower() != "off":
            out.append(p)
    return out


def _find_member_by_name(guild, name, role):
    target = (name or "").strip().lower()
    if not target:
        return None

    def exact(m):
        return (m.display_name or "").lower() == target or (m.name or "").lower() == target

    def partial(m):
        return target in (m.display_name or "").lower() or target in (m.name or "").lower()

    members = [m for m in guild.members if not m.bot]
    if role is not None:
        for m in members:
            if role in m.roles and exact(m):
                return m
    for m in members:
        if exact(m):
            return m
    if role is not None:
        for m in members:
            if role in m.roles and partial(m):
                return m
    for m in members:
        if partial(m):
            return m
    return None


def find_chatter_mentions(guild, chatter_str, shift):
    names = extract_chatters(chatter_str)
    role_id = SHIFT_ROLES.get(shift) if shift else None
    role = guild.get_role(role_id) if role_id else None
    mentions = []
    for name in names:
        member = _find_member_by_name(guild, name, role)
        if member:
            mentions.append(member.mention)
    return mentions


def parse_schedule(text):
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    token_re = re.compile(r"(COVER\s+TEAM|TEAM\s*\d+)\s*\(\s*([^)]*?)\s*\)", re.IGNORECASE)
    blocks = []
    current = None
    for ln in lines:
        m = token_re.search(ln)
        is_header = bool(m) and (ln[: m.start()].strip() == "")
        if is_header:
            if current is not None:
                blocks.append(current)
            targets = []
            for raw_label, raw_name in token_re.findall(ln):
                label = raw_label.strip()
                name = raw_name.strip()
                if label.upper().startswith("COVER"):
                    targets.append({"kind": "cover", "num": None, "name": name, "chatter": name})
                else:
                    nm = re.search(r"\d+", label)
                    num = nm.group(0) if nm else None
                    targets.append({"kind": "team", "num": num, "name": None, "chatter": name})
            current = {"header": ln.strip(), "targets": targets, "models": []}
        else:
            if current is not None:
                for p in re.split(r"/", ln):
                    p = p.strip()
                    if p:
                        current["models"].append(p)
    if current is not None:
        blocks.append(current)
    return blocks


def parse_schedule_meta(text):
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        m = re.search(
            r"(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)\s*(?:[-–—]\s*)?(graveyard|grave|afternoon|after|main)",
            ln,
            re.IGNORECASE,
        )
        if m:
            date_str = m.group(1)
            raw = m.group(2).lower()
            if raw in ("grave", "graveyard"):
                shift = "graveyard"
            elif raw in ("after", "afternoon"):
                shift = "afternoon"
            else:
                shift = "main"
            return {"date": date_str, "shift": shift}
        break
    return None


SHIFT_LABELS = {"afternoon": "AFTERNOON", "graveyard": "GRAVEYARD", "main": "MAIN"}


def format_channel_schedule(info):
    models_text = " / ".join(info["models"])
    date_str = info.get("date")
    mentions = info.get("mentions") or []
    shift = info.get("shift")
    part = info.get("part")  # None / "first" / "second"

    shift_label = SHIFT_LABELS.get(shift) if shift else None

    parts = []
    if shift_label:
        if part == "first":
            parts.append(f"prvi deo {shift_label} smene")
        elif part == "second":
            parts.append(f"drugi deo {shift_label} smene")
        else:
            parts.append(shift_label)
    if date_str:
        parts.append(date_str)
    if mentions:
        parts.append(" ".join(mentions))

    header = " ".join(parts)
    if header:
        return f"{header}\n{models_text}"
    return models_text


async def route_schedule(guild, text, check_channel=None, dry_run=False):
    """dry_run=True: ništa ne šalje, samo vraća check_line(s) (za izmenjen raspored na Telegramu)."""
    blocks = parse_schedule(text)
    if not blocks:
        return {"ok": False, "error": "Nisam pronašao nijedan TEAM u tekstu."}

    meta = parse_schedule_meta(text)
    date_str = meta.get("date") if meta else None
    shift = meta.get("shift") if meta else None
    try:
        _sched_store(guild, meta, blocks)  # za cover-ask (ko je u kojoj smeni/timu)
    except Exception as e:
        print("[COVER-ASK] sched store fail:", e, flush=True)

    sent = []
    skipped = []
    for block in ([] if dry_run else blocks):
        models = block["models"]
        if not models:
            skipped.append(f"{block['header']} (off)")
            continue
        for i, target in enumerate(block["targets"]):
            if target["kind"] == "team":
                num = target["num"]
                if not (num and num in AS_CHANNELS):
                    skipped.append(f"{block['header']} (nepoznat tim {num})")
                    continue
                tgt = bot.get_channel(AS_CHANNELS[num])
                desc = f"TEAM {num}"
            else:
                tgt = await find_cover_channel(guild, target["name"])
                desc = f"COVER {target['name']}"
                if not tgt:
                    skipped.append(f"{block['header']} (cover kanal nije nađen: {cover_channel_name(target['name'])})")
                    continue

            mentions = find_chatter_mentions(guild, target["chatter"], shift)
            if not mentions and shift:
                role_id = SHIFT_ROLES.get(shift)
                if role_id:
                    mentions = [f"<@&{role_id}>"]

            part = None
            if len(block["targets"]) > 1:
                part = "first" if i == 0 else "second"

            info = {"models": models, "date": date_str, "mentions": mentions, "shift": shift, "part": part}
            try:
                await tgt.send(format_channel_schedule(info))
                sent.append(desc)
            except Exception as e:
                skipped.append(f"{block['header']} → {desc} (greška)")
                print("[AS] auto send fail:", e)

    first_half = []
    second_half = []
    for block in blocks:
        targets = block["targets"]
        for i, target in enumerate(targets):
            names = extract_chatters(target["chatter"])
            if len(targets) == 1 or i == 0:
                first_half.extend(names)
            else:
                second_half.extend(names)

    def _dedupe(lst):
        seen = set()
        out = []
        for c in lst:
            k = c.lower()
            if k not in seen:
                seen.add(k)
                out.append(c)
        return out

    check_line = "!check " + ", ".join(_dedupe(first_half)) if first_half else "!check"
    check_line_second = "!check " + ", ".join(_dedupe(second_half)) if second_half else ""

    if check_channel is not None and not dry_run:
        try:
            full = ", ".join(_dedupe(first_half + second_half))
            await check_channel.send("!check " + full if full else "!check")
        except Exception as e:
            print("[AS] check send fail:", e)

    return {
        "ok": True,
        "sent": sent,
        "skipped": skipped,
        "check_line": check_line,
        "check_line_second": check_line_second,
    }


class AsModal(Modal, title="Auto Schedule"):
    def __init__(self):
        super().__init__(timeout=None)
        self.schedule = TextInput(
            label="Zalepi raspored",
            style=TextStyle.paragraph,
            placeholder="Zalepi ceo raspored ovde...",
            required=True,
            max_length=4000,
        )
        self.add_item(self.schedule)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await route_schedule(
            interaction.guild, self.schedule.value, check_channel=interaction.channel
        )
        if not result.get("ok"):
            return await interaction.followup.send(
                f"❌ {result['error']}", ephemeral=True
            )
        sent = result["sent"]
        skipped = result["skipped"]
        summary = f"✅ Poslao {len(sent)} poruka"
        if sent:
            summary += ": " + ", ".join(sent)
        if skipped:
            summary += "\nPreskočeno: " + ", ".join(skipped)
        await interaction.followup.send(summary, ephemeral=True)


@tree.command(name="as", description="Auto schedule: podeli raspored po timovima i rutiraj", guild=GUILD_OBJ)
async def as_cmd(interaction: discord.Interaction):
    await interaction.response.send_modal(AsModal())


# ========== REASSIGN ==========
# /reassign radi samo u kanalima čije ime počinje ovim prefiksom (npr. reassigns-team-3)
REASSIGN_CHANNEL_PREFIX = os.getenv("REASSIGN_CHANNEL_PREFIX", "reassigns-")
# prihvata i česte varijante imena (reassings-, reassign-) — zarezom odvojeno u env-u
REASSIGN_CHANNEL_PREFIXES = tuple(
    x.strip().lower() for x in os.getenv(
        "REASSIGN_CHANNEL_PREFIXES", "reassigns,reassings,reassign"
    ).split(",") if x.strip()
)
REASSIGN_CHANNEL_ID = 1543240286615117925
# dodatno dozvoljeni kanali po ID-u (zarezom odvojeno u env-u)
REASSIGN_ALLOWED_CHANNEL_IDS = {
    int(x) for x in os.getenv(
        "REASSIGN_ALLOWED_CHANNEL_IDS", "1549009721984290866"
    ).split(",") if x.strip().isdigit()
}


def _is_reassign_channel(ch) -> bool:
    """True ako je kanal (ili parent kanal threada) reassign kanal — po ID-u ili po imenu."""
    import unicodedata
    for c in (ch, getattr(ch, "parent", None)):
        if c is None:
            continue
        if getattr(c, "id", None) in REASSIGN_ALLOWED_CHANNEL_IDS:
            return True
        raw = unicodedata.normalize("NFKD", getattr(c, "name", "") or "").lower()
        name = "".join(x for x in raw if x.isascii() and (x.isalnum() or x == "-"))
        name = name.lstrip("-")
        if name.startswith(REASSIGN_CHANNEL_PREFIXES) or "reass" in name:
            return True
    return False
pending_reassigns = {}  # user_id -> {"model","date","reassign_to","fans":[(name,sale),...],"preview_msg": Message}
reassign_msg_ids = set()  # cache id-jeva poruka (pending) da ne querijemo DB na svaku reakciju


def load_reassign_msg_ids():
    global reassign_msg_ids
    conn = _db()
    rows = conn.execute("SELECT ticket_msg_id, overview_msg_id FROM reassigns WHERE done=0").fetchall()
    conn.close()
    reassign_msg_ids = set()
    for r in rows:
        if r["ticket_msg_id"]:
            reassign_msg_ids.add(r["ticket_msg_id"])
        if r["overview_msg_id"]:
            reassign_msg_ids.add(r["overview_msg_id"])


def save_reassign(data, channel_id=None, user_id=None):
    conn = _db()
    cur = conn.execute(
        "INSERT INTO reassigns (model, date, chatter, fans, created_at, channel_id, user_id, kind) VALUES (?,?,?,?,?,?,?,?)",
        (
            data["model"],
            data["date"],
            data["reassign_to"],
            json.dumps(data["fans"], ensure_ascii=False),
            _local_now().isoformat(),
            channel_id,
            user_id,
            data.get("kind") or "sale",
        ),
    )
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def set_reassign_messages(rid, ticket_msg_id, overview_msg_id):
    conn = _db()
    conn.execute(
        "UPDATE reassigns SET ticket_msg_id=?, overview_msg_id=? WHERE id=?",
        (ticket_msg_id, overview_msg_id, rid),
    )
    conn.commit()
    conn.close()
    if ticket_msg_id:
        reassign_msg_ids.add(ticket_msg_id)
    if overview_msg_id:
        reassign_msg_ids.add(overview_msg_id)


def get_reassign_by_message(message_id):
    conn = _db()
    row = conn.execute(
        "SELECT id, channel_id, user_id, ticket_msg_id, overview_msg_id, done FROM reassigns WHERE ticket_msg_id=? OR overview_msg_id=?",
        (message_id, message_id),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "id": row["id"],
        "channel_id": row["channel_id"],
        "user_id": row["user_id"],
        "ticket_msg_id": row["ticket_msg_id"],
        "overview_msg_id": row["overview_msg_id"],
        "done": row["done"],
    }


def mark_reassign_done(rid):
    conn = _db()
    conn.execute("UPDATE reassigns SET done=1 WHERE id=?", (rid,))
    conn.commit()
    conn.close()


def mark_reassigns_done(ids):
    """Označi ID-eve kao urađeno (batch). Vraća (novi_id_evi, ukupno_traženo, potvrđeno_u_bazi)."""
    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return [], 0, 0
    marks = ",".join("?" * len(ids))
    conn = _db()
    newly_ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM reassigns WHERE id IN ({marks}) AND done=0", ids
    ).fetchall()]
    if newly_ids:
        conn.execute(
            f"UPDATE reassigns SET done=1 WHERE id IN ({','.join('?' * len(newly_ids))})",
            newly_ids,
        )
        conn.commit()
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM reassigns WHERE id IN ({marks}) AND done=1", ids
    ).fetchone()
    confirmed = row["n"] if row else 0
    conn.close()
    print(
        f"[REASSIGN] done: novo={len(newly_ids)} confirmed={confirmed}/{len(ids)}",
        flush=True,
    )
    return newly_ids, len(ids), confirmed


def mark_reassigns_undone(ids):
    """Vrati ID-eve u nerešeno (batch). Vraća (vraćeno, ukupno_traženo)."""
    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return 0, 0
    marks = ",".join("?" * len(ids))
    conn = _db()
    target = [r["id"] for r in conn.execute(
        f"SELECT id FROM reassigns WHERE id IN ({marks}) AND done=1", ids
    ).fetchall()]
    if target:
        conn.execute(
            f"UPDATE reassigns SET done=0 WHERE id IN ({','.join('?' * len(target))})",
            target,
        )
        conn.commit()
    conn.close()
    print(f"[REASSIGN] undone: {len(target)}/{len(ids)}", flush=True)
    return target, len(ids)


def delete_reassign(rid):
    conn = _db()
    conn.execute("DELETE FROM reassigns WHERE id=?", (rid,))
    conn.commit()
    conn.close()


def get_reassigns(done=False, kind="sale"):
    """kind: 'sale' = obični /reassign (default svuda), 'tip' = /tipreassign."""
    conn = _db()
    rows = conn.execute(
        "SELECT id, model, date, chatter, fans, channel_id, ticket_msg_id, overview_msg_id, user_id FROM reassigns "
        "WHERE done=? AND COALESCE(kind, 'sale')=? ORDER BY created_at DESC, id DESC",
        (1 if done else 0, kind),
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        try:
            fans = json.loads(r["fans"]) if r["fans"] else []
        except Exception:
            fans = []
        out.append({
            "id": r["id"],
            "model": r["model"],
            "date": r["date"],
            "chatter": r["chatter"],
            "fans": fans,
            "channel_id": r["channel_id"],
            "ticket_msg_id": r["ticket_msg_id"],
            "overview_msg_id": r["overview_msg_id"],
            "user_id": r["user_id"],
        })
    return out


def parse_date_str(s):
    s = (s or "").strip().rstrip(".")
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        pass
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.?$", s)
    if m:
        try:
            return datetime(_local_now().year, int(m.group(2)), int(m.group(1))).date()
        except Exception:
            return None
    return None


def format_date_str(s):
    d = parse_date_str(s)
    return d.strftime("%d.%m.%Y") if d else s


def format_reassign(data):
    lines = [f"MODEL: {data['model']}"]
    for name, sale in data["fans"]:
        lines.append(f"FAN'S NAME (ne fan's @): {name}")
        lines.append(f"{'TIP' if data.get('kind') == 'tip' else 'SALE'}: ${sale}")
    lines.append(f"DATE: {format_date_str(data['date'])}")
    lines.append(f"REASSIGN TO: {data['reassign_to']}")
    return "\n".join(lines)


class ReassignActionsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=900)

    @discord.ui.button(label="➕ Dodaj još", style=discord.ButtonStyle.secondary)
    async def add_fan(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddFanModal())

    @discord.ui.button(label="✅ Završi", style=discord.ButtonStyle.success)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = pending_reassigns.pop(interaction.user.id, None)
        if not data:
            await interaction.response.send_message("❌ Nema započetog reassign-a.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        original_channel = interaction.channel
        info_text = ("💸 **TIP REASSIGN**" if data.get("kind") == "tip" else "🔄 **REASSIGN**") + f"\n\n{format_reassign(data)}"

        rid = save_reassign(
            data,
            channel_id=original_channel.id if original_channel else None,
            user_id=interaction.user.id,
        )

        ticket_msg_id = None
        overview_msg_id = None
        # 1) info u kanalu gde je komanda pokrenuta (npr. ticket)
        if original_channel:
            try:
                m1 = await original_channel.send(info_text)
                await m1.add_reaction("✅")
                ticket_msg_id = m1.id
            except Exception as e:
                print("[REASSIGN] ticket send fail:", e)

        # 2) info u preglednom kanalu (preskoči ako je komanda već pokrenuta u njemu)
        overview = bot.get_channel(REASSIGN_CHANNEL_ID)
        if overview and original_channel and overview.id == original_channel.id:
            overview = None
        if overview:
            try:
                m2 = await overview.send(info_text)
                await m2.add_reaction("✅")
                overview_msg_id = m2.id
            except Exception as e:
                print("[REASSIGN] overview send fail:", e)

        set_reassign_messages(rid, ticket_msg_id, overview_msg_id)

        await interaction.edit_original_response(content="✅ Reassign poslat.", view=None)


class ReassignModal(Modal, title="Reassign unos"):
    def __init__(self, model, date, kind="sale"):
        super().__init__(timeout=None, title=("Tip reassign unos" if kind == "tip" else "Reassign unos"))
        self.model = model
        self.date = date
        self.kind = kind
        self.fan = TextInput(label="Fan's name (ne @)", required=True, max_length=100)
        self.sale = TextInput(label=("Tip ($)" if kind == "tip" else "Sale ($)"), required=True, max_length=20)
        self.add_item(self.fan)
        self.add_item(self.sale)

    async def on_submit(self, interaction: discord.Interaction):
        _, err = _validate_sale(self.sale.value)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)
        data = {
            "model": self.model,
            "date": self.date,
            "reassign_to": interaction.user.display_name,
            "fans": [(self.fan.value.strip(), self.sale.value.strip())],
            "kind": self.kind,
        }
        pending_reassigns[interaction.user.id] = data
        await interaction.response.send_message(
            "**Reassign (u izradi):**\n\n" + format_reassign(data),
            view=ReassignActionsView(),
            ephemeral=True,
        )
        msg = await interaction.original_response()
        data["preview_msg"] = msg


class AddFanModal(Modal, title="Dodaj fan-a"):
    def __init__(self):
        super().__init__(timeout=None)
        self.fan = TextInput(label="Fan's name (ne @)", required=True, max_length=100)
        self.sale = TextInput(label="Sale ($)", required=True, max_length=20)
        self.add_item(self.fan)
        self.add_item(self.sale)

    async def on_submit(self, interaction: discord.Interaction):
        data = pending_reassigns.get(interaction.user.id)
        if not data:
            await interaction.response.send_message("❌ Nema započetog reassign-a.", ephemeral=True)
            return
        _, err = _validate_sale(self.sale.value)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)
        fan_name = self.fan.value.strip()
        if any((n or "").strip().lower() == fan_name.lower() for n, _ in data["fans"]):
            return await interaction.response.send_message(
                f"❌ Fan `{fan_name}` je već unet u ovaj reassign. Ako su dve različite osobe, dodaj nešto u ime (npr. `{fan_name} 2`).",
                ephemeral=True,
            )
        data["fans"].append((fan_name, self.sale.value.strip()))
        await interaction.response.defer(ephemeral=True)
        preview_msg = data.get("preview_msg")
        if preview_msg:
            try:
                await preview_msg.edit(
                    content="**Reassign (u izradi):**\n\n" + format_reassign(data),
                    view=ReassignActionsView(),
                )
            except Exception as e:
                print("[REASSIGN] preview edit fail:", e)


_creators_cache = None
_creators_cache_time = 0.0


async def fetch_creators():
    if not NOTION_TOKEN or not NOTION_DATABASE_ID:
        return []

    def _fetch():
        headers = {
            "Authorization": f"Bearer {NOTION_TOKEN}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
        names = []
        seen = set()
        payload = {
            "page_size": 100,
            "filter": {"property": "STATUS", "select": {"equals": "Active"}},
        }
        while True:
            r = requests.post(url, headers=headers, json=payload, timeout=30)
            if r.status_code != 200:
                break
            data = r.json()
            for item in data.get("results", []):
                title = "".join(t.get("plain_text", "") for t in item["properties"].get("CREATOR", {}).get("title", []))
                name = title.strip().split("\n", 1)[0].strip()[:100]
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
            if data.get("has_more") and data.get("next_cursor"):
                payload["start_cursor"] = data["next_cursor"]
            else:
                break
        return names

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        print("[REASSIGN] fetch_creators fail:", e)
        return []


async def get_creators_cached():
    global _creators_cache, _creators_cache_time
    if _creators_cache and (time.time() - _creators_cache_time) < 3600:
        return _creators_cache
    creators = await fetch_creators()
    if creators:
        _creators_cache = creators
        _creators_cache_time = time.time()
    return _creators_cache or []


async def model_autocomplete(interaction: discord.Interaction, current: str):
    creators = await get_creators_cached()
    current = (current or "").strip().lower()
    matches = [c for c in creators if current in c.lower()][:25]
    return [app_commands.Choice(name=c, value=c) for c in matches]


REASSIGN_PAUSED = False  # True = /reassign potpuno ugašen
REASSIGN_ONLY_MONTH = "2026-11"  # od 01.12.2026 /reassign samo za zaostale novembarske datume ("" = normalno, 3 dana)


@tree.command(name="reassign", description="Prijavi reassign prodaje", guild=GUILD_OBJ)
@app_commands.autocomplete(model=model_autocomplete)
async def reassign_cmd(interaction: discord.Interaction, model: str):
    if REASSIGN_PAUSED:
        return await interaction.response.send_message(
            "⏸ /reassign je trenutno **pauziran** i više se ne koristi.", ephemeral=True,
        )
    if REASSIGN_ONLY_MONTH:
        y, mo = map(int, REASSIGN_ONLY_MONTH.split("-"))
        first = datetime(y, mo, 1).date()
        nxt = datetime(y + (mo == 12), mo % 12 + 1, 1).date()
        last = min(nxt - timedelta(days=1), _local_now().date())
        nov_dates = [last - timedelta(days=i) for i in range((last - first).days + 1)]
        if not nov_dates or not _is_reassign_channel(interaction.channel):
            return await interaction.response.send_message(
                f"❌ /reassign se sada koristi samo za zaostale reassignove iz {first.strftime('%m.%Y')} i samo u reassigns kanalima.", ephemeral=True,
            )
        return await interaction.response.send_message(
            f"🗓 Izaberi datum za **{model}** (samo {first.strftime('%m.%Y')} — /reassign za nove datume više ne radi):",
            view=ReassignDateView(model, nov_dates),
            ephemeral=True,
        )
    if not _is_reassign_channel(interaction.channel):
        ch = interaction.channel
        return await interaction.response.send_message(
            f"❌ /reassign se koristi samo u reassigns kanalima "
            f"(npr. #{REASSIGN_CHANNEL_PREFIX}team-1).\n"
            f"-# kanal: `{getattr(ch, 'name', '?')}` / id `{getattr(ch, 'id', '?')}`",
            ephemeral=True,
        )
    dates = build_reassign_dates()
    await interaction.response.send_message(
        f"🗓 Izaberi datum za **{model}**:",
        view=ReassignDateView(model, dates),
        ephemeral=True,
    )


@tree.command(name="tipreassign", description="Prijavi reassign TIPA (isto kao /reassign, samo za tipove)", guild=GUILD_OBJ)
@app_commands.autocomplete(model=model_autocomplete)
async def tipreassign_cmd(interaction: discord.Interaction, model: str):
    if not _is_reassign_channel(interaction.channel):
        ch = interaction.channel
        return await interaction.response.send_message(
            f"❌ /tipreassign se koristi samo u reassigns kanalima "
            f"(npr. #{REASSIGN_CHANNEL_PREFIX}team-1).\n"
            f"-# kanal: `{getattr(ch, 'name', '?')}` / id `{getattr(ch, 'id', '?')}`",
            ephemeral=True,
        )
    dates = build_reassign_dates()
    await interaction.response.send_message(
        f"💸 Tip reassign — izaberi datum za **{model}**:",
        view=ReassignDateView(model, dates, kind="tip"),
        ephemeral=True,
    )


def build_reassign_dates():
    today = _local_now().date()
    return [today - timedelta(days=i) for i in range(0, 3)]


class ReassignDateSelect(discord.ui.Select):
    def __init__(self, dates):
        rel = {0: "DANAS", 1: "JUČE", 2: "PREKJUČE"}
        today = _local_now().date()
        options = []
        for i, d in enumerate(dates):
            options.append(
                discord.SelectOption(
                    label=rel.get((today - d).days, d.strftime("%d.%m.%Y")),
                    value=d.isoformat(),
                    description=f"{d.strftime('%d.%m.%Y')} · {SR_WEEKDAYS[d.weekday()]}",
                )
            )
        super().__init__(placeholder="Izaberi datum", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReassignModal(self.view.model, self.values[0], getattr(self.view, "kind", "sale")))


class ReassignDateView(discord.ui.View):
    def __init__(self, model, dates, kind="sale"):
        super().__init__(timeout=600)
        self.kind = kind
        self.model = model
        self.dates = dates
        self.page = 0
        self._render()

    @property
    def total_pages(self):
        return (len(self.dates) + 24) // 25

    def _page_dates(self):
        return self.dates[self.page * 25:(self.page + 1) * 25]

    def _render(self):
        self.clear_items()
        self.add_item(ReassignDateSelect(self._page_dates()))
        prev_btn = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="◀", row=1, disabled=(self.page == 0))
        prev_btn.callback = self._prev
        next_btn = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="▶", row=1, disabled=(self.page >= self.total_pages - 1))
        next_btn.callback = self._next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    async def _prev(self, interaction: discord.Interaction):
        self.page -= 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction):
        self.page += 1
        self._render()
        await interaction.response.edit_message(view=self)


def _fans_str(fans):
    return ", ".join(f"{name} (${sale})" for name, sale in fans)


def reassign_jump(r):
    msg_id = r.get("overview_msg_id") or r.get("ticket_msg_id")
    if not msg_id or not GUILD_ID:
        return None
    ch_id = REASSIGN_CHANNEL_ID if r.get("overview_msg_id") else r.get("channel_id")
    if not ch_id:
        return None
    return f"https://discord.com/channels/{GUILD_ID}/{ch_id}/{msg_id}"


def _entry_lines(r, name):
    jump = reassign_jump(r)
    link = f" ↪ [skoči na poruku]({jump})" if jump else ""
    return f"• {name}: {_fans_str(r['fans'])}{link}"


def _date_sort_key(s):
    d = parse_date_str(s)
    return d if d else datetime(9999, 12, 31).date()


async def _send_chunks(interaction, lines, limit=1900):
    chunks = []
    cur = []
    cur_len = 0
    for ln in lines:
        if cur and cur_len + len(ln) + 1 > limit:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))
    for ch in chunks:
        await interaction.followup.send(ch, ephemeral=True)


REASSIGN_DELETE_DM = "proverite da li je dobar datum unet. Ako je javljeno već da reassign ne treba da se odradi, samo ignorisite poruku"


class ReassignListSelect(discord.ui.Select):
    def __init__(self, reassigns):
        options = []
        for r in reassigns[:25]:
            label = f"{r['model']} — {format_date_str(r['date'])} ({r['chatter']})"
            options.append(discord.SelectOption(label=label[:100], value=str(r["id"])))
        super().__init__(placeholder="Izaberi reassign", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.selected_id = int(self.values[0])
        await interaction.response.defer()


DONE_EMOJI = "☑️"


async def remove_done_reactions(reassigns, delay=0.3):
    """Skida ☑️ sa poruka i vraća ih u listu onih koje ✅ može da zatvori."""
    for r in reassigns:
        targets = [
            (r.get("channel_id"), r.get("ticket_msg_id")),
            (REASSIGN_CHANNEL_ID, r.get("overview_msg_id")),
        ]
        for chan_id, msg_id in targets:
            if not msg_id:
                continue
            reassign_msg_ids.add(msg_id)
            ch = bot.get_channel(chan_id) if chan_id else None
            if not ch:
                continue
            try:
                msg = await ch.fetch_message(msg_id)
                await msg.remove_reaction(DONE_EMOJI, bot.user)
            except Exception as e:
                print(f"[REASSIGN] skidanje ☑️ (msg {msg_id}) nije uspelo:", e, flush=True)
            await asyncio.sleep(delay)
    print(f"[REASSIGN] ☑️ skinuto za {len(reassigns)} reassign(a)", flush=True)


async def add_done_reactions(reassigns, delay=0.3):
    """Dodaje ☑️ na originalne reassign poruke (ticket + pregledni kanal)."""
    ok = 0
    for r in reassigns:
        targets = [
            (r.get("channel_id"), r.get("ticket_msg_id")),
            (REASSIGN_CHANNEL_ID, r.get("overview_msg_id")),
        ]
        for chan_id, msg_id in targets:
            if not chan_id or not msg_id:
                continue
            ch = bot.get_channel(chan_id)
            if not ch:
                continue
            try:
                msg = await ch.fetch_message(msg_id)
                await msg.add_reaction(DONE_EMOJI)
                ok += 1
                reassign_msg_ids.discard(msg_id)
            except Exception as e:
                print(f"[REASSIGN] react fail (msg {msg_id}):", e, flush=True)
            await asyncio.sleep(delay)
    print(f"[REASSIGN] ☑️ dodato na {ok} poruka", flush=True)
    return ok


def build_reassign_xlsx(reassigns):
    """Vraća (bytes, broj_redova). Kolone: creator / fan / date / sale amount ($); za TIP export + chatter."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    is_tip = any(r.get("kind") == "tip" for r in reassigns)
    wb = Workbook()
    ws = wb.active
    ws.title = "Tips" if is_tip else "Reassigns"
    ws.append(["creator", "fan", "date", "tip amount ($)" if is_tip else "sale amount ($)"] + (["chatter"] if is_tip else []))
    rows = 0
    ordered = sorted(
        reassigns,
        key=lambda x: (_date_sort_key(x.get("date")), (x.get("model") or "").lower()),
    )
    for r in ordered:
        d = parse_date_str(r.get("date"))
        date_txt = d.strftime("%d.%m.%Y") if d else (r.get("date") or "")
        for fan in (r.get("fans") or []):
            try:
                name, sale = fan
            except Exception:
                name, sale = str(fan), 0
            ws.append([r.get("model") or "", name or "", date_txt, _parse_sale(sale)] + ([r.get("chatter") or ""] if is_tip else []))
            rows += 1
    for col, width in (("A", 28), ("B", 30), ("C", 14), ("D", 16), ("E", 22)):
        ws.column_dimensions[col].width = width
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2, min_col=4, max_col=4):
        for cell in row:
            cell.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue(), rows


async def send_reassign_xlsx(interaction, reassigns, label="reassigns"):
    """Napravi i pošalji .xlsx (ephemeral)."""
    if not reassigns:
        return await interaction.followup.send("Nema reassignova za export.", ephemeral=True)
    data, rows = await asyncio.to_thread(build_reassign_xlsx, reassigns)
    if not rows:
        return await interaction.followup.send("Nema nijednog fan zapisa za export.", ephemeral=True)
    fname = f"{label}-{_local_now().strftime('%Y%m%d-%H%M')}.xlsx"
    await interaction.followup.send(
        f"📄 Export: {rows} red(ova) iz {len(reassigns)} reassign(a).",
        file=discord.File(io.BytesIO(data), filename=fname),
        ephemeral=True,
    )


class ConfirmAllDoneView(discord.ui.View):
    def __init__(self, parent):
        super().__init__(timeout=120)
        self.parent = parent

    @discord.ui.button(label="✅ Da, označi sve", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await self.parent._run_all_done(interaction)

    @discord.ui.button(label="↩ Otkaži", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Otkazano, ništa nije promenjeno.", view=None)


class ReassignListActions(discord.ui.View):
    def __init__(self, reassigns, all_reassigns=None):
        super().__init__(timeout=1800)
        self.reassigns = reassigns
        self.all_reassigns = list(all_reassigns) if all_reassigns is not None else list(reassigns)
        # ID-evi se pamte odmah, da dugmad rade i kad se lista u međuvremenu promeni
        self.chunk_ids = [r["id"] for r in self.reassigns if r.get("id")]
        self.all_ids = [r["id"] for r in self.all_reassigns if r.get("id")]
        self.selected_id = None
        if reassigns:
            self.add_item(ReassignListSelect(reassigns))

    async def _notify_ceter(self, interaction, r):
        if not r or not r.get("user_id"):
            return
        guild = interaction.guild
        user = guild.get_member(r["user_id"])
        if not user:
            try:
                user = await guild.fetch_member(r["user_id"])
            except Exception:
                return
        try:
            await user.send(REASSIGN_DELETE_DM)
        except Exception as e:
            print("[REASSIGN] DM ceteru neuspelo:", e)

    @discord.ui.button(label="✅ Urađeno", style=discord.ButtonStyle.success)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            await interaction.response.send_message("Prvo izaberi reassign iz liste.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        newly_ids, _total, _conf = await asyncio.to_thread(mark_reassigns_done, [self.selected_id])
        picked = next((x for x in self.all_reassigns if x.get("id") == self.selected_id), None)
        if picked and newly_ids:
            asyncio.create_task(add_done_reactions([picked]))
        msg = "✅ Označeno kao urađeno." if newly_ids else "ℹ️ Taj reassign je već bio označen kao urađen."
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🗑 Izbriši", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            await interaction.response.send_message("Prvo izaberi reassign iz liste.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        r = next((x for x in self.reassigns if x["id"] == self.selected_id), None)
        await asyncio.to_thread(delete_reassign, self.selected_id)
        await self._notify_ceter(interaction, r)
        await interaction.followup.send("🗑 Reassign obrisan.", ephemeral=True)

    @discord.ui.button(label="📦 Označi ovaj deo kao urađeno", style=discord.ButtonStyle.primary)
    async def chunk_done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.chunk_ids:
            await interaction.response.send_message(
                "ℹ️ U ovom delu liste nema nijednog reassigna za označavanje.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        newly_ids, total, confirmed = await asyncio.to_thread(mark_reassigns_done, self.chunk_ids)
        new_set = set(newly_ids)
        fresh = [r for r in self.reassigns if r.get("id") in new_set]
        if fresh:
            asyncio.create_task(add_done_reactions(fresh))
        await interaction.followup.send(
            f"✅ Ovaj deo: sada je urađeno {confirmed}/{total} "
            f"(novo označeno: {len(newly_ids)}). ☑️ reakcija ide samo na te nove.",
            ephemeral=True,
        )

    @discord.ui.button(label="📄 Export .xlsx", style=discord.ButtonStyle.secondary)
    async def export_xlsx(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await send_reassign_xlsx(interaction, self.all_reassigns,
                                     "tips" if any(r.get("kind") == "tip" for r in self.all_reassigns) else "reassigns")
        except Exception as e:
            print("[EXPORT] fail:", e, flush=True)
            await interaction.followup.send(f"❌ Export nije uspeo: {e}", ephemeral=True)

    @discord.ui.button(label="↩ Vrati SVE izlistane u nerešeno", style=discord.ButtonStyle.secondary)
    async def all_undone(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.all_ids:
            await interaction.response.send_message("ℹ️ Nema izlistanih reassignova.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        back_ids, total = await asyncio.to_thread(mark_reassigns_undone, self.all_ids)
        back_set = set(back_ids)
        back = [r for r in self.all_reassigns if r.get("id") in back_set]
        if back:
            asyncio.create_task(remove_done_reactions(back))
        await interaction.followup.send(
            f"↩ Vraćeno u nerešeno: {len(back_ids)} od {total} reassign(a). "
            "☑️ se skida, a ✅ ponovo radi na tim porukama.",
            ephemeral=True,
        )

    @discord.ui.button(label="✔ Označi SVE izlistane kao urađeno", style=discord.ButtonStyle.secondary)
    async def all_done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.all_ids:
            await interaction.response.send_message(
                "ℹ️ Nema izlistanih reassignova za označavanje.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"⚠️ Označiće **{len(self.all_ids)}** reassign(a) iz cele liste kao urađeno. Jesi siguran/na?",
            view=ConfirmAllDoneView(self),
            ephemeral=True,
        )

    async def _run_all_done(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content="⏳ Označavam...", view=None)
        newly_ids, total, confirmed = await asyncio.to_thread(mark_reassigns_done, self.all_ids)
        new_set = set(newly_ids)
        fresh = [r for r in self.all_reassigns if r.get("id") in new_set]
        if fresh:
            asyncio.create_task(add_done_reactions(fresh))
        await interaction.followup.send(
            f"✅ Cela lista: sada je urađeno {confirmed}/{total} "
            f"(novo označeno: {len(newly_ids)}). ☑️ reakcija ide samo na te nove.",
            ephemeral=True,
        )


async def _send_list_with_actions(interaction, lines, reassigns):
    chunks = []
    cur = []
    cur_len = 0
    for ln in lines:
        if cur and cur_len + len(ln) + 1 > 1900:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))

    view = ReassignListActions(reassigns)
    for i, ch in enumerate(chunks):
        if i == 0:
            await interaction.followup.send(ch, ephemeral=True, view=view)
        else:
            await interaction.followup.send(ch, ephemeral=True)


def _ceter_sort_key(name):
    """y -> yy -> yyy -> ostali (abecedno unutar grupe)."""
    n = (name or "").strip().lower()
    m = re.match(r"^(y+)", n)
    return (len(m.group(1)) if m else 99, n)


async def _send_items_with_actions(interaction, items, all_reassigns, limit=1900):
    """items = [(tekst_linije, reassign_ili_None)]. Svaki chunk dobija svoja dugmad."""
    chunks = []
    cur_lines, cur_rs, cur_len = [], [], 0
    for text, r in items:
        if cur_lines and cur_len + len(text) + 1 > limit:
            chunks.append((cur_lines, cur_rs))
            cur_lines, cur_rs, cur_len = [], [], 0
        cur_lines.append(text)
        cur_len += len(text) + 1
        if r is not None and r.get("id"):
            cur_rs.append(r)
    if cur_lines:
        chunks.append((cur_lines, cur_rs))

    all_list = list(all_reassigns) if all_reassigns else [r for _, r in items if r is not None and r.get("id")]
    total = len(chunks)
    for i, (lines_, rs_) in enumerate(chunks, start=1):
        body = "\n".join(lines_)
        if total > 1:
            body = f"{body}\n*— deo {i}/{total} —*"
        if rs_ or all_list:
            view = ReassignListActions(rs_, all_reassigns=all_list)
            await interaction.followup.send(body, ephemeral=True, view=view)
        else:
            await interaction.followup.send(body, ephemeral=True)


_listr_counts_cache = {"t": 0.0, "data": {}}


def _listr_counts():
    """Broj reassignova po datumu; keš 30s da autocomplete ne obara bazu."""
    now = time.time()
    if now - _listr_counts_cache["t"] < 30 and _listr_counts_cache["data"]:
        return _listr_counts_cache["data"]
    counts = {}
    try:
        for r in get_reassigns(done=False) + get_reassigns(done=True):
            d = parse_date_str(r["date"])
            if d:
                counts[d] = counts.get(d, 0) + 1
    except Exception as e:
        print("[LISTR] counts fail:", e, flush=True)
        return _listr_counts_cache["data"]
    _listr_counts_cache["t"] = now
    _listr_counts_cache["data"] = counts
    return counts


async def listr_date_autocomplete(interaction: discord.Interaction, current: str):
    """Predlozi: poslednjih 30 dana (danas -> unazad), bez budućnosti. Discord max 25 — kucanjem se filtrira ostatak."""
    current = (current or "").strip()
    q = current.lower()
    today = _local_now().date()
    counts = _listr_counts()

    def label(d):
        delta = (today - d).days
        name = "danas" if delta == 0 else "juče" if delta == 1 else SR_WEEKDAYS[d.weekday()]
        extra = f" • {counts[d]} reassign" if counts.get(d) else ""
        return f"{d.strftime('%d.%m.%Y')} — {name}{extra}"

    def choice(d):
        return app_commands.Choice(name=label(d), value=d.strftime("%d.%m.%Y"))

    typed = parse_date_str(current)
    if typed:
        # ukucan konkretan datum → samo on (budućnost se ne nudi)
        return [choice(typed)] if typed <= today else []
    days = [today - timedelta(days=i) for i in range(30)]  # danas → 29 dana unazad
    matches = [d for d in days if not q or q in label(d).lower()]
    return [choice(d) for d in matches[:25]]


async def _list_reassigns_range(interaction, od, do_, status, group_by, model_q="", kind="sale"):
    """Zajednička logika za /listr (po modelu) i /listch (po chatteru) u opsegu datuma."""
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    start = parse_date_str(od)
    if not start:
        return await interaction.followup.send(f"❌ Neispravan datum 'od': `{od}` (koristi DD.MM.YYYY).", ephemeral=True)
    end = parse_date_str(do_) if (do_ or "").strip() else today
    if not end:
        return await interaction.followup.send(f"❌ Neispravan datum 'do': `{do_}` (koristi DD.MM.YYYY).", ephemeral=True)
    if start > end:
        start, end = end, start
    if start > today:
        return await interaction.followup.send("❌ Datum ne može biti u budućnosti.", ephemeral=True)
    if end > today:
        end = today

    open_reassigns = get_reassigns(done=False, kind=kind)
    done_reassigns = get_reassigns(done=True, kind=kind)
    for r in open_reassigns:
        r["done"] = False
        r["kind"] = kind
    for r in done_reassigns:
        r["done"] = True
        r["kind"] = kind
    reassigns = open_reassigns + done_reassigns
    if not reassigns:
        return await interaction.followup.send("Nema tip reassignova." if kind == "tip" else "Nema reassignova.", ephemeral=True)

    mq = (model_q or "").strip().lower()
    filtered = []
    for r in reassigns:
        if status == "open" and r.get("done"):
            continue
        if status == "done" and not r.get("done"):
            continue
        if mq and (r.get("model") or "").strip().lower() != mq:
            continue
        d = parse_date_str(r["date"])
        if d and start <= d <= end:
            filtered.append(r)
    status_txt = {"open": "nerešeni", "done": "urađeni", "all": "svi"}.get(status, "nerešeni")
    range_txt = f"{start.strftime('%d.%m.%Y')} – {end.strftime('%d.%m.%Y')} ({status_txt})"
    if mq:
        range_txt += f" • model: {model_q.strip()}"
    if not filtered:
        return await interaction.followup.send(f"Nema reassignova za {range_txt}.", ephemeral=True)

    open_count = sum(1 for r in filtered if not r.get("done"))
    items = [
        (
            f"📅 {range_txt} — {len(filtered)} reassign(a) "
            f"({open_count} nerešeno, {len(filtered) - open_count} urađeno)",
            None,
        ),
        ("", None),
    ]
    groups = {}
    if group_by == "model":
        for r in filtered:
            groups.setdefault((r.get("model") or "—").strip(), []).append(r)
        for model in sorted(groups, key=lambda m: m.lower()):
            rs = sorted(groups[model], key=lambda r: (_date_sort_key(r["date"]), _ceter_sort_key((r.get("chatter") or "").strip())))
            items.append((f"**{model}** ({len(rs)})", None))
            for r in rs:
                prefix = "✅ " if r.get("done") else ""
                label = f"{(r.get('chatter') or '—').strip()} — {format_date_str(r['date'])}"
                items.append((prefix + _entry_lines(r, label), r))
            items.append(("", None))
    else:
        for r in filtered:
            groups.setdefault((r.get("chatter") or "—").strip(), []).append(r)
        for ceter in sorted(groups, key=_ceter_sort_key):
            rs = sorted(groups[ceter], key=lambda r: (_date_sort_key(r["date"]), (r["model"] or "").lower()))
            items.append((f"**{ceter}**", None))
            for r in rs:
                prefix = "✅ " if r.get("done") else ""
                label = f"{r['model']} — {format_date_str(r['date'])}"
                items.append((prefix + _entry_lines(r, label), r))
            items.append(("", None))

    await _send_items_with_actions(interaction, items, filtered)


@tree.command(name="listr", description="Team: svi reassignovi poređani po modelu (A–Z) u opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listr(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "model")


@tree.command(name="listtip", description="Team: svi TIP reassignovi poređani po modelu (A–Z) u opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listtip(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "model", kind="tip")


@tree.command(name="exportr", description="Export reassignova u .xlsx (creator/fan/date/sale)", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma (opciono, DD.MM.YYYY)",
    do_="Do datuma (opciono, prazno = danas)",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def exportr(interaction: discord.Interaction, od: str = "", do_: str = "", status: str = "open"):
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    start = parse_date_str(od) if (od or "").strip() else None
    end = parse_date_str(do_) if (do_ or "").strip() else (today if start else None)
    if (od or "").strip() and not start:
        return await interaction.followup.send(f"❌ Neispravan datum 'od': `{od}`.", ephemeral=True)
    if (do_ or "").strip() and not end:
        return await interaction.followup.send(f"❌ Neispravan datum 'do': `{do_}`.", ephemeral=True)
    if start and end and start > end:
        start, end = end, start

    open_reassigns = get_reassigns(done=False)
    done_reassigns = get_reassigns(done=True)
    for r in open_reassigns:
        r["done"] = False
    for r in done_reassigns:
        r["done"] = True
    if status == "open":
        pool = open_reassigns
    elif status == "done":
        pool = done_reassigns
    else:
        pool = open_reassigns + done_reassigns

    selected = []
    for r in pool:
        if start:
            d = parse_date_str(r.get("date"))
            if not d or d < start or (end and d > end):
                continue
        selected.append(r)

    label = "reassigns-" + {"open": "neresen", "done": "uradjen", "all": "svi"}.get(status, "neresen")
    try:
        await send_reassign_xlsx(interaction, selected, label)
    except Exception as e:
        print("[EXPORT] fail:", e, flush=True)
        await interaction.followup.send(f"❌ Export nije uspeo: {e}", ephemeral=True)


@tree.command(name="listch", description="Team: reassignovi po CHATTERU u izabranom opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listch(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "chatter")


@tree.command(name="listundone", description="Lista nerešenih reassignova za jednog cetera", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (chattera)")
async def listundone(interaction: discord.Interaction, ceter: str):
    await interaction.response.defer(ephemeral=True)
    reassigns = get_reassigns()  # done=False po default-u -> samo nerešeni
    query = ceter.strip().lower()
    matched = [r for r in reassigns if r["chatter"].lower() == query]
    if not matched:
        return await interaction.followup.send(f"Nema nerešenih reassignova za '{ceter}'.", ephemeral=True)

    groups = {}
    for r in matched:
        groups.setdefault(r["date"], []).append(r)

    items = [(f"Nerešeni reassignovi — {ceter}", None), ("", None)]
    for date, rs in sorted(groups.items(), key=lambda x: _date_sort_key(x[0])):
        items.append((f"{format_date_str(date)}", None))
        for r in rs:
            items.append((_entry_lines(r, r["model"]), r))
        items.append(("", None))

    await _send_items_with_actions(interaction, items, matched)


MAX_SALE = 200.0


def _validate_sale(raw):
    """Vraća (iznos, greška). Iznos preko MAX_SALE se odbija da se unos proveri još jednom."""
    txt = str(raw or "").strip()
    cleaned = txt.replace("$", "").replace(",", ".").replace(" ", "")
    try:
        val = float(cleaned)
    except Exception:
        return None, f"❌ Iznos `{txt}` nije broj. Unesi npr. `120` ili `120.5`."
    if val <= 0:
        return None, f"❌ Iznos mora biti veći od 0 (uneo si `{txt}`)."
    if val > MAX_SALE:
        return None, (
            f"⚠️ Uneo si **${val:,.2f}**, što je više od ${MAX_SALE:,.0f}.\n"
            "Proveri još jednom unos pa probaj ponovo. Ako je iznos stvarno toliki, javi menadžeru."
        )
    return val, None


def _parse_sale(s):
    s = str(s or "").replace("$", "").replace(",", "").replace(" ", "").strip()
    try:
        return float(s)
    except Exception:
        return 0.0


@tree.command(name="rtotal", description="Zbir reassignova jednog cetera za mesec (gross)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (chattera)", mesec="Mesec u formatu MM.YYYY (npr. 09.2026)")
@need_off_manager()
async def rtotal(interaction: discord.Interaction, ceter: str, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"

    reassigns = get_reassigns(done=False) + get_reassigns(done=True)
    query = ceter.strip().lower()
    total_reassigns = 0
    total_fans = 0
    total_usd = 0.0
    for r in reassigns:
        if r["chatter"].lower() != query:
            continue
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        total_reassigns += 1
        fans = r.get("fans") or []
        total_fans += len(fans)
        for name, sale in fans:
            total_usd += _parse_sale(sale)

    await interaction.followup.send(
        f"📊 **{ceter}** — {month}\n"
        f"Reassignova: {total_reassigns}\n"
        f"Fanova: {total_fans}\n"
        f"Ukupno: ${total_usd:,.0f}",
        ephemeral=True,
    )


@tree.command(name="tiptotal", description="Zbir TIP reassignova za mesec — jedan ceter ili svi (prazno)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (prazno = svi ceteri)", mesec="Mesec u formatu MM.YYYY (npr. 11.2026)")
@need_off_manager()
async def tiptotal(interaction: discord.Interaction, ceter: str = None, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"
    tips = get_reassigns(done=False, kind="tip") + get_reassigns(done=True, kind="tip")
    query = (ceter or "").strip().lower()
    per = {}
    for r in tips:
        name = (r.get("chatter") or "—").strip()
        if query and name.lower() != query:
            continue
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        row = per.setdefault(name, {"n": 0, "fans": 0, "usd": 0.0})
        row["n"] += 1
        for _fan, amt in (r.get("fans") or []):
            row["fans"] += 1
            row["usd"] += _parse_sale(amt)
    label = datetime.strptime(month, "%Y-%m").strftime("%m.%Y")
    if not per:
        return await interaction.followup.send(f"💸 Nema tip reassignova za {ceter + ' — ' if ceter else ''}{label}.", ephemeral=True)
    lines = [f"💸 **TIP reassign — {label}**" + (f" — {ceter}" if ceter else ""), ""]
    for name, row in sorted(per.items(), key=lambda kv: -kv[1]["usd"]):
        lines.append(f"**{name}** — ${row['usd']:,.0f} ({row['n']} reassign, {row['fans']} fan)")
    tot = sum(r["usd"] for r in per.values())
    lines += ["", f"Ukupno: **${tot:,.0f}** · ceter(a): {len(per)} · reassignova: {sum(r['n'] for r in per.values())}"]
    text = "\n".join(lines)
    for i in range(0, len(text), 1900):
        await interaction.followup.send(text[i:i + 1900], ephemeral=True)


@tree.command(name="rtotaltotal", description="Zbir svih reassignova svih cetera za mesec (gross)", guild=GUILD_OBJ)
@app_commands.describe(mesec="Mesec u formatu MM.YYYY (npr. 09.2026)")
@need_off_manager()
async def rtotaltotal(interaction: discord.Interaction, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"

    reassigns = get_reassigns(done=False) + get_reassigns(done=True)
    total_reassigns = 0
    total_fans = 0
    total_usd = 0.0
    per_ceter = {}
    for r in reassigns:
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        total_reassigns += 1
        fans = r.get("fans") or []
        total_fans += len(fans)
        ceter = (r.get("chatter") or "—").strip()
        row = per_ceter.setdefault(ceter, {"reassigns": 0, "fans": 0, "usd": 0.0})
        row["reassigns"] += 1
        row["fans"] += len(fans)
        for name, sale in fans:
            val = _parse_sale(sale)
            total_usd += val
            row["usd"] += val

    if not per_ceter:
        return await interaction.followup.send(f"📊 Nema reassignova za {month}.", ephemeral=True)

    lines = [f"📊 **UKUPNO — {month}**", ""]
    for ceter, row in sorted(per_ceter.items(), key=lambda x: (-x[1]["usd"], x[0].lower())):
        lines.append(
            f"• **{ceter}** — ${row['usd']:,.0f} "
            f"({row['reassigns']} reassign, {row['fans']} fan)"
        )
    lines += [
        "",
        f"**TOTAL: ${total_usd:,.0f}**",
        f"Cetera: {len(per_ceter)} | Reassignova: {total_reassigns} | Fanova: {total_fans}",
    ]
    await _send_chunks(interaction, lines)


# ========== OFF DAYS ==========
class DayPickSelect(discord.ui.Select):
    def __init__(self, dates, taken, has_prev=False, next_from=None, page_txt=""):
        options = []
        if has_prev:
            options.append(discord.SelectOption(
                label="⬅️ PRETHODNI DATUMI", value="__prev__",
                description="Vrati se na ranije datume",
            ))
        for d in dates:
            options.append(
                discord.SelectOption(
                    label=d.strftime("%d.%m.%Y"),
                    value=d.isoformat(),
                    description="zauzeto" if d in taken else SR_WEEKDAYS[d.weekday()],
                )
            )
        if next_from:
            options.append(discord.SelectOption(
                label=f"➡️ SLEDEĆI DATUMI (od {next_from.strftime('%d.%m.')}) — KLIKNI OVDE",
                value="__next__",
                description="Kasniji datumi nisu na ovoj listi — klikni da ih vidiš",
            ))
        rng = f"{dates[0].strftime('%d.%m.')}–{dates[-1].strftime('%d.%m.')}" if dates else ""
        super().__init__(
            placeholder=f"🗓 Izaberi datum ({rng}{page_txt}) — za KASNIJE datume skroluj do dna liste",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "__next__":
            return await self.view._next(interaction)
        if self.values[0] == "__prev__":
            return await self.view._prev(interaction)
        d = datetime.strptime(self.values[0], "%Y-%m-%d").date()
        await self.view.handle_date(interaction, d)


class OffDayPickerView(discord.ui.View):
    def __init__(self, taken, all_dates, on_pick):
        super().__init__(timeout=600)
        self.taken = taken
        self.all_dates = all_dates
        self.on_pick = on_pick
        self.page = 0
        self._render()

    PAGE = 23  # 23 datuma + opcije PRETHODNI/SLEDEĆI u istoj listi (max 25)

    @property
    def total_pages(self):
        return (len(self.all_dates) + self.PAGE - 1) // self.PAGE

    def _page_dates(self):
        return self.all_dates[self.page * self.PAGE:(self.page + 1) * self.PAGE]

    def _render(self):
        self.clear_items()
        has_next = self.page < self.total_pages - 1
        next_from = self.all_dates[(self.page + 1) * self.PAGE] if has_next else None
        self.add_item(DayPickSelect(self._page_dates(), self.taken, has_prev=self.page > 0, next_from=next_from,
                                    page_txt=f", strana {self.page + 1}/{self.total_pages}"))
        prev_btn = discord.ui.Button(
            style=discord.ButtonStyle.secondary, label="◀ PRETHODNI DATUMI", row=1, disabled=(self.page == 0)
        )
        prev_btn.callback = self._prev
        next_btn = discord.ui.Button(
            style=discord.ButtonStyle.primary, label="SLEDEĆI DATUMI ▶", row=1,
            disabled=not has_next,
        )
        next_btn.callback = self._next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    async def _prev(self, interaction: discord.Interaction):
        self.page -= 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction):
        self.page += 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def handle_date(self, interaction: discord.Interaction, d):
        await self.on_pick(interaction, d)


async def book_off_days(interaction, start_date, end_date, shift):
    days = []
    d = start_date
    while d <= end_date:
        days.append(d)
        d += timedelta(days=1)

    taken = taken_dates_for_shift(shift)
    conflict = sorted(x for x in days if x in taken)
    if conflict:
        msg = ", ".join(x.strftime("%d.%m.%Y") for x in conflict)
        await interaction.response.send_message(
            f"❌ Ne može — već zauzeti dan(i) u tvojoj smeni: {msg}", ephemeral=True
        )
        return

    # limit: maksimalno MAX_OFF_PER_MONTH off dana po KALENDARSKOM mesecu u kom je off dan
    hc = holiday_conflict(interaction.user.id, [x.isoformat() for x in days])
    if hc:
        await interaction.response.send_message(hc, ephemeral=True)
        return
    per_month = {}
    for day in days:
        if not HOLIDAY_COUNT_IN_LIMIT and day.isoformat() in HOLIDAY_DATES:
            continue
        per_month[day.strftime("%Y-%m")] = per_month.get(day.strftime("%Y-%m"), 0) + 1
    for month, cnt in sorted(per_month.items()):
        used = count_month_off_days(interaction.user.id, month)
        if used + cnt > MAX_OFF_PER_MONTH:
            label = datetime.strptime(month, "%Y-%m").strftime("%m.%Y")
            remaining = max(0, MAX_OFF_PER_MONTH - used)
            await interaction.response.send_message(
                f"❌ Maksimalno {MAX_OFF_PER_MONTH} off dana za mesec {label}. "
                f"Za taj mesec već imaš {used} — ostalo ti je {remaining}, a tražiš {cnt}.\n"
                f"Računaju se: " + ", ".join(
                    datetime.strptime(x, "%Y-%m-%d").strftime("%d.%m.") for x in month_off_dates(interaction.user.id, month)
                ),
                ephemeral=True,
            )
            return

    group_id = f"{interaction.user.id}-{int(datetime.now().timestamp())}"
    # potvrdi interakciju odmah (Discord daje 3s), posao ide posle
    try:
        await interaction.response.defer(thinking=True)
    except Exception as e:
        print("[OFF] defer fail:", e, flush=True)

    _mine = {e.get("date") for e in off_days if e.get("user_id") == interaction.user.id}
    for day in days:
        if day.isoformat() in _mine:
            continue
        off_days.append({
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "date": day.isoformat(),
            "shift": shift,
            "message_id": None,
            "confirmed": False,
            "group_id": group_id,
            "channel_id": interaction.channel.id,
        })
    await asyncio.to_thread(save_off_days)

    if len(days) == 1:
        date_str = f"{days[0].strftime('%d.%m.%Y')} ({SR_WEEKDAYS[days[0].weekday()]})"
    else:
        date_str = (
            f"{days[0].strftime('%d.%m.%Y')} → {days[-1].strftime('%d.%m.%Y')} ({len(days)} dana)"
        )

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel:
        try:
            await channel.send(
                f"📅 **OFF DAY**\n"
                f"**Datum:** {date_str}\n"
                f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
                f"**Smena:** {shift}"
            )
        except Exception as e:
            print("[OFF] slanje u management kanal nije uspelo:", e, flush=True)

    _months = sorted({x.strftime("%Y-%m") for x in days})
    left = ", ".join(
        f"{datetime.strptime(mk, '%Y-%m').strftime('%m.%Y')}: {max(0, MAX_OFF_PER_MONTH - count_month_off_days(interaction.user.id, mk))}"
        for mk in _months
    )
    month_label = "po mesecu" if len(_months) > 1 else days[0].strftime("%m.%Y")
    if len(_months) == 1:
        left = left.split(": ", 1)[1]

    msg = await interaction.edit_original_response(
        content=(
            f"📅 **{interaction.user.mention} je rezervisao/la off day**\n"
            f"**Datum:** {date_str}\n"
            f"**Smena:** {shift}\n"
            f"**Preostalo off dana za {month_label}:** {left}\n"
            f"Potvrdi klikom na ✅ da si video/la, ili klikni ❌ da obrišeš."
        )
    )
    for e in off_days:
        if e.get("group_id") == group_id:
            e["message_id"] = msg.id
    await asyncio.to_thread(save_off_days)
    try:
        await msg.add_reaction("✅")
        await msg.add_reaction("❌")
    except Exception as e:
        print("[OFF] dodavanje reakcija nije uspelo:", e, flush=True)


STAFF_OFF_ROLE_IDS = {1504564869569970196, 1410962105749995591}  # VA / supervizori — poseban off, ne zavisi od chatterskih


def _is_staff(member):
    return any(r.id in STAFF_OFF_ROLE_IDS for r in getattr(member, "roles", []))


async def _require_shift(interaction):
    if _is_staff(interaction.user):
        return "staff"
    shift = get_user_shift(interaction.user)
    if shift is None:
        await interaction.response.send_message(
            "❌ Moraš imati tačno jednu smensku rolu (graveyard / afternoon / main).",
            ephemeral=True,
        )
        return None
    if shift == "multiple":
        await interaction.response.send_message(
            "❌ Imaš više smenskih rola — javi se managementu.",
            ephemeral=True,
        )
        return None
    return shift


@tree.command(name="off", description="Rezerviši slobodan dan (off day)", guild=GUILD_OBJ)
async def off(interaction: discord.Interaction):
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    dates = build_date_range()

    async def on_pick(i, d):
        await book_off_days(i, d, d, shift)

    view = OffDayPickerView(taken, dates, on_pick)
    note = ""
    if taken:
        taken_lines = "\n".join(
            f"- ~~{x.strftime('%d.%m.%Y')}~~" for x in sorted(taken)
        )
        note = f"\n\n**Već zauzeti dani ({shift} smena):**\n{taken_lines}"
    await interaction.response.send_message(
        f"🗓 **Off day** — izaberi datum (narednih 60 dana):{note}",
        view=view,
        ephemeral=True,
    )


class MultiOffReqView(discord.ui.View):
    """Kad /multioff opseg ima zauzete dane → zahtev menadžeru (kao /reqoff)."""

    def __init__(self, start, end, shift, days, conflict):
        super().__init__(timeout=600)
        self.start, self.end, self.shift, self.days, self.conflict = start, end, shift, days, conflict

    @discord.ui.button(label="Pošalji zahtev menadžeru", emoji="📨", style=discord.ButtonStyle.primary)
    async def send_req(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="⏳ Šaljem zahtev menadžerima...", view=None)
        per_month = {}
        for x in self.days:
            per_month.setdefault(x.strftime("%Y-%m"), 0)
            per_month[x.strftime("%Y-%m")] += 1
        month_txt = ", ".join(
            f"{datetime.strptime(m, '%Y-%m').strftime('%m.%Y')}: već {count_month_off_days(interaction.user.id, m)} + traži {c} (max {MAX_OFF_PER_MONTH})"
            for m, c in sorted(per_month.items())
        )
        busy_lines = []
        for x in self.conflict:
            who = [str(e.get("username")) for e in off_days
                   if e.get("date") == x.isoformat() and e.get("shift") == self.shift and e.get("user_id") != interaction.user.id]
            busy_lines.append(f"{x.strftime('%d.%m.')} — {', '.join(who) or 'zauzeto'}")
        req_id = await asyncio.to_thread(
            _req_insert,
            kind="multioff", user_id=interaction.user.id, username=interaction.user.display_name, shift=self.shift,
            date=self.start.isoformat(), reason=self.end.isoformat(), status="pending",
            channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        )
        await _post_request(
            interaction, req_id,
            f"📨 **ZAHTEV ZA MULTI OFF**\n"
            f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
            f"**Period:** {self.start.strftime('%d.%m.%Y')} → {self.end.strftime('%d.%m.%Y')} ({len(self.days)} dana)\n"
            f"**Smena:** {self.shift}\n"
            f"**Zauzeto:**\n" + "\n".join(busy_lines) + "\n"
            f"**Off dana po mesecu:** {month_txt}",
        )
        await interaction.edit_original_response(content="✅ Zahtev poslat — čeka odobrenje menadžera.")


SHIFT_NAMES = {"main": "MAIN", "afternoon": "AFTERNOON", "graveyard": "GRAVEYARD"}


def _member_shift(member):
    ids = {r.id for r in getattr(member, "roles", [])}
    for k, rid in SHIFT_ROLES.items():
        if rid in ids:
            return SHIFT_NAMES.get(k, k.upper())
    return None


async def shiftchange_date_autocomplete(interaction: discord.Interaction, current: str):
    today = _local_now().date()
    q = (current or "").lower()
    out = []
    for i in range(0, 15):
        d = today + timedelta(days=i)
        lab = "DANAS" if i == 0 else ("SUTRA" if i == 1 else SR_WEEKDAYS[d.weekday()])
        name = f"{d.strftime('%d.%m.%Y')} — {lab}"
        if q and q not in name.lower():
            continue
        out.append(app_commands.Choice(name=name, value=d.isoformat()))
    return out[:25]


@tree.command(name="shiftchange", description="Zahtev za zamenu smene sa kolegom (rotacija) — samo u tiketu", guild=GUILD_OBJ)
@app_commands.describe(
    sa_kim="Sa kim menjaš smenu (kolega je pristao)",
    datum="Kog dana menjate smene",
    napomena="Opciono — kratko objašnjenje",
)
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
async def shiftchange(interaction: discord.Interaction, sa_kim: discord.Member, datum: str, napomena: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    if sa_kim.id == interaction.user.id or sa_kim.bot:
        return await interaction.response.send_message("❌ Izaberi kolegu sa kojim menjaš smenu.", ephemeral=True)
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    if d < _local_now().date():
        return await interaction.response.send_message("❌ Datum je u prošlosti.", ephemeral=True)
    my_shift = _member_shift(interaction.user)
    partner_shift = _member_shift(sa_kim)
    if not my_shift or not partner_shift:
        who = interaction.user.display_name if not my_shift else sa_kim.display_name
        return await interaction.response.send_message(f"❌ {who} nema rolu smene (MAIN / AFTERNOON / GRAVEYARD).", ephemeral=True)
    if my_shift == partner_shift:
        return await interaction.response.send_message(f"❌ Oboje ste u istoj smeni ({my_shift}) — nema šta da se menja.", ephemeral=True)
    await interaction.response.send_message("⏳ Šaljem zahtev menadžerima...", ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="shiftchange", user_id=interaction.user.id, username=interaction.user.display_name, shift=my_shift,
        date=d.isoformat(), status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        reason=json.dumps({
            "partner_id": sa_kim.id, "partner_name": sa_kim.display_name,
            "my_shift": my_shift, "partner_shift": partner_shift, "note": napomena,
        }),
    )
    when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
    await _post_request(
        interaction, req_id,
        f"🔄 **ZAHTEV ZA ZAMENU SMENE**\n"
        f"**Datum:** {when}\n"
        f"**{interaction.user.display_name}** ({interaction.user.mention}): {my_shift} → **{partner_shift}**\n"
        f"**{sa_kim.display_name}** ({sa_kim.mention}): {partner_shift} → **{my_shift}**"
        + (f"\n**Napomena:** {napomena}" if napomena else ""),
    )
    note_txt = (f"\n**Napomena:** {napomena}" if napomena else "")
    partner_ok = await _notify_partner_ticket(
        interaction.guild, sa_kim.id,
        f"🔄 {sa_kim.mention} — **{interaction.user.display_name}** je poslao/la zahtev za **zamenu smene** sa tobom.\n"
        f"**Datum:** {when}\n"
        f"Ti: {partner_shift} → **{my_shift}** | {interaction.user.display_name}: {my_shift} → **{partner_shift}**{note_txt}\n"
        f"Čeka odobrenje menadžera (zahtev je u tiketu {interaction.channel.mention}).",
    )
    ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if ov:
        try:
            await ov.send(
                f"🔄 **SHIFT CHANGE — zahtev (čeka odobrenje)**\n"
                f"**Datum:** {when}\n"
                f"{interaction.user.mention}: {my_shift} → {partner_shift}\n"
                f"{sa_kim.mention}: {partner_shift} → {my_shift}{note_txt}\n"
                f"Zahtev: {interaction.channel.mention}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print("[SHIFTCHANGE] overview fail:", e, flush=True)
    await interaction.edit_original_response(
        content="✅ Zahtev za zamenu smene poslat — čeka odobrenje menadžera."
        + ("" if partner_ok else f"\n⚠️ Nisam našao tiket za {sa_kim.display_name} — javi mu/joj sam/a.")
    )


@tree.command(name="shiftswap", description="Promena SVOJE smene za jedan dan (bez kolege) — samo u tiketu, odobrava supervisor/manager", guild=GUILD_OBJ)
@app_commands.describe(
    datum="Kog dana menjaš smenu",
    nova_smena="U kojoj smeni radiš tog dana",
    napomena="Opciono — razlog",
)
@app_commands.choices(nova_smena=[
    app_commands.Choice(name="MAIN", value="MAIN"),
    app_commands.Choice(name="AFTERNOON", value="AFTERNOON"),
    app_commands.Choice(name="GRAVEYARD", value="GRAVEYARD"),
])
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
async def shiftswap(interaction: discord.Interaction, datum: str, nova_smena: app_commands.Choice[str], napomena: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    if d < _local_now().date():
        return await interaction.response.send_message("❌ Datum je u prošlosti.", ephemeral=True)
    my_shift = _member_shift(interaction.user)
    if not my_shift:
        return await interaction.response.send_message("❌ Nemaš rolu smene (MAIN / AFTERNOON / GRAVEYARD).", ephemeral=True)
    to_shift = nova_smena.value
    if to_shift == my_shift:
        return await interaction.response.send_message(f"❌ Već si u smeni {my_shift}.", ephemeral=True)
    await interaction.response.send_message("⏳ Šaljem zahtev...", ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="shiftswap", user_id=interaction.user.id, username=interaction.user.display_name, shift=my_shift,
        date=d.isoformat(), status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        reason=json.dumps({"my_shift": my_shift, "partner_shift": to_shift, "note": napomena}),
    )
    when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
    note_txt = (f"\n**Napomena:** {napomena}" if napomena else "")
    iso = d.isoformat()

    def _offs(sh):
        names = [str(e.get("username") or e.get("user_id")) for e in off_days
                 if e.get("date") == iso and str(e.get("shift") or "").upper() == sh.upper()
                 and e.get("user_id") != interaction.user.id]
        return ", ".join(names) if names else "niko"
    await _post_request(
        interaction, req_id,
        f"🔁 **ZAHTEV ZA PROMENU SMENE (shiftswap)**\n"
        f"**Datum:** {when}\n"
        f"**{interaction.user.display_name}** ({interaction.user.mention}): {my_shift} → **{to_shift}**{note_txt}\n"
        f"📴 **Off tog dana u {my_shift}** (smena koju napušta): {_offs(my_shift)}\n"
        f"📴 **Off tog dana u {to_shift}** (smena u koju ide): {_offs(to_shift)}\n"
        f"Odobrava supervisor ili manager.",
    )
    ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if ov:
        try:
            await ov.send(
                f"🔁 **SHIFT SWAP — zahtev (čeka odobrenje)**\n**Datum:** {when}\n"
                f"{interaction.user.mention}: {my_shift} → {to_shift}{note_txt}\nZahtev: {interaction.channel.mention}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print("[SHIFTSWAP] overview fail:", e, flush=True)
    await interaction.edit_original_response(content="✅ Zahtev za promenu smene poslat — čeka odobrenje supervisora/managera.")


@tree.command(name="multioff", description="Rezerviši više uzastopnih dana (putovanje, svadba...)", guild=GUILD_OBJ)
async def multioff(interaction: discord.Interaction):
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    dates = build_date_range()

    async def on_start(i, d):
        end_dates = [x for x in dates if x >= d]
        if not end_dates:
            await i.response.send_message("❌ Nema dostupnih datuma posle tog dana.", ephemeral=True)
            return

        async def on_end(i2, d2):
            days = []
            x = d
            while x <= d2:
                days.append(x)
                x += timedelta(days=1)
            conflict = [x for x in days if x in taken]
            if not conflict:
                await book_off_days(i2, d, d2, shift)
                return
            busy = ", ".join(x.strftime("%d.%m.") for x in conflict)
            if not _in_ticket(i2):
                await i2.response.edit_message(
                    content=(
                        f"⚠️ Zauzeti dani u tvojoj smeni: **{busy}**.\n"
                        "Možeš da pošalješ zahtev menadžeru — pokreni **/multioff u svom tiketu** i izaberi iste datume."
                    ),
                    view=None,
                )
                return
            await i2.response.edit_message(
                content=(
                    f"⚠️ **{d.strftime('%d.%m.%Y')} → {d2.strftime('%d.%m.%Y')}** ({len(days)} dana)\n"
                    f"Zauzeti dani u tvojoj smeni: **{busy}**.\n"
                    "Klikni dugme da pošalješ zahtev menadžeru — on odlučuje."
                ),
                view=MultiOffReqView(d, d2, shift, days, conflict),
            )

        view2 = OffDayPickerView(taken, end_dates, on_end)
        await i.response.edit_message(
            content=f"🗓 **Multi off** — početak: **{d.strftime('%d.%m.%Y')}**. Sada izaberi **poslednji dan**:",
            view=view2,
        )

    view = OffDayPickerView(taken, dates, on_start)
    await interaction.response.send_message(
        "🗓 **Multi off** — izaberi **prvi dan** (narednih 60 dana):",
        view=view,
        ephemeral=True,
    )


async def _announce_override_in_channel(interaction, ceter, when_txt, shift):
    """Javna poruka u kanalu gde je override urađen — da je chatter vidi (taguje ga)."""
    ch = interaction.channel
    if ch is None or getattr(ch, "id", None) == OFF_DAY_CHANNEL_ID:
        return  # u off-day kanalu je već poslata poruka sa tagom
    try:
        await ch.send(
            f"🛡 **OFF ODOBREN (manager override)**\n"
            f"{ceter.mention} — tvoj off je upisan: **{when_txt}** ({shift})\n"
            f"Odobrio: {interaction.user.mention}",
            allowed_mentions=discord.AllowedMentions(users=[ceter], roles=False, everyone=False),
        )
    except Exception as e:
        print("[OFF] override javna poruka nije uspela:", e, flush=True)


@tree.command(name="approvedoff", description="Manager override: odobri off dan (bez limita i zauzeća)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Chatter", datum="Datum (YYYY-MM-DD ili DD.MM.YYYY)")
@need_off_manager()
async def approvedoff(interaction: discord.Interaction, ceter: discord.Member, datum: str):
    shift = get_user_shift(ceter)
    if shift is None:
        return await interaction.response.send_message("❌ Taj član nema tačno jednu smensku rolu.", ephemeral=True)
    if shift == "multiple":
        return await interaction.response.send_message("❌ Član ima više smenskih rola.", ephemeral=True)

    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Loš format datuma. Koristi YYYY-MM-DD ili DD.MM.YYYY.", ephemeral=True)

    cover_due = (d - timedelta(days=3)).isoformat()
    off_days.append({
        "user_id": ceter.id,
        "username": ceter.display_name,
        "date": d.isoformat(),
        "shift": shift,
        "message_id": None,
        "confirmed": True,
        "group_id": f"{ceter.id}-{int(datetime.now().timestamp())}",
        "channel_id": interaction.channel.id,
        "approved_by": interaction.user.id,
        "needs_cover": 1,
        "cover_reminder_due": cover_due,
    })
    save_off_days()

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel:
        try:
            await channel.send(
                f"🛡 **MANAGER OVERRIDE — OFF DAY**\n"
                f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
                f"**Chatter:** {ceter.mention} ({ceter.display_name})\n"
                f"**Smena:** {shift}\n"
                f"**Odobrio:** {interaction.user.mention}\n"
                f"⚠️ Treba cover"
            )
        except Exception as e:
            print("[OFF] MANAGER OVERRIDE slanje nije uspelo:", e)

    await interaction.response.send_message(
        f"🛡 Manager override off dan upisan za {ceter.mention} ({d.strftime('%d.%m.%Y')}, {shift}).",
        ephemeral=True,
    )
    await _announce_override_in_channel(
        interaction, ceter, f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})", shift
    )


@tree.command(
    name="approvedmultioff",
    description="Manager override: odobri više off dana zaredom (bez limita i zauzeća)",
    guild=GUILD_OBJ,
)
@app_commands.describe(
    ceter="Chatter",
    od="Prvi dan (YYYY-MM-DD ili DD.MM.YYYY)",
    do="Poslednji dan (YYYY-MM-DD ili DD.MM.YYYY)",
)
@need_off_manager()
async def approvedmultioff(interaction: discord.Interaction, ceter: discord.Member, od: str, do: str):
    shift = get_user_shift(ceter)
    if shift is None:
        return await interaction.response.send_message("❌ Taj član nema tačno jednu smensku rolu.", ephemeral=True)
    if shift == "multiple":
        return await interaction.response.send_message("❌ Član ima više smenskih rola.", ephemeral=True)

    start = parse_date_str(od)
    end = parse_date_str(do)
    if not start or not end:
        return await interaction.response.send_message(
            "❌ Loš format datuma. Koristi YYYY-MM-DD ili DD.MM.YYYY.", ephemeral=True
        )
    if start > end:
        start, end = end, start
    days = []
    d = start
    while d <= end:
        days.append(d)
        d += timedelta(days=1)
    if len(days) > 31:
        return await interaction.response.send_message(
            f"❌ Opseg je {len(days)} dana — maksimum je 31.", ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    group_id = f"{ceter.id}-{int(datetime.now().timestamp())}"
    existing = {
        e.get("date") for e in off_days if e.get("user_id") == ceter.id
    }
    added = []
    skipped = []
    for day in days:
        iso = day.isoformat()
        if iso in existing:
            skipped.append(day)
            continue
        off_days.append({
            "user_id": ceter.id,
            "username": ceter.display_name,
            "date": iso,
            "shift": shift,
            "message_id": None,
            "confirmed": True,
            "group_id": group_id,
            "channel_id": interaction.channel.id,
            "approved_by": interaction.user.id,
            "needs_cover": 1,
            "cover_reminder_due": (day - timedelta(days=3)).isoformat(),
        })
        added.append(day)
    if added:
        await asyncio.to_thread(save_off_days)

    range_txt = (
        f"{start.strftime('%d.%m.%Y')} → {end.strftime('%d.%m.%Y')} ({len(added)} dana)"
        if len(added) != 1
        else f"{added[0].strftime('%d.%m.%Y')} ({SR_WEEKDAYS[added[0].weekday()]})"
    )

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel and added:
        try:
            await channel.send(
                f"🛡 **MANAGER OVERRIDE — OFF DANI**\n"
                f"**Datum:** {range_txt}\n"
                f"**Chatter:** {ceter.mention} ({ceter.display_name})\n"
                f"**Smena:** {shift}\n"
                f"**Odobrio:** {interaction.user.mention}\n"
                f"⚠️ Treba cover"
            )
        except Exception as e:
            print("[OFF] MANAGER OVERRIDE (multi) slanje nije uspelo:", e, flush=True)

    msg = f"🛡 Upisano {len(added)} off dan(a) za {ceter.mention} ({shift})."
    if added:
        msg += "\n" + ", ".join(x.strftime("%d.%m.%Y") for x in added)
    if skipped:
        msg += "\nPreskočeno (već postoji): " + ", ".join(x.strftime("%d.%m.%Y") for x in skipped)
    print(f"[OFF] approvedmultioff {ceter} +{len(added)} (skip {len(skipped)})", flush=True)
    await interaction.followup.send(msg, ephemeral=True)
    if added:
        await _announce_override_in_channel(interaction, ceter, range_txt, shift)


@tree.command(name="loff", description="Pregled svih off dana po datumima", guild=GUILD_OBJ)
async def loff(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    covers = await asyncio.to_thread(approved_covers)
    if not off_days and not covers:
        return await interaction.followup.send("Nema nijednog off dana.", ephemeral=True)

    by_date = defaultdict(list)
    for e in off_days:
        by_date[e.get("date")].append(e)
    for r in covers:
        by_date[r["date"]].append({"_cover": r, "username": r.get("username")})

    today = _local_now().date()
    lines = []
    for date_iso in sorted(k for k in by_date.keys() if k):
        try:
            d = datetime.strptime(date_iso, "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        wd = SR_WEEKDAYS[d.weekday()]
        names = []
        for e in sorted(by_date[date_iso], key=lambda x: str(x.get("username", ""))):
            if e.get("_cover"):
                names.append(cover_line(e["_cover"]))
                continue
            mark = "✅" if e.get("confirmed") else "⏳"
            if e.get("approved_by"):
                mark = "🛡"
            extra = " ⚠️ treba cover" if e.get("needs_cover") else ""
            names.append(f"{mark} {e.get('username', e.get('user_id'))} ({e.get('shift')}){extra}")
        lines.append(f"**{d.strftime('%d.%m.%Y')}** ({wd})\n" + "\n".join(names))

    if not lines:
        return await interaction.followup.send("Nema nijednog budućeg off dana.", ephemeral=True)

    embed = discord.Embed(
        title="📅 Off dani",
        description="\n\n".join(lines),
        color=0x00b0f4,
    )
    embed.set_footer(text=f"Ukupno: {len(off_days)} off dana")
    await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="checkoff", description="Proveri ko je off izabranog dana", guild=GUILD_OBJ)
async def checkoff(interaction: discord.Interaction):
    today = _local_now().date()
    dates = [today + timedelta(days=i) for i in range(62)]
    busy = set()
    for e in off_days:
        try:
            busy.add(datetime.strptime(e.get("date") or "", "%Y-%m-%d").date())
        except Exception:
            pass

    async def on_pick(i, d):
        iso = d.isoformat()
        entries = sorted(
            (e for e in off_days if e.get("date") == iso),
            key=lambda x: (str(x.get("shift") or ""), str(x.get("username") or "")),
        )
        title = f"📅 {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
        covers = await asyncio.to_thread(approved_covers, iso, iso)
        swaps = await asyncio.to_thread(approved_shiftchanges, iso)
        if not entries and not covers and not swaps:
            return await i.response.send_message(f"{title}\nNiko nije off tog dana. ✅", ephemeral=True)
        lines = []
        for e in entries:
            mark = "✅" if e.get("confirmed") else "⏳"
            if e.get("approved_by"):
                mark = "🛡"
            extra = " ⚠️ treba cover" if e.get("needs_cover") else ""
            lines.append(f"{mark} <@{e.get('user_id')}> — {e.get('username') or ''} ({e.get('shift')}){extra}")
        lines += [cover_line(r, with_tag=True) for r in covers]
        for r in swaps:
            try:
                sc = json.loads(r.get("reason") or "{}")
            except Exception:
                sc = {}
            a, b = sc.get("my_shift", "?"), sc.get("partner_shift", "?")
            if r.get("kind") == "shiftswap":
                lines.append(f"🔁 <@{r['user_id']}> — {r.get('username') or ''} — off u **{a}**, shift swap **{a} → {b}**")
            else:
                lines.append(f"🔄 <@{r['user_id']}> — off u **{a}**, shift change **{a} → {b}** (sa <@{sc.get('partner_id')}>)")
                lines.append(f"🔄 <@{sc.get('partner_id')}> — off u **{b}**, shift change **{b} → {a}** (sa <@{r['user_id']}>)")
        embed = discord.Embed(title=title, description="\n".join(lines), color=0x00b0f4)
        embed.set_footer(text=f"Off: {len(entries)}  •  Swap/change: {len(swaps)}  •  ✅ potvrđen  ⏳ čeka  🛡 odobren  🔁 shift swap  🔄 shift change")
        await i.response.send_message(embed=embed, ephemeral=True)

    view = OffDayPickerView(busy, dates, on_pick)
    await interaction.response.send_message(
        "🔎 **Check off** — izaberi datum (\"zauzeto\" = neko je off tog dana):",
        view=view,
        ephemeral=True,
    )


class DelOffSelect(discord.ui.Select):
    def __init__(self, entries):
        options = []
        for i, e in enumerate(entries[:25]):
            try:
                d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                date_txt = d.strftime("%d.%m.%Y")
            except Exception:
                date_txt = str(e.get("date"))
            mark = "✅" if e.get("confirmed") else "⏳"
            label = f"{mark} {date_txt} — {e.get('username') or e.get('user_id')}"
            options.append(
                discord.SelectOption(label=label[:100], value=str(i), description=str(e.get("shift"))[:50])
            )
        super().__init__(placeholder="Izaberi off dan(e) za brisanje", min_values=1, max_values=min(25, len(options)), options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.picked = [int(v) for v in self.values]
        await interaction.response.send_message(
            f"Izabrano: {len(self.view.picked)}. Sada klikni 🗑 Obriši.", ephemeral=True
        )


class DelOffView(discord.ui.View):
    def __init__(self, entries):
        super().__init__(timeout=600)
        self.entries = entries[:25]
        self.picked = []
        self.add_item(DelOffSelect(self.entries))

    @discord.ui.button(label="🗑 Obriši izabrano", style=discord.ButtonStyle.danger)
    async def do_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.picked:
            return await interaction.response.send_message("Prvo izaberi iz liste.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        targets = [self.entries[i] for i in self.picked if i < len(self.entries)]
        removed = []
        for t in targets:
            for e in list(off_days):
                if (
                    e.get("user_id") == t.get("user_id")
                    and e.get("date") == t.get("date")
                    and e.get("shift") == t.get("shift")
                ):
                    off_days.remove(e)
                    removed.append(e)
        if removed:
            await asyncio.to_thread(save_off_days)
        # probaj da obrišeš i poruku o off danu
        for e in removed:
            ch = bot.get_channel(e.get("channel_id")) if e.get("channel_id") else None
            if ch and e.get("message_id"):
                try:
                    m = await ch.fetch_message(e["message_id"])
                    await m.delete()
                except Exception as ex:
                    print("[OFF] brisanje poruke nije uspelo:", ex, flush=True)
        names = ", ".join(
            f"{e.get('username')} {format_date_str(e.get('date'))}" for e in removed
        ) or "—"
        print(f"[OFF] obrisano {len(removed)} off dana ({interaction.user})", flush=True)
        await interaction.followup.send(
            f"🗑 Obrisano {len(removed)} off dan(a): {names}", ephemeral=True
        )


@tree.command(name="deloff", description="Obriši off dan(e) — npr. greškom unete", guild=GUILD_OBJ)
@app_commands.describe(
    ceter="Ime chattera (opciono, filter)",
    samo_nepotvrdjeni="Prikaži samo one koji čekaju potvrdu (podrazumevano da)",
)
@need_off_manager()
async def deloff(interaction: discord.Interaction, ceter: str = "", samo_nepotvrdjeni: bool = True):
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    q = (ceter or "").strip().lower()
    entries = []
    for e in off_days:
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        if samo_nepotvrdjeni and e.get("confirmed"):
            continue
        if q and q not in str(e.get("username", "")).lower():
            continue
        entries.append(e)

    if not entries:
        return await interaction.followup.send(
            "Nema off dana koji odgovaraju filteru.", ephemeral=True
        )

    entries.sort(key=lambda e: (e.get("date") or "", str(e.get("username") or "")))
    head = f"Nađeno {len(entries)} off dan(a)"
    if len(entries) > 25:
        head += " — prikazano prvih 25 (suzi filterom)"
    await interaction.followup.send(head, view=DelOffView(entries), ephemeral=True)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    guild = bot.get_guild(payload.guild_id) if payload.guild_id else None
    if not guild:
        return
    member = payload.member
    if member is None:
        try:
            member = await guild.fetch_member(payload.user_id)
        except Exception:
            return
    if member.bot:
        return

    # /reassign potvrda
    if payload.message_id in reassign_msg_ids:
        info = get_reassign_by_message(payload.message_id)
        if info is not None and str(payload.emoji) == "✅" and not info["done"]:
            if not any(r.id in REASSIGN_DONE_ROLE_IDS for r in getattr(member, "roles", [])):
                print(f"[REASSIGN] ✅ bez prava: {member} (msg {payload.message_id})", flush=True)
                try:
                    ch = bot.get_channel(payload.channel_id)
                    msg_obj = await ch.fetch_message(payload.message_id) if ch else None
                    if msg_obj:
                        await msg_obj.remove_reaction("✅", member)
                except Exception as ex:
                    print("[REASSIGN] skidanje reakcije nije uspelo:", ex, flush=True)
                return
            mark_reassign_done(info["id"])
            reassign_msg_ids.discard(payload.message_id)
            if info.get("ticket_msg_id"):
                reassign_msg_ids.discard(info["ticket_msg_id"])
            if info.get("overview_msg_id"):
                reassign_msg_ids.discard(info["overview_msg_id"])
            ticket_channel = bot.get_channel(info["channel_id"])
            ticket_msg_id = info.get("ticket_msg_id")
            if ticket_channel and ticket_msg_id:
                try:
                    msg = await ticket_channel.fetch_message(ticket_msg_id)
                    await msg.add_reaction(DONE_EMOJI)
                except Exception as e:
                    print("[REASSIGN] ticket react fail:", e)

            overview_channel = bot.get_channel(REASSIGN_CHANNEL_ID)
            overview_msg_id = info.get("overview_msg_id")
            if overview_channel and overview_msg_id:
                try:
                    msg = await overview_channel.fetch_message(overview_msg_id)
                    await msg.add_reaction(DONE_EMOJI)
                except Exception as e:
                    print("[REASSIGN] overview react fail:", e)
        return

    # /farm potvrda
    if payload.message_id in farm_reminders:
        info = farm_reminders.get(payload.message_id)
        if info and str(payload.emoji) == "✅" and member.id == info["user_id"]:
            info["done"] = True
            channel = bot.get_channel(payload.channel_id)
            if channel:
                try:
                    qmsg = await channel.fetch_message(payload.message_id)
                    await qmsg.edit(content=f"{qmsg.content}\n\n✅ Odgovoreno.")
                except Exception as e:
                    print("[FARM] confirm edit fail:", e)
        return

    # /off otkazivanje — potvrda (✅ na cancel request poruci, role required)
    if payload.message_id in off_cancel_requests:
        info = off_cancel_requests.get(payload.message_id)
        if info and str(payload.emoji) == "✅":
            has_role = any(r.id == OFF_CANCEL_ROLE_ID for r in member.roles) or _is_super(member)
            if has_role:
                off_message_id = info["off_message_id"]
                user_id = info["user_id"]
                off_channel_id = info.get("off_channel_id")
                off_days[:] = [e for e in off_days if e.get("message_id") != off_message_id]
                save_off_days()
                off_cancel_requests.pop(payload.message_id, None)
                # edit reply (zahtev) na potvrđeno
                channel = bot.get_channel(payload.channel_id)
                if channel:
                    try:
                        msg = await channel.fetch_message(payload.message_id)
                        await msg.edit(content=f"✅ Off day je obrisan — <@{user_id}>")
                        await msg.clear_reactions()
                    except Exception as e:
                        print("[OFF] cancel confirm edit fail:", e)
                # edit originalnu off-day poruku
                chatter_channel = bot.get_channel(off_channel_id) if off_channel_id else None
                if chatter_channel:
                    try:
                        off_msg = await chatter_channel.fetch_message(off_message_id)
                        await off_msg.edit(content=f"{off_msg.content}\n\n❌ Off day je obrisan.")
                    except Exception as e:
                        print("[OFF] cancel orig edit fail:", e)
        return

    entries = [e for e in off_days if e.get("message_id") == payload.message_id]
    if not entries:
        return

    emoji = str(payload.emoji)
    channel = bot.get_channel(payload.channel_id)

    if emoji == "✅":
        if member.id == entries[0].get("user_id") and not entries[0].get("confirmed"):
            for e in entries:
                e["confirmed"] = True
            save_off_days()
            if channel:
                try:
                    msg = await channel.fetch_message(payload.message_id)
                    await msg.edit(
                        content=f"{msg.content}\n\n✅ Potvrđeno od strane {member.mention}"
                    )
                except Exception as e:
                    print("[OFF] edit confirm fail:", e)

    elif emoji == "❌":
        # admin / supervisor / sam chatter — briše odmah, bez potvrde managera
        if member.guild_permissions.manage_roles or _is_super(member) or member.id == entries[0].get("user_id"):
            off_days[:] = [e for e in off_days if e.get("message_id") != payload.message_id]
            save_off_days()
            if channel:
                try:
                    msg = await channel.fetch_message(payload.message_id)
                    await msg.edit(content="❌ Off day je obrisan.")
                    await msg.clear_reactions()
                except Exception as e:
                    print("[OFF] edit delete fail:", e)


@tasks.loop(minutes=1)
async def off_day_reminder_loop():
    now = _local_now()
    if now.hour != 10:
        return
    today_iso = now.date().isoformat()
    if get_state("last_off_reminder_date") == today_iso:
        return
    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if not channel:
        return

    tomorrow = now.date() + timedelta(days=1)
    tomorrow_iso = tomorrow.isoformat()
    entries = [e for e in off_days if e.get("date") == tomorrow_iso]
    covers = approved_covers(tomorrow_iso, tomorrow_iso)
    shiftchanges = approved_shiftchanges(tomorrow_iso)
    if entries or covers or shiftchanges:
        lines = []
        for e in sorted(entries, key=lambda x: str(x.get("username", ""))):
            lines.append(f"• <@{e.get('user_id')}> — {e.get('shift')}")
        lines += ["• " + cover_line(r, with_tag=True) for r in covers]
        lines += ["• " + shiftchange_line(r) for r in shiftchanges]
        date_str = tomorrow.strftime("%d.%m.%Y")
        try:
            await channel.send(
                f"🔔 **Podsetnik — off dani za sutra** ({date_str}):\n"
                + "\n".join(lines)
                + f"\n\n<@{REMINDER_TARGET_USER_ID}>"
            )
        except Exception as e:
            print("[OFF] reminder send fail:", e)
            return
    set_state("last_off_reminder_date", today_iso)


@off_day_reminder_loop.before_loop
async def _before_off_reminder():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def farm_reminder_loop():
    now = time.time()
    for msg_id in list(farm_reminders.keys()):
        info = farm_reminders.get(msg_id)
        if not info:
            continue
        if info["done"]:
            farm_reminders.pop(msg_id, None)
            continue
        elapsed = now - info["created_at"]
        channel = bot.get_channel(info["channel_id"])
        for i, threshold in enumerate(FARM_REMINDER_TIMES):
            if elapsed >= threshold and not info["sent"][i]:
                info["sent"][i] = True
                if channel:
                    try:
                        qmsg = await channel.fetch_message(msg_id)
                        await qmsg.reply(
                            f"⏰ <@{info['user_id']}> podsetnik: reaguj ✅ na pitanje o farmi (da li je fan dodat na liste i ažurirane beleške).",
                            mention_author=False,
                        )
                    except Exception as e:
                        print("[FARM] reminder fail:", e)
        if elapsed >= FARM_REMINDER_TIMES[-1] and all(info["sent"]):
            farm_reminders.pop(msg_id, None)


@farm_reminder_loop.before_loop
async def _before_farm_reminder():
    await bot.wait_until_ready()


@tasks.loop(minutes=30)
async def off_confirm_reminder_loop():
    today = _local_now().date()
    for e in list(off_days):
        if e.get("confirmed"):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        key = f"off_confirm_reminders:{e.get('user_id')}:{e.get('date')}"
        sent = int(get_state(key) or 0)
        if sent >= MAX_TAG_REMINDERS:
            continue
        ch = bot.get_channel(e.get("channel_id")) if e.get("channel_id") else None
        if not ch:
            continue
        try:
            left = MAX_TAG_REMINDERS - sent - 1
            suffix = "" if left else " (poslednji podsetnik)"
            await ch.send(
                f"⏳ <@{e.get('user_id')}> — nisi potvrdio/la svoj off day ({d.strftime('%d.%m.%Y')}). "
                f"Klikni ✅ (potvrda) ili ❌ (otkazivanje) na svoju off-day poruku."
                f"{suffix}"
            )
            set_state(key, str(sent + 1))
        except Exception as ex:
            print("[OFF] confirm reminder fail:", ex, flush=True)


@off_confirm_reminder_loop.before_loop
async def _before_off_confirm_reminder():
    await bot.wait_until_ready()


# ========== COVER PODSETNIK ==========
class CoverReminderView(discord.ui.View):
    def __init__(self, entry):
        super().__init__(timeout=None)
        self.entry = entry

    @discord.ui.button(label="🔁 Podseti me sutra", style=discord.ButtonStyle.secondary)
    async def remind_tomorrow(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.entry["cover_reminder_due"] = (_local_now().date() + timedelta(days=1)).isoformat()
        save_off_days()
        await interaction.response.send_message("🔁 Podsetiću te sutra.", ephemeral=True)

    @discord.ui.button(label="✅ Nađen cover", style=discord.ButtonStyle.success)
    async def cover_found(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.entry["needs_cover"] = 0
        save_off_days()
        await interaction.response.send_message("✅ Cover nađen — prestajem da podsećam.", ephemeral=True)


@tasks.loop(minutes=60)
async def cover_reminder_loop():
    now = _local_now()
    if now.hour != 11:
        return
    today_iso = now.date().isoformat()
    if get_state("last_cover_reminder_date") == today_iso:
        return
    today = now.date()
    changed = False
    for e in list(off_days):
        if not e.get("needs_cover"):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            e["needs_cover"] = 0
            changed = True
            continue
        due = e.get("cover_reminder_due")
        if not due:
            continue
        try:
            due_d = datetime.strptime(due, "%Y-%m-%d").date()
        except Exception:
            continue
        if due_d <= today:
            manager_id = e.get("approved_by")
            channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
            if manager_id and channel:
                try:
                    await channel.send(
                        f"🛡 <@{manager_id}> — još nije nađen cover za off dan <@{e['user_id']}> ({e.get('username')}) {d.strftime('%d.%m.%Y')}.",
                        view=CoverReminderView(e),
                    )
                except Exception as ex:
                    print("[COVER] reminder fail:", ex)
    if changed:
        save_off_days()
    set_state("last_cover_reminder_date", today_iso)


@cover_reminder_loop.before_loop
async def _before_cover_reminder():
    await bot.wait_until_ready()


# ---------- /mojid (upis Discord ID-a u BOGY-jev sheet) ----------
MOJID_URL = os.getenv("MOJID_URL", "https://support-bot-olive.vercel.app/api/mojid")


@tree.command(name="mojid", description="Upiši svoj Discord ID u spisak (ime kako piše u rasporedu, npr. ilke)", guild=GUILD_OBJ)
@app_commands.describe(ime="Tvoje ime kako piše u rasporedu, npr. ilke")
async def mojid(interaction: discord.Interaction, ime: str):
    await interaction.response.defer(ephemeral=True)
    import aiohttp
    payload = {
        "token": BRIDGE_TOKEN,
        "ime": ime,
        "discord_id": str(interaction.user.id),
        "username": interaction.user.name,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
            async with session.post(MOJID_URL, json=payload) as r:
                data = await r.json(content_type=None)
        msg = data.get("message") or ("✅ Upisano." if data.get("ok") else "❌ Nije uspelo, javi BOGY-ju.")
    except Exception as e:
        print("[MOJID] fail:", e, flush=True)
        msg = "❌ Nije uspelo, probaj ponovo za par minuta ili javi BOGY-ju."
    await interaction.followup.send(msg, ephemeral=True)


# ---------- BRIDGE (telegram -> discord) ----------
_bridge_started = False


async def handle_health(request):
    return web.Response(text="ok" if bot.is_ready() else "starting (discord not ready)")


def _bridge_not_ready():
    if not bot.is_ready():
        return web.json_response({"ok": False, "error": "Discord bot još nije spreman (restart/deploy u toku), probaj ponovo za minut."}, status=503)
    return None


TEAM_ANNOUNCE_CHANNELS = {f"t{i}": f"announcements-team-{i}" for i in range(1, 12)}
TEAM_ANNOUNCE_CHANNELS["ct"] = "announcements-cover-team"
ALL_ANNOUNCE_ROLE_ID = 1410962215770656768


def normalize_shift(s):
    s = (s or "").strip().lower()
    if s in ("after", "afternoon"):
        return "afternoon"
    if s in ("grave", "graveyard"):
        return "graveyard"
    if s == "main":
        return "main"
    return None


TICKET_BROADCAST_ROLE_ID = 1410962215770656768  # LV chatter

# ========== BROADCAST CAPTURE (za !withdraw sa Telegrama) ==========
# Sve poruke koje bot pošalje dok traje bridge zahtev (/as, /announcement, /ticket_broadcast)
# beleže se pod broadcast_id, pa /withdraw može da ih obriše.
import contextvars
import uuid as _uuid
_BC_SINK = contextvars.ContextVar("_BC_SINK", default=None)


def _bc_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS bc_msgs (bid TEXT, channel_id INTEGER, msg_id INTEGER, created_at TEXT)")
    return conn


def _bc_store(bid, channel_id, msg_id):
    try:
        conn = _bc_db()
        conn.execute("INSERT INTO bc_msgs (bid, channel_id, msg_id, created_at) VALUES (?,?,?,?)",
                     (bid, channel_id, msg_id, _local_now().isoformat()))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[BC] store fail:", e, flush=True)


if not getattr(discord.abc.Messageable, "_bc_patched", False):
    _bc_orig_send = discord.abc.Messageable.send

    async def _bc_send(self, *args, **kwargs):
        m = await _bc_orig_send(self, *args, **kwargs)
        bid = _BC_SINK.get()
        if bid and m is not None:
            _bc_store(bid, m.channel.id, m.id)
        return m

    discord.abc.Messageable.send = _bc_send
    discord.abc.Messageable._bc_patched = True


def _bc_wrap(handler):
    async def wrapped(request):
        bid = _uuid.uuid4().hex[:12]
        tok = _BC_SINK.set(bid)
        try:
            resp = await handler(request)
        finally:
            _BC_SINK.reset(tok)
        try:
            if getattr(resp, "content_type", "") == "application/json":
                body = json.loads(resp.text)
                if isinstance(body, dict) and body.get("ok"):
                    body["broadcast_id"] = bid
                    return web.json_response(body, status=resp.status)
        except Exception as e:
            print("[BC] wrap fail:", e, flush=True)
        return resp
    return wrapped


async def handle_bridge_withdraw(request):
    """POST /withdraw {token, broadcast_id} → briše sve Discord poruke tog slanja."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not BRIDGE_TOKEN or data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    bid = (data.get("broadcast_id") or "").strip()
    if not bid:
        return web.json_response({"ok": False, "error": "nema broadcast_id"}, status=400)
    conn = _bc_db()
    rows = conn.execute("SELECT channel_id, msg_id FROM bc_msgs WHERE bid=?", (bid,)).fetchall()
    conn.close()
    if not rows:
        return web.json_response({"ok": False, "error": "nema zabeleženih poruka za to slanje (ili su već obrisane)"}, status=404)
    deleted, failed = 0, 0
    for r in rows:
        try:
            ch = bot.get_channel(int(r["channel_id"])) or await bot.fetch_channel(int(r["channel_id"]))
            await ch.get_partial_message(int(r["msg_id"])).delete()
            deleted += 1
        except discord.NotFound:
            deleted += 1
        except Exception as e:
            failed += 1
            print(f"[BC] delete fail {r['channel_id']}/{r['msg_id']}: {e}", flush=True)
        await asyncio.sleep(0.3)
    conn = _bc_db()
    conn.execute("DELETE FROM bc_msgs WHERE bid=?", (bid,))
    conn.commit()
    conn.close()
    print(f"[BC] withdraw {bid}: obrisano {deleted}, greške {failed}", flush=True)
    return web.json_response({"ok": True, "deleted": deleted, "failed": failed})


async def handle_bridge_ticket_broadcast(request):
    """POST /ticket_broadcast {token, text} → poruka u svaki ticket-* kanal sa tagom chatter role."""
    try:
        if not BRIDGE_TOKEN:
            return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if data.get("token") != BRIDGE_TOKEN:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        text = (data.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty text"}, status=400)
        nr = _bridge_not_ready()
        if nr:
            return nr
        guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
        if not guild:
            return web.json_response({"ok": False, "error": "guild not found"}, status=500)
        chans = [c for c in guild.text_channels if c.name.lower().startswith(("ticket-", "tiket-"))]
        # prvi red = target (kao !announcement): main / afternoon / grave → samo tiketi ljudi sa tom shift rolom
        first, _, rest = text.partition("\n")
        key = first.strip().lower().strip("*_:#!. ")
        shift_key = {"main": "main", "afternoon": "afternoon", "after": "afternoon",
                     "grave": "graveyard", "graveyard": "graveyard"}.get(key)
        target = "all"
        role_id = TICKET_BROADCAST_ROLE_ID
        if shift_key:
            if not rest.strip():
                return web.json_response({"ok": False, "error": "posle prvog reda (smena) nema teksta"}, status=400)
            text = rest.strip()
            target = shift_key
            role_id = SHIFT_ROLES[shift_key]
            role = guild.get_role(role_id)
            members = list(role.members) if role else []
            picked, missing = {}, []
            for m in members:
                ch = find_ticket_channel(guild, m.id)
                if ch:
                    picked[ch.id] = ch
                else:
                    missing.append(m.display_name)
            chans = list(picked.values())
            print(f"[TICKET-BROADCAST] target={shift_key} članova={len(members)} tiketa={len(chans)} bez tiketa={missing}", flush=True)
        elif key in ("all", "svi", "sve"):
            if rest.strip():
                text = rest.strip()
        body = f"<@&{role_id}>\n{text}"

        async def _run():
            sent, failed = 0, []
            for ch in chans:
                try:
                    for i in range(0, len(body), 1900):
                        await ch.send(
                            body[i:i + 1900],
                            allowed_mentions=discord.AllowedMentions(roles=True, users=True, everyone=False),
                        )
                    sent += 1
                except Exception as e:
                    failed.append(f"{ch.name} ({type(e).__name__})")
                await asyncio.sleep(0.4)
            print(f"[TICKET-BROADCAST] poslato {sent}/{len(chans)}, greške: {failed}", flush=True)

        asyncio.create_task(_run())
        return web.json_response({"ok": True, "queued": len(chans), "target": target})
    except Exception as e:
        return web.json_response({"ok": False, "error": f"interna greška: {e}"}, status=500)


async def handle_bridge_announcement(request):
    try:
        return await _bridge_announcement_impl(request)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"ok": False, "error": f"interna greška: {e}"}, status=500)


async def _bridge_announcement_impl(request):
    if not BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "empty text"}, status=400)
    nr = _bridge_not_ready()
    if nr:
        return nr
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    lines = text.splitlines()
    head = lines[0].strip().lower() if lines else ""
    body = "\n".join(lines[1:]).strip()
    if not body:
        return web.json_response({"ok": False, "error": "Nema teksta poruke."}, status=400)

    all_announce = [
        ch for ch in guild.channels
        if isinstance(ch, discord.TextChannel) and "announcement" in ch.name.lower()
    ]
    shift = normalize_shift(head)
    mention = ""
    targets = []

    if shift:
        role_id = SHIFT_ROLES.get(shift)
        mention = f"<@&{role_id}>" if role_id else f"@{shift}"
        targets = all_announce
        mode = f"shift={shift}"
    elif head in ("all", "svi", "sve"):
        mention = f"<@&{ALL_ANNOUNCE_ROLE_ID}>"
        targets = all_announce
        mode = "all"
    elif head in TEAM_ANNOUNCE_CHANNELS:
        want = TEAM_ANNOUNCE_CHANNELS[head]
        targets = [ch for ch in all_announce if ch.name.lower() == want]
        if not targets:
            return web.json_response(
                {"ok": False, "error": f"Nema kanala '{want}' na serveru."}, status=400
            )
        mode = f"team={head}"
    else:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    "Prva linija mora biti: smena (main/afternoon/grave), "
                    "tim (t1-t10, ct) ili all."
                ),
            },
            status=400,
        )

    if not targets:
        return web.json_response({"ok": False, "error": "Nema announcement kanala."}, status=400)

    full_text = f"{mention}\n{body}" if mention else body
    print(f"[ANNOUNCE] {mode} kanali={[c.name for c in targets]}", flush=True)
    sent = []
    skipped = []
    for ch in targets:
        try:
            await ch.send(full_text, allowed_mentions=discord.AllowedMentions(roles=True))
            sent.append(ch.name)
        except Exception as e:
            skipped.append(f"{ch.name} (greška)")
            print("[ANNOUNCE] send fail:", e)
    return web.json_response({"ok": True, "sent": sent, "skipped": skipped})


async def handle_bridge_as(request):
    if not BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "empty text"}, status=400)
    nr = _bridge_not_ready()
    if nr:
        return nr
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    check_channel = None
    if AS_CHECK_CHANNEL_ID:
        try:
            check_channel = bot.get_channel(int(AS_CHECK_CHANNEL_ID))
        except Exception:
            check_channel = None
    result = await route_schedule(guild, text, check_channel=check_channel, dry_run=bool(data.get("dry_run")))
    return web.json_response(result)


async def start_bridge_server():
    global _bridge_started
    if _bridge_started:
        return
    _bridge_started = True
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_post("/as", _bc_wrap(handle_bridge_as))
    app.router.add_post("/announcement", _bc_wrap(handle_bridge_announcement))
    app.router.add_post("/ticket_broadcast", _bc_wrap(handle_bridge_ticket_broadcast))
    app.router.add_post("/withdraw", handle_bridge_withdraw)
    app.router.add_get("/qc_inbox", handle_qc_inbox)
    app.router.add_post("/qc_inbox/ack", handle_qc_ack)
    app.router.add_get("/role_pings", handle_role_pings)
    app.router.add_post("/role_pings/ack", handle_role_pings_ack)
    app.router.add_post("/answer", handle_tq_answer)
    app.router.add_post("/post", handle_tq_post)
    app.router.add_get("/members", handle_tq_members)
    app.router.add_get("/channels", handle_tq_channels)
    app.router.add_get("/dayoffs", handle_tq_dayoffs)
    app.router.add_post("/roles", handle_roles)
    app.router.add_post("/qcmove", handle_qcmove)
    app.router.add_post("/qcleave", handle_qcleave)
    app.router.add_post("/qcteam", handle_qcteam)
    app.router.add_get("/reassigns_xlsx", handle_reassigns_xlsx)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", BRIDGE_PORT)
    await site.start()
    print(f"[BRIDGE] HTTP server sluša na portu {BRIDGE_PORT}")


# ---------- SEED (jednokratno vraćanje izgubljenih off dana) ----------
SEED_OFF_DAYS = [
    ("kvu", "graveyard", ["2026-08-28", "2026-08-29"]),
    ("khazperix", "afternoon", ["2026-08-28", "2026-08-23", "2026-09-07"]),
    ("ckevuz", "main", ["2026-08-30", "2026-09-06", "2026-08-27"]),
    ("Dejan", "graveyard", ["2026-08-22", "2026-08-23", "2026-08-30"]),
    ("Nemac", "main", ["2026-08-23", "2026-09-01"]),
]


async def seed_off_days(guild):
    added = 0
    missing = []
    for name, shift, dates in SEED_OFF_DAYS:
        member = _find_member_by_name(guild, name, None)
        if not member:
            missing.append(name)
            continue
        for d in dates:
            if any(e.get("user_id") == member.id and e.get("date") == d for e in off_days):
                continue
            off_days.append({
                "user_id": member.id,
                "username": member.display_name or name,
                "date": d,
                "shift": shift,
                "message_id": None,
                "confirmed": True,
                "group_id": None,
            })
            added += 1
    if added:
        save_off_days()
        print(f"[SEED] vraćeno {added} off dana")
    if missing:
        print(f"[SEED] upozorenje: nije nađen member za: {', '.join(missing)}")


# ========== /test — test posle obuke (osnovni + tehnički) ==========
TEST_DURATION_MIN = 45
TEST_REVIEW_ROLE_IDS = [1410962105749995591, 1504564869569970196]
TEST_REVIEW_REMIND_HOURS = 5

TEST_TITLES = {
    "osnovni": "Nakon zavrsenih obuka - Test potrebno uraditi pre polaska sa radom (osnovni deo)",
    "tehnicki": "Nakon zavrsenih obuka - Test potrebno uraditi pre polaska sa radom (tehnicki deo)",
}
TEST_QUESTIONS = {
    "osnovni": [
        "1. Za koje stvari su propisani penali? (najvise napisi o tos-u, sta je itd.)",
        "2. Kada usledjuje direktan otkaz?",
        "3. Koja su tvoja glavna zaduzenja?",
        "4. Sta radis pre ulaska u smenu? (pored pripreme za smenu)",
        "5. Sta ti je ukljuceno u toku smene?",
        "6. Sta znaci kada pored kreatorke imas inb 1/inb2/inb3? Kako postupas ako nemas da selectujes neki od inboxa na kreatorci?",
        "7. Sta je potrebno uraditi kada dobijes down time report za kreatorku za koju si assignovan/a?",
        "8. Cemu sluzi komanda !chelp",
        "9. Koja komanda se koristi za vise informacija o custom request-u, kako se salje upit, koga i u kojoj formi pitas za custom?",
        "10. Kako i gde se prijavljuje farm i koji je prag?",
        "11. Za sta pitas VA tim na telegramu a za sta pitas menadzere u tiketu?",
        "12. Sem dvojice menadzera, tu su jos neke bitne role - ukratko napisi za sta njih kontaktiras i kada su dostupni?",
        "13. Za sta je namenjen tiket?",
        "14. Kako funkcionise raspored?",
        "15. Kako se prijavljuje day off?",
        "16. Kako se salje upit za day off ako je taj dan zauzet?",
        "17. Kako se submituje reassign za prodaju koju je bot ostvario?",
        "18. Kako da saznas vise informacija o kreatorki?",
        "19. Kako saljes upit za cover ako recimo kasnis prvih sat vremena?",
        "20. Kako funkcionise isplata?",
    ],
    "tehnicki": [
        "1. Kada ti pustas mm?",
        "1.1 Kome se uvek salju mmovi a ko se uvek excluduje?",
        "2. Kada pitchujemo secret? (hint - 3 situacije)",
        "3. Sta je small talk? Navedi primenu small talk-a",
        "4. Sta je ppv i sta se sve moze svesti pod ppv-em?",
        "5. Za sta sluze followupovi ispod ppv-a?",
        "6. Za sta koristimo objectione?",
        "6.1 Iskucaj 3 objectiona.",
        "6.2 Kada dajemo discount za ppv?",
        "7. Na cemu insistiramo posle kupovine mmppv-a?",
        "7.1 Kako upsellujemo mmppv?",
        "8. Kako se razlikuje ulazak u intro skriptu nakon kupljenog welcome ppv-a?",
    ],
}
TEST_LABELS = {"osnovni": "Osnovni", "tehnicki": "Tehnički"}


def _test_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lv_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            first_kind TEXT NOT NULL,
            stage INTEGER DEFAULT 1,
            msg1_id INTEGER,
            msg2_id INTEGER,
            review_msg_id INTEGER,
            started1 TEXT,
            done1 TEXT,
            started2 TEXT,
            done2 TEXT,
            expired_notified INTEGER DEFAULT 0,
            reviewed_by INTEGER,
            reviewed_at TEXT,
            last_reminder TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def _test_other(kind):
    return "tehnicki" if kind == "osnovni" else "osnovni"


def _test_text(kind, member_mention, deadline, part_no):
    qs = "\n".join(TEST_QUESTIONS[kind])
    ts = int(deadline.timestamp())
    return (
        f"📝 **TEST {part_no}/2 — {TEST_LABELS[kind].upper()}**\n"
        f"{member_mention}\n"
        f"**{TEST_TITLES[kind]}**\n\n"
        f"{qs}\n\n"
        f"⏱ Imaš **{TEST_DURATION_MIN} min** — rok: <t:{ts}:t> (<t:{ts}:R>)\n"
        f"Odgovore piši ovde u kanalu, pa klikni **✅ Završio/la sam test**."
    )


def _test_get(where, val):
    conn = _db()
    row = conn.execute(f"SELECT * FROM lv_tests WHERE {where}=?", (val,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _test_update(test_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = _db()
    conn.execute(f"UPDATE lv_tests SET {cols} WHERE id=?", (*fields.values(), test_id))
    conn.commit()
    conn.close()


def _test_find_by_message(message_id):
    conn = _db()
    row = conn.execute(
        "SELECT * FROM lv_tests WHERE msg1_id=? OR msg2_id=? OR review_msg_id=?",
        (message_id, message_id, message_id),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _test_review_mentions():
    return " ".join(f"<@&{r}>" for r in TEST_REVIEW_ROLE_IDS)


def _disabled_view(label, emoji, style):
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=True))
    return v


# ========== ONBOARD FLOW: test -> smena -> tim -> QC kanal ==========
OB_TEAMS = [str(i) for i in range(1, 14)] + ["COVER"]
# popuni ID-jeve kad stignu; ako je prazno, bot traži po imenu ("TEAM 3", "COVER TEAM")
TEAM_ROLE_IDS = {}        # "3": role_id
TEAM_CATEGORY_IDS = {"12": 1562217859248029867, "13": 1565755852516753528}    # "3": category_id
TEAM_QC_ROLE_IDS = {}     # "3": qc_role_id


def _team_label(code):
    return "COVER TEAM" if code == "COVER" else f"TEAM {code}"


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _find_team_role(guild, code):
    rid = TEAM_ROLE_IDS.get(code)
    if rid:
        return guild.get_role(rid)
    want = _norm(_team_label(code))
    return discord.utils.find(lambda r: _norm(r.name) == want, guild.roles)


def _find_team_category(guild, code):
    cid = TEAM_CATEGORY_IDS.get(code)
    if cid:
        return guild.get_channel(cid)
    want = _norm(_team_label(code))
    return discord.utils.find(lambda c: _norm(c.name) == want, guild.categories)


class ShiftPickSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Izaberi smenu",
            custom_id="lvob_shift",
            options=[
                discord.SelectOption(label="MAIN", value="main"),
                discord.SelectOption(label="AFTERNOON", value="afternoon"),
                discord.SelectOption(label="GRAVEYARD", value="graveyard"),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        msg = interaction.message
        target = msg.mentions[0] if msg.mentions else None
        if not target or interaction.user.id != target.id:
            return await interaction.response.send_message("❌ Smenu bira samo chatter kome je poruka namenjena.", ephemeral=True)
        shift = self.values[0]
        guild = interaction.guild
        member = guild.get_member(target.id) or await guild.fetch_member(target.id)
        role = guild.get_role(SHIFT_ROLES[shift])
        await interaction.response.defer()
        try:
            old = [guild.get_role(rid) for k, rid in SHIFT_ROLES.items() if k != shift]
            old = [x for x in old if x and x in member.roles]
            if old:
                await member.remove_roles(*old, reason="onboard: promena smene")
            if role:
                await member.add_roles(role, reason="onboard: izbor smene")
        except Exception as e:
            return await interaction.followup.send(f"❌ Ne mogu da dodelim rolu smene: {e}", ephemeral=True)
        try:
            await msg.edit(content=msg.content + f"\n\n✅ Izabrano: **{SHIFT_LABELS[shift]}**", view=None)
        except Exception:
            pass
        await interaction.channel.send(
            f"{member.mention} je izabrao/la smenu **{SHIFT_LABELS[shift]}**.\n"
            f"<@&{REQ_MANAGER_ROLE_ID}> — dodeli tim:",
            view=TeamPickView(),
            allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
        )


class ShiftPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(ShiftPickSelect())


class TeamPickSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Dodeli tim",
            custom_id="lvob_team",
            options=[discord.SelectOption(label=_team_label(c), value=c) for c in OB_TEAMS],
        )

    async def callback(self, interaction: discord.Interaction):
        if not (any(r.id == REQ_MANAGER_ROLE_ID for r in getattr(interaction.user, "roles", [])) or _is_super(interaction.user)):
            return await interaction.response.send_message("❌ Tim dodeljuje samo manager.", ephemeral=True)
        msg = interaction.message
        target = msg.mentions[0] if msg.mentions else None
        if not target:
            return await interaction.response.send_message("❌ Ne nalazim chattera u poruci.", ephemeral=True)
        code = self.values[0]
        guild = interaction.guild
        await interaction.response.defer()
        member = guild.get_member(target.id) or await guild.fetch_member(target.id)
        notes = []

        role = _find_team_role(guild, code)
        if role:
            try:
                await member.add_roles(role, reason=f"onboard: {_team_label(code)} by {interaction.user}")
            except Exception as e:
                notes.append(f"⚠️ rola tima: {e}")
        else:
            notes.append(f"⚠️ Ne nalazim rolu {_team_label(code)} — dodeli ručno.")

        cat = _find_team_category(guild, code)
        qc_role = guild.get_role(TEAM_QC_ROLE_IDS[code]) if TEAM_QC_ROLE_IDS.get(code) else None
        qc_ch = None
        ch_name = "qc-" + re.sub(r"[^a-z0-9]+", "-", member.display_name.lower()).strip("-")
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        if qc_role:
            overwrites[qc_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        else:
            notes.append(f"⚠️ QC rola za {_team_label(code)} nije podešena — dodaj je ručno na kanal.")
        if not cat:
            notes.append(f"⚠️ Ne nalazim kategoriju {_team_label(code)} — kanal pravim bez kategorije.")
        try:
            qc_ch = await guild.create_text_channel(ch_name, category=cat, overwrites=overwrites, reason="onboard QC kanal")
            await qc_ch.send(
                f"👋 {member.mention} — ovo je tvoj privatni QC kanal ({_team_label(code)})."
                + (f" {qc_role.mention}" if qc_role else ""),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
            )
        except Exception as e:
            notes.append(f"❌ QC kanal nije napravljen: {e}")

        try:
            await msg.edit(content=msg.content + f"\n\n✅ Dodeljeno: **{_team_label(code)}** ({interaction.user.mention})", view=None)
        except Exception:
            pass
        await interaction.channel.send(
            f"✅ {member.mention} je dodeljen/a u **{_team_label(code)}**."
            + (f" QC kanal: {qc_ch.mention}" if qc_ch else "")
            + ("\n" + "\n".join(notes) if notes else ""),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )


class TeamPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TeamPickSelect())


async def send_shift_pick(channel, member):
    await channel.send(
        f"{member.mention} 🎉 Test je predat! Izaberi smenu koju želiš da radiš:",
        view=ShiftPickView(),
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
    )


class TestDoneView(discord.ui.View):
    """Persistentno dugme ispod svakog testa (radi i posle restarta)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Završio/la sam test", emoji="✅", style=discord.ButtonStyle.success, custom_id="lvtest_done")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = await asyncio.to_thread(_test_find_by_message, interaction.message.id)
        if not t:
            return await interaction.response.send_message("❌ Ne nalazim ovaj test u bazi.", ephemeral=True)
        if interaction.user.id != t["user_id"]:
            return await interaction.response.send_message("❌ Samo osoba koja radi test može da ga završi.", ephemeral=True)

        now = _local_now()
        is_first = interaction.message.id == t["msg1_id"]
        if (is_first and t["done1"]) or (not is_first and t["done2"]):
            return await interaction.response.send_message("Ovaj test je već označen kao završen.", ephemeral=True)

        await interaction.response.defer()
        try:
            await interaction.message.edit(view=_disabled_view("Završeno", "✅", discord.ButtonStyle.success))
        except Exception:
            pass
        channel = interaction.channel
        member_mention = interaction.user.mention

        if is_first:
            second = _test_other(t["first_kind"])
            deadline = now + timedelta(minutes=TEST_DURATION_MIN)
            msg2 = await channel.send(
                _test_text(second, member_mention, deadline, 2),
                view=TestDoneView(),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            await asyncio.to_thread(
                _test_update, t["id"],
                done1=now.isoformat(), started2=now.isoformat(), msg2_id=msg2.id, stage=2, expired_notified=0,
            )
        else:
            review = await channel.send(
                f"📋 **TEST ZAVRŠEN — čeka pregled**\n"
                f"{member_mention} je završio/la oba testa (osnovni + tehnički).\n"
                f"{_test_review_mentions()} — pregledajte odgovore u ovom kanalu i kliknite **👀 Test pregledan**.",
                view=TestReviewView(),
                allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
            )
            await asyncio.to_thread(
                _test_update, t["id"],
                done2=now.isoformat(), review_msg_id=review.id, stage=3, last_reminder=now.isoformat(),
            )
            try:
                await send_shift_pick(channel, interaction.user)
            except Exception as e:
                print(f"[ONBOARD] shift pick fail: {e}", flush=True)


class TestReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Test pregledan", emoji="👀", style=discord.ButtonStyle.primary, custom_id="lvtest_reviewed")
    async def reviewed(self, interaction: discord.Interaction, button: discord.ui.Button):
        roles = {r.id for r in getattr(interaction.user, "roles", [])}
        if not roles.intersection(TEST_REVIEW_ROLE_IDS):
            return await interaction.response.send_message("❌ Samo menadžeri mogu da označe test kao pregledan.", ephemeral=True)
        t = await asyncio.to_thread(_test_find_by_message, interaction.message.id)
        if not t:
            return await interaction.response.send_message("❌ Ne nalazim ovaj test u bazi.", ephemeral=True)
        if t["reviewed_by"]:
            return await interaction.response.send_message("Test je već označen kao pregledan.", ephemeral=True)
        now = _local_now()
        await asyncio.to_thread(_test_update, t["id"], reviewed_by=interaction.user.id, reviewed_at=now.isoformat(), stage=4)
        await interaction.response.edit_message(
            view=_disabled_view(f"Pregledao/la: {interaction.user.display_name}"[:80], "👀", discord.ButtonStyle.primary)
        )
        await interaction.followup.send(f"✅ Test za <@{t['user_id']}> je pregledan ({interaction.user.mention}).")


class TestKindSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Izaberi test",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Osnovni", value="osnovni", description="Preporučeno da se radi prvo", emoji="📘"),
                discord.SelectOption(label="Tehnički", value="tehnicki", description="Drugi deo testa", emoji="🛠"),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        kind = self.values[0]
        now = _local_now()
        deadline = now + timedelta(minutes=TEST_DURATION_MIN)
        await interaction.response.edit_message(
            content=f"✅ Pokrenut test: **{TEST_LABELS[kind]}**. Tajmer od {TEST_DURATION_MIN} min je krenuo.",
            view=None,
        )
        msg = await interaction.channel.send(
            _test_text(kind, interaction.user.mention, deadline, 1),
            view=TestDoneView(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )

        def _insert():
            conn = _db()
            conn.execute(
                "INSERT INTO lv_tests (user_id, channel_id, first_kind, stage, msg1_id, started1) VALUES (?,?,?,?,?,?)",
                (interaction.user.id, interaction.channel.id, kind, 1, msg.id, now.isoformat()),
            )
            conn.commit()
            conn.close()

        await asyncio.to_thread(_insert)


class TestKindView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(TestKindSelect())


@tree.command(name="test", description="Pokreni test posle obuke (osnovni + tehnički, 45 min po testu)", guild=GUILD_OBJ)
async def test_cmd(interaction: discord.Interaction):
    def _active():
        conn = _db()
        row = conn.execute(
            "SELECT id FROM lv_tests WHERE user_id=? AND stage IN (1,2)", (interaction.user.id,)
        ).fetchone()
        conn.close()
        return row

    if await asyncio.to_thread(_active):
        return await interaction.response.send_message(
            "❌ Već imaš test u toku — završi ga klikom na ✅ ispod testa.", ephemeral=True
        )
    await interaction.response.send_message(
        "📝 **Test posle obuke** — izaberi koji radiš prvo.\n"
        "Preporučeno: prvo **Osnovni**. Kad završiš prvi, drugi stiže automatski.\n"
        f"Svaki test traje **{TEST_DURATION_MIN} min**.",
        view=TestKindView(),
        ephemeral=True,
    )


@tasks.loop(minutes=1)
async def test_timer_loop():
    """Isteklo vreme (45 min) + podsetnik menadžerima na 5h dok test nije pregledan."""
    try:
        now = _local_now()

        def _rows():
            conn = _db()
            rows = conn.execute("SELECT * FROM lv_tests WHERE stage IN (1,2,3)").fetchall()
            conn.close()
            return [dict(r) for r in rows]

        for t in await asyncio.to_thread(_rows):
            ch = bot.get_channel(t["channel_id"])
            if ch is None:
                continue
            if t["stage"] in (1, 2) and not t["expired_notified"]:
                started = t["started1"] if t["stage"] == 1 else t["started2"]
                try:
                    st = datetime.fromisoformat(started)
                except Exception:
                    continue
                if now >= st + timedelta(minutes=TEST_DURATION_MIN):
                    kind = t["first_kind"] if t["stage"] == 1 else _test_other(t["first_kind"])
                    await ch.send(
                        f"⏰ <@{t['user_id']}> — isteklo je {TEST_DURATION_MIN} min za **{TEST_LABELS[kind]}** test. "
                        f"Završi odgovore i klikni ✅ ispod testa.",
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                    await asyncio.to_thread(_test_update, t["id"], expired_notified=1)
            elif t["stage"] == 3 and not t["reviewed_by"]:
                try:
                    last = datetime.fromisoformat(t["last_reminder"] or t["done2"])
                except Exception:
                    last = now
                if now >= last + timedelta(hours=TEST_REVIEW_REMIND_HOURS):
                    link = ""
                    if t["review_msg_id"] and getattr(ch, "guild", None):
                        link = f"\nhttps://discord.com/channels/{ch.guild.id}/{ch.id}/{t['review_msg_id']}"
                    await ch.send(
                        f"🔔 {_test_review_mentions()} — test od <@{t['user_id']}> još nije pregledan. "
                        f"Kliknite **👀 Test pregledan** kad ga pregledate.{link}",
                        allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
                    )
                    await asyncio.to_thread(_test_update, t["id"], last_reminder=now.isoformat())
    except Exception as e:
        print("[TEST] loop greška:", e, flush=True)


_test_db_init()


# ========== /reqoff + /reqcover (samo u tiketu, odobrava manager) ==========
REQ_MANAGER_ROLE_ID = OFF_CANCEL_ROLE_ID
COVER_TYPES = {"late": "kasniji ulazak u smenu", "early": "raniji izlazak iz smene"}


def _req_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lv_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            shift TEXT,
            date TEXT NOT NULL,
            cover_type TEXT,
            minutes INTEGER,
            reason TEXT,
            status TEXT DEFAULT 'pending',
            channel_id INTEGER,
            msg_id INTEGER,
            decided_by INTEGER,
            created_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def _req_get_by_msg(msg_id):
    conn = _db()
    row = conn.execute("SELECT * FROM lv_requests WHERE msg_id=?", (msg_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _req_set(req_id, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = _db()
    conn.execute(f"UPDATE lv_requests SET {cols} WHERE id=?", (*fields.values(), req_id))
    conn.commit()
    conn.close()


def _req_insert(**fields):
    cols = ", ".join(fields)
    marks = ", ".join("?" * len(fields))
    conn = _db()
    cur = conn.execute(f"INSERT INTO lv_requests ({cols}) VALUES ({marks})", tuple(fields.values()))
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def approved_covers(date_from=None, date_to=None):
    """Odobreni cover zahtevi (za /loff, /checkoff i dnevni podsetnik)."""
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM lv_requests WHERE kind='cover' AND status='approved' ORDER BY date"
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        r = dict(r)
        if date_from and r["date"] < date_from:
            continue
        if date_to and r["date"] > date_to:
            continue
        out.append(r)
    return out


def approved_shiftchanges(date_iso):
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM lv_requests WHERE kind IN ('shiftchange','shiftswap') AND status='approved' AND date=?", (date_iso,)
    ).fetchall()
    conn.close()
    return [dict(x) for x in rows]


def shiftchange_line(r):
    try:
        sc = json.loads(r.get("reason") or "{}")
    except Exception:
        sc = {}
    if r.get("kind") == "shiftswap":
        return f"🔁 SHIFT SWAP: <@{r['user_id']}> {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}"
    return (
        f"🔄 SHIFT CHANGE: <@{r['user_id']}> {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')} | "
        f"<@{sc.get('partner_id')}> {sc.get('partner_shift', '?')} → {sc.get('my_shift', '?')}"
    )


def find_ticket_channel(guild, user_id):
    """Tiket kanal korisnika (ticket-<username>) — ili None."""
    m = guild.get_member(int(user_id)) if guild else None
    if not m:
        return None
    tickets = [c for c in guild.text_channels if c.name.lower().startswith(("ticket-", "tiket-"))]
    # 1) po imenu: username, display name, global name i poslednja reč display name-a ("yyy fap" -> "fap")
    def slug(s):
        return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    names = {slug(m.name), slug(m.display_name), slug(getattr(m, "global_name", "") or "")}
    for s in (m.display_name, getattr(m, "global_name", "") or "", m.name):
        parts = slug(s).split("-")
        if parts and parts[-1]:
            names.add(parts[-1])
    names.discard("")
    for c in tickets:
        suffix = c.name.lower().split("-", 1)[1] if "-" in c.name else ""
        if suffix in names:
            return c
    # 3) kanal u kome korisnik ima lični permission overwrite (tako se tiket pravi)
    for c in tickets:
        if m in c.overwrites:
            return c
    return None


async def _notify_partner_ticket(guild, partner_id, text):
    ch = find_ticket_channel(guild, partner_id)
    if not ch:
        return False
    try:
        await ch.send(text, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        return True
    except Exception as e:
        print("[SHIFTCHANGE] partner ticket fail:", e, flush=True)
        return False


def cover_line(r, with_tag=False):
    who = f"<@{r['user_id']}>" if with_tag else (r.get("username") or str(r["user_id"]))
    typ = COVER_TYPES.get(r.get("cover_type"), r.get("cover_type") or "")
    return f"🔁 {who} ({r.get('shift')}) — cover {r.get('minutes')} min, {typ}"


def _in_ticket(interaction):
    ch = interaction.channel
    name = (getattr(ch, "name", "") or "").lower()
    parent = getattr(ch, "parent", None)
    pname = (getattr(parent, "name", "") or "").lower() if parent else ""
    return name.startswith("ticket-") or pname.startswith("ticket-")


async def _deny_outside_ticket(interaction):
    await interaction.response.send_message(
        "❌ Ova komanda može da se koristi **samo u tvom tiketu**. Otvori tiket sa `/ticket` pa probaj tamo.",
        ephemeral=True,
    )


# ========== COVER ASK: posle odobrenog /reqcover pitaj kolege da uskoče ==========
SHIFT_CYCLE = ["main", "graveyard", "afternoon"]   # main > grave > after > (sledeći dan) main
COVER_ASK_TEAM_WAIT_MIN = 10
MONITOR_TAKEOVER_URL = os.getenv("MONITOR_TAKEOVER_URL", "")   # Bogijev monitor-bot: ?chatter=&token=
MONITOR_TAKEOVER_TOKEN = os.getenv("MONITOR_TAKEOVER_TOKEN", "")


def _sched_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS sched_store (date TEXT, shift TEXT, blocks TEXT, updated_at TEXT, PRIMARY KEY (date, shift))")
    conn.execute("CREATE TABLE IF NOT EXISTS cover_ask (id INTEGER PRIMARY KEY AUTOINCREMENT, req_id INTEGER, user_id INTEGER, "
                 "channel_id INTEGER, msg_id INTEGER, phase TEXT, status TEXT DEFAULT 'open', created_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cover_round (req_id INTEGER PRIMARY KEY, phase TEXT, started_at TEXT, "
                 "status TEXT DEFAULT 'open', winner INTEGER, payload TEXT)")
    return conn


def _sched_iso(date_str):
    d = parse_date_str(date_str or "")
    if d:
        return d.isoformat()
    m = re.match(r"^\s*(\d{1,2})\.(\d{1,2})\.?\s*$", date_str or "")
    if not m:
        return None
    today = _local_now().date()
    y = today.year
    try:
        d = datetime(y, int(m.group(2)), int(m.group(1))).date()
    except Exception:
        return None
    if (d - today).days < -180:
        d = d.replace(year=y + 1)
    elif (d - today).days > 180:
        d = d.replace(year=y - 1)
    return d.isoformat()


def _sched_store(guild, meta, blocks):
    """Sačuvaj raspored (sa Discord ID-jevima chattera) da bi cover-ask znao ko je u kojoj smeni/timu."""
    if not meta or not meta.get("date") or not meta.get("shift"):
        return
    iso = _sched_iso(meta["date"])
    if not iso:
        return
    out = []
    for b in blocks:
        tg = []
        for t in b["targets"]:
            ids = []
            for mnt in find_chatter_mentions(guild, t["chatter"], meta["shift"]):
                mm = re.match(r"<@!?(\d+)>", mnt)
                if mm:
                    ids.append(int(mm.group(1)))
            tg.append({"kind": t["kind"], "num": t["num"], "name": t.get("name"), "chatter": t["chatter"], "ids": ids})
        out.append({"header": b["header"], "models": b["models"], "targets": tg})
    conn = _sched_db()
    conn.execute("INSERT OR REPLACE INTO sched_store (date, shift, blocks, updated_at) VALUES (?,?,?,?)",
                 (iso, meta["shift"], json.dumps(out, ensure_ascii=False), _local_now().isoformat()))
    conn.commit()
    conn.close()


def _sched_get(iso, shift):
    conn = _sched_db()
    row = conn.execute("SELECT blocks FROM sched_store WHERE date=? AND shift=?", (iso, shift)).fetchone()
    conn.close()
    return json.loads(row["blocks"]) if row else None


def _adjacent_shift(iso, shift, direction):
    """direction=+1 sledeća smena, -1 prethodna (main > graveyard > afternoon > main sledećeg dana)."""
    i = SHIFT_CYCLE.index(shift)
    j = i + direction
    d = datetime.strptime(iso, "%Y-%m-%d").date()
    if j >= len(SHIFT_CYCLE):
        j, d = 0, d + timedelta(days=1)
    elif j < 0:
        j, d = len(SHIFT_CYCLE) - 1, d - timedelta(days=1)
    return d.isoformat(), SHIFT_CYCLE[j]


def _find_requester(blocks, uid):
    for b in blocks or []:
        for idx, t in enumerate(b["targets"]):
            if uid in t["ids"]:
                return b, idx
    return None, None


async def _monitor_takeovers(name):
    if not MONITOR_TAKEOVER_URL or not name:
        return []
    try:
        def _get():
            import requests as _rq
            r = _rq.get(MONITOR_TAKEOVER_URL, params={"chatter": name, "token": MONITOR_TAKEOVER_TOKEN}, timeout=10)
            return (r.json() or {}).get("models") or []
        return await asyncio.to_thread(_get)
    except Exception as e:
        print("[COVER-ASK] monitor takeover fail:", e, flush=True)
        return []


class CoverAskView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _row(self, interaction):
        conn = _sched_db()
        row = conn.execute("SELECT * FROM cover_ask WHERE msg_id=?", (interaction.message.id,)).fetchone()
        conn.close()
        if not row:
            await interaction.response.send_message("❌ Ne nalazim ovaj upit.", ephemeral=True)
            return None
        if interaction.user.id != row["user_id"]:
            await interaction.response.send_message("Ovo pitanje je za vlasnika tiketa.", ephemeral=True)
            return None
        if row["status"] != "open":
            await interaction.response.send_message("Ovaj upit više nije aktivan.", ephemeral=True)
            return None
        return row

    @discord.ui.button(label="DA, mogu", style=discord.ButtonStyle.success, custom_id="covask_yes")
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._row(interaction)
        if not row:
            return
        conn = _sched_db()
        rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (row["req_id"],)).fetchone()
        if not rnd or rnd["status"] != "open":
            conn.close()
            return await interaction.response.send_message("Neko je već preuzeo ovaj cover. Hvala!", ephemeral=True)
        conn.execute("UPDATE cover_round SET status='done', winner=? WHERE req_id=?", (interaction.user.id, row["req_id"]))
        conn.execute("UPDATE cover_ask SET status='won' WHERE id=?", (row["id"],))
        others = conn.execute("SELECT * FROM cover_ask WHERE req_id=? AND id<>? AND status='open'", (row["req_id"], row["id"])).fetchall()
        conn.execute("UPDATE cover_ask SET status='closed' WHERE req_id=? AND id<>? AND status='open'", (row["req_id"], row["id"]))
        conn.commit()
        conn.close()
        await interaction.response.defer()
        for o in others:
            try:
                ch = bot.get_channel(int(o["channel_id"]))
                if ch:
                    await ch.get_partial_message(int(o["msg_id"])).delete()
            except Exception:
                pass
        p = json.loads(rnd["payload"] or "{}")
        models = list(p.get("models") or [])
        extra = await _monitor_takeovers(p.get("req_name"))
        extra = [m for m in extra if m.lower() not in {x.lower() for x in models}]
        acc = "\n".join(f"• {m}" for m in models) or "• (nema naloga u rasporedu — pitaj kolegu)"
        if extra:
            acc += "\n➕ Preuzeto tokom smene:\n" + "\n".join(f"• {m}" for m in extra)
        try:
            await interaction.message.edit(
                content=interaction.message.content + f"\n\n✅ **Preuzeo/la si cover.** Nalozi koje pokrivaš:\n{acc}",
                view=None,
            )
        except Exception as e:
            print("[COVER-ASK] edit fail:", e, flush=True)
        req_ch = bot.get_channel(int(p.get("req_channel") or 0))
        if req_ch:
            try:
                await req_ch.send(f"✅ <@{p.get('req_uid')}> — cover je našao/la {interaction.user.mention} ({p.get('label')}).",
                                  allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception:
                pass

    @discord.ui.button(label="NE", style=discord.ButtonStyle.secondary, custom_id="covask_no")
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._row(interaction)
        if not row:
            return
        conn = _sched_db()
        conn.execute("UPDATE cover_ask SET status='no' WHERE id=?", (row["id"],))
        conn.commit()
        rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (row["req_id"],)).fetchone()
        conn.close()
        await interaction.response.edit_message(content=interaction.message.content + "\n\n👍 Ok, pitam ostale.", view=None)
        if rnd and rnd["status"] == "open" and rnd["phase"] == "team":
            await _cover_ask_expand(row["req_id"])


async def _cover_send_asks(req_id, uids, text, phase):
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    sent = 0
    for uid in uids:
        ch = find_ticket_channel(guild, uid) if guild else None
        if not ch:
            continue
        try:
            m = await ch.send(f"<@{uid}> {text}", view=CoverAskView(),
                              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            conn = _sched_db()
            conn.execute("INSERT INTO cover_ask (req_id, user_id, channel_id, msg_id, phase, created_at) VALUES (?,?,?,?,?,?)",
                         (req_id, uid, ch.id, m.id, phase, _local_now().isoformat()))
            conn.commit()
            conn.close()
            sent += 1
        except Exception as e:
            print("[COVER-ASK] send fail:", e, flush=True)
        await asyncio.sleep(0.4)
    return sent


async def _cover_ask_expand(req_id):
    conn = _sched_db()
    rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (req_id,)).fetchone()
    if not rnd or rnd["status"] != "open" or rnd["phase"] != "team":
        conn.close()
        return
    conn.execute("UPDATE cover_round SET phase='all' WHERE req_id=?", (req_id,))
    conn.commit()
    asked = {r["user_id"] for r in conn.execute("SELECT user_id FROM cover_ask WHERE req_id=?", (req_id,)).fetchall()}
    conn.close()
    p = json.loads(rnd["payload"] or "{}")
    rest = [u for u in p.get("all_uids", []) if u not in asked]
    n = await _cover_send_asks(req_id, rest, p.get("text", ""), "all")
    print(f"[COVER-ASK] req {req_id}: proširen na sve ({n})", flush=True)


async def cover_ask_start(guild, req):
    """Pozvati posle odobrenja /reqcover."""
    try:
        iso, shift, uid = req["date"], (req.get("shift") or "").lower(), int(req["user_id"])
        shift = {"grave": "graveyard", "after": "afternoon"}.get(shift, shift)
        if shift not in SHIFT_CYCLE:
            print(f"[COVER-ASK] req {req['id']}: nepoznata smena {shift}", flush=True)
            return
        minutes = req.get("minutes") or "?"
        late = req.get("cover_type") == "late"
        cur = _sched_get(iso, shift)
        my_block, my_idx = _find_requester(cur, uid)
        models = (my_block or {}).get("models") or []
        is_cover = bool(my_block) and my_block["targets"][my_idx]["kind"] == "cover"
        # ko je "susedna" smena: kod podeljenog bloka druga/prva polovina iste smene, inače sledeća/prethodna smena
        team_uids, all_uids = [], []
        if my_block and len(my_block["targets"]) > 1 and ((not late and my_idx == 0) or (late and my_idx == 1)):
            other = my_block["targets"][1 if not late else 0]
            team_uids = list(other["ids"])
            for b in cur:
                if len(b["targets"]) > 1:
                    all_uids += b["targets"][1 if not late else 0]["ids"]
        else:
            adj_iso, adj_shift = _adjacent_shift(iso, shift, -1 if late else +1)
            adj = _sched_get(adj_iso, adj_shift) or []
            for b in adj:
                tg = b["targets"]
                pick = tg[0] if not late else tg[-1]   # ko ulazi (prvi deo) / ko izlazi (drugi deo)
                all_uids += pick["ids"]
                if my_block and not is_cover and pick["kind"] == "team" and pick["num"] == my_block["targets"][my_idx]["num"]:
                    team_uids += pick["ids"]
        all_uids = [u for u in dict.fromkeys(all_uids) if u != uid]
        team_uids = [u for u in dict.fromkeys(team_uids) if u != uid]
        if not all_uids:
            print(f"[COVER-ASK] req {req['id']}: nema sačuvanog rasporeda za susednu smenu", flush=True)
            return
        if late:
            text = f"kolega kasni **{minutes} min** na početak smene — da li možeš da **ostaneš duže** {minutes} min?"
        else:
            text = f"kolegi je potreban cover **{minutes} min** pred kraj smene — da li možeš da **uđeš ranije**?"
        member = guild.get_member(uid)
        payload = {
            "models": models, "all_uids": all_uids, "text": text,
            "req_uid": uid, "req_name": (member.display_name if member else ""), "req_channel": req.get("channel_id"),
            "label": f"{'kasniji ulazak' if late else 'raniji izlazak'} {minutes} min, {iso} {shift}",
        }
        first_phase = "team" if (team_uids and not is_cover) else "all"
        conn = _sched_db()
        conn.execute("INSERT OR REPLACE INTO cover_round (req_id, phase, started_at, status, payload) VALUES (?,?,?,?,?)",
                     (req["id"], first_phase, _local_now().isoformat(), "open", json.dumps(payload, ensure_ascii=False)))
        conn.commit()
        conn.close()
        n = await _cover_send_asks(req["id"], team_uids if first_phase == "team" else all_uids, text, first_phase)
        print(f"[COVER-ASK] req {req['id']}: faza {first_phase}, poslato {n}", flush=True)
    except Exception as e:
        print("[COVER-ASK] start fail:", e, flush=True)


@tasks.loop(minutes=1)
async def cover_ask_loop():
    conn = _sched_db()
    rows = conn.execute("SELECT req_id, started_at FROM cover_round WHERE status='open' AND phase='team'").fetchall()
    conn.close()
    now = _local_now()
    for r in rows:
        try:
            st = datetime.fromisoformat(r["started_at"])
            if (now.replace(tzinfo=None) - st.replace(tzinfo=None)).total_seconds() >= COVER_ASK_TEAM_WAIT_MIN * 60:
                await _cover_ask_expand(r["req_id"])
        except Exception as e:
            print("[COVER-ASK] loop fail:", e, flush=True)


@cover_ask_loop.before_loop
async def _before_cover_ask():
    await bot.wait_until_ready()


class ReqDecisionView(discord.ui.View):
    """Persistentna dugmad za odobravanje zahteva (rade i posle restarta)."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _check(self, interaction):
        if not (any(r.id == REQ_MANAGER_ROLE_ID for r in getattr(interaction.user, "roles", [])) or _is_super(interaction.user)):
            await interaction.response.send_message("❌ Samo manager rola može da odobri/odbije.", ephemeral=True)
            return None
        req = await asyncio.to_thread(_req_get_by_msg, interaction.message.id)
        if not req:
            await interaction.response.send_message("❌ Ne nalazim zahtev u bazi.", ephemeral=True)
            return None
        if req["status"] != "pending":
            # self-heal: status je upisan, ali poruka nije ažurirana (npr. istekao Discord interaction) → sredi poruku
            lbl = "✅ **Odobreno**" if req["status"] == "approved" else "❌ **Odbijeno**"
            who = f"<@{req['decided_by']}>" if req.get("decided_by") else ""
            try:
                await interaction.response.edit_message(
                    content=interaction.message.content + f"\n\n{lbl} — {who}", view=None,
                )
                await interaction.channel.send(
                    f"{'✅' if req['status'] == 'approved' else '❌'} <@{req['user_id']}> tvoj zahtev je **{'odobren' if req['status'] == 'approved' else 'odbijen'}**.",
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
            except Exception:
                try:
                    await interaction.response.send_message(f"Zahtev je već rešen ({req['status']}).", ephemeral=True)
                except Exception:
                    pass
            return None
        await interaction.response.defer()  # Discord daje 3s — sve ostalo (tiketi, overview) ide posle
        return req

    @discord.ui.button(label="Odobri", emoji="✅", style=discord.ButtonStyle.success, custom_id="lvreq_ok")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        req = await self._check(interaction)
        if not req:
            return
        d = datetime.strptime(req["date"], "%Y-%m-%d").date()
        when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
        _partner = None

        if req["kind"] == "shiftchange":
            try:
                sc = json.loads(req.get("reason") or "{}")
            except Exception:
                sc = {}
            _partner = sc.get("partner_id")
            if _partner:
                await _notify_partner_ticket(
                    interaction.guild, _partner,
                    f"✅ <@{_partner}> — zamena smene sa <@{req['user_id']}> za **{when}** je **odobrena** "
                    f"({interaction.user.mention}). Tog dana radiš **{sc.get('my_shift', '?')}**.",
                )
            title = "SHIFT CHANGE (zahtev odobren)"
            detail = (
                f"**Datum:** {when}\n"
                f"<@{req['user_id']}>: {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}\n"
                f"<@{_partner}>: {sc.get('partner_shift', '?')} → {sc.get('my_shift', '?')}"
            )
        elif req["kind"] == "shiftswap":
            try:
                sc = json.loads(req.get("reason") or "{}")
            except Exception:
                sc = {}
            title = "SHIFT SWAP (zahtev odobren)"
            detail = (
                f"**Datum:** {when}\n"
                f"<@{req['user_id']}>: {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}"
                + (f"\n**Napomena:** {sc.get('note')}" if sc.get("note") else "")
            )
        elif req["kind"] == "multioff":
            d_end = datetime.strptime(req["reason"], "%Y-%m-%d").date()
            when = f"{d.strftime('%d.%m.%Y')} → {d_end.strftime('%d.%m.%Y')}"
            day = d
            while day <= d_end:
                iso = day.isoformat()
                if not any(e.get("user_id") == req["user_id"] and e.get("date") == iso for e in off_days):
                    off_days.append({
                        "user_id": req["user_id"],
                        "username": req["username"],
                        "date": iso,
                        "shift": req["shift"],
                        "message_id": None,
                        "confirmed": True,
                        "group_id": f"req-{req['id']}",
                        "channel_id": req["channel_id"],
                        "approved_by": interaction.user.id,
                        "needs_cover": 1,
                        "cover_reminder_due": (day - timedelta(days=3)).isoformat(),
                    })
                day += timedelta(days=1)
            await asyncio.to_thread(save_off_days)
            title = "MULTI OFF (zahtev odobren)"
            detail = f"**Period:** {when}\n**Smena:** {req['shift']}\n⚠️ Treba cover za zauzete dane"
        elif req["kind"] == "off":
            if not any(e.get("user_id") == req["user_id"] and e.get("date") == req["date"] for e in off_days):
                off_days.append({
                    "user_id": req["user_id"],
                    "username": req["username"],
                    "date": req["date"],
                    "shift": req["shift"],
                    "message_id": None,
                    "confirmed": True,
                    "group_id": f"req-{req['id']}",
                    "channel_id": req["channel_id"],
                    "approved_by": interaction.user.id,
                    "needs_cover": 1,
                    "cover_reminder_due": (d - timedelta(days=3)).isoformat(),
                })
                await asyncio.to_thread(save_off_days)
            title = "OFF DAY (zahtev odobren)"
            detail = f"**Datum:** {when}\n**Smena:** {req['shift']}\n⚠️ Treba cover"
        else:
            typ = COVER_TYPES.get(req["cover_type"], req["cover_type"])
            title = "COVER (zahtev odobren)"
            detail = f"**Datum:** {when}\n**Smena:** {req['shift']}\n**Cover:** {req['minutes']} min — {typ}"
            if req.get("reason"):
                detail += f"\n**Razlog:** {req['reason']}"

        await asyncio.to_thread(_req_set, req["id"], status="approved", decided_by=interaction.user.id)
        if req.get("kind") == "cover":
            asyncio.create_task(cover_ask_start(interaction.guild, req))
        await interaction.message.edit(
            content=interaction.message.content + f"\n\n✅ **Odobreno** — {interaction.user.mention}",
            view=None,
        )
        try:
            await interaction.channel.send(
                f"✅ <@{req['user_id']}>" + (f" <@{_partner}>" if _partner else "") + f" tvoj zahtev je **odobren**: {when}.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except Exception:
            pass
        channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
        if channel:
            try:
                await channel.send(
                    f"🛡 **{title}**\n{detail}\n"
                    f"**Chatter:** <@{req['user_id']}> ({req['username']})\n"
                    f"**Odobrio:** {interaction.user.mention}"
                )
            except Exception as e:
                print("[REQ] overview send fail:", e, flush=True)

    @discord.ui.button(label="Odbij", emoji="❌", style=discord.ButtonStyle.danger, custom_id="lvreq_no")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        req = await self._check(interaction)
        if not req:
            return
        await asyncio.to_thread(_req_set, req["id"], status="denied", decided_by=interaction.user.id)
        await interaction.message.edit(
            content=interaction.message.content + f"\n\n❌ **Odbijeno** — {interaction.user.mention}",
            view=None,
        )
        try:
            await interaction.channel.send(
                f"❌ <@{req['user_id']}> tvoj zahtev je **odbijen**.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except Exception:
            pass
        if req.get("kind") == "shiftchange":
            try:
                pid = json.loads(req.get("reason") or "{}").get("partner_id")
            except Exception:
                pid = None
            if pid:
                await _notify_partner_ticket(
                    interaction.guild, pid,
                    f"❌ <@{pid}> — zamena smene sa <@{req['user_id']}> za {req['date']} je **odbijena**.",
                )
            ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
            if ov:
                try:
                    await ov.send(f"❌ SHIFT CHANGE <@{req['user_id']}> ⇄ <@{pid}> ({req['date']}) — odbijeno.",
                                  allowed_mentions=discord.AllowedMentions.none())
                except Exception:
                    pass


async def _post_request(interaction, req_id, text):
    msg = await interaction.channel.send(
        text + f"\n\n<@&{REQ_MANAGER_ROLE_ID}> — odobri ili odbij:",
        view=ReqDecisionView(),
        allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
    )
    await asyncio.to_thread(_req_set, req_id, msg_id=msg.id)


@tree.command(name="reqoff", description="Zahtev za off dan (i kad je dan zauzet) — samo u tiketu", guild=GUILD_OBJ)
async def reqoff(interaction: discord.Interaction):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    # /reqoff dozvoljava i današnji i sutrašnji dan (/off kreće od prekosutra)
    dates = [_local_now().date(), _local_now().date() + timedelta(days=1)] + build_date_range()

    async def on_pick(i, d):
        iso = d.isoformat()
        if any(e.get("user_id") == i.user.id and e.get("date") == iso for e in off_days):
            return await i.response.send_message("❌ Već imaš off taj dan.", ephemeral=True)
        hc = holiday_conflict(i.user.id, [iso])
        if hc:
            return await i.response.send_message(hc, ephemeral=True)
        others = [
            e for e in off_days
            if e.get("date") == iso and e.get("shift") == shift and e.get("user_id") != i.user.id
        ]
        await i.response.edit_message(content="⏳ Šaljem zahtev menadžerima...", view=None)
        used = count_month_off_days(i.user.id, d.strftime("%Y-%m"))
        req_id = await asyncio.to_thread(
            _req_insert,
            kind="off", user_id=i.user.id, username=i.user.display_name, shift=shift,
            date=iso, status="pending", channel_id=i.channel.id, created_at=_local_now().isoformat(),
        )
        busy = (f"već off: {', '.join(str(e.get('username')) for e in others)}" if others else "dan je slobodan")
        await _post_request(
            i, req_id,
            f"📨 **ZAHTEV ZA OFF DAN**\n"
            f"**Chatter:** {i.user.mention} ({i.user.display_name})\n"
            f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
            f"**Smena:** {shift}\n"
            f"**Stanje:** {busy}\n"
            f"**Off dana u tom mesecu:** {used}/{MAX_OFF_PER_MONTH}",
        )
        await i.edit_original_response(content="✅ Zahtev poslat — čeka odobrenje menadžera.")

    note = ""
    if taken:
        note = "\n\nZauzeti dani u tvojoj smeni su označeni sa „zauzeto” — i njih možeš da tražiš, menadžer odlučuje."
    await interaction.response.send_message(
        f"📨 **Zahtev za off** — izaberi datum:{note}",
        view=OffDayPickerView(taken, dates, on_pick),
        ephemeral=True,
    )


async def reqcover_date_autocomplete(interaction: discord.Interaction, current: str):
    """Samo 3 datuma: danas, sutra, prekosutra."""
    today = _local_now().date()
    labels = ["DANAS", "SUTRA", "PREKOSUTRA"]
    out = []
    for i, lab in enumerate(labels):
        d = today + timedelta(days=i)
        out.append(app_commands.Choice(
            name=f"{lab} — {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})",
            value=d.isoformat(),
        ))
    return out


@tree.command(name="reqcover", description="Zahtev za cover do 4h (kasniji ulazak / raniji izlazak) — samo u tiketu", guild=GUILD_OBJ)
@app_commands.describe(
    datum="Izaberi: danas, sutra ili prekosutra",
    tip="Kasniji ulazak ili raniji izlazak",
    trajanje="Koliko (max 4h)",
    razlog="Kratko objašnjenje (opciono)",
)
@app_commands.choices(
    tip=[
        app_commands.Choice(name="Kasniji ulazak u smenu", value="late"),
        app_commands.Choice(name="Raniji izlazak iz smene", value="early"),
    ],
    trajanje=[
        app_commands.Choice(name="30 min", value=30),
        app_commands.Choice(name="1h", value=60),
        app_commands.Choice(name="1h 30min", value=90),
        app_commands.Choice(name="2h", value=120),
        app_commands.Choice(name="2h 30min", value=150),
        app_commands.Choice(name="3h", value=180),
        app_commands.Choice(name="3h 30min", value=210),
        app_commands.Choice(name="4h", value=240),
    ],
)
@app_commands.autocomplete(datum=reqcover_date_autocomplete)
async def reqcover(interaction: discord.Interaction, datum: str, tip: str, trajanje: int, razlog: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    shift = await _require_shift(interaction)
    if not shift:
        return
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Loš datum. Koristi DD.MM.YYYY.", ephemeral=True)
    _today = _local_now().date()
    if not (_today <= d <= _today + timedelta(days=2)):
        return await interaction.response.send_message("❌ Cover može samo za danas, sutra ili prekosutra — izaberi iz menija.", ephemeral=True)
    trajanje = max(1, min(int(trajanje), 240))
    await interaction.response.defer(ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="cover", user_id=interaction.user.id, username=interaction.user.display_name, shift=shift,
        date=d.isoformat(), cover_type=tip, minutes=trajanje, reason=(razlog or "").strip()[:300],
        status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
    )
    text = (
        f"📨 **ZAHTEV ZA COVER**\n"
        f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
        f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
        f"**Smena:** {shift}\n"
        f"**Cover:** {trajanje} min — {COVER_TYPES[tip]}"
    )
    if (razlog or "").strip():
        text += f"\n**Razlog:** {razlog.strip()[:300]}"
    await _post_request(interaction, req_id, text)
    await interaction.followup.send("✅ Zahtev za cover poslat — čeka odobrenje menadžera.", ephemeral=True)


_req_db_init()


# ========== QC report inbox (desni klik → Apps → "Pošalji u QC") ==========
def _qc_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS qc_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER UNIQUE,
            channel_id INTEGER,
            chatter TEXT,
            chatter_id INTEGER,
            qc TEXT,
            qc_id INTEGER,
            date TEXT,
            text TEXT,
            sent_by INTEGER,
            created_at TEXT,
            synced INTEGER DEFAULT 0,
            synced_at TEXT
        )
        """
    )
    # ID-evi poruka koje su već prebačene (report se briše, ID ostaje da se ne pošalje opet)
    conn.execute("CREATE TABLE IF NOT EXISTS qc_sent (message_id INTEGER PRIMARY KEY, sent_at TEXT)")
    conn.commit()
    conn.close()


def _qc_guess_chatter(message):
    """Chatter = prvi tagovan član koji nije bot i nije autor; inače prazno (AI prepoznaje iz teksta)."""
    for m in getattr(message, "mentions", []) or []:
        if not m.bot and m.id != message.author.id:
            return (m.display_name or m.name), m.id
    return "", None


@tree.context_menu(name="Pošalji u QC", guild=GUILD_OBJ)
async def qc_send_ctx(interaction: discord.Interaction, message: discord.Message):
    text = (message.content or "").strip()
    if message.attachments:
        text += "\n" + "\n".join(a.url for a in message.attachments)
    if len(text) < 20:
        return await interaction.response.send_message(
            "❌ Poruka je prekratka za QC report (min 20 znakova).", ephemeral=True
        )
    await interaction.response.defer(ephemeral=True)
    chatter, chatter_id = _qc_guess_chatter(message)
    created = message.created_at.astimezone(ZoneInfo("Europe/Belgrade"))

    def _save():
        conn = _db()
        if conn.execute("SELECT 1 FROM qc_sent WHERE message_id=?", (message.id,)).fetchone():
            conn.close()
            return 0
        cur = conn.execute(
            "INSERT OR IGNORE INTO qc_inbox (message_id, channel_id, chatter, chatter_id, qc, qc_id, date, text, sent_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                message.id, message.channel.id, chatter, chatter_id,
                message.author.display_name, message.author.id,
                created.date().isoformat(), text[:20000], interaction.user.id,
                _local_now().isoformat(),
            ),
        )
        conn.commit()
        n = cur.rowcount
        conn.close()
        return n

    added = await asyncio.to_thread(_save)
    if not added:
        return await interaction.followup.send("ℹ️ Ova poruka je već poslata u QC.", ephemeral=True)
    try:
        await message.add_reaction("📋")
    except Exception:
        pass
    who = f" • chatter: **{chatter}**" if chatter else " • chatter: AI prepoznaje iz teksta"
    await interaction.followup.send(
        f"✅ QC report sačuvan (QC: **{message.author.display_name}**, {created.strftime('%d.%m.%Y')}{who}).\n"
        "Prebacuje se u QC tabelu pri sledećoj sinhronizaciji (na svakih 12h).",
        ephemeral=True,
    )


def _qc_token_ok(request, data=None):
    tok = request.query.get("token") or (data or {}).get("token") or request.headers.get("X-Bridge-Token")
    return bool(BRIDGE_TOKEN) and tok == BRIDGE_TOKEN


async def handle_qc_inbox(request):
    """GET /qc_inbox?token=...&limit=50 → nesinhronizovani QC reporti."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 200))
    except Exception:
        limit = 50

    def _rows():
        conn = _db()
        rows = conn.execute(
            "SELECT id, message_id, channel_id, chatter, chatter_id, qc, qc_id, date, text, created_at "
            "FROM qc_inbox WHERE synced=0 ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    items = await asyncio.to_thread(_rows)
    for it in items:
        it["message_id"] = str(it["message_id"])
        it["channel_id"] = str(it["channel_id"])
        it["chatter_id"] = str(it["chatter_id"]) if it["chatter_id"] else None
        it["qc_id"] = str(it["qc_id"]) if it["qc_id"] else None
        if GUILD_ID:
            it["jump_url"] = f"https://discord.com/channels/{GUILD_ID}/{it['channel_id']}/{it['message_id']}"
    return web.json_response({"ok": True, "items": items})


async def handle_reassigns_xlsx(request):
    """GET /reassigns_xlsx?od=DD.MM.YYYY&do=DD.MM.YYYY&status=open → .xlsx kao /exportr."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    start = parse_date_str(request.query.get("od", ""))
    end = parse_date_str(request.query.get("do", "")) or start
    if not start:
        return web.json_response({"ok": False, "error": "od fali ili nije DD.MM.YYYY"}, status=400)
    if start > end:
        start, end = end, start
    status = request.query.get("status", "open")
    pool = []
    if status in ("open", "all"):
        pool += get_reassigns(done=False)
    if status in ("done", "all"):
        pool += get_reassigns(done=True)
    selected = []
    for r in pool:
        d = parse_date_str(r.get("date"))
        if d and start <= d <= end:
            selected.append(r)
    data, rows = await asyncio.to_thread(build_reassign_xlsx, selected)
    fname = f"reassigns-{start.strftime('%d%m')}-{end.strftime('%d%m')}.xlsx"
    return web.Response(
        body=data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-Rows": str(rows)},
    )


ALLOWED_RT_ROLES = {f"team {i}" for i in range(1, 14)} | {"cover team", "graveyard", "afternoon", "main"}


async def handle_roles(request):
    """POST /roles {token, changes:[{ime, discord_id, add:[naziv role], remove:[naziv role]}]}"""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    by_name = {r.name.strip().lower(): r for r in guild.roles}
    results = []
    for ch in data.get("changes", []):
        ime = str(ch.get("ime", ""))
        try:
            member = await ensure_member(guild, int(ch.get("discord_id")))
            if not member:
                results.append({"ime": ime, "ok": False, "error": "nije na serveru"})
                continue

            def pick(names):
                out, missing = [], []
                for n in names or []:
                    key = str(n).strip().lower()
                    role = by_name.get(key)
                    if key not in ALLOWED_RT_ROLES:
                        missing.append(f"{n} (nije dozvoljena)")
                    elif role is None:
                        missing.append(f"{n} (nema role)")
                    elif not can_touch_role(guild.me, role):
                        missing.append(f"{n} (bot nema pravo)")
                    else:
                        out.append(role)
                return out, missing

            to_add, miss_a = pick(ch.get("add"))
            to_remove, miss_r = pick(ch.get("remove"))
            if to_remove:
                await member.remove_roles(*to_remove, reason="rteams: promena rasporeda")
            if to_add:
                await member.add_roles(*to_add, reason="rteams: promena rasporeda")
            miss = miss_a + miss_r
            results.append({"ime": ime, "ok": not miss, **({"error": ", ".join(miss)} if miss else {})})
        except Exception as e:
            print("[ROLES] fail:", ime, e, flush=True)
            results.append({"ime": ime, "ok": False, "error": f"{type(e).__name__}"})
    return web.json_response({"ok": True, "results": results})


async def handle_qcmove(request):
    """POST /qcmove {token, qc_categories:[id], moves:[{ime, discord_id, to_category, remove_role, add_role}]}
    Bogy /rteams: chatter promeni tim -> njegov QC kanal (kanal u nekoj QC kategoriji gde chatter ima svoju permisiju)
    ide u QC kategoriju novog tima, bez sync permisija (chatter zadrzava pristup). Ako je QC rola druga:
    nova rola dobija iste permisije koje je imala stara, stara se skida sa kanala. Kategorije se ne diraju."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    qc_cats = [guild.get_channel(int(c)) for c in data.get("qc_categories", [])]
    qc_cats = [c for c in qc_cats if isinstance(c, discord.CategoryChannel)]
    results = []
    for mv in data.get("moves", []):
        ime = str(mv.get("ime", ""))
        tk = await _qcmove_ticket(guild, mv, ime)
        try:
            uid = int(mv.get("discord_id"))
            target = guild.get_channel(int(mv.get("to_category")))
            if not isinstance(target, discord.CategoryChannel):
                results.append({"ime": ime, "ok": False, "error": "nova QC kategorija ne postoji"})
                continue
            found = [
                ch for cat in qc_cats for ch in cat.text_channels
                if any(isinstance(t, (discord.Member, discord.User, discord.Object)) and t.id == uid for t in ch.overwrites)
            ]
            if not found:
                results.append({"ime": ime, "ok": False, "error": "nema QC kanal (nijedan kanal u QC kategorijama sa njegovom permisijom)"})
                continue
            if len(found) > 1:
                results.append({"ime": ime, "ok": False, "error": "vise QC kanala: " + ", ".join("#" + c.name for c in found)})
                continue
            ch = found[0]
            if ch.category_id != target.id:
                await ch.edit(category=target, sync_permissions=False, reason=f"rteams: {ime} promenio tim")
            old_role = guild.get_role(int(mv.get("remove_role")))
            new_role = guild.get_role(int(mv.get("add_role")))
            if not new_role:
                results.append({"ime": ime, "ok": False, "channel": ch.name, "error": "kanal pomeren, ali nova QC rola ne postoji"})
                continue
            if not old_role or old_role.id != new_role.id:
                ow = ch.overwrites_for(old_role) if old_role else discord.PermissionOverwrite()
                if ow.is_empty():
                    ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                     attach_files=True, embed_links=True)
                await ch.set_permissions(new_role, overwrite=ow, reason=f"rteams: QC za {ime}")
                if old_role and old_role in ch.overwrites:
                    await ch.set_permissions(old_role, overwrite=None, reason=f"rteams: QC za {ime}")
            results.append({"ime": ime, "ok": True, "channel": ch.name})
        except discord.Forbidden:
            results.append({"ime": ime, "ok": False, "error": "bot nema pravo (Manage Channels / Manage Roles na kanalu)"})
        except Exception as e:
            print("[QCMOVE] fail:", ime, e, flush=True)
            results.append({"ime": ime, "ok": False, "error": f"{type(e).__name__}"})
        finally:
            if results and results[-1].get("ime") == ime:
                results[-1].update(tk)
    return web.json_response({"ok": True, "results": results})


async def handle_qcteam(request):
    """POST /qcteam {token, changes:[{team, category, remove_role, add_role}]}
    Bogy /qc roster: druga QC osoba preuzima tim -> nova QC rola dobija pristup QC kategoriji tima i SVIM kanalima
    u njoj (iste permisije koje je imala stara rola; ako stara nije imala nista: view/send/history/attach/embed),
    stara QC rola se skida sa kategorije i tih kanala. Druge kategorije i permisije chattera se ne diraju."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    results = []
    for chg in data.get("changes", []):
        team = str(chg.get("team", ""))
        try:
            cat = guild.get_channel(int(chg.get("category")))
            if not isinstance(cat, discord.CategoryChannel):
                results.append({"team": team, "ok": False, "error": "QC kategorija ne postoji"})
                continue
            new_role = guild.get_role(int(chg.get("add_role")))
            old_role = guild.get_role(int(chg["remove_role"])) if chg.get("remove_role") else None
            if not new_role:
                results.append({"team": team, "ok": False, "error": "nova QC rola ne postoji"})
                continue
            reason = f"qc roster: {team} -> {new_role.name}"
            failed, done = [], 0
            for ch in [cat, *cat.channels]:
                try:
                    ow = ch.overwrites_for(old_role) if old_role else discord.PermissionOverwrite()
                    if ow.is_empty():
                        ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                         attach_files=True, embed_links=True)
                    await ch.set_permissions(new_role, overwrite=ow, reason=reason)
                    if old_role and old_role.id != new_role.id and old_role in ch.overwrites:
                        await ch.set_permissions(old_role, overwrite=None, reason=reason)
                    if ch is not cat:
                        done += 1
                except discord.Forbidden:
                    failed.append("#" + ch.name)
            res = {"team": team, "ok": not failed, "channels": done}
            if failed:
                res["error"] = "bot nema pravo (Manage Roles) na: " + ", ".join(failed[:10])
            results.append(res)
        except Exception as e:
            print("[QCTEAM] fail:", team, e, flush=True)
            results.append({"team": team, "ok": False, "error": f"{type(e).__name__}"})
    return web.json_response({"ok": True, "results": results})


async def _qcmove_ticket(guild, mv, ime):
    """Tiket kanal chattera (ticket-*/tiket-* gde chatter ima svoju permisiju) -> tiket kategorija novog tima.
    Permisije se NE diraju (bez sync). Bez ticket_to_category -> nista (prazan dict)."""
    cid = mv.get("ticket_to_category")
    if not cid:
        return {}
    try:
        uid = int(mv.get("discord_id"))
        target = guild.get_channel(int(cid))
        if not isinstance(target, discord.CategoryChannel):
            return {"ticket_ok": False, "ticket_error": "tiket kategorija ne postoji"}
        found = [
            ch for ch in guild.text_channels
            if ch.name.lower().startswith(("ticket-", "tiket-"))
            and any(t.id == uid for t in ch.overwrites if not isinstance(t, discord.Role))
        ]
        if not found:
            return {"ticket_ok": False, "ticket_error": "nema tiket kanal"}
        if len(found) > 1:
            return {"ticket_ok": False, "ticket_error": "vise tiket kanala: " + ", ".join("#" + c.name for c in found)}
        ch = found[0]
        if ch.category_id != target.id:
            await ch.edit(category=target, sync_permissions=False, reason=f"rteams: {ime} promenio tim")
        return {"ticket_ok": True, "ticket_channel": ch.name}
    except discord.Forbidden:
        return {"ticket_ok": False, "ticket_error": "bot nema pravo (Manage Channels)"}
    except Exception as e:
        print("[QCMOVE] ticket fail:", ime, e, flush=True)
        return {"ticket_ok": False, "ticket_error": f"{type(e).__name__}"}


async def _qcleave_ticket(guild, uid, ime):
    """Bogy 2026-12-05: tiket chattera koji je otisao se ZATVARA kao /close: transcript (.txt) u transcript kanal,
    pa se tiket brise. Ako transcript ne uspe tiket se NE brise."""
    try:
        found = [
            ch for ch in guild.text_channels
            if ch.name.lower().startswith(("ticket-", "tiket-"))
            and any(t.id == uid for t in ch.overwrites if not isinstance(t, discord.Role))
        ]
        if not found:
            return {"ticket_ok": False, "ticket_error": "nema tiket kanal"}
        if len(found) > 1:
            return {"ticket_ok": False, "ticket_error": "vise tiket kanala: " + ", ".join("#" + c.name for c in found)}
        ch = found[0]
        transcript_cat = guild.get_channel(TRANSCRIPT_CATEGORY_ID)
        target = None
        try:
            if not transcript_cat:
                raise RuntimeError("nema transcript kategorije")
            messages = [msg async for msg in ch.history(limit=None, oldest_first=True)]
            lines = [
                f"Transcript ticketa: {ch.name}",
                f"Zatvoreno automatski: chatter otisao ({ime})",
                f"Vreme zatvaranja (UTC): {discord.utils.utcnow().strftime('%d.%m.%Y %H:%M')}",
                "=" * 60, "",
            ]
            for msg in messages:
                lines.append(f"[{msg.created_at.strftime('%d.%m.%Y %H:%M')}] {msg.author.display_name}: {msg.content}")
                for e in msg.embeds:
                    if e.title or e.description:
                        lines.append(f"   [embed] {e.title or ''} {e.description or ''}".rstrip())
                if msg.attachments:
                    lines.append(f"   Prilozi: {', '.join(a.url for a in msg.attachments)}")
            target = await transcript_cat.create_text_channel(name=f"transcript-{ch.name.split('-', 1)[1]}"[:95])
            await target.send(
                f"📄 **Transcript:** {ch.name} · chatter otisao ({ime}) · {len(messages)} poruka",
                file=discord.File(io.BytesIO(chr(10).join(lines).encode("utf-8")), filename=f"transcript-{ch.name}.txt"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print(f"[QCLEAVE] transcript fail za {ime}: {e}", flush=True)
            target = None
        if target is None:
            # transcript nije sacuvan -> tiket se NE brise (isto kao /close)
            return {"ticket_ok": False, "ticket_channel": ch.name, "ticket_error": "transcript nije uspeo, tiket NIJE obrisan"}
        name = ch.name
        await ch.delete(reason=f"chatter otisao: {ime} (transcript sacuvan)")
        return {"ticket_ok": True, "ticket_closed": True, "ticket_channel": name, "transcript_channel": target.name}
    except discord.Forbidden:
        return {"ticket_ok": False, "ticket_error": "bot nema pravo (Manage Channels)"}
    except Exception as e:
        print("[QCLEAVE] ticket fail:", ime, e, flush=True)
        return {"ticket_ok": False, "ticket_error": f"{type(e).__name__}"}


async def handle_qcleave(request):
    """POST /qcleave {token, qc_categories:[id], ticket_category, kick, people:[{ime, discord_id}]}
    kick=true -> posle kanala chatter se izbacuje sa servera (kick, ne ban).
    Bogy: chatter je otisao (izbacen iz rasporeda + "Da, ugasi") -> njegov QC kanal (kanal u QC kategoriji gde chatter
    ima svoju permisiju) se BRISE, a tiket kanal (ticket-*/tiket-* sa njegovom permisijom) ide u ticket_category,
    bez sync permisija. QC kanal se brise samo kad je nadjen tacno jedan."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    qc_cats = [guild.get_channel(int(c)) for c in data.get("qc_categories", [])]
    qc_cats = [c for c in qc_cats if isinstance(c, discord.CategoryChannel)]
    results = []
    for p in data.get("people", []):
        ime = str(p.get("ime", ""))
        res = {"ime": ime}
        # tiket: zatvara se kao /close (transcript pa brisanje), vidi _qcleave_ticket
        try:
            res.update(await _qcleave_ticket(guild, int(p.get("discord_id")), ime))
        except Exception as e:
            res.update({"ticket_ok": False, "ticket_error": f"{type(e).__name__}"})
        try:
            uid = int(p.get("discord_id"))
            found = [
                ch for cat in qc_cats for ch in cat.text_channels
                if any(isinstance(t, (discord.Member, discord.User, discord.Object)) and t.id == uid for t in ch.overwrites)
            ]
            if not found:
                res.update({"ok": False, "error": "nema QC kanal"})
            elif len(found) > 1:
                res.update({"ok": False, "error": "vise QC kanala (nista nije obrisano): " + ", ".join("#" + c.name for c in found)})
            else:
                name = found[0].name
                await found[0].delete(reason=f"chatter otisao: {ime}")
                res.update({"ok": True, "channel": name})
        except discord.Forbidden:
            res.update({"ok": False, "error": "bot nema pravo (Manage Channels)"})
        except Exception as e:
            print("[QCLEAVE] fail:", ime, e, flush=True)
            res.update({"ok": False, "error": f"{type(e).__name__}"})
        # Bogy: chatter koji je otisao se izbacuje sa servera (posle kanala, da bi se kanali nasli po njegovoj permisiji)
        if data.get("kick"):
            try:
                member = await ensure_member(guild, int(p.get("discord_id")))
                if not member:
                    res.update({"kick_ok": True, "kick_note": "nije na serveru"})
                else:
                    await member.kick(reason=f"chatter otisao: {ime}")
                    res.update({"kick_ok": True})
            except discord.Forbidden:
                res.update({"kick_ok": False, "kick_error": "bot nema pravo (Kick Members) ili osoba ima visu rolu"})
            except Exception as e:
                print("[QCLEAVE] kick fail:", ime, e, flush=True)
                res.update({"kick_ok": False, "kick_error": f"{type(e).__name__}"})
        results.append(res)
    return web.json_response({"ok": True, "results": results})


async def handle_qc_ack(request):
    """POST /qc_inbox/ack {token, ids:[...]} → prebačeni reporti se brišu (ID poruke se pamti da se ne pošalje ponovo)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    ids = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if not ids:
        return web.json_response({"ok": False, "error": "no ids"}, status=400)

    def _ack():
        conn = _db()
        marks = ",".join("?" * len(ids))
        now = _local_now().isoformat()
        for r in conn.execute(f"SELECT message_id FROM qc_inbox WHERE id IN ({marks})", ids).fetchall():
            conn.execute("INSERT OR IGNORE INTO qc_sent (message_id, sent_at) VALUES (?, ?)", (r["message_id"], now))
        cur = conn.execute(f"DELETE FROM qc_inbox WHERE id IN ({marks})", ids)
        conn.commit()
        n = cur.rowcount
        conn.close()
        return n

    n = await asyncio.to_thread(_ack)
    return web.json_response({"ok": True, "acked": n})


_qc_db_init()


# ========== /reqfeature → Notion "Feature requests" ==========
FEATURE_PARENT_PAGE_ID = os.getenv("FEATURE_PARENT_PAGE_ID", "3f6476bd-965e-8095-a4be-e5096f708abb")
FEATURE_DB_TITLE = "Feature requests"
FEATURE_TEAMS = [f"t{i}" for i in range(1, 12)] + ["ct"]
FEATURE_STATUSES = ["Request queue", "Requested"]
FEATURE_DEFAULT_STATUS = "Request queue"
_feature_schema_ok = False


def _feat_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def _feat_find_existing_db():
    """Traži već napravljenu bazu u parent stranici (da se ne pravi duplikat)."""
    cursor = None
    while True:
        url = f"https://api.notion.com/v1/blocks/{FEATURE_PARENT_PAGE_ID}/children?page_size=100"
        if cursor:
            url += f"&start_cursor={cursor}"
        r = requests.get(url, headers=_feat_headers(), timeout=30)
        r.raise_for_status()
        data = r.json()
        for b in data.get("results", []):
            if b.get("type") == "child_database" and (b.get("child_database") or {}).get("title") == FEATURE_DB_TITLE:
                return b["id"]
        if data.get("has_more") and data.get("next_cursor"):
            cursor = data["next_cursor"]
        else:
            return None


def ensure_feature_db():
    """Vrati ID Notion baze; napravi je ako ne postoji. Vraća (db_id, greška)."""
    if not NOTION_TOKEN:
        return None, "NOTION_TOKEN nije podešen."
    db_id = get_state("feature_db_id")
    if db_id:
        _feature_migrate_schema(db_id)
        return db_id, None
    try:
        db_id = _feat_find_existing_db()
        if not db_id:
            payload = {
                "parent": {"type": "page_id", "page_id": FEATURE_PARENT_PAGE_ID},
                "title": [{"type": "text", "text": {"content": FEATURE_DB_TITLE}}],
                "properties": {
                    "Feature": {"title": {}},
                    "Opis": {"rich_text": {}},
                    "Chatter": {"rich_text": {}},
                    "Team": {"select": {"options": [{"name": t} for t in FEATURE_TEAMS]}},
                    "Datum": {"date": {}},
                    "Status": {"select": {"options": [{"name": s} for s in FEATURE_STATUSES]}},
                    "Slika": {"files": {}},
                },
            }
            r = requests.post("https://api.notion.com/v1/databases", headers=_feat_headers(), json=payload, timeout=30)
            if r.status_code >= 400:
                return None, f"Notion {r.status_code}: {r.text[:300]}"
            db_id = r.json()["id"]
            print(f"[FEATURE] napravljena Notion baza {db_id}", flush=True)
    except Exception as e:
        return None, f"Notion greška: {e}"
    set_state("feature_db_id", db_id)
    _feature_migrate_schema(db_id)
    return db_id, None


def _feature_migrate_schema(db_id):
    """Jednom po startu: Status opcije Request queue/Requested, ukloni staru kolonu Discord ID."""
    global _feature_schema_ok
    if _feature_schema_ok:
        return
    for props in (
        {"Discord ID": None},
        {"Slika": {"files": {}}},
        {"Status": {"select": {"options": [{"name": s} for s in FEATURE_STATUSES]}}},
    ):
        try:
            r = requests.patch(
                f"https://api.notion.com/v1/databases/{db_id}",
                headers=_feat_headers(), json={"properties": props}, timeout=30,
            )
            if r.status_code >= 400:
                print(f"[FEATURE] schema update ({list(props)[0]}): {r.status_code} {r.text[:200]}", flush=True)
        except Exception as e:
            print(f"[FEATURE] schema update fail: {e}", flush=True)
    _feature_schema_ok = True


_FEAT_STOP = {"the", "and", "for", "that", "with", "this", "kad", "kada", "koji", "koja", "koje",
              "bude", "biti", "neka", "moze", "mozes", "treba", "bi", "da", "se", "na", "za", "od",
              "je", "su", "sto", "kako", "ili", "ali", "ako", "jos", "vise", "nam", "mi", "nas"}


def _feat_words(text):
    import unicodedata
    t = unicodedata.normalize("NFKD", (text or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).replace("đ", "dj")
    return {w for w in re.findall(r"[a-z0-9]+", t) if len(w) >= 3 and w not in _FEAT_STOP}


def _feat_similar(a, b):
    import difflib
    wa, wb = _feat_words(a), _feat_words(b)
    if not wa or not wb:
        return 0.0
    jac = len(wa & wb) / len(wa | wb)
    cover = len(wa & wb) / min(len(wa), len(wb))
    ratio = difflib.SequenceMatcher(None, " ".join(sorted(wa)), " ".join(sorted(wb))).ratio()
    return max(jac, ratio * 0.9, cover * 0.85 if min(len(wa), len(wb)) >= 3 else 0)


def find_requested_feature(db_id, text, threshold=0.6):
    """Vrati naslov već 'Requested' feature-a koji liči na novi predlog, ili None."""
    payload = {"page_size": 100, "filter": {"property": "Status", "select": {"equals": "Requested"}}}
    best, best_score = None, 0.0
    while True:
        r = requests.post(f"https://api.notion.com/v1/databases/{db_id}/query",
                          headers=_feat_headers(), json=payload, timeout=30)
        if r.status_code >= 400:
            return None
        data = r.json()
        for page in data.get("results", []):
            props = page.get("properties", {})
            title = "".join(t.get("plain_text", "") for t in props.get("Feature", {}).get("title", []))
            opis = "".join(t.get("plain_text", "") for t in props.get("Opis", {}).get("rich_text", []))
            score = max(_feat_similar(text, opis or title), _feat_similar(text, title))
            if score > best_score:
                best, best_score = (title or opis[:80]), score
        if data.get("has_more") and data.get("next_cursor"):
            payload["start_cursor"] = data["next_cursor"]
        else:
            break
    return best if best_score >= threshold else None


FEATURE_MAX_IMAGE = 5 * 1024 * 1024


def _feat_upload_image(data, filename, content_type):
    """Notion File Upload API (single part, ≤5MB). Vraća file_upload id ili None."""
    try:
        r = requests.post(
            "https://api.notion.com/v1/file_uploads",
            headers=_feat_headers(),
            json={"filename": filename, "content_type": content_type},
            timeout=30,
        )
        if r.status_code >= 400:
            print(f"[FEATURE] file_upload create: {r.status_code} {r.text[:200]}", flush=True)
            return None
        up_id = r.json()["id"]
        h = {"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": "2022-06-28"}
        r = requests.post(
            f"https://api.notion.com/v1/file_uploads/{up_id}/send",
            headers=h,
            files={"file": (filename, data, content_type)},
            timeout=60,
        )
        if r.status_code >= 400:
            print(f"[FEATURE] file_upload send: {r.status_code} {r.text[:200]}", flush=True)
            return None
        return up_id
    except Exception as e:
        print(f"[FEATURE] file_upload fail: {e}", flush=True)
        return None


FEATURE_SHEET_URL = os.getenv(
    "FEATURE_SHEET_URL",
    "https://script.google.com/macros/s/AKfycby7wttog07dXZ6zsszYvt3Fq_oCT5SXM3X76vX6ln8pgQGZn-g8yV2lTm-CUBIXw24G-A/exec",
)
FEATURE_SHEET_SECRET = os.getenv("FEATURE_SHEET_SECRET", "ACkpXmZNkUEJcNLPtsYWSqI5FebPhRHC")


def _feat_send_sheet(chatter, team, text, image=None):
    """Best-effort kopija u Google Sheet (tab po danu, slika u Drive). Greška ne blokira Notion."""
    if not FEATURE_SHEET_URL:
        return
    import base64
    payload = {
        "secret": FEATURE_SHEET_SECRET,
        "chatter": chatter,
        "team": team,
        "feature": text,
        "status": FEATURE_DEFAULT_STATUS,
    }
    if image and image[0]:
        payload["image_b64"] = base64.b64encode(image[0]).decode()
        payload["image_name"] = image[1]
        payload["image_type"] = image[2]
    try:
        r = requests.post(FEATURE_SHEET_URL, json=payload, timeout=60)
        ok = False
        try:
            ok = bool(r.json().get("ok"))
        except Exception:
            pass
        if not ok:
            print(f"[FEATURE] sheet: HTTP {r.status_code} {r.text[:200]}", flush=True)
    except Exception as e:
        print(f"[FEATURE] sheet fail: {e}", flush=True)


def create_feature_request(chatter, user_id, team, text, image=None):
    db_id, err = ensure_feature_db()
    if err:
        return False, err
    try:
        dup = find_requested_feature(db_id, text)
    except Exception as e:
        print(f"[FEATURE] dup check fail: {e}", flush=True)
        dup = None
    if dup:
        return "dup", dup
    _feat_send_sheet(chatter, team, text, image)
    title = " ".join(text.split())
    if len(title) > 80:
        title = title[:77] + "..."
    props = {
        "Feature": {"title": [{"text": {"content": title}}]},
        "Opis": {"rich_text": [{"text": {"content": text[:1900]}}]},
        "Chatter": {"rich_text": [{"text": {"content": chatter[:200]}}]},
        "Team": {"select": {"name": team}},
        "Datum": {"date": {"start": _local_now().date().isoformat()}},
        "Status": {"select": {"name": FEATURE_DEFAULT_STATUS}},
    }
    children = []
    if image:
        data, filename, ctype, url = image
        up_id = _feat_upload_image(data, filename, ctype)
        if up_id:
            props["Slika"] = {"files": [{"type": "file_upload", "file_upload": {"id": up_id}, "name": filename[:100]}]}
            children.append({"object": "block", "type": "image", "image": {"type": "file_upload", "file_upload": {"id": up_id}}})
        elif url:
            # rezerva: Discord link (može da istekne posle nekog vremena)
            props["Slika"] = {"files": [{"type": "external", "external": {"url": url}, "name": filename[:100]}]}
    body = {"parent": {"database_id": db_id}, "properties": props}
    if children:
        body["children"] = children
    try:
        r = requests.post(
            "https://api.notion.com/v1/pages",
            headers=_feat_headers(),
            json=body,
            timeout=30,
        )
    except Exception as e:
        return False, f"Notion greška: {e}"
    if r.status_code == 404:
        # baza obrisana/premeštena → zaboravi ID, sledeći put napravi novu
        set_state("feature_db_id", "")
        return False, "Notion baza nije nađena — pokušaj ponovo za minut."
    if r.status_code >= 400:
        return False, f"Notion {r.status_code}: {r.text[:300]}"
    return True, None


class FeatureModal(Modal, title="Predlog za novi feature"):
    def __init__(self, team, image=None):
        super().__init__(timeout=None)
        self.team = team
        self.image = image
        self.feature = TextInput(
            label="Šta bi voleo/la da dodamo ili promenimo?",
            style=TextStyle.paragraph,
            placeholder="Opiši ideju što jasnije (šta, zašto, kako bi pomoglo)...",
            required=True,
            min_length=10,
            max_length=1000,
        )
        self.add_item(self.feature)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        chatter = f"{interaction.user.display_name} (@{interaction.user.name})"
        img = None
        if self.image is not None:
            try:
                img = (await self.image.read(), self.image.filename, self.image.content_type or "image/png", self.image.url)
            except Exception as e:
                print(f"[FEATURE] attachment read fail: {e}", flush=True)
                img = (b"", self.image.filename, self.image.content_type or "image/png", self.image.url)
        ok, err = await asyncio.to_thread(
            create_feature_request, chatter, interaction.user.id, self.team, self.feature.value.strip(), img
        )
        if ok == "dup":
            await interaction.followup.send(
                f"ℹ️ Ovaj feature je **već zatražen**: „{err}”.\nHvala na feedbacku — već radimo na tome!",
                ephemeral=True,
            )
        elif ok:
            await interaction.followup.send("✅ Hvala! Predlog je prijavljen.", ephemeral=True)
        else:
            print(f"[FEATURE] fail: {err}", flush=True)
            await interaction.followup.send(f"❌ Predlog nije sačuvan: {err}", ephemeral=True)


@tree.command(name="reqfeature", description="Predloži novi feature / poboljšanje", guild=GUILD_OBJ)
@app_commands.describe(team="Tvoj tim", slika="Slika / screenshot (opciono, max 5MB)")
@app_commands.choices(team=[app_commands.Choice(name=t.upper(), value=t) for t in FEATURE_TEAMS])
async def reqfeature(interaction: discord.Interaction, team: str, slika: discord.Attachment = None):
    if slika is not None:
        if not (slika.content_type or "").startswith("image/"):
            return await interaction.response.send_message("❌ Prilog mora biti slika (png, jpg, gif, webp).", ephemeral=True)
        if slika.size > FEATURE_MAX_IMAGE:
            return await interaction.response.send_message("❌ Slika je veća od 5MB — smanji je pa probaj ponovo.", ephemeral=True)
    await interaction.response.send_modal(FeatureModal(team, slika))


# ========== slobodni off dani — #day-off-team-N, ponedeljak i četvrtak u 12h ==========
DAYOFF_WEEKLY_DAYS = (0, 3)  # ponedeljak, četvrtak
DAYOFF_WEEKLY_HOUR = 12
DAYOFF_WEEKLY_PING_ROLE_ID = 1410962215770656768  # tag na kraju nedeljnog podsetnika (LV chatter)
DAYOFF_CHANNEL_RE = re.compile(r"^day-?off-team-?\d+$")
SHIFT_ORDER = [("graveyard", "GRAVEYARD"), ("afternoon", "AFTERNOON"), ("main", "MAIN")]


def build_free_days_text(today):
    """Slobodni off dani po smeni: od sutra do kraja nedelje (nedelja)."""
    days_left = 6 - today.weekday()
    if days_left < 1:
        days_left = 7
    days = [today + timedelta(days=i) for i in range(1, days_left + 1)]
    first_off = today + timedelta(days=2)  # /off radi od prekosutra
    lines = [
        f"📅 **Slobodni day off dani — {days[0].strftime('%d.%m.')} – {days[-1].strftime('%d.%m.%Y')}**",
        "",
    ]
    for code, label in SHIFT_ORDER:
        taken = taken_dates_for_shift(code)
        free = [d for d in days if d not in taken]
        if free:
            parts = []
            for d in free:
                tag = f"{SR_WEEKDAYS[d.weekday()]} {d.strftime('%d.%m.')}"
                if d < first_off:
                    tag += " (samo /reqoff)"
                parts.append(tag)
            lines.append(f"**{label}:** " + ", ".join(parts))
        else:
            lines.append(f"**{label}:** nema slobodnih dana")
    lines += ["", "Rezervacija: `/off` (od prekosutra) ili `/reqoff` u tiketu (i za sutra).", "", f"<@&{DAYOFF_WEEKLY_PING_ROLE_ID}>"]
    return "\n".join(lines)


DAYOFF_WEEKLY_ENABLED = False  # zamenjeno dnevnim obaveštenjem u tikete (dayoff_daily_ticket_loop)

# ========== slobodno mesto za off SUTRA — svaki dan u 14h, u tikete članova te smene ==========
DAYOFF_DAILY_HOUR = 14
DAYOFF_DAILY_DEADLINE = {"main": "19:00", "afternoon": "21:00", "graveyard": None}  # do kada javljaju (danas)


async def _dayoff_send_shift(guild, code, label, tomorrow, manual_by=None):
    """Pošalji 'slobodno mesto za off' u tikete svih članova smene. Vraća (poslato, bez_tiketa)."""
    t_iso = tomorrow.isoformat()
    t_txt = f"{SR_WEEKDAYS[tomorrow.weekday()]} {tomorrow.strftime('%d.%m.%Y')}"
    role = guild.get_role(SHIFT_ROLES.get(code, 0))
    members = [m for m in (role.members if role else []) if not m.bot]
    dl = DAYOFF_DAILY_DEADLINE.get(code)
    today = _local_now().date()
    if tomorrow == today + timedelta(days=1):
        dl_txt = f"Javi **danas do {dl}**" if dl else "Javi **što pre**"
    else:
        dl_txt = "Javi **što pre**"
    # kada poruka ističe → bot je briše (rok danas u dl, inače na početku tog dana)
    if dl and tomorrow == today + timedelta(days=1):
        hh, mm_ = map(int, dl.split(":"))
        delete_at = datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm_)
    else:
        delete_at = datetime.combine(tomorrow, datetime.min.time())
    sent, missing = 0, []
    for m in members:
        if any(e.get("user_id") == m.id and e.get("date") == t_iso for e in off_days):
            continue
        ch = find_ticket_channel(guild, m.id)
        if not ch:
            missing.append(m.display_name)
            continue
        try:
            sent_msg = await ch.send(
                f"🟢 {m.mention} — **{'sutra' if tomorrow == today + timedelta(days=1) else 'za'} ({t_txt}) ima slobodno mesto za off u {label} smeni.**\n"
                f"{dl_txt} — pokreni `/reqoff` ovde u tiketu i izaberi taj datum (prvi koji pošalje ima prednost).",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            sent += 1
            try:
                c_ = _db()
                c_.execute("CREATE TABLE IF NOT EXISTS dayoff_msgs (channel_id INTEGER, msg_id INTEGER, delete_at TEXT)")
                c_.execute("INSERT INTO dayoff_msgs (channel_id, msg_id, delete_at) VALUES (?,?,?)",
                           (ch.id, sent_msg.id, delete_at.isoformat()))
                c_.commit()
                c_.close()
            except Exception as e:
                print(f"[DAYOFF-DAILY] save msg fail: {e}", flush=True)
        except Exception as e:
            print(f"[DAYOFF-DAILY] {ch.name} fail: {e}", flush=True)
        await asyncio.sleep(0.4)
    print(f"[DAYOFF-DAILY] {label} {t_iso}{' (ručno: ' + str(manual_by) + ')' if manual_by else ''}: poslato {sent}, bez tiketa {missing}", flush=True)
    return sent, missing


@tasks.loop(minutes=1)
async def dayoff_daily_ticket_loop():
    now = _local_now()
    if now.hour != DAYOFF_DAILY_HOUR:
        return
    key = f"dayoff_daily_{now.date().isoformat()}"
    if get_state(key):
        return
    set_state(key, "1")
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return
    tomorrow = now.date() + timedelta(days=1)
    for code, label in SHIFT_ORDER:
        if get_state(f"dayoff_manual_{code}_{tomorrow.isoformat()}"):
            print(f"[DAYOFF-DAILY] {label} {tomorrow} — već poslato ručno (/offnotify), preskačem", flush=True)
            continue
        if tomorrow in taken_dates_for_shift(code):
            print(f"[DAYOFF-DAILY] {label} {tomorrow} zauzeto — ne šaljem", flush=True)
            continue
        await _dayoff_send_shift(guild, code, label, tomorrow)


@tree.command(name="offnotify", description="Manager: odmah pošalji 'slobodno mesto za off' u tikete jedne smene", guild=GUILD_OBJ)
@app_commands.describe(smena="Kojoj smeni šalješ", datum="Za koji dan (prazno = sutra)")
@app_commands.choices(smena=[
    app_commands.Choice(name="GRAVEYARD", value="graveyard"),
    app_commands.Choice(name="AFTERNOON", value="afternoon"),
    app_commands.Choice(name="MAIN", value="main"),
])
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
@need_off_manager()
async def offnotify(interaction: discord.Interaction, smena: app_commands.Choice[str], datum: str = ""):
    d = parse_date_str(datum) if (datum or "").strip() else (_local_now().date() + timedelta(days=1))
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    code, label = smena.value, smena.name
    set_state(f"dayoff_manual_{code}_{d.isoformat()}", str(interaction.user.id))  # automatska u 14h se preskače
    warn = " ⚠️ (taj dan je već pun po pravilu — poslato svejedno)" if d in taken_dates_for_shift(code) else ""
    sent, missing = await _dayoff_send_shift(interaction.guild, code, label, d, manual_by=interaction.user.display_name)
    await interaction.followup.send(
        f"✅ Poslato u {sent} tiketa ({label}, {d.strftime('%d.%m.%Y')}){warn}. Automatska poruka u 14h za taj dan i smenu se neće slati."
        + (f"\nBez tiketa: {', '.join(missing)}" if missing else ""),
        ephemeral=True,
    )


@tasks.loop(minutes=1)
async def dayoff_msg_cleanup_loop():
    """Briše poruke 'slobodno mesto za off' kad prođe rok (npr. 21:00 za after)."""
    now = _local_now().replace(tzinfo=None)
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS dayoff_msgs (channel_id INTEGER, msg_id INTEGER, delete_at TEXT)")
    rows = conn.execute("SELECT rowid, channel_id, msg_id FROM dayoff_msgs WHERE delete_at<=?", (now.isoformat(),)).fetchall()
    conn.close()
    for r in rows:
        try:
            ch = bot.get_channel(int(r["channel_id"]))
            if ch:
                await ch.get_partial_message(int(r["msg_id"])).delete()
        except Exception:
            pass
        c_ = _db()
        c_.execute("DELETE FROM dayoff_msgs WHERE rowid=?", (r["rowid"],))
        c_.commit()
        c_.close()
        await asyncio.sleep(0.3)


@dayoff_msg_cleanup_loop.before_loop
async def _before_dayoff_cleanup():
    await bot.wait_until_ready()


@dayoff_daily_ticket_loop.before_loop
async def _before_dayoff_daily():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def dayoff_weekly_loop():
    now = _local_now()
    if not DAYOFF_WEEKLY_ENABLED:
        return
    if now.weekday() not in DAYOFF_WEEKLY_DAYS or now.hour != DAYOFF_WEEKLY_HOUR:
        return
    key = f"dayoff_weekly_{now.date().isoformat()}"
    if get_state(key):
        return
    set_state(key, "1")
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return
    text = build_free_days_text(now.date())
    sent = 0
    for ch in guild.text_channels:
        if DAYOFF_CHANNEL_RE.match(ch.name.lower()):
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
                sent += 1
            except Exception as e:
                print(f"[DAYOFF-WEEKLY] {ch.name} fail: {e}", flush=True)
    print(f"[DAYOFF-WEEKLY] poslato u {sent} kanala", flush=True)


@dayoff_weekly_loop.before_loop
async def _before_dayoff_weekly():
    await bot.wait_until_ready()


CHELP_TEXT = (
    "📖 **LV HANDLER — chatter komande**\n\n"
    "⏱ **CLOCK IN / OUT** (Telegram)\n"
    "`!ci` — clock in za smenu\n"
    "`!co` — clock out; odrađeno vreme se dodaje na ukupno\n"
    "`!username <ime>` — ime koje bot prikazuje za tebe\n"
    "`!team t1 … t13 / ct` — postavi svoj tim\n"
    "`!check ime1, ime2, ...` — ko je od navedenih clockinovan\n\n"
    "👩 **MODELI** (Telegram)\n"
    "`!info <model>` — info o modelu iz Notiona (notes, calls, customs, traffic, MM, jezik)\n"
    "`!custom` — kompletna pravila i format za custom request\n"
    "`!issue` — prazna forma za AI chatbot issue (kopiraj, popuni, pošalji)\n\n"
    "💬 **DISCORD KOMANDE**\n"
    "`/off` — rezerviši slobodan dan (izaberi datum iz menija)\n"
    "`/reqoff` — upit za day off i kad je dan zauzet (samo u tiketu, menadžer odobrava)\n"
    "`/reqcover` — upit za cover do 4h za kašnjenje ili raniji odlazak (samo u tiketu, menadžer odobrava)\n"
    "`/multioff` — više uzastopnih off dana; ako je neki zauzet, šalješ zahtev menadžeru\n"
    "`/shiftchange` — zamena smene sa kolegom za jedan dan (samo u tiketu, menadžer odobrava)\n"
    "`/shiftswap` — promena SVOJE smene za jedan dan, bez kolege (samo u tiketu, odobrava supervisor/manager)\n"
    "`/reassign` — samo za zaostale reassignove iz novembra (za nove datume više ne radi)\n"
    "`/tipreassign` — prijava reassign TIPA, isto kao /reassign (samo u reassign kanalima)\n"
    "`/farm` — forma za farm unos\n"
    "`/test` — pokreće test (45 min, radi se odmah)\n"
    "`/chelp` — ova lista (Telegram: `!chelp`)"
)


@tree.command(name="chelp", description="Lista svih chatter komandi (isto kao !chelp na Telegramu)", guild=GUILD_OBJ)
async def chelp_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(CHELP_TEXT, ephemeral=True)


# ---------- on_ready ----------
@bot.event
async def on_ready():
    try:
        if GUILD_OBJ:
            cmds = await tree.sync(guild=GUILD_OBJ)
            print(f"synced {len(cmds)} slash komandi na server {GUILD_ID}")
        else:
            cmds = await tree.sync()
            print(f"synced {len(cmds)} globalnih slash komandi")
        print(f"✅ logged in as {bot.user}")
        if not off_day_reminder_loop.is_running():
            off_day_reminder_loop.start()
            print("✅ Off day reminder task pokrenut")
        if not farm_reminder_loop.is_running():
            farm_reminder_loop.start()
            print("✅ Farm reminder task pokrenut")
        if not off_confirm_reminder_loop.is_running():
            off_confirm_reminder_loop.start()
            print("✅ Off confirm reminder task pokrenut")
        if not cover_reminder_loop.is_running():
            cover_reminder_loop.start()
            print("✅ Cover reminder task pokrenut")
        if not test_timer_loop.is_running():
            test_timer_loop.start()
        if not dayoff_weekly_loop.is_running():
            dayoff_weekly_loop.start()
        if not dayoff_daily_ticket_loop.is_running():
            dayoff_daily_ticket_loop.start()
        if not dayoff_msg_cleanup_loop.is_running():
            dayoff_msg_cleanup_loop.start()
        if not vuk_away_loop.is_running():
            vuk_away_loop.start()
        if not cover_ask_loop.is_running():
            cover_ask_loop.start()
        if not qc_compliance_loop.is_running():
            qc_compliance_loop.start()
            print("✅ Test timer task pokrenut")
        guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
        if guild:
            await seed_off_days(guild)
        load_reassign_msg_ids()
    except Exception as e:
        print("sync fail:", e)


# ---------- global error logging ----------
@bot.event
async def on_error(event_method, *args, **kwargs):
    import traceback
    print(f"[ERROR] event={event_method}")
    traceback.print_exc()


@tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    import traceback
    print(f"[ERROR] command={interaction.command.name if interaction.command else '?'}")
    traceback.print_exc()


# ---------- RUN ----------
async def _setup_hook():
    # bridge (HTTP port) se diže PRE Discord logina, da Render odmah vidi port
    # i da /as i /announcement vrate jasnu grešku (503) umesto 502 dok bot nije spreman
    await start_bridge_server()
    # persistentna dugmad za /test (rade i posle restarta)
    bot.add_view(TestDoneView())
    bot.add_view(TestReviewView())
    bot.add_view(ReqDecisionView())
    bot.add_view(VukAwayView())
    bot.add_view(CoverAskView())
    bot.add_view(ShiftPickView())
    bot.add_view(TeamPickView())
    bot.add_view(TicketAnswerFullView())

bot.setup_hook = _setup_hook
bot.run(TOKEN)
# main.py — lv-clean
# Role/channel management + ticket sistem + farm/ratio/qc + !mm AI/FU + off days
import os
import io
import re
import json
import sqlite3
import time
import asyncio
import random
import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ui import Modal, TextInput
from discord import TextStyle
from dotenv import load_dotenv
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from openai import OpenAI
from aiohttp import web
import requests
from collections import defaultdict

# --- env first ---
load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")
USE_AI_FU = os.getenv("USE_AI_FU", "false").lower() in ("1", "true", "yes", "on")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
# bridge (telegram -> discord)
BRIDGE_TOKEN = os.getenv("BRIDGE_TOKEN", "")
BRIDGE_PORT = int(os.getenv("PORT", os.getenv("BRIDGE_PORT", "8080")))
AS_CHECK_CHANNEL_ID = os.getenv("AS_CHECK_CHANNEL_ID", "")
# notion (za /reassign dropdown modela)
NOTION_TOKEN = os.getenv("NOTION_TOKEN", "")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID", "a397b3af-356c-4024-8229-2e81ffc11654")
# build client only after env is loaded
client = OpenAI(api_key=OPENAI_API_KEY) if (USE_AI_FU and OPENAI_API_KEY) else None
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN nije setovan u .env")
# ---------- TUNABLES ----------
SLEEP_BETWEEN_CALLS = 0.35
CHUNK_SIZE = 24
RETRIES = 5
RETRY_BASE_SLEEP = 0.8
PROGRESS_EVERY_N = 5

# QC statistika za /qcurrent
qc_history = defaultdict(list)   # (year, month, user_id) -> list of {'date': day, 'count': num_chattera}

# ---------- BOT ----------
INTENTS = discord.Intents.default()
INTENTS.members = True
INTENTS.message_content = True  # za !mm detekciju
bot = commands.Bot(command_prefix="!", intents=INTENTS)
tree = bot.tree
GUILD_OBJ = discord.Object(id=int(GUILD_ID)) if GUILD_ID else None
# ==== OFF DAYS ====
OFF_DAY_CHANNEL_ID = 1539560126061478049
OFF_CANCEL_ROLE_ID = 1410958063824801802
off_cancel_requests = {}  # cancel_msg_id -> {"off_message_id": int, "user_id": int}
OFF_DAYS_FILE = "off_days.json"   # legacy (migrira se jednom u bazu)
OFF_DAYS_DB = os.getenv("OFF_DAYS_DB", "off_days.db")

SHIFT_ROLES = {
    "afternoon": 1410962344124612710,
    "graveyard": 1410962300554313870,
    "main": 1410962407454675047,
}

# raspored kanala po smeni (koristi /cic)
SCHEDULE_CHANNEL = {
    "grave": 1364850505234518067,
    "after": 1364850574205648967,
    "main": 1364850795215982634,
}

SR_WEEKDAYS = ["ponedeljak", "utorak", "sreda", "četvrtak", "petak", "subota", "nedelja"]

# kome se taguje podsetnik za off dan
REMINDER_TARGET_USER_ID = 923657835164889119

off_days = []


def _db():
    parent = os.path.dirname(OFF_DAYS_DB)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(OFF_DAYS_DB)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS off_days (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            date TEXT NOT NULL,
            shift TEXT,
            message_id INTEGER,
            confirmed INTEGER DEFAULT 0,
            group_id TEXT,
            channel_id INTEGER,
            UNIQUE(user_id, date)
        )
        """
    )
    try:
        conn.execute("ALTER TABLE off_days ADD COLUMN channel_id INTEGER")
    except sqlite3.OperationalError:
        pass
    for col in ["approved_by INTEGER", "needs_cover INTEGER DEFAULT 0", "cover_reminder_due TEXT"]:
        try:
            conn.execute(f"ALTER TABLE off_days ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reassigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model TEXT,
            date TEXT,
            chatter TEXT,
            fans TEXT,
            created_at TEXT,
            done INTEGER DEFAULT 0,
            channel_id INTEGER,
            user_id INTEGER,
            ticket_msg_id INTEGER,
            overview_msg_id INTEGER
        )
        """
    )
    for col in ["done INTEGER DEFAULT 0", "channel_id INTEGER", "user_id INTEGER", "ticket_msg_id INTEGER", "overview_msg_id INTEGER", "kind TEXT DEFAULT 'sale'"]:
        try:
            conn.execute(f"ALTER TABLE reassigns ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    conn.commit()
    conn.close()


def migrate_from_json():
    if not os.path.exists(OFF_DAYS_FILE):
        return
    try:
        with open(OFF_DAYS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            data = []
    except Exception as e:
        print("[DB] čitanje off_days.json nije uspelo:", e)
        return
    conn = _db()
    inserted = 0
    for e in data:
        if not e.get("date"):
            continue
        try:
            cur = conn.execute(
                "INSERT OR IGNORE INTO off_days (user_id, username, date, shift, message_id, confirmed, group_id) VALUES (?,?,?,?,?,?,?)",
                (
                    e.get("user_id"),
                    e.get("username"),
                    e.get("date"),
                    e.get("shift"),
                    e.get("message_id"),
                    1 if e.get("confirmed") else 0,
                    None,
                ),
            )
            if cur.rowcount:
                inserted += 1
        except Exception:
            continue
    conn.commit()
    conn.close()
    try:
        os.rename(OFF_DAYS_FILE, OFF_DAYS_FILE + ".migrated")
    except Exception:
        pass
    if inserted:
        print(f"[DB] migrirano {inserted} off dana iz off_days.json u bazu")


def clear_reassigns_once():
    """Jednokratno: označi sve postojeće reassignove kao done."""
    conn = _db()
    row = conn.execute("SELECT value FROM state WHERE key='reassigns_cleared_2026_09'").fetchone()
    if row:
        conn.close()
        return
    cur = conn.execute("UPDATE reassigns SET done=1 WHERE done=0")
    conn.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('reassigns_cleared_2026_09', '1')")
    conn.commit()
    conn.close()
    print(f"[DB] reassign cleanup: {cur.rowcount} označeno kao done")


def load_off_days():
    global off_days
    init_db()
    migrate_from_json()
    clear_reassigns_once()
    conn = _db()
    rows = conn.execute(
        "SELECT user_id, username, date, shift, message_id, confirmed, group_id, channel_id, approved_by, needs_cover, cover_reminder_due FROM off_days ORDER BY date"
    ).fetchall()
    conn.close()
    off_days = [
        {
            "user_id": r["user_id"],
            "username": r["username"],
            "date": r["date"],
            "shift": r["shift"],
            "message_id": r["message_id"],
            "confirmed": bool(r["confirmed"]),
            "group_id": r["group_id"],
            "channel_id": r["channel_id"],
            "approved_by": r["approved_by"],
            "needs_cover": r["needs_cover"] or 0,
            "cover_reminder_due": r["cover_reminder_due"],
        }
        for r in rows
    ]


def save_off_days():
    conn = _db()
    conn.execute("DELETE FROM off_days")
    for e in off_days:
        conn.execute(
            "INSERT INTO off_days (user_id, username, date, shift, message_id, confirmed, group_id, channel_id, approved_by, needs_cover, cover_reminder_due) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                e.get("user_id"),
                e.get("username"),
                e.get("date"),
                e.get("shift"),
                e.get("message_id"),
                1 if e.get("confirmed") else 0,
                e.get("group_id"),
                e.get("channel_id"),
                e.get("approved_by"),
                1 if e.get("needs_cover") else 0,
                e.get("cover_reminder_due"),
            ),
        )
    conn.commit()
    conn.close()


def get_state(key):
    conn = _db()
    row = conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
    conn.close()
    return row["value"] if row else None


def set_state(key, value):
    conn = _db()
    conn.execute(
        "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)", (key, value)
    )
    conn.commit()
    conn.close()


def get_user_shift(member):
    found = [name for name, rid in SHIFT_ROLES.items() if any(r.id == rid for r in member.roles)]
    if len(found) == 1:
        return found[0]
    if len(found) == 0:
        return None
    return "multiple"


# Praznici: neograničen broj ljudi može biti off (dan se nikad ne vodi kao "zauzet")
HOLIDAY_DATES = {"2026-12-31", "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04", "2027-01-07"}
HOLIDAY_COUNT_IN_LIMIT = True    # praznični off SE RAČUNA u MAX_OFF_PER_MONTH (4)
HOLIDAY_EXCLUSIVE = [("2027-01-01", "2027-01-07")]  # ista osoba ne može oba


def holiday_conflict(user_id, new_isos):
    """Vrati poruku greške ako bi osoba imala oba datuma iz nekog HOLIDAY_EXCLUSIVE para."""
    have = {e.get("date") for e in off_days if e.get("user_id") == user_id} | set(new_isos)
    for a, b in HOLIDAY_EXCLUSIVE:
        if a in have and b in have:
            fa = datetime.strptime(a, "%Y-%m-%d").strftime("%d.%m.")
            fb = datetime.strptime(b, "%Y-%m-%d").strftime("%d.%m.")
            return f"❌ Ne možeš uzeti off i {fa} i {fb} — za praznike možeš samo jedan od ta dva dana."
    return None


MAX_OFF_PER_SHIFT_DAY = 2  # koliko ljudi iz iste smene sme biti off istog dana


def taken_dates_for_shift(shift):
    """Dan je 'zauzet' tek kad je već MAX_OFF_PER_SHIFT_DAY različitih ljudi iz te smene off."""
    out = set()
    if shift == "staff":
        return out  # staff off ne blokiraju ni chatterski ni međusobni dani
    today = _local_now().date()
    per_day = {}
    for e in off_days:
        if e.get("shift") == shift and e.get("date") not in HOLIDAY_DATES:
            try:
                d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                if d >= today:
                    per_day.setdefault(d, set()).add(e.get("user_id"))
            except Exception:
                pass
    for d, users in per_day.items():
        if len(users) >= MAX_OFF_PER_SHIFT_DAY:
            out.add(d)
    return out


MAX_OFF_PER_MONTH = 4


def count_month_off_days(user_id, month=None):
    """Broj off dana korisnika u datom mesecu (YYYY-MM); podrazumevano tekući mesec."""
    month = month or _local_now().strftime("%Y-%m")
    return len(month_off_dates(user_id, month))


def month_off_dates(user_id, month):
    """Jedinstveni off datumi korisnika u mesecu (duplikati se ne broje dvaput)."""
    return sorted({
        e.get("date") for e in off_days
        if e.get("user_id") == user_id and (e.get("date") or "").startswith(month)
        and (HOLIDAY_COUNT_IN_LIMIT or e.get("date") not in HOLIDAY_DATES)
    })


def build_date_range():
    today = _local_now().date()
    start = today + timedelta(days=2)  # prvi dostupan dan = prekosutra
    return [start + timedelta(days=i) for i in range(60)]  # narednih 60 dana


load_off_days()

# ==== anti-spam za AI pozive ====
AI_BLOCKED_UNTIL = None


def ai_available():
    return (AI_BLOCKED_UNTIL is None) or (datetime.utcnow() >= AI_BLOCKED_UNTIL)


def backoff_ai(minutes=30):
    global AI_BLOCKED_UNTIL
    AI_BLOCKED_UNTIL = datetime.utcnow() + timedelta(minutes=minutes)


async def safe_generate_fus(mm_line: str, channel_id: int) -> list[str]:
    """Proba AI, ako ne moze ili nema AI, pada na offline, bez rate limita."""
    # ako nema AI ili smo u backoff stanju → offline
    if (not USE_AI_FU) or (not client) or (not ai_available()):
        fus = await generate_fus_offline(mm_line)
        print(f"[AI_FU] offline only, got {len(fus)} fus")
        return fus
    try:
        fus = await generate_fus(mm_line)
        if fus:
            print(f"[AI_FU] ai ok, got {len(fus)} fus")
            return fus
        print("[AI_FU] ai returned empty, using offline fallback")
        return await generate_fus_offline(mm_line)
    except Exception as e:
        text = str(e).lower()
        if "insufficient_quota" in text or "error code: 429" in text or "quota" in text:
            backoff_ai(60)
            print("[AI_FU] quota hit, switching to offline for 60 minutes")
        else:
            print("[AI_FU] fail, offline fallback:", e)
        return await generate_fus_offline(mm_line)


async def generate_fus_offline(mm_line: str) -> list[str]:
    txt = await gen_fu_offline(mm_line)
    lines = [ln for ln in txt.splitlines() if ln.strip().startswith("fu")]
    return lines[:4]





def _local_now():
    """Tačno vreme za Beograd (automatski CET/CEST)"""
    return datetime.now(ZoneInfo("Europe/Belgrade"))









async def sort_team_categories(guild):
    categories = guild.categories
    non_team = [c for c in categories if not c.name.upper().startswith("TEAM ")]
    team = [c for c in categories if c.name.upper().startswith("TEAM ")]
    team_sorted = sorted(team, key=lambda c: c.name.lower())
    start_pos = max(c.position for c in non_team)
    pos = start_pos + 1
    for cat in team_sorted:
        await cat.edit(position=pos)
        pos += 1
        await asyncio.sleep(0.35)
    print("TEAM categories sorted")



# ====== AI/FU HELPERI ======
def _sanitize_mm_text(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[\U00010000-\U0010ffff]", "", s)  # skini emojije (van BMP)
    s = s.replace("—", " ").replace("-", " ")  # zabrana crtica i duge crte
    s = re.sub(r"\s+", " ", s)
    return s


async def gen_fu_offline(question: str) -> str:
    q = _sanitize_mm_text(question)
    if any(k in q for k in ["bath", "shower", "tub"]):
        fu1 = "fu1: you like it hot or just steamy"
        fu2 = "fu2: i’ll sit on the edge and make the water useless"
        fu3 = "fu3: which part do you soap first when i step in"
    elif any(k in q for k in ["bed", "couch", "sofa", "ride"]):
        fu1 = "fu1: on your lap or on my face"
        fu2 = "fu2: i bounce till your legs shake"
        fu3 = "fu3: how long till you beg me to slow down"
    elif any(k in q for k in ["minute", "last", "control", "tease"]):
        fu1 = "fu1: bite or kiss first"
        fu2 = "fu2: i keep you on the edge till you whine"
        fu3 = "fu3: where do you lose control the fastest"
    else:
        banks = [
            (
                "fu1: taster or toucher",
                "fu2: i’ll keep it just out of reach till you ask nice",
                "fu3: where do you want me first",
            ),
            (
                "fu1: slow or rough tonight",
                "fu2: i set the pace you just try to keep up",
                "fu3: what safe word are you not going to use",
            ),
            (
                "fu1: hands behind your back or on my hips",
                "fu2: i make you work for every inch",
                "fu3: what do you want me to say when you break",
            ),
        ]
        fu1, fu2, fu3 = random.choice(banks)
    return f"!mma\n{q}\n\n{fu1}\n{fu2}\n{fu3}"


AI_FU_SYSTEM = (
    "from now on you write engaging follow ups.\n"
    "format and rules:\n"
    "!mma\n"
    "<short simple question already written by the user>\n\n"
    "you never write the question yourself.\n"
    "you only write follow ups for an existing !mma line.\n\n"
    "critical logic:\n"
    "- before writing follow ups you must silently infer the most likely fan reply to the !mma question.\n"
    "- the inferred reply is never shown.\n"
    "- do not answer the !mma question.\n"
    "- do not react directly to the !mma question.\n"
    "- always assume the fan has already replied.\n"
    "- fu1 must react to the inferred fan reply.\n"
    "- for vague questions assume the fan replied with curiosity confusion surprise or a request for clarification.\n"
    "- write follow ups that work for the most likely category of replies rather than one exact reply.\n\n"
    "fu1: response to the inferred fan reply. statement only. no question.\n"
    "fu1.5: open ended question related to fu1.\n"
    "fu2: statement that deepens the conversation.\n"
    "fu2.5: open ended question related to fu2.\n"
    "fu3: final engaging statement.\n"
    "fu3.5: one more open ended question.\n\n"
    "hard style rules:\n"
    "- everything must be in lowercase.\n"
    "- no bold no emojis.\n"
    "- no commas no dashes. only periods and spaces.\n"
    "- vary structure and wording every time.\n"
    "- never repeat lines.\n"
    "- fu1.5 fu2.5 and fu3.5 cannot be answered with yes or no.\n"
    "- never use the phrase either way.\n"
    "- never start with soft intros like ever wondered or what if.\n\n"
    "output rules:\n"
    "- output only fu lines.\n"
    "- never output !mma.\n"
    "- never output the question.\n"
    "- output only lines starting with: fu1: fu1.5: fu2: fu2.5: fu3: fu3.5:\n"
)


def _fu_prompt(mm_line: str) -> str:
    return (
        "user mm line:\n"
        f"!mma {mm_line}\n\n"
        "generate fus for this mm.\n"
        "follow all system rules.\n"
        "do not rewrite the question.\n"
        "do not add anything except fu1 fu1.5 fu2 fu2.5 fu3 fu3.5 lines.\n"
    )


async def generate_fus(mm_line: str) -> list[str]:
    if not client:
        return []
    prompt = _fu_prompt(mm_line)
    # OpenAI python lib je sync; izvrši u thread-u da ne blokira event loop
    def _call():
        rsp = client.chat.completions.create(
            model=OPENAI_MODEL,
            messages=[
                {"role": "system", "content": AI_FU_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0.9,
            max_tokens=120,
        )
        return rsp.choices[0].message.content.strip()

    text = await asyncio.to_thread(_call)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    labeled, i = [], 1
    for ln in lines:
        if ":" in ln[:8].lower():
            labeled.append(ln)
        else:
            key = (
                "fu1:"
                if i == 1
                else ("fu1.5:" if i == 2 else ("fu2:" if i == 3 else "fu2.5:"))
            )
            labeled.append(f"{key} {ln.lower()}")
        i += 1
    return labeled[:4]


# ---------- ROLE LOOKUP ----------
def norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", (s or "").upper())


def parse_roles_from_text(guild: discord.Guild, text: str) -> list[discord.Role]:
    ids = re.findall(r"<@&(\d+)>", text or "")
    return [guild.get_role(int(x)) for x in ids if guild.get_role(int(x))]


def parse_user_ids(text: str) -> list[int]:
    return [int(x) for x in re.findall(r"<@!?(\d+)>", text or "")]


async def ensure_member(guild: discord.Guild, user_id: int):
    m = guild.get_member(user_id)
    if m:
        return m
    try:
        return await guild.fetch_member(user_id)
    except:
        return None


def member_from_token(guild: discord.Guild, token: str):
    ids = parse_user_ids(token)
    if ids:
        return guild.get_member(ids[0]) or None
    cleaned = token.replace("@", "").strip()
    if not cleaned:
        return None
    for m in guild.members:
        if m.display_name.lower() == cleaned.lower() or (
            m.name and m.name.lower() == cleaned.lower()
        ):
            return m
    target = norm(cleaned)
    for m in guild.members:
        if norm(m.display_name) == target or norm(m.name) == target:
            return m
    return None


def can_touch_role(bot_member: discord.Member, role: discord.Role) -> bool:
    if role is None:
        return False
    if role.is_default():
        return False
    if role.managed:
        return False
    return bot_member.guild_permissions.manage_roles and bot_member.top_role > role


def why_blocked(bot_member: discord.Member, role: discord.Role):
    r = []
    if role.is_default():
        r.append("everyone")
    if role.managed:
        r.append("managed")
    if not bot_member.guild_permissions.manage_roles:
        r.append("no Manage Roles")
    if bot_member.top_role <= role:
        r.append("bot below role")
    return r or ["ok"]


# ==================== PERMISSION CHECKS ====================
SUPER_ROLE_ID = 1410962105749995591  # supervisor — sme sve što i admin/manager


def _is_super(member):
    return any(r.id == SUPER_ROLE_ID for r in getattr(member, "roles", []))


def need_manage_roles():
    def predicate(interaction: discord.Interaction):
        gp = interaction.user.guild_permissions
        if gp.manage_roles or gp.administrator or _is_super(interaction.user):
            return True
        raise app_commands.CheckFailure("treba ti Manage Roles.")

    return app_commands.check(predicate)


def need_off_manager():
    async def predicate(interaction: discord.Interaction):
        if any(r.id == OFF_CANCEL_ROLE_ID for r in interaction.user.roles) or _is_super(interaction.user):
            return True
        await interaction.response.send_message("Samo manager rola može ovo.", ephemeral=True)
        return False

    return app_commands.check(predicate)


def need_manage_channels():
    async def predicate(interaction: discord.Interaction):
        if not (interaction.user.guild_permissions.manage_channels or _is_super(interaction.user)):
            await interaction.response.send_message(
                "Nemaš Manage Channels permisiju.", ephemeral=True
            )
            return False
        return True

    return app_commands.check(predicate)




async def safe_add_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
):
    added = []
    for i in range(0, len(roles), CHUNK_SIZE):
        chunk = roles[i : i + CHUNK_SIZE]
        for attempt in range(1, RETRIES + 1):
            try:
                if chunk:
                    await member.add_roles(*chunk, reason=reason)
                    added.extend(chunk)
                await asyncio.sleep(SLEEP_BETWEEN_CALLS)
                break
            except discord.Forbidden:
                raise
            except Exception:
                if attempt >= RETRIES:
                    raise
                await asyncio.sleep(RETRY_BASE_SLEEP * attempt)
    return added


async def safe_remove_roles(
    member: discord.Member, roles: list[discord.Role], reason: str
):
    removed = []
    for i in range(0, len(roles), CHUNK_SIZE):
        chunk = roles[i : i + CHUNK_SIZE]
        for attempt in range(1, RETRIES + 1):
            try:
                if chunk:
                    await member.remove_roles(*chunk, reason=reason)
                    removed.extend(chunk)
                await asyncio.sleep(SLEEP_BETWEEN_CALLS)
                break
            except discord.Forbidden:
                raise
            except Exception:
                if attempt >= RETRIES:
                    raise
                await asyncio.sleep(RETRY_BASE_SLEEP * attempt)
    return removed


@tree.command(description="dodeli više rola jednom useru", guild=GUILD_OBJ)
@need_manage_roles()
async def assign(interaction: discord.Interaction, user: discord.Member, roles: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    role_objs = parse_roles_from_text(guild, roles)
    if not role_objs:
        return await interaction.followup.send(
            "pinguj role: @Role1 @Role2", ephemeral=True
        )
    ok = [r for r in role_objs if can_touch_role(bot_member, r)]
    bad = [r for r in role_objs if r not in ok]
    try:
        added = await safe_add_roles(user, ok, reason=f"by {interaction.user}")
        msg = [
            f"dodato {user.display_name}: {', '.join(r.name for r in added) or 'ništa'}"
        ]
        for r in bad:
            msg.append(f"preskočeno {r.name}: {' / '.join(why_blocked(bot_member, r))}")
        await interaction.followup.send(
            "```\n" + "\n".join(msg) + "\n```", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"fail: {e}", ephemeral=True)

# ========== /d - Brisanje trenutnog kanala (bez potvrde) ==========
@tree.command(
    name="d",
    description="Briše trenutni kanal u kojem se komanda koristi",
    guild=GUILD_OBJ
)
@need_manage_channels()
async def delete_channel(interaction: discord.Interaction):
    channel = interaction.channel

    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message("❌ Ova komanda radi samo u tekstualnim kanalima.", ephemeral=True)
        return

    channel_name = channel.name

    try:
        # Prvo odgovori, pa onda obriši
        await interaction.response.send_message(
            f"🗑 Brišem kanal `{channel_name}`...",
            ephemeral=True
        )
        await asyncio.sleep(0.8)  # malo vremena da se poruka pošalje
        await channel.delete(reason=f"/d by {interaction.user}")
    except discord.Forbidden:
        await interaction.followup.send("❌ Nemam dozvolu da obrišem ovaj kanal.", ephemeral=True)
    except Exception as e:
        try:
            await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)
        except:
            pass

# ========== /dcat - BRISANJE KANALA + KATEGORIJE ==========
@tree.command(
    name="dcat",
    description="Briše trenutni kanal + celu kategoriju u kojoj se nalazi (OPREZNO!)",
    guild=GUILD_OBJ
)
@need_manage_channels()  # ili @need_admin() ako imaš tu dekorator
async def dcat(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    channel = interaction.channel
    if not channel:
        await interaction.followup.send("❌ Nije moguće dohvatiti kanal.", ephemeral=True)
        return

    category = channel.category
    if not category:
        await interaction.followup.send("❌ Ovaj kanal nije u kategoriji.", ephemeral=True)
        return

    channel_name = channel.name
    category_name = category.name
    channel_count = len(category.channels)

    try:
        # Prvo šaljemo potvrdu
        await interaction.followup.send(
            f"🗑 **Brišem kanal** `{channel_name}`\n"
            f"📁 **I kategoriju** `{category_name}` (ima {channel_count} kanala)\n\n"
            f"**Ovo se ne može vratiti!** Potvrdi sa `da` ako si siguran.",
            ephemeral=True
        )

        # Čekamo potvrdu od korisnika (30 sekundi)
        def check(msg):
            return msg.author == interaction.user and msg.channel == interaction.channel and msg.content.lower() in ["da", "yes", "ok"]

        try:
            msg = await bot.wait_for('message', check=check, timeout=30.0)
        except asyncio.TimeoutError:
            await interaction.followup.send("⏰ Vreme je isteklo. Ništa nije obrisano.", ephemeral=True)
            return

        # Brisanje
        await channel.delete(reason=f"dcat by {interaction.user}")
        await asyncio.sleep(1)  # malo pauze

        await category.delete(reason=f"dcat by {interaction.user}")

        await interaction.followup.send(
            f"✅ **Uspešno obrisano!**\n"
            f"Kanal: `{channel_name}`\n"
            f"Kategorija: `{category_name}`",
            ephemeral=True
        )

    except discord.Forbidden:
        await interaction.followup.send("❌ Nemam dozvolu da brišem kanale/kategorije.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)

@tree.command(description="skini konkretne role sa usera", guild=GUILD_OBJ)
@need_manage_roles()
async def deassign(interaction: discord.Interaction, user: discord.Member, roles: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    role_objs = parse_roles_from_text(guild, roles)
    if not role_objs:
        return await interaction.followup.send(
            "pinguj role: @Role1 @Role2", ephemeral=True
        )
    ok = [r for r in role_objs if can_touch_role(bot_member, r)]
    bad = [r for r in role_objs if r not in ok]
    try:
        removed = await safe_remove_roles(user, ok, reason=f"by {interaction.user}")
        msg = [
            f"skinuto {user.display_name}: {', '.join(r.name for r in removed) or 'ništa'}"
        ]
        for r in bad:
            msg.append(f"preskočeno {r.name}: {' / '.join(why_blocked(bot_member, r))}")
        await interaction.followup.send(
            "```\n" + "\n".join(msg) + "\n```", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"fail: {e}", ephemeral=True)


@tree.command(description="skini sve role koje bot sme (jedan user)", guild=GUILD_OBJ)
@need_manage_roles()
async def clean(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    removable = [r for r in user.roles if can_touch_role(bot_member, r)]
    blocked = [r for r in user.roles if r not in removable and not r.is_default()]
    if not removable:
        return await interaction.followup.send(
            f"nema šta da skidam sa {user.display_name}", ephemeral=True
        )
    removed = await safe_remove_roles(user, removable, reason=f"by {interaction.user}")
    msg = [
        f"obrisano {user.display_name}: {', '.join(r.name for r in removed) or 'ništa'}"
    ]
    if blocked:
        msg.append("preskočeno:")
        for r in blocked:
            msg.append(f"- {r.name}: {' / '.join(why_blocked(bot_member, r))}")
    await interaction.followup.send("```\n" + "\n".join(msg) + "\n```", ephemeral=True)

# ========== /migrateprefix - Zamena TEAM → > prefix ==========
@tree.command(
    name="migrateprefix",
    description="Jednokratno: menja sve TEAM role u > prefix",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def migrate_prefix(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    bot_member = guild.me

    # Pronalazimo sve TEAM role
    team_roles = [
        r for r in guild.roles 
        if r.name.upper().startswith("TEAM ") 
        and r < bot_member.top_role 
        and not r.managed
    ]

    if not team_roles:
        return await interaction.followup.send("❌ Nisam pronašao nijednu TEAM rolu.", ephemeral=True)

    await interaction.followup.send(
        f"🔄 Počinjem migraciju **{len(team_roles)}** rola...\n"
        "Ovo može potrajati. Ne zatvaraj Discord.",
        ephemeral=True
    )

    success = 0
    errors = []

    for role in team_roles:
        try:
            old_name = role.name
            new_name = ">" + old_name[5:].strip()  # TEAM XXX → >XXX

            if new_name == old_name:
                continue

            await role.edit(name=new_name, reason=f"Migrate prefix by {interaction.user}")
            success += 1
            print(f"✅ {old_name} → {new_name}")
            await asyncio.sleep(1.2)  # da ne bi rate limit

        except discord.Forbidden:
            errors.append(f"❌ Nema permisiju za: {role.name}")
        except Exception as e:
            errors.append(f"❌ Greška kod {role.name}: {e}")

    # Završni izveštaj
    embed = discord.Embed(
        title="✅ Migracija prefixa završena",
        color=0x00ff88
    )
    embed.add_field(name="Uspešno promenjeno", value=f"{success}/{len(team_roles)} rola", inline=False)

    if errors:
        embed.add_field(name="Greške", value="\n".join(errors[:15]), inline=False)  # max 15 grešaka

    embed.set_footer(text=f"Izvršio: {interaction.user}")

    await interaction.followup.send(embed=embed)

@tree.command(
    name="a", description="batch assign: @u1 @r1 @r2 ; @u2 @r3 ...", guild=GUILD_OBJ
)
@need_manage_roles()
async def a_batch(interaction: discord.Interaction, payload: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    text = payload.replace(";", " ")
    tokens = re.findall(r"<@!?(\d+)>|<@&(\d+)>", text)
    batches, current_uid, current_roles = [], None, []
    for uid, rid in tokens:
        if uid:
            if current_uid and current_roles:
                batches.append((current_uid, current_roles))
                current_roles = []
            current_uid = int(uid)
        else:
            role = guild.get_role(int(rid))
            if current_uid:
                current_roles.append(role)
    if current_uid and current_roles:
        batches.append((current_uid, current_roles))
    if not batches:
        return await interaction.followup.send(
            "nisam našao user+role kombinacije", ephemeral=True
        )
    lines = []
    for idx, (uid, roles) in enumerate(batches, start=1):
        member = await ensure_member(guild, uid)
        if not member:
            lines.append(f"[{idx}] user nije nađen")
            continue
        ok = [r for r in roles if can_touch_role(bot_member, r)]
        try:
            added = await safe_add_roles(
                member, ok, reason=f"batch by {interaction.user}"
            )
            lines.append(
                f"[{idx}] {member.display_name} dodato: {', '.join(r.name for r in added) or 'ništa'}"
            )
        except Exception as e:
            lines.append(f"[{idx}] {member.display_name} FAIL: {e}")
        if idx % PROGRESS_EVERY_N == 0:
            await interaction.followup.send(
                f"napredak: {idx}/{len(batches)} gotovih…", ephemeral=True
            )
    msg = "rezime:\n" + "\n".join(lines)
    for i in range(0, len(msg), 1800):
        await interaction.followup.send(f"```\n{msg[i:i+1800]}\n```", ephemeral=True)


@tree.command(
    name="cleanmulti",
    description="clean više usera; zadrži navedene role (keep)",
    guild=GUILD_OBJ,
)
@need_manage_roles()
async def clean_multi(interaction: discord.Interaction, users: str, keep: str = ""):
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    bot_member = guild.me
    user_ids = parse_user_ids(users)
    keep_roles = parse_roles_from_text(guild, keep or "")
    keep_ids = {r.id for r in keep_roles}
    if not user_ids:
        return await interaction.followup.send("nisi tagovao korisnike", ephemeral=True)
    lines = []
    for idx, uid in enumerate(user_ids, start=1):
        member = await ensure_member(guild, uid)
        if not member:
            lines.append(f"[{idx}] user nije nađen")
            continue
        removable = [
            r
            for r in member.roles
            if can_touch_role(bot_member, r) and r.id not in keep_ids
        ]
        blocked = [
            r
            for r in member.roles
            if (r.id in keep_ids)
            or (not can_touch_role(bot_member, r) and not r.is_default())
        ]
        try:
            removed = await safe_remove_roles(
                member, removable, reason=f"cleanmulti by {interaction.user}"
            )
            ok_names = ", ".join(r.name for r in removed) if removed else "ništa"
            if blocked:
                why = "; ".join(
                    f"{r.name} [{' / '.join(['KEEP'] if r.id in keep_ids else why_blocked(bot_member, r))}]"
                    for r in blocked
                    if r
                )
                lines.append(
                    f"[{idx}] {member.display_name} obrisano: {ok_names} preskočeno: {why}"
                )
            else:
                lines.append(f"[{idx}] {member.display_name} obrisano: {ok_names}")
        except Exception as e:
            lines.append(f"[{idx}] {member.display_name} FAIL: {e}")
        if idx % PROGRESS_EVERY_N == 0:
            await interaction.followup.send(
                f"napredak: {idx}/{len(user_ids)} gotovih…", ephemeral=True
            )
    msg = "rezime /cleanmulti:\n" + "\n".join(lines)
    for i in range(0, len(msg), 1800):
        await interaction.followup.send(f"```\n{msg[i:i+1800]}\n```", ephemeral=True)


# ---------- /farm (modal forma) ----------
# Maksimalan broj podsetnika sa tagom (off day potvrda i farm potvrda)
MAX_TAG_REMINDERS = 6
FARM_REMINDER_TIMES = [3600, 7200, 10800, 14400, 18000, 21600][:MAX_TAG_REMINDERS]  # 1h..6h
farm_reminders = {}  # message_id -> {"user_id", "channel_id", "created_at", "sent":[b,b,b], "done": bool}


class FarmModal(Modal, title="Farm unos"):
    def __init__(self, opener: discord.Member):
        super().__init__(timeout=None)
        self.opener = opener
        self.amount = TextInput(
            label="Iznos", placeholder="npr. 25 ili $25", required=True, max_length=32
        )
        self.model_name = TextInput(
            label="Ime modela",
            placeholder="npr. cami / haley / ...",
            required=True,
            max_length=100,
        )
        self.fan_username = TextInput(
            label="Username fana",
            placeholder="npr. @fan123 ili fan#0001",
            required=True,
            max_length=100,
        )
        self.more_details = TextInput(
            label="Više detalja",
            style=TextStyle.paragraph,
            placeholder="optionalno: linkovi, napomena…",
            required=False,
            max_length=1000,
        )
        self.add_item(self.amount)
        self.add_item(self.model_name)
        self.add_item(self.fan_username)
        self.add_item(self.more_details)

    async def on_submit(self, interaction: discord.Interaction):
        farm_roles = " ".join(
            f"<@&{rid}>" for rid in [1410958063824801802, 1410962105749995591, 1474070997274464379]
        )
        lines = [
            f"**Novi farm unos** (by {self.opener.mention}):",
            f"- Iznos: `{self.amount.value.strip()}`",
            f"- Model: `{self.model_name.value.strip()}`",
            f"- Fan: `{self.fan_username.value.strip()}`",
        ]
        extra = self.more_details.value.strip() if self.more_details.value else ""
        if extra:
            lines.append(f"- Detalji: {extra}")

        # 1) forma (bez pitanja)
        await interaction.response.send_message("\n".join(lines))
        msg = await interaction.original_response()
        try:
            await msg.add_reaction("✅")
            await msg.add_reaction("🚫")
        except:
            pass

        # 2) pitanje + tag onog ko je poslao + ✅ react + reminder tracking
        try:
            q_msg = await interaction.channel.send(
                f"**Pitanje:** da li je fan dodat na odgovarajuće liste i da li su ažurirane beleške o istom?\n{self.opener.mention}"
            )
            await q_msg.add_reaction("✅")
            farm_reminders[q_msg.id] = {
                "user_id": self.opener.id,
                "channel_id": interaction.channel.id,
                "created_at": time.time(),
                "sent": [False] * len(FARM_REMINDER_TIMES),
                "done": False,
            }
        except Exception as e:
            print("[FARM] question send fail:", e)

        # 3) zasebna poruka sa tagom rola
        try:
            await interaction.channel.send(farm_roles)
        except Exception as e:
            print("[FARM] role ping fail:", e)


@tree.command(name="farm", description="Otvori formu za farm unos", guild=GUILD_OBJ)
async def farm(interaction: discord.Interaction):
    await interaction.response.send_modal(FarmModal(opener=interaction.user))


# ========== QC - JEDNOSTAVNA VERZIJA SA ČUVANJEM PODATAKA ==========
@tree.command(name="dailyqc", description="Pošalji Daily QC listu chattera", guild=GUILD_OBJ)
async def qc(interaction: discord.Interaction):
    await interaction.response.send_message(
        "**Daily QC - Unos chattera**\n\n"
        "Pošalji listu chattera (jedno ime po liniji):",
        ephemeral=True
    )

    def check(m):
        return m.author.id == interaction.user.id and m.channel.id == interaction.channel.id

    try:
        msg = await bot.wait_for('message', check=check, timeout=300)
        
        chatters = [line.strip() for line in msg.content.strip().split("\n") if line.strip()]
        
        if not chatters:
            return await interaction.followup.send("❌ Nisi uneo nijednog chattera.", ephemeral=True)

        now = datetime.now()

        # === ČUVANJE ZA /QCURRENT ===
        month_key = (now.year, now.month, interaction.user.id)
        qc_history[month_key].append({
            'date': now.day,
            'count': len(chatters),
            'timestamp': now
        })

        # Broj QC-a ovog meseca
        monthly_count = len(qc_history[month_key])

        # Pravljenje reporta
        report = f"**qc broj {monthly_count} ovog meseca**\n"
        report += f"**Datum i vreme:** {now.strftime('%d.%m.%Y %H:%M')}\n"
        report += f"**Broj chattera:** {len(chatters)}\n"
        report += f"**Popunio:** {interaction.user.mention}\n\n"
        report += "**Chatteri:**\n"
        
        for i, chatter in enumerate(chatters, 1):
            report += f"{i}. {chatter}\n"

        qc_channel = interaction.guild.get_channel(1493996105380266114)
        if qc_channel:
            await qc_channel.send(report)
            await qc_channel.send(
                f"<@{923657835164889119}> <@{886983698321391667}> "
                f"**Daily QC je poslat (broj {monthly_count} ovog meseca).**"
            )

        await interaction.followup.send(
            f"✅ QC uspešno poslat (ovo je tvoj **{monthly_count}.** QC ovog meseca).", 
            ephemeral=True
        )

    except asyncio.TimeoutError:
        await interaction.followup.send("Vreme za unos liste je isteklo.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)



# ========== /qc — QC REPORT (editor: svaka sekcija posebno, napred/nazad, slike po sekciji) ==========
QC_FOOTER = "NAKON SVAKOG POSLATOG QC REPORTA NEOPHODNO JE DA REAGUJES NA PORUKU I DA DAS SVOJ FEEDBACK NA POSLAT QC REPORT"
QC_SECTIONS = [
    ("mms", "MMS:"),
    ("mmppv", "MMPPVS:"),
    ("bads", "BADs"),
    ("goods", "GOODs"),
    ("fixed", "ISPRAVLJENO OD PROSLOG QC-A:"),
    ("repeat", "PONAVLJA SE:"),
    ("concl", "ZAKLJUCAK"),
]
QC_LABELS = dict(QC_SECTIONS)
_qc_drafts = {}  # user_id -> {chatter, datum, text{}, imgs{}, editor}


async def qc_date_autocomplete(interaction: discord.Interaction, current: str):
    today = _local_now().date()
    out = []
    for i in range(0, 8):
        d = today - timedelta(days=i)
        lab = "DANAS" if i == 0 else ("JUČE" if i == 1 else SR_WEEKDAYS[d.weekday()])
        out.append(app_commands.Choice(name=f"{d.strftime('%d.%m.%Y')} — {lab}", value=d.strftime("%d.%m.%Y")))
    return out


def _qc_render(d):
    lines = [f"📝 **QC ZA: {d['chatter']} {d['datum']}**", "Klikni sekciju da je upišeš ili izmeniš (možeš da se vraćaš koliko hoćeš).", ""]
    for key, label in QC_SECTIONS:
        val = (d["text"].get(key) or "").strip()
        n = len(d["imgs"].get(key, []))
        mark = "✅" if val or n else "⬜"
        prev = (val[:70] + "…") if len(val) > 70 else val
        lines.append(f"{mark} **{label}** {('📎' + str(n)) if n else ''} {('— ' + prev) if prev else ''}")
    lines += ["", "📎 Slike: samo ih pošalji u ovaj kanal (Add photo → izaberi iz foldera, može više odjednom) — bot ih sam ubacuje u BADs i briše tvoju poruku."]
    return "\n".join(lines)


async def _qc_refresh(d):
    try:
        await d["editor"].edit_original_response(content=_qc_render(d), view=QCEditorView(d["uid"]))
    except Exception:
        pass


class QCSectionModal(discord.ui.Modal):
    def __init__(self, uid, key):
        super().__init__(title=QC_LABELS[key][:45], timeout=1800)
        self.uid, self.key = uid, key
        cur = _qc_drafts.get(uid, {}).get("text", {}).get(key, "")
        self.field = discord.ui.TextInput(
            label=QC_LABELS[key][:45], style=discord.TextStyle.paragraph, required=False,
            max_length=3500, default=cur or None,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        d = _qc_drafts.get(self.uid)
        if not d:
            return await interaction.response.send_message("❌ Draft je istekao — pokreni /qc ponovo.", ephemeral=True)
        d["text"][self.key] = self.field.value
        await interaction.response.edit_message(content=_qc_render(d), view=QCEditorView(self.uid))


class _QCSecButton(discord.ui.Button):
    def __init__(self, uid, key, row):
        super().__init__(label=QC_LABELS[key].rstrip(":")[:30], style=discord.ButtonStyle.secondary, row=row)
        self.uid, self.key = uid, key

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.uid:
            return await interaction.response.send_message("❌ Nije tvoj QC.", ephemeral=True)
        await interaction.response.send_modal(QCSectionModal(self.uid, self.key))


QC_IMG_SECTION = "bads"


async def qc_capture_images(message):
    """Dok je /qc otvoren: svaka slika koju autor pošalje u isti kanal ide u BADs (poruka se briše)."""
    d = _qc_drafts.get(message.author.id)
    if not d or not message.attachments or message.channel.id != d.get("channel_id"):
        return False
    got = 0
    for att in message.attachments:
        if (att.content_type or "").startswith("image") or att.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            try:
                d["imgs"].setdefault(QC_IMG_SECTION, []).append((att.filename, await att.read()))
                got += 1
            except Exception as e:
                print("[QC] img read fail:", e, flush=True)
    if not got:
        return False
    try:
        await message.delete()
    except Exception:
        pass
    await _qc_refresh(d)
    return True


class QCEditorView(discord.ui.View):
    def __init__(self, uid):
        super().__init__(timeout=3600)
        self.uid = uid
        for i, (key, _) in enumerate(QC_SECTIONS):
            self.add_item(_QCSecButton(uid, key, row=0 if i < 4 else 1))

    def _mine(self, interaction):
        return interaction.user.id == self.uid and self.uid in _qc_drafts

    @discord.ui.button(label="Obriši slike", emoji="🗑", style=discord.ButtonStyle.secondary, row=2)
    async def clear_imgs(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._mine(interaction):
            return await interaction.response.send_message("❌ Nema aktivnog QC-a.", ephemeral=True)
        d = _qc_drafts[self.uid]
        d["imgs"] = {}
        await interaction.response.edit_message(content=_qc_render(d), view=QCEditorView(self.uid))

    @discord.ui.button(label="Pošalji", emoji="✅", style=discord.ButtonStyle.success, row=2)
    async def send(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._mine(interaction):
            return await interaction.response.send_message("❌ Nema aktivnog QC-a.", ephemeral=True)
        d = _qc_drafts[self.uid]
        if not (d["text"].get("concl") or "").strip():
            return await interaction.response.send_message("❌ Popuni ZAKLJUCAK pre slanja.", ephemeral=True)
        _qc_drafts.pop(self.uid, None)
        await interaction.response.edit_message(content="✅ QC report poslat.", view=None)
        import io
        ch = interaction.channel
        buf = f"QC ZA: {d['chatter']} {d['datum']}\n\n"

        async def flush(text):
            for i in range(0, len(text), 1900):
                part = text[i:i + 1900]
                if part.strip():
                    await ch.send(part, allowed_mentions=discord.AllowedMentions.none())

        for key, label in QC_SECTIONS:
            buf += f"{label}\n\n{(d['text'].get(key) or '').strip() or '-'}\n\n"
            imgs = d["imgs"].get(key) or []
            if imgs:
                await flush(buf)
                buf = ""
                for j in range(0, len(imgs), 10):
                    files = [discord.File(io.BytesIO(b), filename=fn) for fn, b in imgs[j:j + 10]]
                    await ch.send(files=files)
        buf += QC_FOOTER
        await flush(buf)
        try:
            await asyncio.to_thread(qc_log_insert, self.uid, d['chatter'], d['datum'], ch.id, getattr(ch, 'name', ''))
        except Exception as e:
            print('[QC] log fail:', e, flush=True)

    @discord.ui.button(label="Otkaži", emoji="❌", style=discord.ButtonStyle.danger, row=2)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.uid:
            return await interaction.response.send_message("❌ Nije tvoj QC.", ephemeral=True)
        _qc_drafts.pop(self.uid, None)
        await interaction.response.edit_message(content="❌ QC otkazan.", view=None)


# ========== QC COMPLIANCE: svaki radni dan bar jedan /qc report (bilo koji kanal) ==========
QC_PEOPLE = {
    424921277212393472: "ticket-rema",
    # 410482844469821470: "ticket-razor",   # od 04.12.2026 ne radi QC
    # 198739070665359361: "ticket-ikachu",  # od 04.12.2026 ne radi QC
}
QC_MIN_PER_DAY = 1
QC_CHECK_HOUR = 10  # u 10h proverava prethodni dan (Beograd)
QC_TRACK_FROM = "2026-11-23"  # brojanje kreće od ovog dana (pre toga nije bilo loga)
QC_DAY_CUTOFF_H = 3  # radni dan traje do 03:00 sledećeg dana (after smena se završava u 02:00)


def _qc_log_db():
    conn = _db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qc_log (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, chatter TEXT, "
        "report_date TEXT, sent_day TEXT, sent_at TEXT, channel_id INTEGER, channel_name TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS qc_miss (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, day TEXT, "
        "kind TEXT, n_in_month INTEGER, created_at TEXT, UNIQUE(user_id, day))"
    )
    return conn


def qc_log_insert(user_id, chatter, report_date, channel_id, channel_name):
    now = _local_now()
    conn = _qc_log_db()
    conn.execute(
        "INSERT INTO qc_log (user_id, chatter, report_date, sent_day, sent_at, channel_id, channel_name) VALUES (?,?,?,?,?,?,?)",
        (user_id, chatter, report_date, now.date().isoformat(), now.isoformat(), channel_id, channel_name),
    )
    conn.commit()
    conn.close()


def _qc_count(user_id, day_iso):
    """Broj /qc reporta tog QC-a za radni dan day_iso (od 03:00 tog dana do 03:00 sledećeg), u BILO KOM kanalu."""
    start = datetime.strptime(day_iso, "%Y-%m-%d") + timedelta(hours=QC_DAY_CUTOFF_H)
    end = start + timedelta(days=1)
    conn = _qc_log_db()
    rows = conn.execute("SELECT sent_at FROM qc_log WHERE user_id=? AND sent_day IN (?, ?)",
                        (user_id, day_iso, end.date().isoformat())).fetchall()
    conn.close()
    n = 0
    for r in rows:
        try:
            t = datetime.fromisoformat(r["sent_at"]).replace(tzinfo=None)
        except Exception:
            continue
        if start <= t < end:
            n += 1
    return n


async def qc_recheck_misses():
    """Jednokratno posle izmene pravila: povuci opomene/penale za dane koji po novom pravilu imaju report."""
    if get_state("qc_recheck_v2") == "done":
        return
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    conn = _qc_log_db()
    misses = conn.execute("SELECT id, user_id, day, kind FROM qc_miss").fetchall()
    conn.close()
    for m in misses:
        cnt = await asyncio.to_thread(_qc_count, m["user_id"], m["day"])
        if cnt < QC_MIN_PER_DAY:
            continue
        c2 = _qc_log_db()
        c2.execute("DELETE FROM qc_miss WHERE id=?", (m["id"],))
        c2.commit()
        c2.close()
        ch = _qc_ticket(guild, m["user_id"])
        d_txt = datetime.strptime(m["day"], "%Y-%m-%d").strftime("%d.%m.%Y")
        if ch:
            try:
                await ch.send(f"✅ <@{m['user_id']}> — {m['kind']} za **{d_txt}** je **povučen/a**. "
                              f"Report se sada računa u bilo kom kanalu, a radni dan traje do {QC_DAY_CUTOFF_H}:00 sledećeg dana.",
                              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception as e:
                print("[QC] recheck send fail:", e, flush=True)
        print(f"[QC] recheck: povučen {m['kind']} {m['user_id']} {m['day']}", flush=True)
    set_state("qc_recheck_v2", "done")


def _qc_is_off(user_id, day_iso):
    return any(e.get("user_id") == user_id and e.get("date") == day_iso for e in off_days)


def _qc_ticket(guild, user_id):
    want = QC_PEOPLE.get(user_id, "").lower()
    return discord.utils.find(lambda c: c.name.lower() == want, guild.text_channels) if guild else None


@tasks.loop(minutes=5)
async def qc_compliance_loop():
    now = _local_now()
    try:
        await qc_recheck_misses()
    except Exception as e:
        print("[QC] recheck fail:", e, flush=True)
    if now.hour < QC_CHECK_HOUR:
        return
    day = (now.date() - timedelta(days=1)).isoformat()
    if day < QC_TRACK_FROM:
        return
    if get_state("qc_compliance_last") == day:
        return
    set_state("qc_compliance_last", day)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    d_txt = datetime.strptime(day, "%Y-%m-%d").strftime("%d.%m.%Y")
    for uid in QC_PEOPLE:
        if _qc_is_off(uid, day):
            continue
        cnt = await asyncio.to_thread(_qc_count, uid, day)
        if cnt >= QC_MIN_PER_DAY:
            continue
        month = day[:7]

        def _miss():
            conn = _qc_log_db()
            n = conn.execute("SELECT COUNT(*) AS c FROM qc_miss WHERE user_id=? AND substr(day,1,7)=?", (uid, month)).fetchone()["c"] + 1
            kind = "opomena" if n == 1 else "penal"
            conn.execute("INSERT OR IGNORE INTO qc_miss (user_id, day, kind, n_in_month, created_at) VALUES (?,?,?,?,?)",
                         (uid, day, kind, n, now.isoformat()))
            conn.commit()
            conn.close()
            return n, kind

        n, kind = await asyncio.to_thread(_miss)
        ch = _qc_ticket(guild, uid)
        txt = (
            f"{'⚠️ OPOMENA' if kind == 'opomena' else '💸 PENAL'} — <@{uid}> nije poslat nijedan /qc report za radni dan **{d_txt}** (do {QC_DAY_CUTOFF_H}:00 sledećeg dana) "
            f"(propust #{n} ovog meseca).\n"
            + ("Sledeći propušten dan ide penal." if kind == "opomena" else "Svaki sledeći propušten dan je novi penal.")
        )
        if ch:
            try:
                await ch.send(txt, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception as e:
                print("[QC] miss send fail:", e, flush=True)
        print(f"[QC] miss {uid} {day} {kind} #{n}", flush=True)


@qc_compliance_loop.before_loop
async def _before_qc_compliance():
    await bot.wait_until_ready()


@tree.command(name="qcstat", description="QC: koliko je ko poslao reporta i propusta ovog meseca", guild=GUILD_OBJ)
@need_off_manager()
async def qcstat(interaction: discord.Interaction):
    today = _local_now().date()
    month = today.strftime("%Y-%m")
    conn = _qc_log_db()
    lines = [f"📊 **QC — {today.strftime('%m.%Y')}**", ""]
    for uid, ticket in QC_PEOPLE.items():
        sent = conn.execute("SELECT COUNT(*) AS c FROM qc_log WHERE user_id=? AND substr(sent_day,1,7)=? AND ?<>''", (uid, month, ticket)).fetchone()["c"]
        days = conn.execute("SELECT COUNT(DISTINCT sent_day) AS c FROM qc_log WHERE user_id=? AND substr(sent_day,1,7)=? AND ?<>''", (uid, month, ticket)).fetchone()["c"]
        miss = conn.execute("SELECT day, kind FROM qc_miss WHERE user_id=? AND substr(day,1,7)=? ORDER BY day", (uid, month)).fetchall()
        today_cnt = conn.execute("SELECT COUNT(*) AS c FROM qc_log WHERE user_id=? AND sent_day=? AND ?<>''", (uid, today.isoformat(), ticket)).fetchone()["c"]
        miss_txt = ", ".join(f"{datetime.strptime(m['day'], '%Y-%m-%d').strftime('%d.%m')} ({m['kind']})" for m in miss) or "nema"
        lines.append(f"<@{uid}> ({ticket}) — danas: {today_cnt} {'✅' if today_cnt >= QC_MIN_PER_DAY else '⏳'} · mesec: {sent} reporta u {days} dana · propusti: {miss_txt}")
    conn.close()
    await interaction.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@tree.command(name="qc", description="QC report template (chatter + datum, sekcije, slike)", guild=GUILD_OBJ)
@app_commands.describe(chatter="Ime chattera (slovima)", datum="Datum QC-a (danas ili do 7 dana unazad)")
@app_commands.autocomplete(datum=qc_date_autocomplete)
async def qc_report(interaction: discord.Interaction, chatter: str, datum: str):
    d = {"uid": interaction.user.id, "chatter": chatter.strip(), "datum": datum.strip(), "text": {}, "imgs": {}}
    d["editor"] = interaction
    d["channel_id"] = interaction.channel.id
    _qc_drafts[interaction.user.id] = d
    await interaction.response.send_message(_qc_render(d), view=QCEditorView(interaction.user.id), ephemeral=True)


@tree.command(name="qcurrent", description="Pregled QC reporta za trenutni mesec", guild=GUILD_OBJ)
@need_manage_roles()
async def qcurrent(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    now = datetime.now()
    current_month = (now.year, now.month)

    user_stats = defaultdict(list)

    for key, entries in qc_history.items():
        year, month, user_id = key
        if (year, month) == current_month:
            user = interaction.guild.get_member(user_id)
            username = user.display_name if user else f"@{user_id}"
            for entry in entries:
                user_stats[username].append((entry['date'], entry['count']))

    if not user_stats:
        return await interaction.followup.send("Još nema QC reporta ovog meseca.", ephemeral=True)

    lines = []
    total_reports = 0

    for username, data in sorted(user_stats.items()):
        data = sorted(data)
        count = len(data)
        total_reports += count
        dates_str = ", ".join([f"{day}. ({num})" for day, num in data])
        lines.append(f"**{username}** - {count} qc reportova\n{dates_str}")

    response = f"**QC Report - {now.strftime('%B %Y')}**\n\n"
    response += "\n\n".join(lines)
    response += f"\n\n**Ukupno: {total_reports} QC reportova ovog meseca**"

    embed = discord.Embed(description=response, color=0x00ff88)
    embed.set_footer(text=f"Generisano: {now.strftime('%d.%m.%Y %H:%M')}")

    await interaction.followup.send(embed=embed, ephemeral=True)

# ========== /ratio - RATIO REPORT (sa 20% odbitkom + ko je poslao) ==========
class RatioModal(Modal, title="Ratio Report"):
    def __init__(self):
        super().__init__(timeout=None)

        self.model = TextInput(
            label="Ime modela",
            placeholder="npr. Celeste ili Kara",
            required=True,
            max_length=100
        )
        self.shift = TextInput(
            label="Shift",
            placeholder="GRAVEYARD / AFTERNOON / MAIN",
            required=True,
            max_length=50
        )
        self.gross_made = TextInput(
            label="Gross Made ($)",
            placeholder="npr. 1550",
            required=True,
            max_length=20
        )
        self.new_subs = TextInput(
            label="New Subs",
            placeholder="npr. 45",
            required=True,
            max_length=10
        )
        self.avg_sub_price = TextInput(
            label="Avg Sub Price ($)",
            placeholder="npr. 8.5",
            required=True,
            max_length=10
        )

        self.add_item(self.model)
        self.add_item(self.shift)
        self.add_item(self.gross_made)
        self.add_item(self.new_subs)
        self.add_item(self.avg_sub_price)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            model_name = self.model.value.strip()
            shift_name = self.shift.value.strip().upper()
            gross_made = float(self.gross_made.value.replace(',', '.').strip())
            new_subs = int(self.new_subs.value.strip())
            avg_sub_price = float(self.avg_sub_price.value.replace(',', '.').strip())

            if new_subs <= 0:
                ratio_formatted = "N/A (0 subs)"
            else:
                net_made = gross_made * 0.8
                effective_sub_price = avg_sub_price * 0.8
                expected = new_subs * effective_sub_price
                ratio_value = net_made / expected

                if ratio_value >= 1:
                    ratio_formatted = f"1:{ratio_value:.1f}"
                else:
                    ratio_formatted = f"{ratio_value:.1f}:1"

            now = _local_now()

            # === PUNA PORUKA U PRIVATNI KANAL (sa imenom chattera) ===
            full_report = (
                f"**Ratio Report**\n"
                f"**Poslao:** {interaction.user.mention} ({interaction.user.display_name})\n"
                f"**Datum i vreme:** {now.strftime('%d.%m.%Y %H:%M')}\n"
                f"**Model:** {model_name}\n"
                f"**Shift:** {shift_name}\n"
                f"**Gross Made:** ${gross_made:,.0f}\n"
                f"**Net Made (posle 20%):** ${net_made:,.0f}\n"
                f"**New Subs:** {new_subs}\n"
                f"**Avg Sub Price:** ${avg_sub_price:.2f}\n"
                f"**Effective Sub Price (posle 20%):** ${effective_sub_price:.2f}\n"
                f"**Ratio:** `{ratio_formatted}`"
            )

            private_channel = bot.get_channel(1496174722151354418)
            if private_channel:
                await private_channel.send(full_report)

            # === KRATKA POTVRDA U JAVNOM KANALU ===
            short_confirm = (
                f"✅ {interaction.user.mention} je uspešno poslao ratio za **{model_name}** "
                f"({now.strftime('%d.%m.%Y %H:%M')}, {shift_name} smena).\n"
            )
            await interaction.response.send_message(short_confirm, ephemeral=False)

        except ValueError:
            await interaction.response.send_message(
                "❌ Greška pri unosu brojeva. Proveri da li si uneo validne brojeve (Gross Made, New Subs, Avg Sub Price).",
                ephemeral=True
            )
        except Exception as e:
            await interaction.response.send_message(f"❌ Neočekivana greška: {e}", ephemeral=True)


@tree.command(
    name="ratio",
    description="Popuni i pošalji Ratio Report (sa 20% odbitkom)",
    guild=GUILD_OBJ
)
async def ratio_command(interaction: discord.Interaction):
    await interaction.response.send_modal(RatioModal())


@tree.command(name="sortteamroles", description="Bulk sort TEAM roles", guild=GUILD_OBJ)
@need_manage_roles()
async def sortteamroles(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    bot_top = guild.me.top_role.position
    editable = [
        r
        for r in guild.roles
        if not r.managed and r != guild.default_role and r.position < bot_top
    ]
    team = sorted(
        [r for r in editable if r.name.startswith("TEAM ")],
        key=lambda r: r.name.lower(),
    )
    non_team = sorted(
        [r for r in editable if not r.name.startswith("TEAM ")],
        key=lambda r: r.position,
        reverse=True,  # da zadrži postojeći red gore
    )
    final_stack = non_team + team
    # 🔥 OVO JE KLJUČ
    final_stack.reverse()
    payload = {role: i + 1 for i, role in enumerate(final_stack)}
    await guild.edit_role_positions(payload)
    await interaction.followup.send(
        "Roles sorted: NON TEAM top → TEAM A-Z bottom", ephemeral=True
    )

@tree.command(
    name="sortteamcats",
    description="Sortira TEAM kategorije A-Z (od vrha ka dnu)",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def sortteamcats(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    
    try:
        await sort_team_categories(guild)
        await interaction.followup.send("✅ TEAM kategorije su uspešno sortirane (A-Z).", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Greška pri sortiranju kategorija: {e}", ephemeral=True)

# ========== /cic - Clock In Check + Blanko lista za copy ==========
@tree.command(
    name="cic",
    description="Clock In Check - pojedinačne poruke + blanko lista za copy",
    guild=GUILD_OBJ
)
@need_manage_roles()
async def cic(interaction: discord.Interaction, shift: str = None):
    await interaction.response.defer(ephemeral=True)

    if shift is None:
        ch_name = interaction.channel.name.lower()
        if "grave" in ch_name: shift = "grave"
        elif "after" in ch_name or "afternoon" in ch_name: shift = "after"
        elif "main" in ch_name: shift = "main"
        else:
            return await interaction.followup.send("❌ Koristi: `/cic grave` / `after` / `main`", ephemeral=True)

    mgmt_channel = bot.get_channel(1498220907775262750)
    schedule_channel = bot.get_channel(SCHEDULE_CHANNEL.get(shift))

    if not mgmt_channel or not schedule_channel:
        return await interaction.followup.send("❌ Neki kanal nije pronađen.", ephemeral=True)

    # Pronalazak poslednjeg rasporeda
    messages = [msg async for msg in schedule_channel.history(limit=30)]
    schedule_msg = None
    for msg in messages:
        if "@" in msg.content and any(x in msg.content for x in [":", "/", ","]):
            schedule_msg = msg
            break

    if not schedule_msg:
        return await interaction.followup.send(f"❌ Nisam pronašao raspored u {shift.upper()} kanalu.", ephemeral=True)

    # Parsiranje chattera
    text = schedule_msg.content
    pattern = re.compile(r'(@[\.\w]+|<\@!?\d+>)(.*?)((?=@[\.\w]+|<\@!?\d+>)|$)', re.S)
    blocks = pattern.findall(text)

    chatter_names = []
    for first_user, content, _ in blocks:
        assignees = re.findall(r'(@[\.\w]+|<\@!?\d+>)', first_user + content)
        for token in assignees:
            member = member_from_token(interaction.guild, token)
            name = member.display_name if member else token
            chatter_names.append(name)

    unique_names = list(dict.fromkeys(chatter_names))  # uklanja duplikate

    # === 1. Header poruka ===
    await mgmt_channel.send(
        f"**🕒 {shift.upper()} CLOCK IN CHECK**\n"
        f"**Raspored:** {schedule_msg.jump_url}\n"
        f"**Ukupno:** {len(unique_names)} chattera\n"
        "────────────────────"
    )

    # === 2. Pojedinačne poruke sa ✅ ===
    for i, name in enumerate(unique_names, 1):
        msg = await mgmt_channel.send(f"`{i:2d}.` **{name}**")
        await msg.add_reaction("✅")

    # === 3. BLANKO PORUKA ZA COPY (ono što si tražio) ===
    blanko_lista = ", ".join(unique_names)
    await mgmt_channel.send(f"!check {blanko_lista}")

    await interaction.followup.send(
        f"✅ Gotovo! Poslao sam **{len(unique_names)}** chattera u management kanal.\n"
        "Na dnu je **blanko lista** koju možeš desni klik → Copy.", 
        ephemeral=True
    )

# ========== /vis - Dodeli vidljivost roli za sve TEAM kategorije ==========
@tree.command(
    name="vis",
    description="Dodeljuje @roli vidljivost na sve TEAM kategorije i kanale u njima",
    guild=GUILD_OBJ
)
@need_manage_channels()
async def vis(interaction: discord.Interaction, role: discord.Role):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    team_categories = [cat for cat in guild.categories if cat.name.upper().startswith("TEAM ")]

    if not team_categories:
        return await interaction.followup.send("❌ Nisam pronašao nijednu TEAM kategoriju.", ephemeral=True)

    success = 0
    errors = []

    await interaction.followup.send(f"🔄 Počinjem dodeljivanje vidljivosti roli **{role.name}** na {len(team_categories)} TEAM kategorija...", ephemeral=True)

    for category in team_categories:
        try:
            # 1. Dodeli permisiju na kategoriju
            await category.set_permissions(role, view_channel=True, reason=f"/vis by {interaction.user}")
            await asyncio.sleep(1.2)

            # 2. Dodeli permisiju na sve kanale unutar kategorije
            for channel in category.channels:
                if isinstance(channel, discord.TextChannel) or isinstance(channel, discord.VoiceChannel):
                    await channel.set_permissions(role, view_channel=True, reason=f"/vis by {interaction.user}")
                    await asyncio.sleep(1.0)

            success += 1
            print(f"[VIS] Uspešno za kategoriju: {category.name}")

        except discord.Forbidden:
            errors.append(f"❌ Nema permisiju za kategoriju {category.name}")
        except Exception as e:
            errors.append(f"❌ Greška kod {category.name}: {e}")

    # Završni izveštaj
    embed = discord.Embed(
        title="✅ /vis završeno",
        color=0x00ff88
    )
    embed.add_field(name="Uspešno obrađeno", value=f"{success}/{len(team_categories)} TEAM kategorija", inline=False)
    
    if errors:
        embed.add_field(name="Greške", value="\n".join(errors[:10]), inline=False)  # max 10 grešaka
    else:
        embed.add_field(name="Status", value="Sve TEAM kategorije i kanali su uspešno ažurirani.", inline=False)

    embed.set_footer(text=f"Izvršio: {interaction.user}")

    await interaction.followup.send(embed=embed)

# ========== /ticket - Uslovna vidljivost po shiftu ==========
TICKET_CATEGORY_ID = 1504735887307837513
TRANSCRIPT_CATEGORY_ID = 1504739040706953228

# Shift roles i njihovi supervizori
SHIFT_SUPERVISOR_MAP = {
    1410962300554313870: 1504564869569970196,   # Graveyard Shift → Graveyard Supervisor
    # Ako kasnije imaš i za Afternoon/Main, dodaj ovde:
    # 1410962344124612710: 1234567890,         # Afternoon Shift → Supervisor
    # 1410962407454675047: 9876543210,         # Main Shift → Supervisor
}

# ko sme da zatvori reassign reakcijom ✅ (popuni se odmah ispod)
REASSIGN_DONE_ROLE_IDS = set()

OTHER_SUPPORT_ROLES = [
    1410962105749995591,
    1410958063824801802,
    1474070997274464379,
    1504564869569970196
]

async def create_ticket_channel(guild, member, razlog):
    """Kreira ticket kanal za member-a (isto kao /ticket). Vraća kanal ili baca exception."""
    category = guild.get_channel(TICKET_CATEGORY_ID)
    ticket_name = f"ticket-{member.name}"

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True),
    }

    # Dodajemo ostale support role
    for role_id in OTHER_SUPPORT_ROLES:
        role = guild.get_role(role_id)
        if role:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True)

    # === USLOVNA VIDLJIVOST ZA SUPERVIZORA ===
    supervisor_to_ping = None
    for shift_role_id, sup_role_id in SHIFT_SUPERVISOR_MAP.items():
        if any(r.id == shift_role_id for r in member.roles):
            supervisor_to_ping = sup_role_id
            break

    if supervisor_to_ping:
        sup_role = guild.get_role(supervisor_to_ping)
        if sup_role:
            overwrites[sup_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_messages=True)

    ticket_channel = await guild.create_text_channel(
        name=ticket_name,
        category=category,
        overwrites=overwrites,
        reason=f"Ticket by {member}"
    )

    # === Pingovi van embeda ===
    mentions = [f"<@{member.id}>"]
    if supervisor_to_ping:
        mentions.append(f"<@&{supervisor_to_ping}>")
    for rid in OTHER_SUPPORT_ROLES:
        mentions.append(f"<@&{rid}>")
    await ticket_channel.send(" ".join(mentions))

    # === Embed ===
    embed = discord.Embed(
        title="🎟️ Novi Ticket",
        description=f"**Korisnik:** {member.mention}\n**Razlog:** {razlog}",
        color=0x00b0f4,
        timestamp=discord.utils.utcnow()
    )
    embed.set_footer(text="Koristite /close za zatvaranje sa transcriptom\n/delete za brisanje bez transcripta")
    await ticket_channel.send(embed=embed)
    return ticket_channel


REASSIGN_DONE_ROLE_IDS = set(OTHER_SUPPORT_ROLES) | {OFF_CANCEL_ROLE_ID}


@tree.command(
    name="ticket",
    description="Otvori novi ticket",
    guild=GUILD_OBJ
)
@app_commands.describe(razlog="Razlog otvaranja ticketa")
async def ticket(interaction: discord.Interaction, razlog: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ticket_channel = await create_ticket_channel(interaction.guild, interaction.user, razlog)
        await interaction.followup.send(
            f"✅ Ticket je uspešno otvoren! → {ticket_channel.mention}",
            ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"❌ Greška: {e}", ephemeral=True)


# ========== AUTO ONBOARDING (novi član na serveru) ==========
JOIN_ROLE_IDS = [1410962215770656768, 1438523502901592064]
JOIN_TICKET_RAZLOG = "Onboarding — novi član"

WELCOME_TEXT = """Hej, {mention}

drago nam je da si prosao test obuke i da uskoro kreces sa radom

Molimo te da budes strpljiv i da bez obzira da li imao ili nemao iskustva, pratis nase upute i radis kao sto si radio i na obukama

Prvo polazis od pregledavanja svih kanala na telegramu u folderu LV start: 

https://t.me/addlist/s2nHCQZUNXI0OTY0

i zatim ces odraditi 2 kratka testa koja se ticu osnovnih i tehnickih pitanja.

kratak rezime kanala:

U kanalu #pravilnik ces naci sve o pravilima, uslovima koji se ticu setup-a bez kojih ne mozes kretati u koliko nemas mogucnost za stabilnom internet konekcijom, pc racunarom ili laptopom (pozeljno oba) i slusalicama sa mikrofonom uz sve pratece hardverske komponente. vise o role-ama koje su zastupljene na discord serveru i pravila komunikacije,

Sekcija zabranjeno i zabranjeno primeri je prebitna i zato obrati paznju da predjes tu sekciju posle sekcije pravilno

Sekcija schedules gde jasno stoji sve oko rasporeda, kako sta, day-a off itd

Inspo je kanal gde saljemo ideje, iako smo sada presli na drugaciju taktiku tj da saljemo objasnjenja, ideje i primere za svaki segment u poseban kanal (sekcija IMPORTANT)

New features - kanal gde smo objedinili obavestenja za AI alate koje ce ti pomoci da vremenom pravis bolje rezultate ali i da imas neke od informacija na dohvat ruke. Pazljivo procitaj sve jer je jako bitno razumevanje bas svega sto je u kanalu

Announcements - kanal za obavestenja gde saljemo najbitnije stvari a ticu se performansi, upitnika za feedback, skretanje paznje na pojedinosti, greske koje se ponavljaju itd.

svaki od ostalih kanala koji je pod sekcijom LV start sluzi za smernice koje ti mogu pomoci u laksem snalazenju, hendlovanju vise trafika, pravilima u odredjenim situacijama, primerima, detaljnim review-ovima farmi itd. Posveti paznju ovoj sekciji jer sto vise stvari pohvatas, pravices vise love

Na discordu (vec sad u tiketu) mozes probati neke od komandi kako bi kasnije prilikom odgovaranja na pitanja iz testa, znao cemu sluze osnovne komande!

Obavezno predji sve sekcije jer pre pocetka rada ces imati jos jedan "mini test" gde ces na osnovu prikupljenog znanja odgovoriti na par pitanja cisto da budemo sigurni da si sve procitao.

Moze da zvuci dosadno, naporno itd ali znamo da neke od stvari su toliko detaljno objasnjene da ce ti ustedeli masu vremena i pomoci pri vecem broju prodaja pa samim tim i boljim prihodima.

Za sva pitanja slobodno pisi nadleznima za to pitanje 

Gore pomenuti mini test pokreces komandom /test kada si spreman da ga radis (traje 45 min i mora da se uradi odmah nakon komande)

Srecno!"""

# "#ime" u tekstu -> pravi link na kanal, ako kanal sa tim imenom postoji
WELCOME_CHANNEL_LINKS = {
    "#zabranjeno primeri": "zabranjeno-primeri",
    "#zabranjeno": "zabranjeno",
    "#pravilnik": "pravilnik",
}


def _welcome_chunks(guild, member, limit=1900):
    text = WELCOME_TEXT.replace("{mention}", member.mention)
    for token, ch_name in WELCOME_CHANNEL_LINKS.items():
        ch = discord.utils.find(lambda c: isinstance(c, discord.TextChannel) and c.name.lower() == ch_name, guild.channels)
        if ch:
            text = text.replace(token, ch.mention)
    # Discord limit 2000 znakova po poruci -> seci po pasusima
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        piece = para if not cur else "\n\n" + para
        if cur and len(cur) + len(piece) > limit:
            chunks.append(cur)
            cur = para
        else:
            cur += piece
    if cur:
        chunks.append(cur)
    return chunks


@bot.event
async def on_member_join(member: discord.Member):
    if member.bot:
        return
    guild = member.guild
    if GUILD_ID and guild.id != int(GUILD_ID):
        return

    # 1) role
    roles = [guild.get_role(rid) for rid in JOIN_ROLE_IDS]
    roles = [r for r in roles if r]
    if roles:
        try:
            await member.add_roles(*roles, reason="Auto role na ulasku")
        except Exception as e:
            print(f"[JOIN] add_roles fail za {member}: {e}", flush=True)

    # 2) ticket (preskoči ako već postoji, npr. rejoin)
    ticket_name = f"ticket-{member.name}".lower()
    existing = discord.utils.find(lambda c: isinstance(c, discord.TextChannel) and c.name == ticket_name, guild.channels)
    try:
        ch = existing or await create_ticket_channel(guild, member, JOIN_TICKET_RAZLOG)
    except Exception as e:
        print(f"[JOIN] ticket fail za {member}: {e}", flush=True)
        return

    # 3) welcome poruka
    try:
        for chunk in _welcome_chunks(guild, member):
            await ch.send(chunk, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        await ch.send(
            f"{member.mention} da li si spreman/na da uradiš test? Pokreni komandu **/test**",
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
    except Exception as e:
        print(f"[JOIN] welcome fail za {member}: {e}", flush=True)
    print(f"[JOIN] {member} → role={[r.name for r in roles]} ticket=#{ch.name}", flush=True)


# ========== /close - Zatvara ticket + čuva transcript ==========
@tree.command(
    name="close",
    description="Zatvori ticket i sačuva transcript",
    guild=GUILD_OBJ
)
async def close_ticket(interaction: discord.Interaction):
    if not interaction.channel.name.startswith("ticket-"):
        return await interaction.response.send_message(
            "❌ Ova komanda radi samo unutar ticketa.", 
            ephemeral=True
        )

    await interaction.response.send_message("**Zatvaram ticket i čuvam transcript...**", ephemeral=False)

    transcript_cat = interaction.guild.get_channel(TRANSCRIPT_CATEGORY_ID)
    saved_in = None
    try:
        messages = [msg async for msg in interaction.channel.history(limit=None, oldest_first=True)]
        lines = [
            f"Transcript ticketa: {interaction.channel.name}",
            f"Zatvorio: {interaction.user.display_name} ({interaction.user.id})",
            f"Vreme zatvaranja (UTC): {discord.utils.utcnow().strftime('%d.%m.%Y %H:%M')}",
            "=" * 60, "",
        ]
        for msg in messages:
            time_str = msg.created_at.strftime("%d.%m.%Y %H:%M")
            lines.append(f"[{time_str}] {msg.author.display_name}: {msg.content}")
            for e in msg.embeds:
                if e.title or e.description:
                    lines.append(f"   [embed] {e.title or ''} {e.description or ''}".rstrip())
            if msg.attachments:
                lines.append(f"   Prilozi: {', '.join(a.url for a in msg.attachments)}")
        txt = "\n".join(lines)
        fname = f"transcript-{interaction.channel.name}.txt"
        head = (f"📄 **Transcript:** {interaction.channel.name} · zatvorio {interaction.user.mention} · "
                f"{len(messages)} poruka")
        target = None
        if transcript_cat:
            try:
                target = await transcript_cat.create_text_channel(
                    name=f"transcript-{interaction.channel.name.replace('ticket-', '')}"[:95]
                )
            except Exception as e:
                print(f"[CLOSE] transcript kanal nije napravljen (kategorija puna?): {e}", flush=True)
        if target is None:
            raise RuntimeError("nema transcript kanala")
        await target.send(head, file=discord.File(io.BytesIO(txt.encode("utf-8")), filename=fname),
                          allowed_mentions=discord.AllowedMentions.none())
        saved_in = target
    except Exception as e:
        print(f"[CLOSE] Transcript error: {e}", flush=True)

    if not saved_in:
        # transcript nije sačuvan → NE briši tiket
        return await interaction.followup.send("❌ Transcript nije uspeo da se sačuva — tiket NIJE obrisan. Javi Vuku.")
    await interaction.followup.send(f"✅ Transcript sačuvan u {saved_in.mention}. Brišem tiket za 3s...")
    await asyncio.sleep(3)
    try:
        await interaction.channel.delete(reason=f"Closed with transcript by {interaction.user}")
    except Exception as e:
        print(f"[CLOSE] delete fail: {e}", flush=True)


# ========== /delete - Potpuno brisanje bez transcripta ==========
@tree.command(
    name="delete",
    description="Potpuno obriši ticket bez čuvanja transcripta",
    guild=GUILD_OBJ
)
async def delete_ticket(interaction: discord.Interaction):
    if not interaction.channel.name.startswith("ticket-"):
        return await interaction.response.send_message(
            "❌ Ova komanda radi samo unutar ticketa.", 
            ephemeral=True
        )

    await interaction.response.send_message("**Brišem ticket zauvek...**", ephemeral=False)
    await asyncio.sleep(2)
    
    try:
        await interaction.channel.delete(reason=f"Deleted by {interaction.user}")
    except Exception as e:
        await interaction.followup.send(f"❌ Greška pri brisanju: {e}", ephemeral=True)

# /newm
@tree.command(
    name="newm",
    description="Napravi novi model",
    guild=GUILD_OBJ
)
@need_manage_roles()
@need_manage_channels()
async def new_model(interaction: discord.Interaction, ime: str):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild

    model_name = ime.strip().upper()
    role_name = f"> {model_name}"
    category_name = f"TEAM {model_name}"

    try:
        print("START")

        # ROLE
        new_role = await guild.create_role(
            name=role_name,
            colour=discord.Colour(0x2b2d31),
            mentionable=True
        )
        print("ROLE CREATED")

        # CATEGORY
        new_category = await guild.create_category(
            name=category_name
        )
        
        team_categories = sorted(
            [c for c in guild.categories if c.name.startswith("TEAM ")],
            key=lambda c: c.name.upper()
        )
        
        for category in team_categories:
            if category == new_category:
                continue
        
            if category.name.upper() > new_category.name.upper():
                await new_category.edit(position=category.position)
                break
        
        print("CATEGORY CREATED")

        # CHANNELS
        general = await new_category.create_text_channel(
            "general"
        )
        print("GENERAL CREATED")

        whales = await new_category.create_text_channel(
            "whales"
        )
        print("WHALES CREATED")

        welcome_message = (
            "Ovo je kanal u koji se upisuju sve bitne stavke vezane za model, spendere, ostale fanove i slično.\n\n"
            "Ukoliko ste imali farmu, nju upisujete u kanalu **#whales** koristeći komandu `/farm` uz sve adekvatne podatke.\n\n"
            "Ako vam je potrebno više informacija od onih koje već imate o modelu, obavezno to napišite u grupnom chatu vaše smene na Telegramu.\n\n"
            "Što se tiče customa – ako nema dovoljno informacija, a fan je mali spender, možete odokativno napraviti pitch za nešto ekskluzivno za određenu sumu.\n\n"
            "Ne pitati za custome fanove koji su potrošili 0 ili su tek došli.\n\n"
            "Za sve lične podatke koji nisu navedeni u postojećim informacijama, dozvoljeno je odokativno improvizovati uz upisivanje u notes šta je izmišljeno."
        )

        await general.send(welcome_message)

        # PERMISSIONS
        await new_category.set_permissions(
            guild.default_role,
            view_channel=False
        )

        await new_category.set_permissions(
            new_role,
            view_channel=True
        )

        print("PERMISSIONS SET")

        await interaction.followup.send(
            f"✅ Napravljeno:\n"
            f"Role: {role_name}\n"
            f"Category: {category_name}",
            ephemeral=True
        )

    except Exception as e:
        import traceback

        traceback.print_exc()

        await interaction.followup.send(
            f"❌ {type(e).__name__}: {e}",
            ephemeral=True
        )




# ---------- /resync ----------
@tree.command(name="resync", description="force guild sync instant", guild=GUILD_OBJ)
@need_manage_roles()
async def resync(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if GUILD_OBJ is None:
            return await interaction.followup.send(
                "GUILD_ID nije setovan.", ephemeral=True
            )
        # FORCE COPY GLOBAL → GUILD
        tree.copy_global_to(guild=GUILD_OBJ)
        cmds = await tree.sync(guild=GUILD_OBJ)
        names = ", ".join(sorted(c.name for c in cmds))
        await interaction.followup.send(
            f"Guild sync OK. {len(cmds)} komandi → {names}", ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"Resync FAIL: {e}", ephemeral=True)


# ---------- global error ----------
@tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(f"greška: {error}", ephemeral=True)
        else:
            await interaction.response.send_message(f"greška: {error}", ephemeral=True)
    except Exception:
        pass


# ---------- MM HOOKS ----------
def _mm_text_from_message(content: str) -> str:
    raw = (content or "").strip()
    if raw.lower().startswith("!mm"):
        return raw[3:].strip(": \n\t")
    return raw


# ===== TICKET AI (Bogy): forward poruka iz tiketa + /answer /post /members =====
TQ_URL = os.getenv("TICKET_AI_URL", "")        # njihov endpoint (poruke + klikovi)
TQ_TOKEN = os.getenv("TICKET_AI_TOKEN", "")    # njihov token (šaljemo njima)
TQ_CHATTER_ROLE = 1410962215770656768
TQ_FORWARD_ROLES = {TQ_CHATTER_ROLE, 1410958063824801802, 1410962105749995591}  # chatter, manager, supervisor
TQ_IN_TOKEN = os.getenv("TICKET_AI_IN_TOKEN", "")  # token kojim ONI zovu /answer /post /members


def _tq_in_ok(request, data=None):
    tok = request.headers.get("X-Bridge-Token") or request.query.get("token") or (data or {}).get("token")
    return bool(TQ_IN_TOKEN) and tok == TQ_IN_TOKEN


def _tq_is_ticket(channel):
    n = (getattr(channel, "name", "") or "").lower()
    return n.startswith("tiket") or n.startswith("ticket")


async def _tq_send(payload):
    if not TQ_URL:
        return
    import aiohttp
    payload = {"token": TQ_TOKEN, **payload}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            async with s.post(TQ_URL, json=payload, headers={"X-Bridge-Token": TQ_TOKEN}) as resp:
                if resp.status >= 300:
                    print("[TQ] forward HTTP", resp.status, flush=True)
    except Exception as e:
        print("[TQ] forward fail:", e, flush=True)


async def tq_forward_message(message):
    if not (message.guild and _tq_is_ticket(message.channel)):
        return
    role_ids = [r.id for r in getattr(message.author, "roles", [])]
    if not TQ_FORWARD_ROLES.intersection(role_ids):
        return
    asyncio.create_task(_tq_send({
        "type": "message",
        "text": message.content or "",
        "channel_id": str(message.channel.id),
        "channel_name": message.channel.name,
        "message_id": str(message.id),
        "author_id": str(message.author.id),
        "author_name": message.author.display_name,
        "role_ids": [str(x) for x in role_ids],
    }))


class TicketAnswerView(discord.ui.View):
    def __init__(self, take=False, answer=True, cancel=False):
        super().__init__(timeout=None)
        if cancel:
            self.add_item(_TQButton("Otkaži penal", "↩️", discord.ButtonStyle.danger, "tq:cancel"))
        if answer:
            self.add_item(_TQButton("Pomoglo", "✅", discord.ButtonStyle.success, "tq:ok"))
            self.add_item(_TQButton("Nije pomoglo", "❌", discord.ButtonStyle.danger, "tq:no"))
            self.add_item(_TQButton("Hitno", "🚨", discord.ButtonStyle.secondary, "tq:urgent"))
        if take:
            self.add_item(_TQButton("Preuzimam", "🙋", discord.ButtonStyle.primary, "tq:take"))


class _TQButton(discord.ui.Button):
    def __init__(self, label, emoji, style, cid):
        super().__init__(label=label, emoji=emoji, style=style, custom_id=cid)

    async def callback(self, interaction: discord.Interaction):
        btn = self.custom_id.split(":", 1)[1]
        u = interaction.user
        if btn == "cancel" and not {1410958063824801802, 1410962105749995591}.intersection(r.id for r in getattr(u, "roles", [])):
            await interaction.response.send_message("Penal mogu da otkažu samo supervizor i menadžer.", ephemeral=True)
            return
        if btn == "cancel":
            # odgovor odmah (Discord daje 3 s), pa tek onda javljanje support botu
            await interaction.response.send_message("Zabeleženo: otkazivanje penala.", ephemeral=True)
        await _tq_send({
            "type": "button",
            "button": btn,
            "user_id": str(u.id),
            "user_name": u.display_name,
            "role_ids": [str(r.id) for r in getattr(u, "roles", [])],
            "channel_id": str(interaction.channel.id),
            "channel_name": getattr(interaction.channel, "name", ""),
            "message_id": str(interaction.message.id),
        })
        if btn == "cancel":
            return
        labels = {"ok": "✅ Pomoglo", "no": "❌ Nije pomoglo", "urgent": "🚨 Hitno", "take": "🙋 Preuzimam"}
        if btn == "take":
            try:
                await interaction.response.send_message(f"🙋 {u.mention} je preuzeo/la.", allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                pass
            return
        await interaction.response.send_message(f"Zabeleženo: {labels.get(btn, btn)}", ephemeral=True)


class TicketAnswerFullView(TicketAnswerView):
    """Registracija svih custom_id-jeva za persistent dugmad posle restarta."""
    def __init__(self):
        super().__init__(take=True, answer=True, cancel=True)


async def _tq_json(request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    return data


async def handle_tq_answer(request):
    """POST /answer {token, channel_id, reply_to?, text} → odgovor sa ✅ ❌ 🚨."""
    data = await _tq_json(request)
    if not _tq_in_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await _tq_post(data, answer=True, take=bool(data.get("take", False)))


async def handle_tq_post(request):
    """POST /post {token, channel_id, text, reply_to?, take?=true, cancel?=false} → objava (tagovi) sa dugmetom Preuzimam / Otkaži penal."""
    data = await _tq_json(request)
    if not _tq_in_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await _tq_post(data, answer=False, take=bool(data.get("take", True)), cancel=bool(data.get("cancel", False)))


async def _tq_post(data, answer, take, cancel=False):
    try:
        ch = bot.get_channel(int(data.get("channel_id"))) or await bot.fetch_channel(int(data.get("channel_id")))
    except Exception:
        return web.json_response({"ok": False, "error": "channel not found"}, status=404)
    if not _tq_is_ticket(ch):
        return web.json_response({"ok": False, "error": "dozvoljeno samo u tiket kanalima"}, status=403)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "text fali"}, status=400)
    ref = None
    if data.get("reply_to"):
        try:
            ref = discord.MessageReference(message_id=int(data["reply_to"]), channel_id=ch.id, fail_if_not_exists=False)
        except Exception:
            ref = None
    view = TicketAnswerView(take=take, answer=answer, cancel=cancel) if (take or answer or cancel) else None
    try:
        msgs = []
        chunks = [text[i:i + 1900] for i in range(0, len(text), 1900)]
        for idx, part in enumerate(chunks):
            last = idx == len(chunks) - 1
            m = await ch.send(
                part,
                view=view if last else None,
                reference=ref if idx == 0 else None,
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False, replied_user=False),
            )
            msgs.append(str(m.id))
    except Exception as e:
        return web.json_response({"ok": False, "error": f"{type(e).__name__}: {e}"}, status=500)
    return web.json_response({"ok": True, "message_id": msgs[-1], "message_ids": msgs, "cancel": cancel})


async def handle_tq_dayoffs(request):
    """GET /dayoffs?date=YYYY-MM-DD → off dani, odobreni coveri i zamene smena za taj dan (isto što /checkoff), kao JSON."""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    d = parse_date_str(request.query.get("date", "")) or _local_now().date()
    iso = d.isoformat()
    entries = []
    for e in sorted((x for x in off_days if x.get("date") == iso),
                    key=lambda x: (str(x.get("shift") or ""), str(x.get("username") or ""))):
        typ = "approved" if e.get("approved_by") else ("confirmed" if e.get("confirmed") else "pending")
        entries.append({
            "discord_id": str(e.get("user_id") or ""),
            "name": e.get("username") or "",
            "shift": e.get("shift") or "",
            "type": "off",
            "status": typ,  # confirmed = ✅, approved = 🛡 (manager), pending = ⏳
            "needs_cover": bool(e.get("needs_cover")),
        })
    for c in await asyncio.to_thread(approved_covers, iso, iso):
        entries.append({
            "discord_id": str(c.get("user_id") or ""),
            "name": c.get("username") or "",
            "shift": c.get("shift") or "",
            "type": "cover",
            "cover_type": c.get("cover_type"),  # late = kasniji ulazak, early = raniji izlazak
            "minutes": c.get("minutes"),
            "needs_cover": True,
        })
    for s in await asyncio.to_thread(approved_shiftchanges, iso):
        try:
            sc = json.loads(s.get("reason") or "{}")
        except Exception:
            sc = {}
        entries.append({
            "type": "shift_swap" if s.get("kind") == "shiftswap" else "shift_change",
            "discord_id": str(s.get("user_id") or ""),
            "name": s.get("username") or "",
            "from": (sc.get("my_shift") or "").lower(),
            "to": (sc.get("partner_shift") or "").lower(),
            "with": sc.get("partner_name") or "",
            "with_discord_id": str(sc.get("partner_id") or ""),
        })
    return web.json_response({"ok": True, "date": iso, "entries": entries})


async def handle_tq_channels(request):
    """GET /channels?token=... → [{id, name}] svih ticket-*/tiket-* kanala."""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    chans = [
        {"id": str(c.id), "name": c.name}
        for c in guild.text_channels
        if c.name.lower().startswith(("ticket-", "tiket-"))
    ]
    return web.json_response(chans)


async def handle_tq_members(request):
    """GET /members?role=<id>&token=... → [{id, name}]"""
    if not _tq_in_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    try:
        role = guild.get_role(int(request.query.get("role", "0")))
    except Exception:
        role = None
    if not role:
        return web.json_response({"ok": False, "error": "role not found"}, status=404)
    return web.json_response({
        "ok": True, "role": role.name,
        "members": [{"id": str(m.id), "name": m.display_name, "username": m.name} for m in role.members],
    })


# ===== ROLE PING -> Telegram (lv-tg povlači preko /role_pings) =====
ROLE_PING_ID = 1410962105749995591


def _role_ping_db():
    conn = _db()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS role_pings (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER UNIQUE, "
        "channel_id INTEGER, channel_name TEXT, author TEXT, content TEXT, url TEXT, created_at TEXT, acked INTEGER DEFAULT 0)"
    )
    return conn


def _role_ping_insert(message):
    conn = _role_ping_db()
    conn.execute(
        "INSERT OR IGNORE INTO role_pings (message_id, channel_id, channel_name, author, content, url, created_at) VALUES (?,?,?,?,?,?,?)",
        (
            message.id, message.channel.id, getattr(message.channel, "name", "?"),
            message.author.display_name, (message.clean_content or "")[:500], message.jump_url,
            _local_now().isoformat(),
        ),
    )
    conn.commit()
    conn.close()


async def handle_role_pings(request):
    """GET /role_pings?token=... → nepreuzeti tagovi role (max 50)."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

    def _rows():
        conn = _role_ping_db()
        rows = conn.execute(
            "SELECT id, channel_name, author, content, url, created_at FROM role_pings WHERE acked=0 ORDER BY id LIMIT 50"
        ).fetchall()
        conn.close()
        return [dict(x) for x in rows]

    return web.json_response({"ok": True, "items": await asyncio.to_thread(_rows)})


async def handle_role_pings_ack(request):
    """POST /role_pings/ack {token, ids:[...]}"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    ids = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if ids:
        def _ack():
            conn = _role_ping_db()
            conn.execute(f"UPDATE role_pings SET acked=1 WHERE id IN ({','.join('?' * len(ids))})", ids)
            conn.commit()
            conn.close()
        await asyncio.to_thread(_ack)
    return web.json_response({"ok": True, "acked": len(ids)})


# ========== VUK VAN RADNOG VREMENA — auto-odgovor + podsetnik ==========
VUK_DISCORD_ID = 886983698321391667
VUK_SUPER_ROLE_ID = 1410962105749995591
VUK_WORK_HOURS = [(9, 14), (17, 22)]
VUK_AWAY_COOLDOWN_MIN = 30  # isti autor u istom kanalu ne dobija ponovo auto-odgovor 30 min
_vuk_away_last = {}


def _vuk_available(now=None):
    h = (now or _local_now()).hour
    return any(a <= h < b for a, b in VUK_WORK_HOURS)


def _vuk_next_start(now=None):
    now = now or _local_now()
    base = now.replace(minute=0, second=0, microsecond=0)
    for a, _b in VUK_WORK_HOURS:
        if now.hour < a:
            return base.replace(hour=a)
    return (base + timedelta(days=1)).replace(hour=VUK_WORK_HOURS[0][0])


def _va_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS vuk_away (bot_msg_id INTEGER PRIMARY KEY, channel_id INTEGER, src_msg_id INTEGER, "
                 "author_id INTEGER, excerpt TEXT, due TEXT, status TEXT DEFAULT 'asked', created_at TEXT)")
    return conn


class VukAwayView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _get(self, interaction):
        conn = _va_db()
        row = conn.execute("SELECT * FROM vuk_away WHERE bot_msg_id=?", (interaction.message.id,)).fetchone()
        conn.close()
        if not row:
            await interaction.response.send_message("❌ Ne nalazim ovaj upit.", ephemeral=True)
            return None
        if interaction.user.id != row["author_id"]:
            await interaction.response.send_message("Ovo pitanje je za osobu koja je tagovala Vuka.", ephemeral=True)
            return None
        if row["status"] != "asked":
            await interaction.response.send_message("Već si odgovorio/la.", ephemeral=True)
            return None
        return row

    @discord.ui.button(label="Da", style=discord.ButtonStyle.success, custom_id="vukaway_yes")
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._get(interaction)
        if not row:
            return
        due = _vuk_next_start()
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='pending', due=? WHERE bot_msg_id=?", (due.isoformat(), row["bot_msg_id"]))
        conn.commit()
        conn.close()
        await interaction.response.edit_message(
            content=interaction.message.content + f"\n✅ Podsetiću ga u {due.strftime('%H:%M')}.",
            view=None,
        )

    @discord.ui.button(label="Ne", style=discord.ButtonStyle.secondary, custom_id="vukaway_no")
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._get(interaction)
        if not row:
            return
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='no' WHERE bot_msg_id=?", (row["bot_msg_id"],))
        conn.commit()
        conn.close()
        await interaction.response.edit_message(content=interaction.message.content + "\n👍 Ok.", view=None)


async def vuk_away_check(message):
    """Neko (ne bot) taguje Vuka ili supervisor rolu van radnog vremena → odgovor u njegovo ime + DA/NE."""
    if not message.guild or message.author.id == VUK_DISCORD_ID:
        return
    tagged = any(u.id == VUK_DISCORD_ID for u in message.mentions) or any(r.id == VUK_SUPER_ROLE_ID for r in message.role_mentions)
    if not tagged or _vuk_available():
        return
    k = (message.channel.id, message.author.id)
    now_ts = _local_now().timestamp()
    if now_ts - _vuk_away_last.get(k, 0) < VUK_AWAY_COOLDOWN_MIN * 60:
        return
    _vuk_away_last[k] = now_ts
    nxt = _vuk_next_start()
    day = "danas" if nxt.date() == _local_now().date() else "sutra"
    m = await message.reply(
        f"🌙 Vuk nije tu do {day} {nxt.strftime('%H:%M')}. Da ga podsetim?\n"
        f"Hitno → management u tiketu ili VA tim u grupi.",
        view=VukAwayView(),
        allowed_mentions=discord.AllowedMentions(users=[message.author], roles=False, everyone=False, replied_user=False),
    )
    conn = _va_db()
    conn.execute("INSERT OR REPLACE INTO vuk_away (bot_msg_id, channel_id, src_msg_id, author_id, excerpt, status, created_at) VALUES (?,?,?,?,?,?,?)",
                 (m.id, message.channel.id, message.id, message.author.id, (message.content or "")[:300], "asked", _local_now().isoformat()))
    conn.commit()
    conn.close()


@tasks.loop(minutes=1)
async def vuk_away_loop():
    if not _vuk_available():
        return
    now = _local_now()
    conn = _va_db()
    rows = conn.execute("SELECT * FROM vuk_away WHERE status='pending' AND due<=?", (now.isoformat(),)).fetchall()
    conn.close()
    for r in rows:
        ch = bot.get_channel(int(r["channel_id"]))
        try:
            if ch:
                ref = ch.get_partial_message(int(r["src_msg_id"]))
                await ch.send(
                    f"⏰ <@{VUK_DISCORD_ID}> — podsetnik: <@{r['author_id']}> te je tražio/la dok si bio van radnog vremena:\n> {r['excerpt'][:300]}",
                    reference=ref, mention_author=False,
                    allowed_mentions=discord.AllowedMentions(users=[discord.Object(VUK_DISCORD_ID)], roles=False, everyone=False),
                )
        except Exception as e:
            print("[VUK-AWAY] remind fail:", e, flush=True)
        conn = _va_db()
        conn.execute("UPDATE vuk_away SET status='done' WHERE bot_msg_id=?", (r["bot_msg_id"],))
        conn.commit()
        conn.close()


@vuk_away_loop.before_loop
async def _before_vuk_away():
    await bot.wait_until_ready()


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    try:
        await vuk_away_check(message)
    except Exception as e:
        print("[VUK-AWAY] check fail:", e, flush=True)
    try:
        if _qc_drafts and await qc_capture_images(message):
            return
    except Exception as e:
        print("[QC] capture fail:", e, flush=True)
    try:
        await tq_forward_message(message)
    except Exception as e:
        print("[TQ] on_message fail:", e, flush=True)
    try:
        if message.guild and any(r.id == ROLE_PING_ID for r in message.role_mentions):
            await asyncio.to_thread(_role_ping_insert, message)
    except Exception as e:
        print("[ROLEPING] capture fail:", e, flush=True)
    content_raw = message.content or ""
    content = content_raw.strip().lower()
    if content.startswith("!mm"):
        mentions = " ".join(
            f"<@{uid}>" for uid in [886983698321391667, 1301678435776598107]
        )
        await message.channel.send(
            f"{mentions} {message.author.mention} je upravo poslao !mm."
        )
        # auto FU
        mm_line = _mm_text_from_message(message.content)
        if mm_line:
            fus = await safe_generate_fus(mm_line, message.channel.id)
            if fus:
                block = "```\n" + "\n".join(fus) + "\n```"
                await message.channel.send(block)
    await bot.process_commands(message)


# ========== AUTO SCHEDULE (/as) ==========
AS_CHANNELS = {
    "1": 1517504193735426148,
    "2": 1520415486725193768,
    "3": 1520415502458028032,
    "4": 1520415519679840417,
    "5": 1520415544304472134,
    "6": 1520415560519782482,
    "7": 1520415584171331604,
    "8": 1520415611522515055,
    "9": 1520415630296092682,
    "10": 1520415659089985566,
    "11": 1520415681802141847,
    "12": 1562218059349893221,
    "13": 1565756280730034387,
}
COVER_CATEGORY_ID = 1520385768214888530


def cover_channel_name(name):
    return "cover-team-" + re.sub(r"\s+", "-", (name or "").strip().lower())


async def find_cover_channel(guild, name):
    target = cover_channel_name(name)
    cat = guild.get_channel(COVER_CATEGORY_ID)
    if cat is not None:
        for ch in cat.channels:
            if isinstance(ch, discord.TextChannel) and ch.name.lower() == target:
                return ch
    for ch in guild.text_channels:
        if ch.name.lower() == target:
            return ch
    return None


def extract_chatters(chatter_str):
    out = []
    for p in re.split(r"[/,]", chatter_str or ""):
        p = p.strip()
        if p and p.lower() != "off":
            out.append(p)
    return out


def _find_member_by_name(guild, name, role):
    target = (name or "").strip().lower()
    if not target:
        return None

    def exact(m):
        return (m.display_name or "").lower() == target or (m.name or "").lower() == target

    def partial(m):
        return target in (m.display_name or "").lower() or target in (m.name or "").lower()

    members = [m for m in guild.members if not m.bot]
    if role is not None:
        for m in members:
            if role in m.roles and exact(m):
                return m
    for m in members:
        if exact(m):
            return m
    if role is not None:
        for m in members:
            if role in m.roles and partial(m):
                return m
    for m in members:
        if partial(m):
            return m
    return None


def find_chatter_mentions(guild, chatter_str, shift):
    names = extract_chatters(chatter_str)
    role_id = SHIFT_ROLES.get(shift) if shift else None
    role = guild.get_role(role_id) if role_id else None
    mentions = []
    for name in names:
        member = _find_member_by_name(guild, name, role)
        if member:
            mentions.append(member.mention)
    return mentions


def parse_schedule(text):
    lines = [ln.rstrip() for ln in (text or "").splitlines()]
    token_re = re.compile(r"(COVER\s+TEAM|TEAM\s*\d+)\s*\(\s*([^)]*?)\s*\)", re.IGNORECASE)
    blocks = []
    current = None
    for ln in lines:
        m = token_re.search(ln)
        is_header = bool(m) and (ln[: m.start()].strip() == "")
        if is_header:
            if current is not None:
                blocks.append(current)
            targets = []
            for raw_label, raw_name in token_re.findall(ln):
                label = raw_label.strip()
                name = raw_name.strip()
                if label.upper().startswith("COVER"):
                    targets.append({"kind": "cover", "num": None, "name": name, "chatter": name})
                else:
                    nm = re.search(r"\d+", label)
                    num = nm.group(0) if nm else None
                    targets.append({"kind": "team", "num": num, "name": None, "chatter": name})
            current = {"header": ln.strip(), "targets": targets, "models": []}
        else:
            if current is not None:
                for p in re.split(r"/", ln):
                    p = p.strip()
                    if p:
                        current["models"].append(p)
    if current is not None:
        blocks.append(current)
    return blocks


def parse_schedule_meta(text):
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        m = re.search(
            r"(\d{1,2}\.\d{1,2}(?:\.\d{2,4})?)\s*(?:[-–—]\s*)?(graveyard|grave|afternoon|after|main)",
            ln,
            re.IGNORECASE,
        )
        if m:
            date_str = m.group(1)
            raw = m.group(2).lower()
            if raw in ("grave", "graveyard"):
                shift = "graveyard"
            elif raw in ("after", "afternoon"):
                shift = "afternoon"
            else:
                shift = "main"
            return {"date": date_str, "shift": shift}
        break
    return None


SHIFT_LABELS = {"afternoon": "AFTERNOON", "graveyard": "GRAVEYARD", "main": "MAIN"}


def format_channel_schedule(info):
    models_text = " / ".join(info["models"])
    date_str = info.get("date")
    mentions = info.get("mentions") or []
    shift = info.get("shift")
    part = info.get("part")  # None / "first" / "second"

    shift_label = SHIFT_LABELS.get(shift) if shift else None

    parts = []
    if shift_label:
        if part == "first":
            parts.append(f"prvi deo {shift_label} smene")
        elif part == "second":
            parts.append(f"drugi deo {shift_label} smene")
        else:
            parts.append(shift_label)
    if date_str:
        parts.append(date_str)
    if mentions:
        parts.append(" ".join(mentions))

    header = " ".join(parts)
    if header:
        return f"{header}\n{models_text}"
    return models_text


async def route_schedule(guild, text, check_channel=None, dry_run=False):
    """dry_run=True: ništa ne šalje, samo vraća check_line(s) (za izmenjen raspored na Telegramu)."""
    blocks = parse_schedule(text)
    if not blocks:
        return {"ok": False, "error": "Nisam pronašao nijedan TEAM u tekstu."}

    meta = parse_schedule_meta(text)
    date_str = meta.get("date") if meta else None
    shift = meta.get("shift") if meta else None
    try:
        _sched_store(guild, meta, blocks)  # za cover-ask (ko je u kojoj smeni/timu)
    except Exception as e:
        print("[COVER-ASK] sched store fail:", e, flush=True)

    sent = []
    skipped = []
    for block in ([] if dry_run else blocks):
        models = block["models"]
        if not models:
            skipped.append(f"{block['header']} (off)")
            continue
        for i, target in enumerate(block["targets"]):
            if target["kind"] == "team":
                num = target["num"]
                if not (num and num in AS_CHANNELS):
                    skipped.append(f"{block['header']} (nepoznat tim {num})")
                    continue
                tgt = bot.get_channel(AS_CHANNELS[num])
                desc = f"TEAM {num}"
            else:
                tgt = await find_cover_channel(guild, target["name"])
                desc = f"COVER {target['name']}"
                if not tgt:
                    skipped.append(f"{block['header']} (cover kanal nije nađen: {cover_channel_name(target['name'])})")
                    continue

            mentions = find_chatter_mentions(guild, target["chatter"], shift)
            if not mentions and shift:
                role_id = SHIFT_ROLES.get(shift)
                if role_id:
                    mentions = [f"<@&{role_id}>"]

            part = None
            if len(block["targets"]) > 1:
                part = "first" if i == 0 else "second"

            info = {"models": models, "date": date_str, "mentions": mentions, "shift": shift, "part": part}
            try:
                await tgt.send(format_channel_schedule(info))
                sent.append(desc)
            except Exception as e:
                skipped.append(f"{block['header']} → {desc} (greška)")
                print("[AS] auto send fail:", e)

    first_half = []
    second_half = []
    for block in blocks:
        targets = block["targets"]
        for i, target in enumerate(targets):
            names = extract_chatters(target["chatter"])
            if len(targets) == 1 or i == 0:
                first_half.extend(names)
            else:
                second_half.extend(names)

    def _dedupe(lst):
        seen = set()
        out = []
        for c in lst:
            k = c.lower()
            if k not in seen:
                seen.add(k)
                out.append(c)
        return out

    check_line = "!check " + ", ".join(_dedupe(first_half)) if first_half else "!check"
    check_line_second = "!check " + ", ".join(_dedupe(second_half)) if second_half else ""

    if check_channel is not None and not dry_run:
        try:
            full = ", ".join(_dedupe(first_half + second_half))
            await check_channel.send("!check " + full if full else "!check")
        except Exception as e:
            print("[AS] check send fail:", e)

    return {
        "ok": True,
        "sent": sent,
        "skipped": skipped,
        "check_line": check_line,
        "check_line_second": check_line_second,
    }


class AsModal(Modal, title="Auto Schedule"):
    def __init__(self):
        super().__init__(timeout=None)
        self.schedule = TextInput(
            label="Zalepi raspored",
            style=TextStyle.paragraph,
            placeholder="Zalepi ceo raspored ovde...",
            required=True,
            max_length=4000,
        )
        self.add_item(self.schedule)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        result = await route_schedule(
            interaction.guild, self.schedule.value, check_channel=interaction.channel
        )
        if not result.get("ok"):
            return await interaction.followup.send(
                f"❌ {result['error']}", ephemeral=True
            )
        sent = result["sent"]
        skipped = result["skipped"]
        summary = f"✅ Poslao {len(sent)} poruka"
        if sent:
            summary += ": " + ", ".join(sent)
        if skipped:
            summary += "\nPreskočeno: " + ", ".join(skipped)
        await interaction.followup.send(summary, ephemeral=True)


@tree.command(name="as", description="Auto schedule: podeli raspored po timovima i rutiraj", guild=GUILD_OBJ)
async def as_cmd(interaction: discord.Interaction):
    await interaction.response.send_modal(AsModal())


# ========== REASSIGN ==========
# /reassign radi samo u kanalima čije ime počinje ovim prefiksom (npr. reassigns-team-3)
REASSIGN_CHANNEL_PREFIX = os.getenv("REASSIGN_CHANNEL_PREFIX", "reassigns-")
# prihvata i česte varijante imena (reassings-, reassign-) — zarezom odvojeno u env-u
REASSIGN_CHANNEL_PREFIXES = tuple(
    x.strip().lower() for x in os.getenv(
        "REASSIGN_CHANNEL_PREFIXES", "reassigns,reassings,reassign"
    ).split(",") if x.strip()
)
REASSIGN_CHANNEL_ID = 1543240286615117925
# dodatno dozvoljeni kanali po ID-u (zarezom odvojeno u env-u)
REASSIGN_ALLOWED_CHANNEL_IDS = {
    int(x) for x in os.getenv(
        "REASSIGN_ALLOWED_CHANNEL_IDS", "1549009721984290866"
    ).split(",") if x.strip().isdigit()
}


def _is_reassign_channel(ch) -> bool:
    """True ako je kanal (ili parent kanal threada) reassign kanal — po ID-u ili po imenu."""
    import unicodedata
    for c in (ch, getattr(ch, "parent", None)):
        if c is None:
            continue
        if getattr(c, "id", None) in REASSIGN_ALLOWED_CHANNEL_IDS:
            return True
        raw = unicodedata.normalize("NFKD", getattr(c, "name", "") or "").lower()
        name = "".join(x for x in raw if x.isascii() and (x.isalnum() or x == "-"))
        name = name.lstrip("-")
        if name.startswith(REASSIGN_CHANNEL_PREFIXES) or "reass" in name:
            return True
    return False
pending_reassigns = {}  # user_id -> {"model","date","reassign_to","fans":[(name,sale),...],"preview_msg": Message}
reassign_msg_ids = set()  # cache id-jeva poruka (pending) da ne querijemo DB na svaku reakciju


def load_reassign_msg_ids():
    global reassign_msg_ids
    conn = _db()
    rows = conn.execute("SELECT ticket_msg_id, overview_msg_id FROM reassigns WHERE done=0").fetchall()
    conn.close()
    reassign_msg_ids = set()
    for r in rows:
        if r["ticket_msg_id"]:
            reassign_msg_ids.add(r["ticket_msg_id"])
        if r["overview_msg_id"]:
            reassign_msg_ids.add(r["overview_msg_id"])


def save_reassign(data, channel_id=None, user_id=None):
    conn = _db()
    cur = conn.execute(
        "INSERT INTO reassigns (model, date, chatter, fans, created_at, channel_id, user_id, kind) VALUES (?,?,?,?,?,?,?,?)",
        (
            data["model"],
            data["date"],
            data["reassign_to"],
            json.dumps(data["fans"], ensure_ascii=False),
            _local_now().isoformat(),
            channel_id,
            user_id,
            data.get("kind") or "sale",
        ),
    )
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def set_reassign_messages(rid, ticket_msg_id, overview_msg_id):
    conn = _db()
    conn.execute(
        "UPDATE reassigns SET ticket_msg_id=?, overview_msg_id=? WHERE id=?",
        (ticket_msg_id, overview_msg_id, rid),
    )
    conn.commit()
    conn.close()
    if ticket_msg_id:
        reassign_msg_ids.add(ticket_msg_id)
    if overview_msg_id:
        reassign_msg_ids.add(overview_msg_id)


def get_reassign_by_message(message_id):
    conn = _db()
    row = conn.execute(
        "SELECT id, channel_id, user_id, ticket_msg_id, overview_msg_id, done FROM reassigns WHERE ticket_msg_id=? OR overview_msg_id=?",
        (message_id, message_id),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "id": row["id"],
        "channel_id": row["channel_id"],
        "user_id": row["user_id"],
        "ticket_msg_id": row["ticket_msg_id"],
        "overview_msg_id": row["overview_msg_id"],
        "done": row["done"],
    }


def mark_reassign_done(rid):
    conn = _db()
    conn.execute("UPDATE reassigns SET done=1 WHERE id=?", (rid,))
    conn.commit()
    conn.close()


def mark_reassigns_done(ids):
    """Označi ID-eve kao urađeno (batch). Vraća (novi_id_evi, ukupno_traženo, potvrđeno_u_bazi)."""
    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return [], 0, 0
    marks = ",".join("?" * len(ids))
    conn = _db()
    newly_ids = [r["id"] for r in conn.execute(
        f"SELECT id FROM reassigns WHERE id IN ({marks}) AND done=0", ids
    ).fetchall()]
    if newly_ids:
        conn.execute(
            f"UPDATE reassigns SET done=1 WHERE id IN ({','.join('?' * len(newly_ids))})",
            newly_ids,
        )
        conn.commit()
    row = conn.execute(
        f"SELECT COUNT(*) AS n FROM reassigns WHERE id IN ({marks}) AND done=1", ids
    ).fetchone()
    confirmed = row["n"] if row else 0
    conn.close()
    print(
        f"[REASSIGN] done: novo={len(newly_ids)} confirmed={confirmed}/{len(ids)}",
        flush=True,
    )
    return newly_ids, len(ids), confirmed


def mark_reassigns_undone(ids):
    """Vrati ID-eve u nerešeno (batch). Vraća (vraćeno, ukupno_traženo)."""
    ids = [int(i) for i in ids if i is not None]
    if not ids:
        return 0, 0
    marks = ",".join("?" * len(ids))
    conn = _db()
    target = [r["id"] for r in conn.execute(
        f"SELECT id FROM reassigns WHERE id IN ({marks}) AND done=1", ids
    ).fetchall()]
    if target:
        conn.execute(
            f"UPDATE reassigns SET done=0 WHERE id IN ({','.join('?' * len(target))})",
            target,
        )
        conn.commit()
    conn.close()
    print(f"[REASSIGN] undone: {len(target)}/{len(ids)}", flush=True)
    return target, len(ids)


def delete_reassign(rid):
    conn = _db()
    conn.execute("DELETE FROM reassigns WHERE id=?", (rid,))
    conn.commit()
    conn.close()


def get_reassigns(done=False, kind="sale"):
    """kind: 'sale' = obični /reassign (default svuda), 'tip' = /tipreassign."""
    conn = _db()
    rows = conn.execute(
        "SELECT id, model, date, chatter, fans, channel_id, ticket_msg_id, overview_msg_id, user_id FROM reassigns "
        "WHERE done=? AND COALESCE(kind, 'sale')=? ORDER BY created_at DESC, id DESC",
        (1 if done else 0, kind),
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        try:
            fans = json.loads(r["fans"]) if r["fans"] else []
        except Exception:
            fans = []
        out.append({
            "id": r["id"],
            "model": r["model"],
            "date": r["date"],
            "chatter": r["chatter"],
            "fans": fans,
            "channel_id": r["channel_id"],
            "ticket_msg_id": r["ticket_msg_id"],
            "overview_msg_id": r["overview_msg_id"],
            "user_id": r["user_id"],
        })
    return out


def parse_date_str(s):
    s = (s or "").strip().rstrip(".")
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        pass
    for fmt in ("%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(s, fmt).date()
        except Exception:
            continue
    m = re.match(r"^(\d{1,2})\.(\d{1,2})\.?$", s)
    if m:
        try:
            return datetime(_local_now().year, int(m.group(2)), int(m.group(1))).date()
        except Exception:
            return None
    return None


def format_date_str(s):
    d = parse_date_str(s)
    return d.strftime("%d.%m.%Y") if d else s


def format_reassign(data):
    lines = [f"MODEL: {data['model']}"]
    for name, sale in data["fans"]:
        lines.append(f"FAN'S NAME (ne fan's @): {name}")
        lines.append(f"{'TIP' if data.get('kind') == 'tip' else 'SALE'}: ${sale}")
    lines.append(f"DATE: {format_date_str(data['date'])}")
    lines.append(f"REASSIGN TO: {data['reassign_to']}")
    return "\n".join(lines)


class ReassignActionsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=900)

    @discord.ui.button(label="➕ Dodaj još", style=discord.ButtonStyle.secondary)
    async def add_fan(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddFanModal())

    @discord.ui.button(label="✅ Završi", style=discord.ButtonStyle.success)
    async def finish(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = pending_reassigns.pop(interaction.user.id, None)
        if not data:
            await interaction.response.send_message("❌ Nema započetog reassign-a.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        original_channel = interaction.channel
        info_text = ("💸 **TIP REASSIGN**" if data.get("kind") == "tip" else "🔄 **REASSIGN**") + f"\n\n{format_reassign(data)}"

        rid = save_reassign(
            data,
            channel_id=original_channel.id if original_channel else None,
            user_id=interaction.user.id,
        )

        ticket_msg_id = None
        overview_msg_id = None
        # 1) info u kanalu gde je komanda pokrenuta (npr. ticket)
        if original_channel:
            try:
                m1 = await original_channel.send(info_text)
                await m1.add_reaction("✅")
                ticket_msg_id = m1.id
            except Exception as e:
                print("[REASSIGN] ticket send fail:", e)

        # 2) info u preglednom kanalu (preskoči ako je komanda već pokrenuta u njemu)
        overview = bot.get_channel(REASSIGN_CHANNEL_ID)
        if overview and original_channel and overview.id == original_channel.id:
            overview = None
        if overview:
            try:
                m2 = await overview.send(info_text)
                await m2.add_reaction("✅")
                overview_msg_id = m2.id
            except Exception as e:
                print("[REASSIGN] overview send fail:", e)

        set_reassign_messages(rid, ticket_msg_id, overview_msg_id)

        await interaction.edit_original_response(content="✅ Reassign poslat.", view=None)


class ReassignModal(Modal, title="Reassign unos"):
    def __init__(self, model, date, kind="sale"):
        super().__init__(timeout=None, title=("Tip reassign unos" if kind == "tip" else "Reassign unos"))
        self.model = model
        self.date = date
        self.kind = kind
        self.fan = TextInput(label="Fan's name (ne @)", required=True, max_length=100)
        self.sale = TextInput(label=("Tip ($)" if kind == "tip" else "Sale ($)"), required=True, max_length=20)
        self.add_item(self.fan)
        self.add_item(self.sale)

    async def on_submit(self, interaction: discord.Interaction):
        _, err = _validate_sale(self.sale.value)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)
        data = {
            "model": self.model,
            "date": self.date,
            "reassign_to": interaction.user.display_name,
            "fans": [(self.fan.value.strip(), self.sale.value.strip())],
            "kind": self.kind,
        }
        pending_reassigns[interaction.user.id] = data
        await interaction.response.send_message(
            "**Reassign (u izradi):**\n\n" + format_reassign(data),
            view=ReassignActionsView(),
            ephemeral=True,
        )
        msg = await interaction.original_response()
        data["preview_msg"] = msg


class AddFanModal(Modal, title="Dodaj fan-a"):
    def __init__(self):
        super().__init__(timeout=None)
        self.fan = TextInput(label="Fan's name (ne @)", required=True, max_length=100)
        self.sale = TextInput(label="Sale ($)", required=True, max_length=20)
        self.add_item(self.fan)
        self.add_item(self.sale)

    async def on_submit(self, interaction: discord.Interaction):
        data = pending_reassigns.get(interaction.user.id)
        if not data:
            await interaction.response.send_message("❌ Nema započetog reassign-a.", ephemeral=True)
            return
        _, err = _validate_sale(self.sale.value)
        if err:
            return await interaction.response.send_message(err, ephemeral=True)
        fan_name = self.fan.value.strip()
        if any((n or "").strip().lower() == fan_name.lower() for n, _ in data["fans"]):
            return await interaction.response.send_message(
                f"❌ Fan `{fan_name}` je već unet u ovaj reassign. Ako su dve različite osobe, dodaj nešto u ime (npr. `{fan_name} 2`).",
                ephemeral=True,
            )
        data["fans"].append((fan_name, self.sale.value.strip()))
        await interaction.response.defer(ephemeral=True)
        preview_msg = data.get("preview_msg")
        if preview_msg:
            try:
                await preview_msg.edit(
                    content="**Reassign (u izradi):**\n\n" + format_reassign(data),
                    view=ReassignActionsView(),
                )
            except Exception as e:
                print("[REASSIGN] preview edit fail:", e)


_creators_cache = None
_creators_cache_time = 0.0


async def fetch_creators():
    if not NOTION_TOKEN or not NOTION_DATABASE_ID:
        return []

    def _fetch():
        headers = {
            "Authorization": f"Bearer {NOTION_TOKEN}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json",
        }
        url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
        names = []
        seen = set()
        payload = {
            "page_size": 100,
            "filter": {"property": "STATUS", "select": {"equals": "Active"}},
        }
        while True:
            r = requests.post(url, headers=headers, json=payload, timeout=30)
            if r.status_code != 200:
                break
            data = r.json()
            for item in data.get("results", []):
                title = "".join(t.get("plain_text", "") for t in item["properties"].get("CREATOR", {}).get("title", []))
                name = title.strip().split("\n", 1)[0].strip()[:100]
                if name and name not in seen:
                    seen.add(name)
                    names.append(name)
            if data.get("has_more") and data.get("next_cursor"):
                payload["start_cursor"] = data["next_cursor"]
            else:
                break
        return names

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        print("[REASSIGN] fetch_creators fail:", e)
        return []


async def get_creators_cached():
    global _creators_cache, _creators_cache_time
    if _creators_cache and (time.time() - _creators_cache_time) < 3600:
        return _creators_cache
    creators = await fetch_creators()
    if creators:
        _creators_cache = creators
        _creators_cache_time = time.time()
    return _creators_cache or []


async def model_autocomplete(interaction: discord.Interaction, current: str):
    creators = await get_creators_cached()
    current = (current or "").strip().lower()
    matches = [c for c in creators if current in c.lower()][:25]
    return [app_commands.Choice(name=c, value=c) for c in matches]


REASSIGN_PAUSED = False  # True = /reassign potpuno ugašen
REASSIGN_ONLY_MONTH = "2026-11"  # od 01.12.2026 /reassign samo za zaostale novembarske datume ("" = normalno, 3 dana)


@tree.command(name="reassign", description="Prijavi reassign prodaje", guild=GUILD_OBJ)
@app_commands.autocomplete(model=model_autocomplete)
async def reassign_cmd(interaction: discord.Interaction, model: str):
    if REASSIGN_PAUSED:
        return await interaction.response.send_message(
            "⏸ /reassign je trenutno **pauziran** i više se ne koristi.", ephemeral=True,
        )
    if REASSIGN_ONLY_MONTH:
        y, mo = map(int, REASSIGN_ONLY_MONTH.split("-"))
        first = datetime(y, mo, 1).date()
        nxt = datetime(y + (mo == 12), mo % 12 + 1, 1).date()
        last = min(nxt - timedelta(days=1), _local_now().date())
        nov_dates = [last - timedelta(days=i) for i in range((last - first).days + 1)]
        if not nov_dates or not _is_reassign_channel(interaction.channel):
            return await interaction.response.send_message(
                f"❌ /reassign se sada koristi samo za zaostale reassignove iz {first.strftime('%m.%Y')} i samo u reassigns kanalima.", ephemeral=True,
            )
        return await interaction.response.send_message(
            f"🗓 Izaberi datum za **{model}** (samo {first.strftime('%m.%Y')} — /reassign za nove datume više ne radi):",
            view=ReassignDateView(model, nov_dates),
            ephemeral=True,
        )
    if not _is_reassign_channel(interaction.channel):
        ch = interaction.channel
        return await interaction.response.send_message(
            f"❌ /reassign se koristi samo u reassigns kanalima "
            f"(npr. #{REASSIGN_CHANNEL_PREFIX}team-1).\n"
            f"-# kanal: `{getattr(ch, 'name', '?')}` / id `{getattr(ch, 'id', '?')}`",
            ephemeral=True,
        )
    dates = build_reassign_dates()
    await interaction.response.send_message(
        f"🗓 Izaberi datum za **{model}**:",
        view=ReassignDateView(model, dates),
        ephemeral=True,
    )


@tree.command(name="tipreassign", description="Prijavi reassign TIPA (isto kao /reassign, samo za tipove)", guild=GUILD_OBJ)
@app_commands.autocomplete(model=model_autocomplete)
async def tipreassign_cmd(interaction: discord.Interaction, model: str):
    if not _is_reassign_channel(interaction.channel):
        ch = interaction.channel
        return await interaction.response.send_message(
            f"❌ /tipreassign se koristi samo u reassigns kanalima "
            f"(npr. #{REASSIGN_CHANNEL_PREFIX}team-1).\n"
            f"-# kanal: `{getattr(ch, 'name', '?')}` / id `{getattr(ch, 'id', '?')}`",
            ephemeral=True,
        )
    dates = build_reassign_dates()
    await interaction.response.send_message(
        f"💸 Tip reassign — izaberi datum za **{model}**:",
        view=ReassignDateView(model, dates, kind="tip"),
        ephemeral=True,
    )


def build_reassign_dates():
    today = _local_now().date()
    return [today - timedelta(days=i) for i in range(0, 3)]


class ReassignDateSelect(discord.ui.Select):
    def __init__(self, dates):
        rel = {0: "DANAS", 1: "JUČE", 2: "PREKJUČE"}
        today = _local_now().date()
        options = []
        for i, d in enumerate(dates):
            options.append(
                discord.SelectOption(
                    label=rel.get((today - d).days, d.strftime("%d.%m.%Y")),
                    value=d.isoformat(),
                    description=f"{d.strftime('%d.%m.%Y')} · {SR_WEEKDAYS[d.weekday()]}",
                )
            )
        super().__init__(placeholder="Izaberi datum", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(ReassignModal(self.view.model, self.values[0], getattr(self.view, "kind", "sale")))


class ReassignDateView(discord.ui.View):
    def __init__(self, model, dates, kind="sale"):
        super().__init__(timeout=600)
        self.kind = kind
        self.model = model
        self.dates = dates
        self.page = 0
        self._render()

    @property
    def total_pages(self):
        return (len(self.dates) + 24) // 25

    def _page_dates(self):
        return self.dates[self.page * 25:(self.page + 1) * 25]

    def _render(self):
        self.clear_items()
        self.add_item(ReassignDateSelect(self._page_dates()))
        prev_btn = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="◀", row=1, disabled=(self.page == 0))
        prev_btn.callback = self._prev
        next_btn = discord.ui.Button(style=discord.ButtonStyle.secondary, emoji="▶", row=1, disabled=(self.page >= self.total_pages - 1))
        next_btn.callback = self._next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    async def _prev(self, interaction: discord.Interaction):
        self.page -= 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction):
        self.page += 1
        self._render()
        await interaction.response.edit_message(view=self)


def _fans_str(fans):
    return ", ".join(f"{name} (${sale})" for name, sale in fans)


def reassign_jump(r):
    msg_id = r.get("overview_msg_id") or r.get("ticket_msg_id")
    if not msg_id or not GUILD_ID:
        return None
    ch_id = REASSIGN_CHANNEL_ID if r.get("overview_msg_id") else r.get("channel_id")
    if not ch_id:
        return None
    return f"https://discord.com/channels/{GUILD_ID}/{ch_id}/{msg_id}"


def _entry_lines(r, name):
    jump = reassign_jump(r)
    link = f" ↪ [skoči na poruku]({jump})" if jump else ""
    return f"• {name}: {_fans_str(r['fans'])}{link}"


def _date_sort_key(s):
    d = parse_date_str(s)
    return d if d else datetime(9999, 12, 31).date()


async def _send_chunks(interaction, lines, limit=1900):
    chunks = []
    cur = []
    cur_len = 0
    for ln in lines:
        if cur and cur_len + len(ln) + 1 > limit:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))
    for ch in chunks:
        await interaction.followup.send(ch, ephemeral=True)


REASSIGN_DELETE_DM = "proverite da li je dobar datum unet. Ako je javljeno već da reassign ne treba da se odradi, samo ignorisite poruku"


class ReassignListSelect(discord.ui.Select):
    def __init__(self, reassigns):
        options = []
        for r in reassigns[:25]:
            label = f"{r['model']} — {format_date_str(r['date'])} ({r['chatter']})"
            options.append(discord.SelectOption(label=label[:100], value=str(r["id"])))
        super().__init__(placeholder="Izaberi reassign", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.selected_id = int(self.values[0])
        await interaction.response.defer()


DONE_EMOJI = "☑️"


async def remove_done_reactions(reassigns, delay=0.3):
    """Skida ☑️ sa poruka i vraća ih u listu onih koje ✅ može da zatvori."""
    for r in reassigns:
        targets = [
            (r.get("channel_id"), r.get("ticket_msg_id")),
            (REASSIGN_CHANNEL_ID, r.get("overview_msg_id")),
        ]
        for chan_id, msg_id in targets:
            if not msg_id:
                continue
            reassign_msg_ids.add(msg_id)
            ch = bot.get_channel(chan_id) if chan_id else None
            if not ch:
                continue
            try:
                msg = await ch.fetch_message(msg_id)
                await msg.remove_reaction(DONE_EMOJI, bot.user)
            except Exception as e:
                print(f"[REASSIGN] skidanje ☑️ (msg {msg_id}) nije uspelo:", e, flush=True)
            await asyncio.sleep(delay)
    print(f"[REASSIGN] ☑️ skinuto za {len(reassigns)} reassign(a)", flush=True)


async def add_done_reactions(reassigns, delay=0.3):
    """Dodaje ☑️ na originalne reassign poruke (ticket + pregledni kanal)."""
    ok = 0
    for r in reassigns:
        targets = [
            (r.get("channel_id"), r.get("ticket_msg_id")),
            (REASSIGN_CHANNEL_ID, r.get("overview_msg_id")),
        ]
        for chan_id, msg_id in targets:
            if not chan_id or not msg_id:
                continue
            ch = bot.get_channel(chan_id)
            if not ch:
                continue
            try:
                msg = await ch.fetch_message(msg_id)
                await msg.add_reaction(DONE_EMOJI)
                ok += 1
                reassign_msg_ids.discard(msg_id)
            except Exception as e:
                print(f"[REASSIGN] react fail (msg {msg_id}):", e, flush=True)
            await asyncio.sleep(delay)
    print(f"[REASSIGN] ☑️ dodato na {ok} poruka", flush=True)
    return ok


def build_reassign_xlsx(reassigns):
    """Vraća (bytes, broj_redova). Kolone: creator / fan / date / sale amount ($); za TIP export + chatter."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    is_tip = any(r.get("kind") == "tip" for r in reassigns)
    wb = Workbook()
    ws = wb.active
    ws.title = "Tips" if is_tip else "Reassigns"
    ws.append(["creator", "fan", "date", "tip amount ($)" if is_tip else "sale amount ($)"] + (["chatter"] if is_tip else []))
    rows = 0
    ordered = sorted(
        reassigns,
        key=lambda x: (_date_sort_key(x.get("date")), (x.get("model") or "").lower()),
    )
    for r in ordered:
        d = parse_date_str(r.get("date"))
        date_txt = d.strftime("%d.%m.%Y") if d else (r.get("date") or "")
        for fan in (r.get("fans") or []):
            try:
                name, sale = fan
            except Exception:
                name, sale = str(fan), 0
            ws.append([r.get("model") or "", name or "", date_txt, _parse_sale(sale)] + ([r.get("chatter") or ""] if is_tip else []))
            rows += 1
    for col, width in (("A", 28), ("B", 30), ("C", 14), ("D", 16), ("E", 22)):
        ws.column_dimensions[col].width = width
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2, min_col=4, max_col=4):
        for cell in row:
            cell.number_format = "#,##0.00"
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.getvalue(), rows


async def send_reassign_xlsx(interaction, reassigns, label="reassigns"):
    """Napravi i pošalji .xlsx (ephemeral)."""
    if not reassigns:
        return await interaction.followup.send("Nema reassignova za export.", ephemeral=True)
    data, rows = await asyncio.to_thread(build_reassign_xlsx, reassigns)
    if not rows:
        return await interaction.followup.send("Nema nijednog fan zapisa za export.", ephemeral=True)
    fname = f"{label}-{_local_now().strftime('%Y%m%d-%H%M')}.xlsx"
    await interaction.followup.send(
        f"📄 Export: {rows} red(ova) iz {len(reassigns)} reassign(a).",
        file=discord.File(io.BytesIO(data), filename=fname),
        ephemeral=True,
    )


class ConfirmAllDoneView(discord.ui.View):
    def __init__(self, parent):
        super().__init__(timeout=120)
        self.parent = parent

    @discord.ui.button(label="✅ Da, označi sve", style=discord.ButtonStyle.danger)
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await self.parent._run_all_done(interaction)

    @discord.ui.button(label="↩ Otkaži", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(content="Otkazano, ništa nije promenjeno.", view=None)


class ReassignListActions(discord.ui.View):
    def __init__(self, reassigns, all_reassigns=None):
        super().__init__(timeout=1800)
        self.reassigns = reassigns
        self.all_reassigns = list(all_reassigns) if all_reassigns is not None else list(reassigns)
        # ID-evi se pamte odmah, da dugmad rade i kad se lista u međuvremenu promeni
        self.chunk_ids = [r["id"] for r in self.reassigns if r.get("id")]
        self.all_ids = [r["id"] for r in self.all_reassigns if r.get("id")]
        self.selected_id = None
        if reassigns:
            self.add_item(ReassignListSelect(reassigns))

    async def _notify_ceter(self, interaction, r):
        if not r or not r.get("user_id"):
            return
        guild = interaction.guild
        user = guild.get_member(r["user_id"])
        if not user:
            try:
                user = await guild.fetch_member(r["user_id"])
            except Exception:
                return
        try:
            await user.send(REASSIGN_DELETE_DM)
        except Exception as e:
            print("[REASSIGN] DM ceteru neuspelo:", e)

    @discord.ui.button(label="✅ Urađeno", style=discord.ButtonStyle.success)
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            await interaction.response.send_message("Prvo izaberi reassign iz liste.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        newly_ids, _total, _conf = await asyncio.to_thread(mark_reassigns_done, [self.selected_id])
        picked = next((x for x in self.all_reassigns if x.get("id") == self.selected_id), None)
        if picked and newly_ids:
            asyncio.create_task(add_done_reactions([picked]))
        msg = "✅ Označeno kao urađeno." if newly_ids else "ℹ️ Taj reassign je već bio označen kao urađen."
        await interaction.followup.send(msg, ephemeral=True)

    @discord.ui.button(label="🗑 Izbriši", style=discord.ButtonStyle.danger)
    async def delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_id:
            await interaction.response.send_message("Prvo izaberi reassign iz liste.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        r = next((x for x in self.reassigns if x["id"] == self.selected_id), None)
        await asyncio.to_thread(delete_reassign, self.selected_id)
        await self._notify_ceter(interaction, r)
        await interaction.followup.send("🗑 Reassign obrisan.", ephemeral=True)

    @discord.ui.button(label="📦 Označi ovaj deo kao urađeno", style=discord.ButtonStyle.primary)
    async def chunk_done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.chunk_ids:
            await interaction.response.send_message(
                "ℹ️ U ovom delu liste nema nijednog reassigna za označavanje.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        newly_ids, total, confirmed = await asyncio.to_thread(mark_reassigns_done, self.chunk_ids)
        new_set = set(newly_ids)
        fresh = [r for r in self.reassigns if r.get("id") in new_set]
        if fresh:
            asyncio.create_task(add_done_reactions(fresh))
        await interaction.followup.send(
            f"✅ Ovaj deo: sada je urađeno {confirmed}/{total} "
            f"(novo označeno: {len(newly_ids)}). ☑️ reakcija ide samo na te nove.",
            ephemeral=True,
        )

    @discord.ui.button(label="📄 Export .xlsx", style=discord.ButtonStyle.secondary)
    async def export_xlsx(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await send_reassign_xlsx(interaction, self.all_reassigns,
                                     "tips" if any(r.get("kind") == "tip" for r in self.all_reassigns) else "reassigns")
        except Exception as e:
            print("[EXPORT] fail:", e, flush=True)
            await interaction.followup.send(f"❌ Export nije uspeo: {e}", ephemeral=True)

    @discord.ui.button(label="↩ Vrati SVE izlistane u nerešeno", style=discord.ButtonStyle.secondary)
    async def all_undone(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.all_ids:
            await interaction.response.send_message("ℹ️ Nema izlistanih reassignova.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        back_ids, total = await asyncio.to_thread(mark_reassigns_undone, self.all_ids)
        back_set = set(back_ids)
        back = [r for r in self.all_reassigns if r.get("id") in back_set]
        if back:
            asyncio.create_task(remove_done_reactions(back))
        await interaction.followup.send(
            f"↩ Vraćeno u nerešeno: {len(back_ids)} od {total} reassign(a). "
            "☑️ se skida, a ✅ ponovo radi na tim porukama.",
            ephemeral=True,
        )

    @discord.ui.button(label="✔ Označi SVE izlistane kao urađeno", style=discord.ButtonStyle.secondary)
    async def all_done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.all_ids:
            await interaction.response.send_message(
                "ℹ️ Nema izlistanih reassignova za označavanje.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"⚠️ Označiće **{len(self.all_ids)}** reassign(a) iz cele liste kao urađeno. Jesi siguran/na?",
            view=ConfirmAllDoneView(self),
            ephemeral=True,
        )

    async def _run_all_done(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content="⏳ Označavam...", view=None)
        newly_ids, total, confirmed = await asyncio.to_thread(mark_reassigns_done, self.all_ids)
        new_set = set(newly_ids)
        fresh = [r for r in self.all_reassigns if r.get("id") in new_set]
        if fresh:
            asyncio.create_task(add_done_reactions(fresh))
        await interaction.followup.send(
            f"✅ Cela lista: sada je urađeno {confirmed}/{total} "
            f"(novo označeno: {len(newly_ids)}). ☑️ reakcija ide samo na te nove.",
            ephemeral=True,
        )


async def _send_list_with_actions(interaction, lines, reassigns):
    chunks = []
    cur = []
    cur_len = 0
    for ln in lines:
        if cur and cur_len + len(ln) + 1 > 1900:
            chunks.append("\n".join(cur))
            cur = []
            cur_len = 0
        cur.append(ln)
        cur_len += len(ln) + 1
    if cur:
        chunks.append("\n".join(cur))

    view = ReassignListActions(reassigns)
    for i, ch in enumerate(chunks):
        if i == 0:
            await interaction.followup.send(ch, ephemeral=True, view=view)
        else:
            await interaction.followup.send(ch, ephemeral=True)


def _ceter_sort_key(name):
    """y -> yy -> yyy -> ostali (abecedno unutar grupe)."""
    n = (name or "").strip().lower()
    m = re.match(r"^(y+)", n)
    return (len(m.group(1)) if m else 99, n)


async def _send_items_with_actions(interaction, items, all_reassigns, limit=1900):
    """items = [(tekst_linije, reassign_ili_None)]. Svaki chunk dobija svoja dugmad."""
    chunks = []
    cur_lines, cur_rs, cur_len = [], [], 0
    for text, r in items:
        if cur_lines and cur_len + len(text) + 1 > limit:
            chunks.append((cur_lines, cur_rs))
            cur_lines, cur_rs, cur_len = [], [], 0
        cur_lines.append(text)
        cur_len += len(text) + 1
        if r is not None and r.get("id"):
            cur_rs.append(r)
    if cur_lines:
        chunks.append((cur_lines, cur_rs))

    all_list = list(all_reassigns) if all_reassigns else [r for _, r in items if r is not None and r.get("id")]
    total = len(chunks)
    for i, (lines_, rs_) in enumerate(chunks, start=1):
        body = "\n".join(lines_)
        if total > 1:
            body = f"{body}\n*— deo {i}/{total} —*"
        if rs_ or all_list:
            view = ReassignListActions(rs_, all_reassigns=all_list)
            await interaction.followup.send(body, ephemeral=True, view=view)
        else:
            await interaction.followup.send(body, ephemeral=True)


_listr_counts_cache = {"t": 0.0, "data": {}}


def _listr_counts():
    """Broj reassignova po datumu; keš 30s da autocomplete ne obara bazu."""
    now = time.time()
    if now - _listr_counts_cache["t"] < 30 and _listr_counts_cache["data"]:
        return _listr_counts_cache["data"]
    counts = {}
    try:
        for r in get_reassigns(done=False) + get_reassigns(done=True):
            d = parse_date_str(r["date"])
            if d:
                counts[d] = counts.get(d, 0) + 1
    except Exception as e:
        print("[LISTR] counts fail:", e, flush=True)
        return _listr_counts_cache["data"]
    _listr_counts_cache["t"] = now
    _listr_counts_cache["data"] = counts
    return counts


async def listr_date_autocomplete(interaction: discord.Interaction, current: str):
    """Predlozi: poslednjih 30 dana (danas -> unazad), bez budućnosti. Discord max 25 — kucanjem se filtrira ostatak."""
    current = (current or "").strip()
    q = current.lower()
    today = _local_now().date()
    counts = _listr_counts()

    def label(d):
        delta = (today - d).days
        name = "danas" if delta == 0 else "juče" if delta == 1 else SR_WEEKDAYS[d.weekday()]
        extra = f" • {counts[d]} reassign" if counts.get(d) else ""
        return f"{d.strftime('%d.%m.%Y')} — {name}{extra}"

    def choice(d):
        return app_commands.Choice(name=label(d), value=d.strftime("%d.%m.%Y"))

    typed = parse_date_str(current)
    if typed:
        # ukucan konkretan datum → samo on (budućnost se ne nudi)
        return [choice(typed)] if typed <= today else []
    days = [today - timedelta(days=i) for i in range(30)]  # danas → 29 dana unazad
    matches = [d for d in days if not q or q in label(d).lower()]
    return [choice(d) for d in matches[:25]]


async def _list_reassigns_range(interaction, od, do_, status, group_by, model_q="", kind="sale"):
    """Zajednička logika za /listr (po modelu) i /listch (po chatteru) u opsegu datuma."""
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    start = parse_date_str(od)
    if not start:
        return await interaction.followup.send(f"❌ Neispravan datum 'od': `{od}` (koristi DD.MM.YYYY).", ephemeral=True)
    end = parse_date_str(do_) if (do_ or "").strip() else today
    if not end:
        return await interaction.followup.send(f"❌ Neispravan datum 'do': `{do_}` (koristi DD.MM.YYYY).", ephemeral=True)
    if start > end:
        start, end = end, start
    if start > today:
        return await interaction.followup.send("❌ Datum ne može biti u budućnosti.", ephemeral=True)
    if end > today:
        end = today

    open_reassigns = get_reassigns(done=False, kind=kind)
    done_reassigns = get_reassigns(done=True, kind=kind)
    for r in open_reassigns:
        r["done"] = False
        r["kind"] = kind
    for r in done_reassigns:
        r["done"] = True
        r["kind"] = kind
    reassigns = open_reassigns + done_reassigns
    if not reassigns:
        return await interaction.followup.send("Nema tip reassignova." if kind == "tip" else "Nema reassignova.", ephemeral=True)

    mq = (model_q or "").strip().lower()
    filtered = []
    for r in reassigns:
        if status == "open" and r.get("done"):
            continue
        if status == "done" and not r.get("done"):
            continue
        if mq and (r.get("model") or "").strip().lower() != mq:
            continue
        d = parse_date_str(r["date"])
        if d and start <= d <= end:
            filtered.append(r)
    status_txt = {"open": "nerešeni", "done": "urađeni", "all": "svi"}.get(status, "nerešeni")
    range_txt = f"{start.strftime('%d.%m.%Y')} – {end.strftime('%d.%m.%Y')} ({status_txt})"
    if mq:
        range_txt += f" • model: {model_q.strip()}"
    if not filtered:
        return await interaction.followup.send(f"Nema reassignova za {range_txt}.", ephemeral=True)

    open_count = sum(1 for r in filtered if not r.get("done"))
    items = [
        (
            f"📅 {range_txt} — {len(filtered)} reassign(a) "
            f"({open_count} nerešeno, {len(filtered) - open_count} urađeno)",
            None,
        ),
        ("", None),
    ]
    groups = {}
    if group_by == "model":
        for r in filtered:
            groups.setdefault((r.get("model") or "—").strip(), []).append(r)
        for model in sorted(groups, key=lambda m: m.lower()):
            rs = sorted(groups[model], key=lambda r: (_date_sort_key(r["date"]), _ceter_sort_key((r.get("chatter") or "").strip())))
            items.append((f"**{model}** ({len(rs)})", None))
            for r in rs:
                prefix = "✅ " if r.get("done") else ""
                label = f"{(r.get('chatter') or '—').strip()} — {format_date_str(r['date'])}"
                items.append((prefix + _entry_lines(r, label), r))
            items.append(("", None))
    else:
        for r in filtered:
            groups.setdefault((r.get("chatter") or "—").strip(), []).append(r)
        for ceter in sorted(groups, key=_ceter_sort_key):
            rs = sorted(groups[ceter], key=lambda r: (_date_sort_key(r["date"]), (r["model"] or "").lower()))
            items.append((f"**{ceter}**", None))
            for r in rs:
                prefix = "✅ " if r.get("done") else ""
                label = f"{r['model']} — {format_date_str(r['date'])}"
                items.append((prefix + _entry_lines(r, label), r))
            items.append(("", None))

    await _send_items_with_actions(interaction, items, filtered)


@tree.command(name="listr", description="Team: svi reassignovi poređani po modelu (A–Z) u opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listr(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "model")


@tree.command(name="listtip", description="Team: svi TIP reassignovi poređani po modelu (A–Z) u opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listtip(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "model", kind="tip")


@tree.command(name="exportr", description="Export reassignova u .xlsx (creator/fan/date/sale)", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma (opciono, DD.MM.YYYY)",
    do_="Do datuma (opciono, prazno = danas)",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def exportr(interaction: discord.Interaction, od: str = "", do_: str = "", status: str = "open"):
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    start = parse_date_str(od) if (od or "").strip() else None
    end = parse_date_str(do_) if (do_ or "").strip() else (today if start else None)
    if (od or "").strip() and not start:
        return await interaction.followup.send(f"❌ Neispravan datum 'od': `{od}`.", ephemeral=True)
    if (do_ or "").strip() and not end:
        return await interaction.followup.send(f"❌ Neispravan datum 'do': `{do_}`.", ephemeral=True)
    if start and end and start > end:
        start, end = end, start

    open_reassigns = get_reassigns(done=False)
    done_reassigns = get_reassigns(done=True)
    for r in open_reassigns:
        r["done"] = False
    for r in done_reassigns:
        r["done"] = True
    if status == "open":
        pool = open_reassigns
    elif status == "done":
        pool = done_reassigns
    else:
        pool = open_reassigns + done_reassigns

    selected = []
    for r in pool:
        if start:
            d = parse_date_str(r.get("date"))
            if not d or d < start or (end and d > end):
                continue
        selected.append(r)

    label = "reassigns-" + {"open": "neresen", "done": "uradjen", "all": "svi"}.get(status, "neresen")
    try:
        await send_reassign_xlsx(interaction, selected, label)
    except Exception as e:
        print("[EXPORT] fail:", e, flush=True)
        await interaction.followup.send(f"❌ Export nije uspeo: {e}", ephemeral=True)


@tree.command(name="listch", description="Team: reassignovi po CHATTERU u izabranom opsegu datuma", guild=GUILD_OBJ)
@app_commands.rename(do_="do")
@app_commands.describe(
    od="Od datuma — izaberi iz poslednjih 30 dana ili ukucaj (DD.MM.YYYY)",
    do_="Do datuma — prazno = danas",
)
@app_commands.choices(status=[
    app_commands.Choice(name="Samo nerešeni", value="open"),
    app_commands.Choice(name="Svi (nerešeni + urađeni)", value="all"),
    app_commands.Choice(name="Samo urađeni", value="done"),
])
@app_commands.autocomplete(od=listr_date_autocomplete, do_=listr_date_autocomplete)
async def listch(interaction: discord.Interaction, od: str, do_: str = "", status: str = "open"):
    await _list_reassigns_range(interaction, od, do_, status, "chatter")


@tree.command(name="listundone", description="Lista nerešenih reassignova za jednog cetera", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (chattera)")
async def listundone(interaction: discord.Interaction, ceter: str):
    await interaction.response.defer(ephemeral=True)
    reassigns = get_reassigns()  # done=False po default-u -> samo nerešeni
    query = ceter.strip().lower()
    matched = [r for r in reassigns if r["chatter"].lower() == query]
    if not matched:
        return await interaction.followup.send(f"Nema nerešenih reassignova za '{ceter}'.", ephemeral=True)

    groups = {}
    for r in matched:
        groups.setdefault(r["date"], []).append(r)

    items = [(f"Nerešeni reassignovi — {ceter}", None), ("", None)]
    for date, rs in sorted(groups.items(), key=lambda x: _date_sort_key(x[0])):
        items.append((f"{format_date_str(date)}", None))
        for r in rs:
            items.append((_entry_lines(r, r["model"]), r))
        items.append(("", None))

    await _send_items_with_actions(interaction, items, matched)


MAX_SALE = 200.0


def _validate_sale(raw):
    """Vraća (iznos, greška). Iznos preko MAX_SALE se odbija da se unos proveri još jednom."""
    txt = str(raw or "").strip()
    cleaned = txt.replace("$", "").replace(",", ".").replace(" ", "")
    try:
        val = float(cleaned)
    except Exception:
        return None, f"❌ Iznos `{txt}` nije broj. Unesi npr. `120` ili `120.5`."
    if val <= 0:
        return None, f"❌ Iznos mora biti veći od 0 (uneo si `{txt}`)."
    if val > MAX_SALE:
        return None, (
            f"⚠️ Uneo si **${val:,.2f}**, što je više od ${MAX_SALE:,.0f}.\n"
            "Proveri još jednom unos pa probaj ponovo. Ako je iznos stvarno toliki, javi menadžeru."
        )
    return val, None


def _parse_sale(s):
    s = str(s or "").replace("$", "").replace(",", "").replace(" ", "").strip()
    try:
        return float(s)
    except Exception:
        return 0.0


@tree.command(name="rtotal", description="Zbir reassignova jednog cetera za mesec (gross)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (chattera)", mesec="Mesec u formatu MM.YYYY (npr. 09.2026)")
@need_off_manager()
async def rtotal(interaction: discord.Interaction, ceter: str, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"

    reassigns = get_reassigns(done=False) + get_reassigns(done=True)
    query = ceter.strip().lower()
    total_reassigns = 0
    total_fans = 0
    total_usd = 0.0
    for r in reassigns:
        if r["chatter"].lower() != query:
            continue
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        total_reassigns += 1
        fans = r.get("fans") or []
        total_fans += len(fans)
        for name, sale in fans:
            total_usd += _parse_sale(sale)

    await interaction.followup.send(
        f"📊 **{ceter}** — {month}\n"
        f"Reassignova: {total_reassigns}\n"
        f"Fanova: {total_fans}\n"
        f"Ukupno: ${total_usd:,.0f}",
        ephemeral=True,
    )


@tree.command(name="tiptotal", description="Zbir TIP reassignova za mesec — jedan ceter ili svi (prazno)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Ime cetera (prazno = svi ceteri)", mesec="Mesec u formatu MM.YYYY (npr. 11.2026)")
@need_off_manager()
async def tiptotal(interaction: discord.Interaction, ceter: str = None, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"
    tips = get_reassigns(done=False, kind="tip") + get_reassigns(done=True, kind="tip")
    query = (ceter or "").strip().lower()
    per = {}
    for r in tips:
        name = (r.get("chatter") or "—").strip()
        if query and name.lower() != query:
            continue
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        row = per.setdefault(name, {"n": 0, "fans": 0, "usd": 0.0})
        row["n"] += 1
        for _fan, amt in (r.get("fans") or []):
            row["fans"] += 1
            row["usd"] += _parse_sale(amt)
    label = datetime.strptime(month, "%Y-%m").strftime("%m.%Y")
    if not per:
        return await interaction.followup.send(f"💸 Nema tip reassignova za {ceter + ' — ' if ceter else ''}{label}.", ephemeral=True)
    lines = [f"💸 **TIP reassign — {label}**" + (f" — {ceter}" if ceter else ""), ""]
    for name, row in sorted(per.items(), key=lambda kv: -kv[1]["usd"]):
        lines.append(f"**{name}** — ${row['usd']:,.0f} ({row['n']} reassign, {row['fans']} fan)")
    tot = sum(r["usd"] for r in per.values())
    lines += ["", f"Ukupno: **${tot:,.0f}** · ceter(a): {len(per)} · reassignova: {sum(r['n'] for r in per.values())}"]
    text = "\n".join(lines)
    for i in range(0, len(text), 1900):
        await interaction.followup.send(text[i:i + 1900], ephemeral=True)


@tree.command(name="rtotaltotal", description="Zbir svih reassignova svih cetera za mesec (gross)", guild=GUILD_OBJ)
@app_commands.describe(mesec="Mesec u formatu MM.YYYY (npr. 09.2026)")
@need_off_manager()
async def rtotaltotal(interaction: discord.Interaction, mesec: str = None):
    await interaction.response.defer(ephemeral=True)
    now = _local_now()
    if not mesec:
        month = now.strftime("%Y-%m")
    else:
        m = re.match(r"^(\d{1,2})\.(\d{4})$", mesec.strip())
        if not m:
            return await interaction.followup.send("❌ Format meseca: MM.YYYY", ephemeral=True)
        month = f"{m.group(2)}-{int(m.group(1)):02d}"

    reassigns = get_reassigns(done=False) + get_reassigns(done=True)
    total_reassigns = 0
    total_fans = 0
    total_usd = 0.0
    per_ceter = {}
    for r in reassigns:
        d = parse_date_str(r["date"])
        if not d or d.strftime("%Y-%m") != month:
            continue
        total_reassigns += 1
        fans = r.get("fans") or []
        total_fans += len(fans)
        ceter = (r.get("chatter") or "—").strip()
        row = per_ceter.setdefault(ceter, {"reassigns": 0, "fans": 0, "usd": 0.0})
        row["reassigns"] += 1
        row["fans"] += len(fans)
        for name, sale in fans:
            val = _parse_sale(sale)
            total_usd += val
            row["usd"] += val

    if not per_ceter:
        return await interaction.followup.send(f"📊 Nema reassignova za {month}.", ephemeral=True)

    lines = [f"📊 **UKUPNO — {month}**", ""]
    for ceter, row in sorted(per_ceter.items(), key=lambda x: (-x[1]["usd"], x[0].lower())):
        lines.append(
            f"• **{ceter}** — ${row['usd']:,.0f} "
            f"({row['reassigns']} reassign, {row['fans']} fan)"
        )
    lines += [
        "",
        f"**TOTAL: ${total_usd:,.0f}**",
        f"Cetera: {len(per_ceter)} | Reassignova: {total_reassigns} | Fanova: {total_fans}",
    ]
    await _send_chunks(interaction, lines)


# ========== OFF DAYS ==========
class DayPickSelect(discord.ui.Select):
    def __init__(self, dates, taken, has_prev=False, next_from=None, page_txt=""):
        options = []
        if has_prev:
            options.append(discord.SelectOption(
                label="⬅️ PRETHODNI DATUMI", value="__prev__",
                description="Vrati se na ranije datume",
            ))
        for d in dates:
            options.append(
                discord.SelectOption(
                    label=d.strftime("%d.%m.%Y"),
                    value=d.isoformat(),
                    description="zauzeto" if d in taken else SR_WEEKDAYS[d.weekday()],
                )
            )
        if next_from:
            options.append(discord.SelectOption(
                label=f"➡️ SLEDEĆI DATUMI (od {next_from.strftime('%d.%m.')}) — KLIKNI OVDE",
                value="__next__",
                description="Kasniji datumi nisu na ovoj listi — klikni da ih vidiš",
            ))
        rng = f"{dates[0].strftime('%d.%m.')}–{dates[-1].strftime('%d.%m.')}" if dates else ""
        super().__init__(
            placeholder=f"🗓 Izaberi datum ({rng}{page_txt}) — za KASNIJE datume skroluj do dna liste",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        if self.values[0] == "__next__":
            return await self.view._next(interaction)
        if self.values[0] == "__prev__":
            return await self.view._prev(interaction)
        d = datetime.strptime(self.values[0], "%Y-%m-%d").date()
        await self.view.handle_date(interaction, d)


class OffDayPickerView(discord.ui.View):
    def __init__(self, taken, all_dates, on_pick):
        super().__init__(timeout=600)
        self.taken = taken
        self.all_dates = all_dates
        self.on_pick = on_pick
        self.page = 0
        self._render()

    PAGE = 23  # 23 datuma + opcije PRETHODNI/SLEDEĆI u istoj listi (max 25)

    @property
    def total_pages(self):
        return (len(self.all_dates) + self.PAGE - 1) // self.PAGE

    def _page_dates(self):
        return self.all_dates[self.page * self.PAGE:(self.page + 1) * self.PAGE]

    def _render(self):
        self.clear_items()
        has_next = self.page < self.total_pages - 1
        next_from = self.all_dates[(self.page + 1) * self.PAGE] if has_next else None
        self.add_item(DayPickSelect(self._page_dates(), self.taken, has_prev=self.page > 0, next_from=next_from,
                                    page_txt=f", strana {self.page + 1}/{self.total_pages}"))
        prev_btn = discord.ui.Button(
            style=discord.ButtonStyle.secondary, label="◀ PRETHODNI DATUMI", row=1, disabled=(self.page == 0)
        )
        prev_btn.callback = self._prev
        next_btn = discord.ui.Button(
            style=discord.ButtonStyle.primary, label="SLEDEĆI DATUMI ▶", row=1,
            disabled=not has_next,
        )
        next_btn.callback = self._next
        self.add_item(prev_btn)
        self.add_item(next_btn)

    async def _prev(self, interaction: discord.Interaction):
        self.page -= 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def _next(self, interaction: discord.Interaction):
        self.page += 1
        self._render()
        await interaction.response.edit_message(view=self)

    async def handle_date(self, interaction: discord.Interaction, d):
        await self.on_pick(interaction, d)


async def book_off_days(interaction, start_date, end_date, shift):
    days = []
    d = start_date
    while d <= end_date:
        days.append(d)
        d += timedelta(days=1)

    taken = taken_dates_for_shift(shift)
    conflict = sorted(x for x in days if x in taken)
    if conflict:
        msg = ", ".join(x.strftime("%d.%m.%Y") for x in conflict)
        await interaction.response.send_message(
            f"❌ Ne može — već zauzeti dan(i) u tvojoj smeni: {msg}", ephemeral=True
        )
        return

    # limit: maksimalno MAX_OFF_PER_MONTH off dana po KALENDARSKOM mesecu u kom je off dan
    hc = holiday_conflict(interaction.user.id, [x.isoformat() for x in days])
    if hc:
        await interaction.response.send_message(hc, ephemeral=True)
        return
    per_month = {}
    for day in days:
        if not HOLIDAY_COUNT_IN_LIMIT and day.isoformat() in HOLIDAY_DATES:
            continue
        per_month[day.strftime("%Y-%m")] = per_month.get(day.strftime("%Y-%m"), 0) + 1
    for month, cnt in sorted(per_month.items()):
        used = count_month_off_days(interaction.user.id, month)
        if used + cnt > MAX_OFF_PER_MONTH:
            label = datetime.strptime(month, "%Y-%m").strftime("%m.%Y")
            remaining = max(0, MAX_OFF_PER_MONTH - used)
            await interaction.response.send_message(
                f"❌ Maksimalno {MAX_OFF_PER_MONTH} off dana za mesec {label}. "
                f"Za taj mesec već imaš {used} — ostalo ti je {remaining}, a tražiš {cnt}.\n"
                f"Računaju se: " + ", ".join(
                    datetime.strptime(x, "%Y-%m-%d").strftime("%d.%m.") for x in month_off_dates(interaction.user.id, month)
                ),
                ephemeral=True,
            )
            return

    group_id = f"{interaction.user.id}-{int(datetime.now().timestamp())}"
    # potvrdi interakciju odmah (Discord daje 3s), posao ide posle
    try:
        await interaction.response.defer(thinking=True)
    except Exception as e:
        print("[OFF] defer fail:", e, flush=True)

    _mine = {e.get("date") for e in off_days if e.get("user_id") == interaction.user.id}
    for day in days:
        if day.isoformat() in _mine:
            continue
        off_days.append({
            "user_id": interaction.user.id,
            "username": interaction.user.display_name,
            "date": day.isoformat(),
            "shift": shift,
            "message_id": None,
            "confirmed": False,
            "group_id": group_id,
            "channel_id": interaction.channel.id,
        })
    await asyncio.to_thread(save_off_days)

    if len(days) == 1:
        date_str = f"{days[0].strftime('%d.%m.%Y')} ({SR_WEEKDAYS[days[0].weekday()]})"
    else:
        date_str = (
            f"{days[0].strftime('%d.%m.%Y')} → {days[-1].strftime('%d.%m.%Y')} ({len(days)} dana)"
        )

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel:
        try:
            await channel.send(
                f"📅 **OFF DAY**\n"
                f"**Datum:** {date_str}\n"
                f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
                f"**Smena:** {shift}"
            )
        except Exception as e:
            print("[OFF] slanje u management kanal nije uspelo:", e, flush=True)

    _months = sorted({x.strftime("%Y-%m") for x in days})
    left = ", ".join(
        f"{datetime.strptime(mk, '%Y-%m').strftime('%m.%Y')}: {max(0, MAX_OFF_PER_MONTH - count_month_off_days(interaction.user.id, mk))}"
        for mk in _months
    )
    month_label = "po mesecu" if len(_months) > 1 else days[0].strftime("%m.%Y")
    if len(_months) == 1:
        left = left.split(": ", 1)[1]

    msg = await interaction.edit_original_response(
        content=(
            f"📅 **{interaction.user.mention} je rezervisao/la off day**\n"
            f"**Datum:** {date_str}\n"
            f"**Smena:** {shift}\n"
            f"**Preostalo off dana za {month_label}:** {left}\n"
            f"Potvrdi klikom na ✅ da si video/la, ili klikni ❌ da obrišeš."
        )
    )
    for e in off_days:
        if e.get("group_id") == group_id:
            e["message_id"] = msg.id
    await asyncio.to_thread(save_off_days)
    try:
        await msg.add_reaction("✅")
        await msg.add_reaction("❌")
    except Exception as e:
        print("[OFF] dodavanje reakcija nije uspelo:", e, flush=True)


STAFF_OFF_ROLE_IDS = {1504564869569970196, 1410962105749995591}  # VA / supervizori — poseban off, ne zavisi od chatterskih


def _is_staff(member):
    return any(r.id in STAFF_OFF_ROLE_IDS for r in getattr(member, "roles", []))


async def _require_shift(interaction):
    if _is_staff(interaction.user):
        return "staff"
    shift = get_user_shift(interaction.user)
    if shift is None:
        await interaction.response.send_message(
            "❌ Moraš imati tačno jednu smensku rolu (graveyard / afternoon / main).",
            ephemeral=True,
        )
        return None
    if shift == "multiple":
        await interaction.response.send_message(
            "❌ Imaš više smenskih rola — javi se managementu.",
            ephemeral=True,
        )
        return None
    return shift


@tree.command(name="off", description="Rezerviši slobodan dan (off day)", guild=GUILD_OBJ)
async def off(interaction: discord.Interaction):
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    dates = build_date_range()

    async def on_pick(i, d):
        await book_off_days(i, d, d, shift)

    view = OffDayPickerView(taken, dates, on_pick)
    note = ""
    if taken:
        taken_lines = "\n".join(
            f"- ~~{x.strftime('%d.%m.%Y')}~~" for x in sorted(taken)
        )
        note = f"\n\n**Već zauzeti dani ({shift} smena):**\n{taken_lines}"
    await interaction.response.send_message(
        f"🗓 **Off day** — izaberi datum (narednih 60 dana):{note}",
        view=view,
        ephemeral=True,
    )


class MultiOffReqView(discord.ui.View):
    """Kad /multioff opseg ima zauzete dane → zahtev menadžeru (kao /reqoff)."""

    def __init__(self, start, end, shift, days, conflict):
        super().__init__(timeout=600)
        self.start, self.end, self.shift, self.days, self.conflict = start, end, shift, days, conflict

    @discord.ui.button(label="Pošalji zahtev menadžeru", emoji="📨", style=discord.ButtonStyle.primary)
    async def send_req(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="⏳ Šaljem zahtev menadžerima...", view=None)
        per_month = {}
        for x in self.days:
            per_month.setdefault(x.strftime("%Y-%m"), 0)
            per_month[x.strftime("%Y-%m")] += 1
        month_txt = ", ".join(
            f"{datetime.strptime(m, '%Y-%m').strftime('%m.%Y')}: već {count_month_off_days(interaction.user.id, m)} + traži {c} (max {MAX_OFF_PER_MONTH})"
            for m, c in sorted(per_month.items())
        )
        busy_lines = []
        for x in self.conflict:
            who = [str(e.get("username")) for e in off_days
                   if e.get("date") == x.isoformat() and e.get("shift") == self.shift and e.get("user_id") != interaction.user.id]
            busy_lines.append(f"{x.strftime('%d.%m.')} — {', '.join(who) or 'zauzeto'}")
        req_id = await asyncio.to_thread(
            _req_insert,
            kind="multioff", user_id=interaction.user.id, username=interaction.user.display_name, shift=self.shift,
            date=self.start.isoformat(), reason=self.end.isoformat(), status="pending",
            channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        )
        await _post_request(
            interaction, req_id,
            f"📨 **ZAHTEV ZA MULTI OFF**\n"
            f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
            f"**Period:** {self.start.strftime('%d.%m.%Y')} → {self.end.strftime('%d.%m.%Y')} ({len(self.days)} dana)\n"
            f"**Smena:** {self.shift}\n"
            f"**Zauzeto:**\n" + "\n".join(busy_lines) + "\n"
            f"**Off dana po mesecu:** {month_txt}",
        )
        await interaction.edit_original_response(content="✅ Zahtev poslat — čeka odobrenje menadžera.")


SHIFT_NAMES = {"main": "MAIN", "afternoon": "AFTERNOON", "graveyard": "GRAVEYARD"}


def _member_shift(member):
    ids = {r.id for r in getattr(member, "roles", [])}
    for k, rid in SHIFT_ROLES.items():
        if rid in ids:
            return SHIFT_NAMES.get(k, k.upper())
    return None


async def shiftchange_date_autocomplete(interaction: discord.Interaction, current: str):
    today = _local_now().date()
    q = (current or "").lower()
    out = []
    for i in range(0, 15):
        d = today + timedelta(days=i)
        lab = "DANAS" if i == 0 else ("SUTRA" if i == 1 else SR_WEEKDAYS[d.weekday()])
        name = f"{d.strftime('%d.%m.%Y')} — {lab}"
        if q and q not in name.lower():
            continue
        out.append(app_commands.Choice(name=name, value=d.isoformat()))
    return out[:25]


@tree.command(name="shiftchange", description="Zahtev za zamenu smene sa kolegom (rotacija) — samo u tiketu", guild=GUILD_OBJ)
@app_commands.describe(
    sa_kim="Sa kim menjaš smenu (kolega je pristao)",
    datum="Kog dana menjate smene",
    napomena="Opciono — kratko objašnjenje",
)
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
async def shiftchange(interaction: discord.Interaction, sa_kim: discord.Member, datum: str, napomena: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    if sa_kim.id == interaction.user.id or sa_kim.bot:
        return await interaction.response.send_message("❌ Izaberi kolegu sa kojim menjaš smenu.", ephemeral=True)
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    if d < _local_now().date():
        return await interaction.response.send_message("❌ Datum je u prošlosti.", ephemeral=True)
    my_shift = _member_shift(interaction.user)
    partner_shift = _member_shift(sa_kim)
    if not my_shift or not partner_shift:
        who = interaction.user.display_name if not my_shift else sa_kim.display_name
        return await interaction.response.send_message(f"❌ {who} nema rolu smene (MAIN / AFTERNOON / GRAVEYARD).", ephemeral=True)
    if my_shift == partner_shift:
        return await interaction.response.send_message(f"❌ Oboje ste u istoj smeni ({my_shift}) — nema šta da se menja.", ephemeral=True)
    await interaction.response.send_message("⏳ Šaljem zahtev menadžerima...", ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="shiftchange", user_id=interaction.user.id, username=interaction.user.display_name, shift=my_shift,
        date=d.isoformat(), status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        reason=json.dumps({
            "partner_id": sa_kim.id, "partner_name": sa_kim.display_name,
            "my_shift": my_shift, "partner_shift": partner_shift, "note": napomena,
        }),
    )
    when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
    await _post_request(
        interaction, req_id,
        f"🔄 **ZAHTEV ZA ZAMENU SMENE**\n"
        f"**Datum:** {when}\n"
        f"**{interaction.user.display_name}** ({interaction.user.mention}): {my_shift} → **{partner_shift}**\n"
        f"**{sa_kim.display_name}** ({sa_kim.mention}): {partner_shift} → **{my_shift}**"
        + (f"\n**Napomena:** {napomena}" if napomena else ""),
    )
    note_txt = (f"\n**Napomena:** {napomena}" if napomena else "")
    partner_ok = await _notify_partner_ticket(
        interaction.guild, sa_kim.id,
        f"🔄 {sa_kim.mention} — **{interaction.user.display_name}** je poslao/la zahtev za **zamenu smene** sa tobom.\n"
        f"**Datum:** {when}\n"
        f"Ti: {partner_shift} → **{my_shift}** | {interaction.user.display_name}: {my_shift} → **{partner_shift}**{note_txt}\n"
        f"Čeka odobrenje menadžera (zahtev je u tiketu {interaction.channel.mention}).",
    )
    ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if ov:
        try:
            await ov.send(
                f"🔄 **SHIFT CHANGE — zahtev (čeka odobrenje)**\n"
                f"**Datum:** {when}\n"
                f"{interaction.user.mention}: {my_shift} → {partner_shift}\n"
                f"{sa_kim.mention}: {partner_shift} → {my_shift}{note_txt}\n"
                f"Zahtev: {interaction.channel.mention}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print("[SHIFTCHANGE] overview fail:", e, flush=True)
    await interaction.edit_original_response(
        content="✅ Zahtev za zamenu smene poslat — čeka odobrenje menadžera."
        + ("" if partner_ok else f"\n⚠️ Nisam našao tiket za {sa_kim.display_name} — javi mu/joj sam/a.")
    )


@tree.command(name="shiftswap", description="Promena SVOJE smene za jedan dan (bez kolege) — samo u tiketu, odobrava supervisor/manager", guild=GUILD_OBJ)
@app_commands.describe(
    datum="Kog dana menjaš smenu",
    nova_smena="U kojoj smeni radiš tog dana",
    napomena="Opciono — razlog",
)
@app_commands.choices(nova_smena=[
    app_commands.Choice(name="MAIN", value="MAIN"),
    app_commands.Choice(name="AFTERNOON", value="AFTERNOON"),
    app_commands.Choice(name="GRAVEYARD", value="GRAVEYARD"),
])
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
async def shiftswap(interaction: discord.Interaction, datum: str, nova_smena: app_commands.Choice[str], napomena: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    if d < _local_now().date():
        return await interaction.response.send_message("❌ Datum je u prošlosti.", ephemeral=True)
    my_shift = _member_shift(interaction.user)
    if not my_shift:
        return await interaction.response.send_message("❌ Nemaš rolu smene (MAIN / AFTERNOON / GRAVEYARD).", ephemeral=True)
    to_shift = nova_smena.value
    if to_shift == my_shift:
        return await interaction.response.send_message(f"❌ Već si u smeni {my_shift}.", ephemeral=True)
    await interaction.response.send_message("⏳ Šaljem zahtev...", ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="shiftswap", user_id=interaction.user.id, username=interaction.user.display_name, shift=my_shift,
        date=d.isoformat(), status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
        reason=json.dumps({"my_shift": my_shift, "partner_shift": to_shift, "note": napomena}),
    )
    when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
    note_txt = (f"\n**Napomena:** {napomena}" if napomena else "")
    iso = d.isoformat()

    def _offs(sh):
        names = [str(e.get("username") or e.get("user_id")) for e in off_days
                 if e.get("date") == iso and str(e.get("shift") or "").upper() == sh.upper()
                 and e.get("user_id") != interaction.user.id]
        return ", ".join(names) if names else "niko"
    await _post_request(
        interaction, req_id,
        f"🔁 **ZAHTEV ZA PROMENU SMENE (shiftswap)**\n"
        f"**Datum:** {when}\n"
        f"**{interaction.user.display_name}** ({interaction.user.mention}): {my_shift} → **{to_shift}**{note_txt}\n"
        f"📴 **Off tog dana u {my_shift}** (smena koju napušta): {_offs(my_shift)}\n"
        f"📴 **Off tog dana u {to_shift}** (smena u koju ide): {_offs(to_shift)}\n"
        f"Odobrava supervisor ili manager.",
    )
    ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if ov:
        try:
            await ov.send(
                f"🔁 **SHIFT SWAP — zahtev (čeka odobrenje)**\n**Datum:** {when}\n"
                f"{interaction.user.mention}: {my_shift} → {to_shift}{note_txt}\nZahtev: {interaction.channel.mention}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print("[SHIFTSWAP] overview fail:", e, flush=True)
    await interaction.edit_original_response(content="✅ Zahtev za promenu smene poslat — čeka odobrenje supervisora/managera.")


@tree.command(name="multioff", description="Rezerviši više uzastopnih dana (putovanje, svadba...)", guild=GUILD_OBJ)
async def multioff(interaction: discord.Interaction):
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    dates = build_date_range()

    async def on_start(i, d):
        end_dates = [x for x in dates if x >= d]
        if not end_dates:
            await i.response.send_message("❌ Nema dostupnih datuma posle tog dana.", ephemeral=True)
            return

        async def on_end(i2, d2):
            days = []
            x = d
            while x <= d2:
                days.append(x)
                x += timedelta(days=1)
            conflict = [x for x in days if x in taken]
            if not conflict:
                await book_off_days(i2, d, d2, shift)
                return
            busy = ", ".join(x.strftime("%d.%m.") for x in conflict)
            if not _in_ticket(i2):
                await i2.response.edit_message(
                    content=(
                        f"⚠️ Zauzeti dani u tvojoj smeni: **{busy}**.\n"
                        "Možeš da pošalješ zahtev menadžeru — pokreni **/multioff u svom tiketu** i izaberi iste datume."
                    ),
                    view=None,
                )
                return
            await i2.response.edit_message(
                content=(
                    f"⚠️ **{d.strftime('%d.%m.%Y')} → {d2.strftime('%d.%m.%Y')}** ({len(days)} dana)\n"
                    f"Zauzeti dani u tvojoj smeni: **{busy}**.\n"
                    "Klikni dugme da pošalješ zahtev menadžeru — on odlučuje."
                ),
                view=MultiOffReqView(d, d2, shift, days, conflict),
            )

        view2 = OffDayPickerView(taken, end_dates, on_end)
        await i.response.edit_message(
            content=f"🗓 **Multi off** — početak: **{d.strftime('%d.%m.%Y')}**. Sada izaberi **poslednji dan**:",
            view=view2,
        )

    view = OffDayPickerView(taken, dates, on_start)
    await interaction.response.send_message(
        "🗓 **Multi off** — izaberi **prvi dan** (narednih 60 dana):",
        view=view,
        ephemeral=True,
    )


async def _announce_override_in_channel(interaction, ceter, when_txt, shift):
    """Javna poruka u kanalu gde je override urađen — da je chatter vidi (taguje ga)."""
    ch = interaction.channel
    if ch is None or getattr(ch, "id", None) == OFF_DAY_CHANNEL_ID:
        return  # u off-day kanalu je već poslata poruka sa tagom
    try:
        await ch.send(
            f"🛡 **OFF ODOBREN (manager override)**\n"
            f"{ceter.mention} — tvoj off je upisan: **{when_txt}** ({shift})\n"
            f"Odobrio: {interaction.user.mention}",
            allowed_mentions=discord.AllowedMentions(users=[ceter], roles=False, everyone=False),
        )
    except Exception as e:
        print("[OFF] override javna poruka nije uspela:", e, flush=True)


@tree.command(name="approvedoff", description="Manager override: odobri off dan (bez limita i zauzeća)", guild=GUILD_OBJ)
@app_commands.describe(ceter="Chatter", datum="Datum (YYYY-MM-DD ili DD.MM.YYYY)")
@need_off_manager()
async def approvedoff(interaction: discord.Interaction, ceter: discord.Member, datum: str):
    shift = get_user_shift(ceter)
    if shift is None:
        return await interaction.response.send_message("❌ Taj član nema tačno jednu smensku rolu.", ephemeral=True)
    if shift == "multiple":
        return await interaction.response.send_message("❌ Član ima više smenskih rola.", ephemeral=True)

    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Loš format datuma. Koristi YYYY-MM-DD ili DD.MM.YYYY.", ephemeral=True)

    cover_due = (d - timedelta(days=3)).isoformat()
    off_days.append({
        "user_id": ceter.id,
        "username": ceter.display_name,
        "date": d.isoformat(),
        "shift": shift,
        "message_id": None,
        "confirmed": True,
        "group_id": f"{ceter.id}-{int(datetime.now().timestamp())}",
        "channel_id": interaction.channel.id,
        "approved_by": interaction.user.id,
        "needs_cover": 1,
        "cover_reminder_due": cover_due,
    })
    save_off_days()

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel:
        try:
            await channel.send(
                f"🛡 **MANAGER OVERRIDE — OFF DAY**\n"
                f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
                f"**Chatter:** {ceter.mention} ({ceter.display_name})\n"
                f"**Smena:** {shift}\n"
                f"**Odobrio:** {interaction.user.mention}\n"
                f"⚠️ Treba cover"
            )
        except Exception as e:
            print("[OFF] MANAGER OVERRIDE slanje nije uspelo:", e)

    await interaction.response.send_message(
        f"🛡 Manager override off dan upisan za {ceter.mention} ({d.strftime('%d.%m.%Y')}, {shift}).",
        ephemeral=True,
    )
    await _announce_override_in_channel(
        interaction, ceter, f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})", shift
    )


@tree.command(
    name="approvedmultioff",
    description="Manager override: odobri više off dana zaredom (bez limita i zauzeća)",
    guild=GUILD_OBJ,
)
@app_commands.describe(
    ceter="Chatter",
    od="Prvi dan (YYYY-MM-DD ili DD.MM.YYYY)",
    do="Poslednji dan (YYYY-MM-DD ili DD.MM.YYYY)",
)
@need_off_manager()
async def approvedmultioff(interaction: discord.Interaction, ceter: discord.Member, od: str, do: str):
    shift = get_user_shift(ceter)
    if shift is None:
        return await interaction.response.send_message("❌ Taj član nema tačno jednu smensku rolu.", ephemeral=True)
    if shift == "multiple":
        return await interaction.response.send_message("❌ Član ima više smenskih rola.", ephemeral=True)

    start = parse_date_str(od)
    end = parse_date_str(do)
    if not start or not end:
        return await interaction.response.send_message(
            "❌ Loš format datuma. Koristi YYYY-MM-DD ili DD.MM.YYYY.", ephemeral=True
        )
    if start > end:
        start, end = end, start
    days = []
    d = start
    while d <= end:
        days.append(d)
        d += timedelta(days=1)
    if len(days) > 31:
        return await interaction.response.send_message(
            f"❌ Opseg je {len(days)} dana — maksimum je 31.", ephemeral=True
        )

    await interaction.response.defer(ephemeral=True)

    group_id = f"{ceter.id}-{int(datetime.now().timestamp())}"
    existing = {
        e.get("date") for e in off_days if e.get("user_id") == ceter.id
    }
    added = []
    skipped = []
    for day in days:
        iso = day.isoformat()
        if iso in existing:
            skipped.append(day)
            continue
        off_days.append({
            "user_id": ceter.id,
            "username": ceter.display_name,
            "date": iso,
            "shift": shift,
            "message_id": None,
            "confirmed": True,
            "group_id": group_id,
            "channel_id": interaction.channel.id,
            "approved_by": interaction.user.id,
            "needs_cover": 1,
            "cover_reminder_due": (day - timedelta(days=3)).isoformat(),
        })
        added.append(day)
    if added:
        await asyncio.to_thread(save_off_days)

    range_txt = (
        f"{start.strftime('%d.%m.%Y')} → {end.strftime('%d.%m.%Y')} ({len(added)} dana)"
        if len(added) != 1
        else f"{added[0].strftime('%d.%m.%Y')} ({SR_WEEKDAYS[added[0].weekday()]})"
    )

    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if channel and added:
        try:
            await channel.send(
                f"🛡 **MANAGER OVERRIDE — OFF DANI**\n"
                f"**Datum:** {range_txt}\n"
                f"**Chatter:** {ceter.mention} ({ceter.display_name})\n"
                f"**Smena:** {shift}\n"
                f"**Odobrio:** {interaction.user.mention}\n"
                f"⚠️ Treba cover"
            )
        except Exception as e:
            print("[OFF] MANAGER OVERRIDE (multi) slanje nije uspelo:", e, flush=True)

    msg = f"🛡 Upisano {len(added)} off dan(a) za {ceter.mention} ({shift})."
    if added:
        msg += "\n" + ", ".join(x.strftime("%d.%m.%Y") for x in added)
    if skipped:
        msg += "\nPreskočeno (već postoji): " + ", ".join(x.strftime("%d.%m.%Y") for x in skipped)
    print(f"[OFF] approvedmultioff {ceter} +{len(added)} (skip {len(skipped)})", flush=True)
    await interaction.followup.send(msg, ephemeral=True)
    if added:
        await _announce_override_in_channel(interaction, ceter, range_txt, shift)


@tree.command(name="loff", description="Pregled svih off dana po datumima", guild=GUILD_OBJ)
async def loff(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    covers = await asyncio.to_thread(approved_covers)
    if not off_days and not covers:
        return await interaction.followup.send("Nema nijednog off dana.", ephemeral=True)

    by_date = defaultdict(list)
    for e in off_days:
        by_date[e.get("date")].append(e)
    for r in covers:
        by_date[r["date"]].append({"_cover": r, "username": r.get("username")})

    today = _local_now().date()
    lines = []
    for date_iso in sorted(k for k in by_date.keys() if k):
        try:
            d = datetime.strptime(date_iso, "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        wd = SR_WEEKDAYS[d.weekday()]
        names = []
        for e in sorted(by_date[date_iso], key=lambda x: str(x.get("username", ""))):
            if e.get("_cover"):
                names.append(cover_line(e["_cover"]))
                continue
            mark = "✅" if e.get("confirmed") else "⏳"
            if e.get("approved_by"):
                mark = "🛡"
            extra = " ⚠️ treba cover" if e.get("needs_cover") else ""
            names.append(f"{mark} {e.get('username', e.get('user_id'))} ({e.get('shift')}){extra}")
        lines.append(f"**{d.strftime('%d.%m.%Y')}** ({wd})\n" + "\n".join(names))

    if not lines:
        return await interaction.followup.send("Nema nijednog budućeg off dana.", ephemeral=True)

    embed = discord.Embed(
        title="📅 Off dani",
        description="\n\n".join(lines),
        color=0x00b0f4,
    )
    embed.set_footer(text=f"Ukupno: {len(off_days)} off dana")
    await interaction.followup.send(embed=embed, ephemeral=True)


@tree.command(name="checkoff", description="Proveri ko je off izabranog dana", guild=GUILD_OBJ)
async def checkoff(interaction: discord.Interaction):
    today = _local_now().date()
    dates = [today + timedelta(days=i) for i in range(62)]
    busy = set()
    for e in off_days:
        try:
            busy.add(datetime.strptime(e.get("date") or "", "%Y-%m-%d").date())
        except Exception:
            pass

    async def on_pick(i, d):
        iso = d.isoformat()
        entries = sorted(
            (e for e in off_days if e.get("date") == iso),
            key=lambda x: (str(x.get("shift") or ""), str(x.get("username") or "")),
        )
        title = f"📅 {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
        covers = await asyncio.to_thread(approved_covers, iso, iso)
        swaps = await asyncio.to_thread(approved_shiftchanges, iso)
        if not entries and not covers and not swaps:
            return await i.response.send_message(f"{title}\nNiko nije off tog dana. ✅", ephemeral=True)
        lines = []
        for e in entries:
            mark = "✅" if e.get("confirmed") else "⏳"
            if e.get("approved_by"):
                mark = "🛡"
            extra = " ⚠️ treba cover" if e.get("needs_cover") else ""
            lines.append(f"{mark} <@{e.get('user_id')}> — {e.get('username') or ''} ({e.get('shift')}){extra}")
        lines += [cover_line(r, with_tag=True) for r in covers]
        for r in swaps:
            try:
                sc = json.loads(r.get("reason") or "{}")
            except Exception:
                sc = {}
            a, b = sc.get("my_shift", "?"), sc.get("partner_shift", "?")
            if r.get("kind") == "shiftswap":
                lines.append(f"🔁 <@{r['user_id']}> — {r.get('username') or ''} — off u **{a}**, shift swap **{a} → {b}**")
            else:
                lines.append(f"🔄 <@{r['user_id']}> — off u **{a}**, shift change **{a} → {b}** (sa <@{sc.get('partner_id')}>)")
                lines.append(f"🔄 <@{sc.get('partner_id')}> — off u **{b}**, shift change **{b} → {a}** (sa <@{r['user_id']}>)")
        embed = discord.Embed(title=title, description="\n".join(lines), color=0x00b0f4)
        embed.set_footer(text=f"Off: {len(entries)}  •  Swap/change: {len(swaps)}  •  ✅ potvrđen  ⏳ čeka  🛡 odobren  🔁 shift swap  🔄 shift change")
        await i.response.send_message(embed=embed, ephemeral=True)

    view = OffDayPickerView(busy, dates, on_pick)
    await interaction.response.send_message(
        "🔎 **Check off** — izaberi datum (\"zauzeto\" = neko je off tog dana):",
        view=view,
        ephemeral=True,
    )


class DelOffSelect(discord.ui.Select):
    def __init__(self, entries):
        options = []
        for i, e in enumerate(entries[:25]):
            try:
                d = datetime.strptime(e["date"], "%Y-%m-%d").date()
                date_txt = d.strftime("%d.%m.%Y")
            except Exception:
                date_txt = str(e.get("date"))
            mark = "✅" if e.get("confirmed") else "⏳"
            label = f"{mark} {date_txt} — {e.get('username') or e.get('user_id')}"
            options.append(
                discord.SelectOption(label=label[:100], value=str(i), description=str(e.get("shift"))[:50])
            )
        super().__init__(placeholder="Izaberi off dan(e) za brisanje", min_values=1, max_values=min(25, len(options)), options=options)

    async def callback(self, interaction: discord.Interaction):
        self.view.picked = [int(v) for v in self.values]
        await interaction.response.send_message(
            f"Izabrano: {len(self.view.picked)}. Sada klikni 🗑 Obriši.", ephemeral=True
        )


class DelOffView(discord.ui.View):
    def __init__(self, entries):
        super().__init__(timeout=600)
        self.entries = entries[:25]
        self.picked = []
        self.add_item(DelOffSelect(self.entries))

    @discord.ui.button(label="🗑 Obriši izabrano", style=discord.ButtonStyle.danger)
    async def do_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.picked:
            return await interaction.response.send_message("Prvo izaberi iz liste.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        targets = [self.entries[i] for i in self.picked if i < len(self.entries)]
        removed = []
        for t in targets:
            for e in list(off_days):
                if (
                    e.get("user_id") == t.get("user_id")
                    and e.get("date") == t.get("date")
                    and e.get("shift") == t.get("shift")
                ):
                    off_days.remove(e)
                    removed.append(e)
        if removed:
            await asyncio.to_thread(save_off_days)
        # probaj da obrišeš i poruku o off danu
        for e in removed:
            ch = bot.get_channel(e.get("channel_id")) if e.get("channel_id") else None
            if ch and e.get("message_id"):
                try:
                    m = await ch.fetch_message(e["message_id"])
                    await m.delete()
                except Exception as ex:
                    print("[OFF] brisanje poruke nije uspelo:", ex, flush=True)
        names = ", ".join(
            f"{e.get('username')} {format_date_str(e.get('date'))}" for e in removed
        ) or "—"
        print(f"[OFF] obrisano {len(removed)} off dana ({interaction.user})", flush=True)
        await interaction.followup.send(
            f"🗑 Obrisano {len(removed)} off dan(a): {names}", ephemeral=True
        )


@tree.command(name="deloff", description="Obriši off dan(e) — npr. greškom unete", guild=GUILD_OBJ)
@app_commands.describe(
    ceter="Ime chattera (opciono, filter)",
    samo_nepotvrdjeni="Prikaži samo one koji čekaju potvrdu (podrazumevano da)",
)
@need_off_manager()
async def deloff(interaction: discord.Interaction, ceter: str = "", samo_nepotvrdjeni: bool = True):
    await interaction.response.defer(ephemeral=True)
    today = _local_now().date()
    q = (ceter or "").strip().lower()
    entries = []
    for e in off_days:
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        if samo_nepotvrdjeni and e.get("confirmed"):
            continue
        if q and q not in str(e.get("username", "")).lower():
            continue
        entries.append(e)

    if not entries:
        return await interaction.followup.send(
            "Nema off dana koji odgovaraju filteru.", ephemeral=True
        )

    entries.sort(key=lambda e: (e.get("date") or "", str(e.get("username") or "")))
    head = f"Nađeno {len(entries)} off dan(a)"
    if len(entries) > 25:
        head += " — prikazano prvih 25 (suzi filterom)"
    await interaction.followup.send(head, view=DelOffView(entries), ephemeral=True)


@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    guild = bot.get_guild(payload.guild_id) if payload.guild_id else None
    if not guild:
        return
    member = payload.member
    if member is None:
        try:
            member = await guild.fetch_member(payload.user_id)
        except Exception:
            return
    if member.bot:
        return

    # /reassign potvrda
    if payload.message_id in reassign_msg_ids:
        info = get_reassign_by_message(payload.message_id)
        if info is not None and str(payload.emoji) == "✅" and not info["done"]:
            if not any(r.id in REASSIGN_DONE_ROLE_IDS for r in getattr(member, "roles", [])):
                print(f"[REASSIGN] ✅ bez prava: {member} (msg {payload.message_id})", flush=True)
                try:
                    ch = bot.get_channel(payload.channel_id)
                    msg_obj = await ch.fetch_message(payload.message_id) if ch else None
                    if msg_obj:
                        await msg_obj.remove_reaction("✅", member)
                except Exception as ex:
                    print("[REASSIGN] skidanje reakcije nije uspelo:", ex, flush=True)
                return
            mark_reassign_done(info["id"])
            reassign_msg_ids.discard(payload.message_id)
            if info.get("ticket_msg_id"):
                reassign_msg_ids.discard(info["ticket_msg_id"])
            if info.get("overview_msg_id"):
                reassign_msg_ids.discard(info["overview_msg_id"])
            ticket_channel = bot.get_channel(info["channel_id"])
            ticket_msg_id = info.get("ticket_msg_id")
            if ticket_channel and ticket_msg_id:
                try:
                    msg = await ticket_channel.fetch_message(ticket_msg_id)
                    await msg.add_reaction(DONE_EMOJI)
                except Exception as e:
                    print("[REASSIGN] ticket react fail:", e)

            overview_channel = bot.get_channel(REASSIGN_CHANNEL_ID)
            overview_msg_id = info.get("overview_msg_id")
            if overview_channel and overview_msg_id:
                try:
                    msg = await overview_channel.fetch_message(overview_msg_id)
                    await msg.add_reaction(DONE_EMOJI)
                except Exception as e:
                    print("[REASSIGN] overview react fail:", e)
        return

    # /farm potvrda
    if payload.message_id in farm_reminders:
        info = farm_reminders.get(payload.message_id)
        if info and str(payload.emoji) == "✅" and member.id == info["user_id"]:
            info["done"] = True
            channel = bot.get_channel(payload.channel_id)
            if channel:
                try:
                    qmsg = await channel.fetch_message(payload.message_id)
                    await qmsg.edit(content=f"{qmsg.content}\n\n✅ Odgovoreno.")
                except Exception as e:
                    print("[FARM] confirm edit fail:", e)
        return

    # /off otkazivanje — potvrda (✅ na cancel request poruci, role required)
    if payload.message_id in off_cancel_requests:
        info = off_cancel_requests.get(payload.message_id)
        if info and str(payload.emoji) == "✅":
            has_role = any(r.id == OFF_CANCEL_ROLE_ID for r in member.roles) or _is_super(member)
            if has_role:
                off_message_id = info["off_message_id"]
                user_id = info["user_id"]
                off_channel_id = info.get("off_channel_id")
                off_days[:] = [e for e in off_days if e.get("message_id") != off_message_id]
                save_off_days()
                off_cancel_requests.pop(payload.message_id, None)
                # edit reply (zahtev) na potvrđeno
                channel = bot.get_channel(payload.channel_id)
                if channel:
                    try:
                        msg = await channel.fetch_message(payload.message_id)
                        await msg.edit(content=f"✅ Off day je obrisan — <@{user_id}>")
                        await msg.clear_reactions()
                    except Exception as e:
                        print("[OFF] cancel confirm edit fail:", e)
                # edit originalnu off-day poruku
                chatter_channel = bot.get_channel(off_channel_id) if off_channel_id else None
                if chatter_channel:
                    try:
                        off_msg = await chatter_channel.fetch_message(off_message_id)
                        await off_msg.edit(content=f"{off_msg.content}\n\n❌ Off day je obrisan.")
                    except Exception as e:
                        print("[OFF] cancel orig edit fail:", e)
        return

    entries = [e for e in off_days if e.get("message_id") == payload.message_id]
    if not entries:
        return

    emoji = str(payload.emoji)
    channel = bot.get_channel(payload.channel_id)

    if emoji == "✅":
        if member.id == entries[0].get("user_id") and not entries[0].get("confirmed"):
            for e in entries:
                e["confirmed"] = True
            save_off_days()
            if channel:
                try:
                    msg = await channel.fetch_message(payload.message_id)
                    await msg.edit(
                        content=f"{msg.content}\n\n✅ Potvrđeno od strane {member.mention}"
                    )
                except Exception as e:
                    print("[OFF] edit confirm fail:", e)

    elif emoji == "❌":
        # admin / supervisor / sam chatter — briše odmah, bez potvrde managera
        if member.guild_permissions.manage_roles or _is_super(member) or member.id == entries[0].get("user_id"):
            off_days[:] = [e for e in off_days if e.get("message_id") != payload.message_id]
            save_off_days()
            if channel:
                try:
                    msg = await channel.fetch_message(payload.message_id)
                    await msg.edit(content="❌ Off day je obrisan.")
                    await msg.clear_reactions()
                except Exception as e:
                    print("[OFF] edit delete fail:", e)


@tasks.loop(minutes=1)
async def off_day_reminder_loop():
    now = _local_now()
    if now.hour != 10:
        return
    today_iso = now.date().isoformat()
    if get_state("last_off_reminder_date") == today_iso:
        return
    channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
    if not channel:
        return

    tomorrow = now.date() + timedelta(days=1)
    tomorrow_iso = tomorrow.isoformat()
    entries = [e for e in off_days if e.get("date") == tomorrow_iso]
    covers = approved_covers(tomorrow_iso, tomorrow_iso)
    shiftchanges = approved_shiftchanges(tomorrow_iso)
    if entries or covers or shiftchanges:
        lines = []
        for e in sorted(entries, key=lambda x: str(x.get("username", ""))):
            lines.append(f"• <@{e.get('user_id')}> — {e.get('shift')}")
        lines += ["• " + cover_line(r, with_tag=True) for r in covers]
        lines += ["• " + shiftchange_line(r) for r in shiftchanges]
        date_str = tomorrow.strftime("%d.%m.%Y")
        try:
            await channel.send(
                f"🔔 **Podsetnik — off dani za sutra** ({date_str}):\n"
                + "\n".join(lines)
                + f"\n\n<@{REMINDER_TARGET_USER_ID}>"
            )
        except Exception as e:
            print("[OFF] reminder send fail:", e)
            return
    set_state("last_off_reminder_date", today_iso)


@off_day_reminder_loop.before_loop
async def _before_off_reminder():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def farm_reminder_loop():
    now = time.time()
    for msg_id in list(farm_reminders.keys()):
        info = farm_reminders.get(msg_id)
        if not info:
            continue
        if info["done"]:
            farm_reminders.pop(msg_id, None)
            continue
        elapsed = now - info["created_at"]
        channel = bot.get_channel(info["channel_id"])
        for i, threshold in enumerate(FARM_REMINDER_TIMES):
            if elapsed >= threshold and not info["sent"][i]:
                info["sent"][i] = True
                if channel:
                    try:
                        qmsg = await channel.fetch_message(msg_id)
                        await qmsg.reply(
                            f"⏰ <@{info['user_id']}> podsetnik: reaguj ✅ na pitanje o farmi (da li je fan dodat na liste i ažurirane beleške).",
                            mention_author=False,
                        )
                    except Exception as e:
                        print("[FARM] reminder fail:", e)
        if elapsed >= FARM_REMINDER_TIMES[-1] and all(info["sent"]):
            farm_reminders.pop(msg_id, None)


@farm_reminder_loop.before_loop
async def _before_farm_reminder():
    await bot.wait_until_ready()


@tasks.loop(minutes=30)
async def off_confirm_reminder_loop():
    today = _local_now().date()
    for e in list(off_days):
        if e.get("confirmed"):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            continue
        key = f"off_confirm_reminders:{e.get('user_id')}:{e.get('date')}"
        sent = int(get_state(key) or 0)
        if sent >= MAX_TAG_REMINDERS:
            continue
        ch = bot.get_channel(e.get("channel_id")) if e.get("channel_id") else None
        if not ch:
            continue
        try:
            left = MAX_TAG_REMINDERS - sent - 1
            suffix = "" if left else " (poslednji podsetnik)"
            await ch.send(
                f"⏳ <@{e.get('user_id')}> — nisi potvrdio/la svoj off day ({d.strftime('%d.%m.%Y')}). "
                f"Klikni ✅ (potvrda) ili ❌ (otkazivanje) na svoju off-day poruku."
                f"{suffix}"
            )
            set_state(key, str(sent + 1))
        except Exception as ex:
            print("[OFF] confirm reminder fail:", ex, flush=True)


@off_confirm_reminder_loop.before_loop
async def _before_off_confirm_reminder():
    await bot.wait_until_ready()


# ========== COVER PODSETNIK ==========
class CoverReminderView(discord.ui.View):
    def __init__(self, entry):
        super().__init__(timeout=None)
        self.entry = entry

    @discord.ui.button(label="🔁 Podseti me sutra", style=discord.ButtonStyle.secondary)
    async def remind_tomorrow(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.entry["cover_reminder_due"] = (_local_now().date() + timedelta(days=1)).isoformat()
        save_off_days()
        await interaction.response.send_message("🔁 Podsetiću te sutra.", ephemeral=True)

    @discord.ui.button(label="✅ Nađen cover", style=discord.ButtonStyle.success)
    async def cover_found(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.entry["needs_cover"] = 0
        save_off_days()
        await interaction.response.send_message("✅ Cover nađen — prestajem da podsećam.", ephemeral=True)


@tasks.loop(minutes=60)
async def cover_reminder_loop():
    now = _local_now()
    if now.hour != 11:
        return
    today_iso = now.date().isoformat()
    if get_state("last_cover_reminder_date") == today_iso:
        return
    today = now.date()
    changed = False
    for e in list(off_days):
        if not e.get("needs_cover"):
            continue
        try:
            d = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < today:
            e["needs_cover"] = 0
            changed = True
            continue
        due = e.get("cover_reminder_due")
        if not due:
            continue
        try:
            due_d = datetime.strptime(due, "%Y-%m-%d").date()
        except Exception:
            continue
        if due_d <= today:
            manager_id = e.get("approved_by")
            channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
            if manager_id and channel:
                try:
                    await channel.send(
                        f"🛡 <@{manager_id}> — još nije nađen cover za off dan <@{e['user_id']}> ({e.get('username')}) {d.strftime('%d.%m.%Y')}.",
                        view=CoverReminderView(e),
                    )
                except Exception as ex:
                    print("[COVER] reminder fail:", ex)
    if changed:
        save_off_days()
    set_state("last_cover_reminder_date", today_iso)


@cover_reminder_loop.before_loop
async def _before_cover_reminder():
    await bot.wait_until_ready()


# ---------- /mojid (upis Discord ID-a u BOGY-jev sheet) ----------
MOJID_URL = os.getenv("MOJID_URL", "https://support-bot-olive.vercel.app/api/mojid")


@tree.command(name="mojid", description="Upiši svoj Discord ID u spisak (ime kako piše u rasporedu, npr. ilke)", guild=GUILD_OBJ)
@app_commands.describe(ime="Tvoje ime kako piše u rasporedu, npr. ilke")
async def mojid(interaction: discord.Interaction, ime: str):
    await interaction.response.defer(ephemeral=True)
    import aiohttp
    payload = {
        "token": BRIDGE_TOKEN,
        "ime": ime,
        "discord_id": str(interaction.user.id),
        "username": interaction.user.name,
    }
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as session:
            async with session.post(MOJID_URL, json=payload) as r:
                data = await r.json(content_type=None)
        msg = data.get("message") or ("✅ Upisano." if data.get("ok") else "❌ Nije uspelo, javi BOGY-ju.")
    except Exception as e:
        print("[MOJID] fail:", e, flush=True)
        msg = "❌ Nije uspelo, probaj ponovo za par minuta ili javi BOGY-ju."
    await interaction.followup.send(msg, ephemeral=True)


# ---------- BRIDGE (telegram -> discord) ----------
_bridge_started = False


async def handle_health(request):
    return web.Response(text="ok" if bot.is_ready() else "starting (discord not ready)")


def _bridge_not_ready():
    if not bot.is_ready():
        return web.json_response({"ok": False, "error": "Discord bot još nije spreman (restart/deploy u toku), probaj ponovo za minut."}, status=503)
    return None


TEAM_ANNOUNCE_CHANNELS = {f"t{i}": f"announcements-team-{i}" for i in range(1, 12)}
TEAM_ANNOUNCE_CHANNELS["ct"] = "announcements-cover-team"
ALL_ANNOUNCE_ROLE_ID = 1410962215770656768


def normalize_shift(s):
    s = (s or "").strip().lower()
    if s in ("after", "afternoon"):
        return "afternoon"
    if s in ("grave", "graveyard"):
        return "graveyard"
    if s == "main":
        return "main"
    return None


TICKET_BROADCAST_ROLE_ID = 1410962215770656768  # LV chatter

# ========== BROADCAST CAPTURE (za !withdraw sa Telegrama) ==========
# Sve poruke koje bot pošalje dok traje bridge zahtev (/as, /announcement, /ticket_broadcast)
# beleže se pod broadcast_id, pa /withdraw može da ih obriše.
import contextvars
import uuid as _uuid
_BC_SINK = contextvars.ContextVar("_BC_SINK", default=None)


def _bc_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS bc_msgs (bid TEXT, channel_id INTEGER, msg_id INTEGER, created_at TEXT)")
    return conn


def _bc_store(bid, channel_id, msg_id):
    try:
        conn = _bc_db()
        conn.execute("INSERT INTO bc_msgs (bid, channel_id, msg_id, created_at) VALUES (?,?,?,?)",
                     (bid, channel_id, msg_id, _local_now().isoformat()))
        conn.commit()
        conn.close()
    except Exception as e:
        print("[BC] store fail:", e, flush=True)


if not getattr(discord.abc.Messageable, "_bc_patched", False):
    _bc_orig_send = discord.abc.Messageable.send

    async def _bc_send(self, *args, **kwargs):
        m = await _bc_orig_send(self, *args, **kwargs)
        bid = _BC_SINK.get()
        if bid and m is not None:
            _bc_store(bid, m.channel.id, m.id)
        return m

    discord.abc.Messageable.send = _bc_send
    discord.abc.Messageable._bc_patched = True


def _bc_wrap(handler):
    async def wrapped(request):
        bid = _uuid.uuid4().hex[:12]
        tok = _BC_SINK.set(bid)
        try:
            resp = await handler(request)
        finally:
            _BC_SINK.reset(tok)
        try:
            if getattr(resp, "content_type", "") == "application/json":
                body = json.loads(resp.text)
                if isinstance(body, dict) and body.get("ok"):
                    body["broadcast_id"] = bid
                    return web.json_response(body, status=resp.status)
        except Exception as e:
            print("[BC] wrap fail:", e, flush=True)
        return resp
    return wrapped


async def handle_bridge_withdraw(request):
    """POST /withdraw {token, broadcast_id} → briše sve Discord poruke tog slanja."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not BRIDGE_TOKEN or data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    bid = (data.get("broadcast_id") or "").strip()
    if not bid:
        return web.json_response({"ok": False, "error": "nema broadcast_id"}, status=400)
    conn = _bc_db()
    rows = conn.execute("SELECT channel_id, msg_id FROM bc_msgs WHERE bid=?", (bid,)).fetchall()
    conn.close()
    if not rows:
        return web.json_response({"ok": False, "error": "nema zabeleženih poruka za to slanje (ili su već obrisane)"}, status=404)
    deleted, failed = 0, 0
    for r in rows:
        try:
            ch = bot.get_channel(int(r["channel_id"])) or await bot.fetch_channel(int(r["channel_id"]))
            await ch.get_partial_message(int(r["msg_id"])).delete()
            deleted += 1
        except discord.NotFound:
            deleted += 1
        except Exception as e:
            failed += 1
            print(f"[BC] delete fail {r['channel_id']}/{r['msg_id']}: {e}", flush=True)
        await asyncio.sleep(0.3)
    conn = _bc_db()
    conn.execute("DELETE FROM bc_msgs WHERE bid=?", (bid,))
    conn.commit()
    conn.close()
    print(f"[BC] withdraw {bid}: obrisano {deleted}, greške {failed}", flush=True)
    return web.json_response({"ok": True, "deleted": deleted, "failed": failed})


async def handle_bridge_ticket_broadcast(request):
    """POST /ticket_broadcast {token, text} → poruka u svaki ticket-* kanal sa tagom chatter role."""
    try:
        if not BRIDGE_TOKEN:
            return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid json"}, status=400)
        if data.get("token") != BRIDGE_TOKEN:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        text = (data.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty text"}, status=400)
        nr = _bridge_not_ready()
        if nr:
            return nr
        guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
        if not guild:
            return web.json_response({"ok": False, "error": "guild not found"}, status=500)
        chans = [c for c in guild.text_channels if c.name.lower().startswith(("ticket-", "tiket-"))]
        # prvi red = target (kao !announcement): main / afternoon / grave → samo tiketi ljudi sa tom shift rolom
        first, _, rest = text.partition("\n")
        key = first.strip().lower().strip("*_:#!. ")
        shift_key = {"main": "main", "afternoon": "afternoon", "after": "afternoon",
                     "grave": "graveyard", "graveyard": "graveyard"}.get(key)
        target = "all"
        role_id = TICKET_BROADCAST_ROLE_ID
        if shift_key:
            if not rest.strip():
                return web.json_response({"ok": False, "error": "posle prvog reda (smena) nema teksta"}, status=400)
            text = rest.strip()
            target = shift_key
            role_id = SHIFT_ROLES[shift_key]
            role = guild.get_role(role_id)
            members = list(role.members) if role else []
            picked, missing = {}, []
            for m in members:
                ch = find_ticket_channel(guild, m.id)
                if ch:
                    picked[ch.id] = ch
                else:
                    missing.append(m.display_name)
            chans = list(picked.values())
            print(f"[TICKET-BROADCAST] target={shift_key} članova={len(members)} tiketa={len(chans)} bez tiketa={missing}", flush=True)
        elif key in ("all", "svi", "sve"):
            if rest.strip():
                text = rest.strip()
        body = f"<@&{role_id}>\n{text}"

        async def _run():
            sent, failed = 0, []
            for ch in chans:
                try:
                    for i in range(0, len(body), 1900):
                        await ch.send(
                            body[i:i + 1900],
                            allowed_mentions=discord.AllowedMentions(roles=True, users=True, everyone=False),
                        )
                    sent += 1
                except Exception as e:
                    failed.append(f"{ch.name} ({type(e).__name__})")
                await asyncio.sleep(0.4)
            print(f"[TICKET-BROADCAST] poslato {sent}/{len(chans)}, greške: {failed}", flush=True)

        asyncio.create_task(_run())
        return web.json_response({"ok": True, "queued": len(chans), "target": target})
    except Exception as e:
        return web.json_response({"ok": False, "error": f"interna greška: {e}"}, status=500)


async def handle_bridge_announcement(request):
    try:
        return await _bridge_announcement_impl(request)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return web.json_response({"ok": False, "error": f"interna greška: {e}"}, status=500)


async def _bridge_announcement_impl(request):
    if not BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "empty text"}, status=400)
    nr = _bridge_not_ready()
    if nr:
        return nr
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    lines = text.splitlines()
    head = lines[0].strip().lower() if lines else ""
    body = "\n".join(lines[1:]).strip()
    if not body:
        return web.json_response({"ok": False, "error": "Nema teksta poruke."}, status=400)

    all_announce = [
        ch for ch in guild.channels
        if isinstance(ch, discord.TextChannel) and "announcement" in ch.name.lower()
    ]
    shift = normalize_shift(head)
    mention = ""
    targets = []

    if shift:
        role_id = SHIFT_ROLES.get(shift)
        mention = f"<@&{role_id}>" if role_id else f"@{shift}"
        targets = all_announce
        mode = f"shift={shift}"
    elif head in ("all", "svi", "sve"):
        mention = f"<@&{ALL_ANNOUNCE_ROLE_ID}>"
        targets = all_announce
        mode = "all"
    elif head in TEAM_ANNOUNCE_CHANNELS:
        want = TEAM_ANNOUNCE_CHANNELS[head]
        targets = [ch for ch in all_announce if ch.name.lower() == want]
        if not targets:
            return web.json_response(
                {"ok": False, "error": f"Nema kanala '{want}' na serveru."}, status=400
            )
        mode = f"team={head}"
    else:
        return web.json_response(
            {
                "ok": False,
                "error": (
                    "Prva linija mora biti: smena (main/afternoon/grave), "
                    "tim (t1-t10, ct) ili all."
                ),
            },
            status=400,
        )

    if not targets:
        return web.json_response({"ok": False, "error": "Nema announcement kanala."}, status=400)

    full_text = f"{mention}\n{body}" if mention else body
    print(f"[ANNOUNCE] {mode} kanali={[c.name for c in targets]}", flush=True)
    sent = []
    skipped = []
    for ch in targets:
        try:
            await ch.send(full_text, allowed_mentions=discord.AllowedMentions(roles=True))
            sent.append(ch.name)
        except Exception as e:
            skipped.append(f"{ch.name} (greška)")
            print("[ANNOUNCE] send fail:", e)
    return web.json_response({"ok": True, "sent": sent, "skipped": skipped})


async def handle_bridge_as(request):
    if not BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "bridge disabled"}, status=403)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if data.get("token") != BRIDGE_TOKEN:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    text = (data.get("text") or "").strip()
    if not text:
        return web.json_response({"ok": False, "error": "empty text"}, status=400)
    nr = _bridge_not_ready()
    if nr:
        return nr
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)
    check_channel = None
    if AS_CHECK_CHANNEL_ID:
        try:
            check_channel = bot.get_channel(int(AS_CHECK_CHANNEL_ID))
        except Exception:
            check_channel = None
    result = await route_schedule(guild, text, check_channel=check_channel, dry_run=bool(data.get("dry_run")))
    return web.json_response(result)


async def start_bridge_server():
    global _bridge_started
    if _bridge_started:
        return
    _bridge_started = True
    app = web.Application()
    app.router.add_get("/", handle_health)
    app.router.add_post("/as", _bc_wrap(handle_bridge_as))
    app.router.add_post("/announcement", _bc_wrap(handle_bridge_announcement))
    app.router.add_post("/ticket_broadcast", _bc_wrap(handle_bridge_ticket_broadcast))
    app.router.add_post("/withdraw", handle_bridge_withdraw)
    app.router.add_get("/qc_inbox", handle_qc_inbox)
    app.router.add_post("/qc_inbox/ack", handle_qc_ack)
    app.router.add_get("/role_pings", handle_role_pings)
    app.router.add_post("/role_pings/ack", handle_role_pings_ack)
    app.router.add_post("/answer", handle_tq_answer)
    app.router.add_post("/post", handle_tq_post)
    app.router.add_get("/members", handle_tq_members)
    app.router.add_get("/channels", handle_tq_channels)
    app.router.add_get("/dayoffs", handle_tq_dayoffs)
    app.router.add_post("/roles", handle_roles)
    app.router.add_post("/qcmove", handle_qcmove)
    app.router.add_post("/qcleave", handle_qcleave)
    app.router.add_post("/qcteam", handle_qcteam)
    app.router.add_get("/reassigns_xlsx", handle_reassigns_xlsx)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", BRIDGE_PORT)
    await site.start()
    print(f"[BRIDGE] HTTP server sluša na portu {BRIDGE_PORT}")


# ---------- SEED (jednokratno vraćanje izgubljenih off dana) ----------
SEED_OFF_DAYS = [
    ("kvu", "graveyard", ["2026-08-28", "2026-08-29"]),
    ("khazperix", "afternoon", ["2026-08-28", "2026-08-23", "2026-09-07"]),
    ("ckevuz", "main", ["2026-08-30", "2026-09-06", "2026-08-27"]),
    ("Dejan", "graveyard", ["2026-08-22", "2026-08-23", "2026-08-30"]),
    ("Nemac", "main", ["2026-08-23", "2026-09-01"]),
]


async def seed_off_days(guild):
    added = 0
    missing = []
    for name, shift, dates in SEED_OFF_DAYS:
        member = _find_member_by_name(guild, name, None)
        if not member:
            missing.append(name)
            continue
        for d in dates:
            if any(e.get("user_id") == member.id and e.get("date") == d for e in off_days):
                continue
            off_days.append({
                "user_id": member.id,
                "username": member.display_name or name,
                "date": d,
                "shift": shift,
                "message_id": None,
                "confirmed": True,
                "group_id": None,
            })
            added += 1
    if added:
        save_off_days()
        print(f"[SEED] vraćeno {added} off dana")
    if missing:
        print(f"[SEED] upozorenje: nije nađen member za: {', '.join(missing)}")


# ========== /test — test posle obuke (osnovni + tehnički) ==========
TEST_DURATION_MIN = 45
TEST_REVIEW_ROLE_IDS = [1410962105749995591, 1504564869569970196]
TEST_REVIEW_REMIND_HOURS = 5

TEST_TITLES = {
    "osnovni": "Nakon zavrsenih obuka - Test potrebno uraditi pre polaska sa radom (osnovni deo)",
    "tehnicki": "Nakon zavrsenih obuka - Test potrebno uraditi pre polaska sa radom (tehnicki deo)",
}
TEST_QUESTIONS = {
    "osnovni": [
        "1. Za koje stvari su propisani penali? (najvise napisi o tos-u, sta je itd.)",
        "2. Kada usledjuje direktan otkaz?",
        "3. Koja su tvoja glavna zaduzenja?",
        "4. Sta radis pre ulaska u smenu? (pored pripreme za smenu)",
        "5. Sta ti je ukljuceno u toku smene?",
        "6. Sta znaci kada pored kreatorke imas inb 1/inb2/inb3? Kako postupas ako nemas da selectujes neki od inboxa na kreatorci?",
        "7. Sta je potrebno uraditi kada dobijes down time report za kreatorku za koju si assignovan/a?",
        "8. Cemu sluzi komanda !chelp",
        "9. Koja komanda se koristi za vise informacija o custom request-u, kako se salje upit, koga i u kojoj formi pitas za custom?",
        "10. Kako i gde se prijavljuje farm i koji je prag?",
        "11. Za sta pitas VA tim na telegramu a za sta pitas menadzere u tiketu?",
        "12. Sem dvojice menadzera, tu su jos neke bitne role - ukratko napisi za sta njih kontaktiras i kada su dostupni?",
        "13. Za sta je namenjen tiket?",
        "14. Kako funkcionise raspored?",
        "15. Kako se prijavljuje day off?",
        "16. Kako se salje upit za day off ako je taj dan zauzet?",
        "17. Kako se submituje reassign za prodaju koju je bot ostvario?",
        "18. Kako da saznas vise informacija o kreatorki?",
        "19. Kako saljes upit za cover ako recimo kasnis prvih sat vremena?",
        "20. Kako funkcionise isplata?",
    ],
    "tehnicki": [
        "1. Kada ti pustas mm?",
        "1.1 Kome se uvek salju mmovi a ko se uvek excluduje?",
        "2. Kada pitchujemo secret? (hint - 3 situacije)",
        "3. Sta je small talk? Navedi primenu small talk-a",
        "4. Sta je ppv i sta se sve moze svesti pod ppv-em?",
        "5. Za sta sluze followupovi ispod ppv-a?",
        "6. Za sta koristimo objectione?",
        "6.1 Iskucaj 3 objectiona.",
        "6.2 Kada dajemo discount za ppv?",
        "7. Na cemu insistiramo posle kupovine mmppv-a?",
        "7.1 Kako upsellujemo mmppv?",
        "8. Kako se razlikuje ulazak u intro skriptu nakon kupljenog welcome ppv-a?",
    ],
}
TEST_LABELS = {"osnovni": "Osnovni", "tehnicki": "Tehnički"}


def _test_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lv_tests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            first_kind TEXT NOT NULL,
            stage INTEGER DEFAULT 1,
            msg1_id INTEGER,
            msg2_id INTEGER,
            review_msg_id INTEGER,
            started1 TEXT,
            done1 TEXT,
            started2 TEXT,
            done2 TEXT,
            expired_notified INTEGER DEFAULT 0,
            reviewed_by INTEGER,
            reviewed_at TEXT,
            last_reminder TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def _test_other(kind):
    return "tehnicki" if kind == "osnovni" else "osnovni"


def _test_text(kind, member_mention, deadline, part_no):
    qs = "\n".join(TEST_QUESTIONS[kind])
    ts = int(deadline.timestamp())
    return (
        f"📝 **TEST {part_no}/2 — {TEST_LABELS[kind].upper()}**\n"
        f"{member_mention}\n"
        f"**{TEST_TITLES[kind]}**\n\n"
        f"{qs}\n\n"
        f"⏱ Imaš **{TEST_DURATION_MIN} min** — rok: <t:{ts}:t> (<t:{ts}:R>)\n"
        f"Odgovore piši ovde u kanalu, pa klikni **✅ Završio/la sam test**."
    )


def _test_get(where, val):
    conn = _db()
    row = conn.execute(f"SELECT * FROM lv_tests WHERE {where}=?", (val,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _test_update(test_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = _db()
    conn.execute(f"UPDATE lv_tests SET {cols} WHERE id=?", (*fields.values(), test_id))
    conn.commit()
    conn.close()


def _test_find_by_message(message_id):
    conn = _db()
    row = conn.execute(
        "SELECT * FROM lv_tests WHERE msg1_id=? OR msg2_id=? OR review_msg_id=?",
        (message_id, message_id, message_id),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def _test_review_mentions():
    return " ".join(f"<@&{r}>" for r in TEST_REVIEW_ROLE_IDS)


def _disabled_view(label, emoji, style):
    v = discord.ui.View(timeout=None)
    v.add_item(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=True))
    return v


# ========== ONBOARD FLOW: test -> smena -> tim -> QC kanal ==========
OB_TEAMS = [str(i) for i in range(1, 14)] + ["COVER"]
# popuni ID-jeve kad stignu; ako je prazno, bot traži po imenu ("TEAM 3", "COVER TEAM")
TEAM_ROLE_IDS = {}        # "3": role_id
TEAM_CATEGORY_IDS = {"12": 1562217859248029867, "13": 1565755852516753528}    # "3": category_id
TEAM_QC_ROLE_IDS = {}     # "3": qc_role_id


def _team_label(code):
    return "COVER TEAM" if code == "COVER" else f"TEAM {code}"


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def _find_team_role(guild, code):
    rid = TEAM_ROLE_IDS.get(code)
    if rid:
        return guild.get_role(rid)
    want = _norm(_team_label(code))
    return discord.utils.find(lambda r: _norm(r.name) == want, guild.roles)


def _find_team_category(guild, code):
    cid = TEAM_CATEGORY_IDS.get(code)
    if cid:
        return guild.get_channel(cid)
    want = _norm(_team_label(code))
    return discord.utils.find(lambda c: _norm(c.name) == want, guild.categories)


class ShiftPickSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Izaberi smenu",
            custom_id="lvob_shift",
            options=[
                discord.SelectOption(label="MAIN", value="main"),
                discord.SelectOption(label="AFTERNOON", value="afternoon"),
                discord.SelectOption(label="GRAVEYARD", value="graveyard"),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        msg = interaction.message
        target = msg.mentions[0] if msg.mentions else None
        if not target or interaction.user.id != target.id:
            return await interaction.response.send_message("❌ Smenu bira samo chatter kome je poruka namenjena.", ephemeral=True)
        shift = self.values[0]
        guild = interaction.guild
        member = guild.get_member(target.id) or await guild.fetch_member(target.id)
        role = guild.get_role(SHIFT_ROLES[shift])
        await interaction.response.defer()
        try:
            old = [guild.get_role(rid) for k, rid in SHIFT_ROLES.items() if k != shift]
            old = [x for x in old if x and x in member.roles]
            if old:
                await member.remove_roles(*old, reason="onboard: promena smene")
            if role:
                await member.add_roles(role, reason="onboard: izbor smene")
        except Exception as e:
            return await interaction.followup.send(f"❌ Ne mogu da dodelim rolu smene: {e}", ephemeral=True)
        try:
            await msg.edit(content=msg.content + f"\n\n✅ Izabrano: **{SHIFT_LABELS[shift]}**", view=None)
        except Exception:
            pass
        await interaction.channel.send(
            f"{member.mention} je izabrao/la smenu **{SHIFT_LABELS[shift]}**.\n"
            f"<@&{REQ_MANAGER_ROLE_ID}> — dodeli tim:",
            view=TeamPickView(),
            allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
        )


class ShiftPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(ShiftPickSelect())


class TeamPickSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Dodeli tim",
            custom_id="lvob_team",
            options=[discord.SelectOption(label=_team_label(c), value=c) for c in OB_TEAMS],
        )

    async def callback(self, interaction: discord.Interaction):
        if not (any(r.id == REQ_MANAGER_ROLE_ID for r in getattr(interaction.user, "roles", [])) or _is_super(interaction.user)):
            return await interaction.response.send_message("❌ Tim dodeljuje samo manager.", ephemeral=True)
        msg = interaction.message
        target = msg.mentions[0] if msg.mentions else None
        if not target:
            return await interaction.response.send_message("❌ Ne nalazim chattera u poruci.", ephemeral=True)
        code = self.values[0]
        guild = interaction.guild
        await interaction.response.defer()
        member = guild.get_member(target.id) or await guild.fetch_member(target.id)
        notes = []

        role = _find_team_role(guild, code)
        if role:
            try:
                await member.add_roles(role, reason=f"onboard: {_team_label(code)} by {interaction.user}")
            except Exception as e:
                notes.append(f"⚠️ rola tima: {e}")
        else:
            notes.append(f"⚠️ Ne nalazim rolu {_team_label(code)} — dodeli ručno.")

        cat = _find_team_category(guild, code)
        qc_role = guild.get_role(TEAM_QC_ROLE_IDS[code]) if TEAM_QC_ROLE_IDS.get(code) else None
        qc_ch = None
        ch_name = "qc-" + re.sub(r"[^a-z0-9]+", "-", member.display_name.lower()).strip("-")
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, attach_files=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
        }
        if qc_role:
            overwrites[qc_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        else:
            notes.append(f"⚠️ QC rola za {_team_label(code)} nije podešena — dodaj je ručno na kanal.")
        if not cat:
            notes.append(f"⚠️ Ne nalazim kategoriju {_team_label(code)} — kanal pravim bez kategorije.")
        try:
            qc_ch = await guild.create_text_channel(ch_name, category=cat, overwrites=overwrites, reason="onboard QC kanal")
            await qc_ch.send(
                f"👋 {member.mention} — ovo je tvoj privatni QC kanal ({_team_label(code)})."
                + (f" {qc_role.mention}" if qc_role else ""),
                allowed_mentions=discord.AllowedMentions(users=True, roles=True, everyone=False),
            )
        except Exception as e:
            notes.append(f"❌ QC kanal nije napravljen: {e}")

        try:
            await msg.edit(content=msg.content + f"\n\n✅ Dodeljeno: **{_team_label(code)}** ({interaction.user.mention})", view=None)
        except Exception:
            pass
        await interaction.channel.send(
            f"✅ {member.mention} je dodeljen/a u **{_team_label(code)}**."
            + (f" QC kanal: {qc_ch.mention}" if qc_ch else "")
            + ("\n" + "\n".join(notes) if notes else ""),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )


class TeamPickView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TeamPickSelect())


async def send_shift_pick(channel, member):
    await channel.send(
        f"{member.mention} 🎉 Test je predat! Izaberi smenu koju želiš da radiš:",
        view=ShiftPickView(),
        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
    )


class TestDoneView(discord.ui.View):
    """Persistentno dugme ispod svakog testa (radi i posle restarta)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Završio/la sam test", emoji="✅", style=discord.ButtonStyle.success, custom_id="lvtest_done")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        t = await asyncio.to_thread(_test_find_by_message, interaction.message.id)
        if not t:
            return await interaction.response.send_message("❌ Ne nalazim ovaj test u bazi.", ephemeral=True)
        if interaction.user.id != t["user_id"]:
            return await interaction.response.send_message("❌ Samo osoba koja radi test može da ga završi.", ephemeral=True)

        now = _local_now()
        is_first = interaction.message.id == t["msg1_id"]
        if (is_first and t["done1"]) or (not is_first and t["done2"]):
            return await interaction.response.send_message("Ovaj test je već označen kao završen.", ephemeral=True)

        await interaction.response.defer()
        try:
            await interaction.message.edit(view=_disabled_view("Završeno", "✅", discord.ButtonStyle.success))
        except Exception:
            pass
        channel = interaction.channel
        member_mention = interaction.user.mention

        if is_first:
            second = _test_other(t["first_kind"])
            deadline = now + timedelta(minutes=TEST_DURATION_MIN)
            msg2 = await channel.send(
                _test_text(second, member_mention, deadline, 2),
                view=TestDoneView(),
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            await asyncio.to_thread(
                _test_update, t["id"],
                done1=now.isoformat(), started2=now.isoformat(), msg2_id=msg2.id, stage=2, expired_notified=0,
            )
        else:
            review = await channel.send(
                f"📋 **TEST ZAVRŠEN — čeka pregled**\n"
                f"{member_mention} je završio/la oba testa (osnovni + tehnički).\n"
                f"{_test_review_mentions()} — pregledajte odgovore u ovom kanalu i kliknite **👀 Test pregledan**.",
                view=TestReviewView(),
                allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
            )
            await asyncio.to_thread(
                _test_update, t["id"],
                done2=now.isoformat(), review_msg_id=review.id, stage=3, last_reminder=now.isoformat(),
            )
            try:
                await send_shift_pick(channel, interaction.user)
            except Exception as e:
                print(f"[ONBOARD] shift pick fail: {e}", flush=True)


class TestReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Test pregledan", emoji="👀", style=discord.ButtonStyle.primary, custom_id="lvtest_reviewed")
    async def reviewed(self, interaction: discord.Interaction, button: discord.ui.Button):
        roles = {r.id for r in getattr(interaction.user, "roles", [])}
        if not roles.intersection(TEST_REVIEW_ROLE_IDS):
            return await interaction.response.send_message("❌ Samo menadžeri mogu da označe test kao pregledan.", ephemeral=True)
        t = await asyncio.to_thread(_test_find_by_message, interaction.message.id)
        if not t:
            return await interaction.response.send_message("❌ Ne nalazim ovaj test u bazi.", ephemeral=True)
        if t["reviewed_by"]:
            return await interaction.response.send_message("Test je već označen kao pregledan.", ephemeral=True)
        now = _local_now()
        await asyncio.to_thread(_test_update, t["id"], reviewed_by=interaction.user.id, reviewed_at=now.isoformat(), stage=4)
        await interaction.response.edit_message(
            view=_disabled_view(f"Pregledao/la: {interaction.user.display_name}"[:80], "👀", discord.ButtonStyle.primary)
        )
        await interaction.followup.send(f"✅ Test za <@{t['user_id']}> je pregledan ({interaction.user.mention}).")


class TestKindSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="Izaberi test",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Osnovni", value="osnovni", description="Preporučeno da se radi prvo", emoji="📘"),
                discord.SelectOption(label="Tehnički", value="tehnicki", description="Drugi deo testa", emoji="🛠"),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        kind = self.values[0]
        now = _local_now()
        deadline = now + timedelta(minutes=TEST_DURATION_MIN)
        await interaction.response.edit_message(
            content=f"✅ Pokrenut test: **{TEST_LABELS[kind]}**. Tajmer od {TEST_DURATION_MIN} min je krenuo.",
            view=None,
        )
        msg = await interaction.channel.send(
            _test_text(kind, interaction.user.mention, deadline, 1),
            view=TestDoneView(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )

        def _insert():
            conn = _db()
            conn.execute(
                "INSERT INTO lv_tests (user_id, channel_id, first_kind, stage, msg1_id, started1) VALUES (?,?,?,?,?,?)",
                (interaction.user.id, interaction.channel.id, kind, 1, msg.id, now.isoformat()),
            )
            conn.commit()
            conn.close()

        await asyncio.to_thread(_insert)


class TestKindView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(TestKindSelect())


@tree.command(name="test", description="Pokreni test posle obuke (osnovni + tehnički, 45 min po testu)", guild=GUILD_OBJ)
async def test_cmd(interaction: discord.Interaction):
    def _active():
        conn = _db()
        row = conn.execute(
            "SELECT id FROM lv_tests WHERE user_id=? AND stage IN (1,2)", (interaction.user.id,)
        ).fetchone()
        conn.close()
        return row

    if await asyncio.to_thread(_active):
        return await interaction.response.send_message(
            "❌ Već imaš test u toku — završi ga klikom na ✅ ispod testa.", ephemeral=True
        )
    await interaction.response.send_message(
        "📝 **Test posle obuke** — izaberi koji radiš prvo.\n"
        "Preporučeno: prvo **Osnovni**. Kad završiš prvi, drugi stiže automatski.\n"
        f"Svaki test traje **{TEST_DURATION_MIN} min**.",
        view=TestKindView(),
        ephemeral=True,
    )


@tasks.loop(minutes=1)
async def test_timer_loop():
    """Isteklo vreme (45 min) + podsetnik menadžerima na 5h dok test nije pregledan."""
    try:
        now = _local_now()

        def _rows():
            conn = _db()
            rows = conn.execute("SELECT * FROM lv_tests WHERE stage IN (1,2,3)").fetchall()
            conn.close()
            return [dict(r) for r in rows]

        for t in await asyncio.to_thread(_rows):
            ch = bot.get_channel(t["channel_id"])
            if ch is None:
                continue
            if t["stage"] in (1, 2) and not t["expired_notified"]:
                started = t["started1"] if t["stage"] == 1 else t["started2"]
                try:
                    st = datetime.fromisoformat(started)
                except Exception:
                    continue
                if now >= st + timedelta(minutes=TEST_DURATION_MIN):
                    kind = t["first_kind"] if t["stage"] == 1 else _test_other(t["first_kind"])
                    await ch.send(
                        f"⏰ <@{t['user_id']}> — isteklo je {TEST_DURATION_MIN} min za **{TEST_LABELS[kind]}** test. "
                        f"Završi odgovore i klikni ✅ ispod testa.",
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                    await asyncio.to_thread(_test_update, t["id"], expired_notified=1)
            elif t["stage"] == 3 and not t["reviewed_by"]:
                try:
                    last = datetime.fromisoformat(t["last_reminder"] or t["done2"])
                except Exception:
                    last = now
                if now >= last + timedelta(hours=TEST_REVIEW_REMIND_HOURS):
                    link = ""
                    if t["review_msg_id"] and getattr(ch, "guild", None):
                        link = f"\nhttps://discord.com/channels/{ch.guild.id}/{ch.id}/{t['review_msg_id']}"
                    await ch.send(
                        f"🔔 {_test_review_mentions()} — test od <@{t['user_id']}> još nije pregledan. "
                        f"Kliknite **👀 Test pregledan** kad ga pregledate.{link}",
                        allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
                    )
                    await asyncio.to_thread(_test_update, t["id"], last_reminder=now.isoformat())
    except Exception as e:
        print("[TEST] loop greška:", e, flush=True)


_test_db_init()


# ========== /reqoff + /reqcover (samo u tiketu, odobrava manager) ==========
REQ_MANAGER_ROLE_ID = OFF_CANCEL_ROLE_ID
COVER_TYPES = {"late": "kasniji ulazak u smenu", "early": "raniji izlazak iz smene"}


def _req_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lv_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            shift TEXT,
            date TEXT NOT NULL,
            cover_type TEXT,
            minutes INTEGER,
            reason TEXT,
            status TEXT DEFAULT 'pending',
            channel_id INTEGER,
            msg_id INTEGER,
            decided_by INTEGER,
            created_at TEXT
        )
        """
    )
    conn.commit()
    conn.close()


def _req_get_by_msg(msg_id):
    conn = _db()
    row = conn.execute("SELECT * FROM lv_requests WHERE msg_id=?", (msg_id,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _req_set(req_id, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    conn = _db()
    conn.execute(f"UPDATE lv_requests SET {cols} WHERE id=?", (*fields.values(), req_id))
    conn.commit()
    conn.close()


def _req_insert(**fields):
    cols = ", ".join(fields)
    marks = ", ".join("?" * len(fields))
    conn = _db()
    cur = conn.execute(f"INSERT INTO lv_requests ({cols}) VALUES ({marks})", tuple(fields.values()))
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def approved_covers(date_from=None, date_to=None):
    """Odobreni cover zahtevi (za /loff, /checkoff i dnevni podsetnik)."""
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM lv_requests WHERE kind='cover' AND status='approved' ORDER BY date"
    ).fetchall()
    conn.close()
    out = []
    for r in rows:
        r = dict(r)
        if date_from and r["date"] < date_from:
            continue
        if date_to and r["date"] > date_to:
            continue
        out.append(r)
    return out


def approved_shiftchanges(date_iso):
    conn = _db()
    rows = conn.execute(
        "SELECT * FROM lv_requests WHERE kind IN ('shiftchange','shiftswap') AND status='approved' AND date=?", (date_iso,)
    ).fetchall()
    conn.close()
    return [dict(x) for x in rows]


def shiftchange_line(r):
    try:
        sc = json.loads(r.get("reason") or "{}")
    except Exception:
        sc = {}
    if r.get("kind") == "shiftswap":
        return f"🔁 SHIFT SWAP: <@{r['user_id']}> {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}"
    return (
        f"🔄 SHIFT CHANGE: <@{r['user_id']}> {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')} | "
        f"<@{sc.get('partner_id')}> {sc.get('partner_shift', '?')} → {sc.get('my_shift', '?')}"
    )


def find_ticket_channel(guild, user_id):
    """Tiket kanal korisnika (ticket-<username>) — ili None."""
    m = guild.get_member(int(user_id)) if guild else None
    if not m:
        return None
    tickets = [c for c in guild.text_channels if c.name.lower().startswith(("ticket-", "tiket-"))]
    # 1) po imenu: username, display name, global name i poslednja reč display name-a ("yyy fap" -> "fap")
    def slug(s):
        return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    names = {slug(m.name), slug(m.display_name), slug(getattr(m, "global_name", "") or "")}
    for s in (m.display_name, getattr(m, "global_name", "") or "", m.name):
        parts = slug(s).split("-")
        if parts and parts[-1]:
            names.add(parts[-1])
    names.discard("")
    for c in tickets:
        suffix = c.name.lower().split("-", 1)[1] if "-" in c.name else ""
        if suffix in names:
            return c
    # 3) kanal u kome korisnik ima lični permission overwrite (tako se tiket pravi)
    for c in tickets:
        if m in c.overwrites:
            return c
    return None


async def _notify_partner_ticket(guild, partner_id, text):
    ch = find_ticket_channel(guild, partner_id)
    if not ch:
        return False
    try:
        await ch.send(text, allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
        return True
    except Exception as e:
        print("[SHIFTCHANGE] partner ticket fail:", e, flush=True)
        return False


def cover_line(r, with_tag=False):
    who = f"<@{r['user_id']}>" if with_tag else (r.get("username") or str(r["user_id"]))
    typ = COVER_TYPES.get(r.get("cover_type"), r.get("cover_type") or "")
    return f"🔁 {who} ({r.get('shift')}) — cover {r.get('minutes')} min, {typ}"


def _in_ticket(interaction):
    ch = interaction.channel
    name = (getattr(ch, "name", "") or "").lower()
    parent = getattr(ch, "parent", None)
    pname = (getattr(parent, "name", "") or "").lower() if parent else ""
    return name.startswith("ticket-") or pname.startswith("ticket-")


async def _deny_outside_ticket(interaction):
    await interaction.response.send_message(
        "❌ Ova komanda može da se koristi **samo u tvom tiketu**. Otvori tiket sa `/ticket` pa probaj tamo.",
        ephemeral=True,
    )


# ========== COVER ASK: posle odobrenog /reqcover pitaj kolege da uskoče ==========
SHIFT_CYCLE = ["main", "graveyard", "afternoon"]   # main > grave > after > (sledeći dan) main
COVER_ASK_TEAM_WAIT_MIN = 10
MONITOR_TAKEOVER_URL = os.getenv("MONITOR_TAKEOVER_URL", "")   # Bogijev monitor-bot: ?chatter=&token=
MONITOR_TAKEOVER_TOKEN = os.getenv("MONITOR_TAKEOVER_TOKEN", "")


def _sched_db():
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS sched_store (date TEXT, shift TEXT, blocks TEXT, updated_at TEXT, PRIMARY KEY (date, shift))")
    conn.execute("CREATE TABLE IF NOT EXISTS cover_ask (id INTEGER PRIMARY KEY AUTOINCREMENT, req_id INTEGER, user_id INTEGER, "
                 "channel_id INTEGER, msg_id INTEGER, phase TEXT, status TEXT DEFAULT 'open', created_at TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cover_round (req_id INTEGER PRIMARY KEY, phase TEXT, started_at TEXT, "
                 "status TEXT DEFAULT 'open', winner INTEGER, payload TEXT)")
    return conn


def _sched_iso(date_str):
    d = parse_date_str(date_str or "")
    if d:
        return d.isoformat()
    m = re.match(r"^\s*(\d{1,2})\.(\d{1,2})\.?\s*$", date_str or "")
    if not m:
        return None
    today = _local_now().date()
    y = today.year
    try:
        d = datetime(y, int(m.group(2)), int(m.group(1))).date()
    except Exception:
        return None
    if (d - today).days < -180:
        d = d.replace(year=y + 1)
    elif (d - today).days > 180:
        d = d.replace(year=y - 1)
    return d.isoformat()


def _sched_store(guild, meta, blocks):
    """Sačuvaj raspored (sa Discord ID-jevima chattera) da bi cover-ask znao ko je u kojoj smeni/timu."""
    if not meta or not meta.get("date") or not meta.get("shift"):
        return
    iso = _sched_iso(meta["date"])
    if not iso:
        return
    out = []
    for b in blocks:
        tg = []
        for t in b["targets"]:
            ids = []
            for mnt in find_chatter_mentions(guild, t["chatter"], meta["shift"]):
                mm = re.match(r"<@!?(\d+)>", mnt)
                if mm:
                    ids.append(int(mm.group(1)))
            tg.append({"kind": t["kind"], "num": t["num"], "name": t.get("name"), "chatter": t["chatter"], "ids": ids})
        out.append({"header": b["header"], "models": b["models"], "targets": tg})
    conn = _sched_db()
    conn.execute("INSERT OR REPLACE INTO sched_store (date, shift, blocks, updated_at) VALUES (?,?,?,?)",
                 (iso, meta["shift"], json.dumps(out, ensure_ascii=False), _local_now().isoformat()))
    conn.commit()
    conn.close()


def _sched_get(iso, shift):
    conn = _sched_db()
    row = conn.execute("SELECT blocks FROM sched_store WHERE date=? AND shift=?", (iso, shift)).fetchone()
    conn.close()
    return json.loads(row["blocks"]) if row else None


def _adjacent_shift(iso, shift, direction):
    """direction=+1 sledeća smena, -1 prethodna (main > graveyard > afternoon > main sledećeg dana)."""
    i = SHIFT_CYCLE.index(shift)
    j = i + direction
    d = datetime.strptime(iso, "%Y-%m-%d").date()
    if j >= len(SHIFT_CYCLE):
        j, d = 0, d + timedelta(days=1)
    elif j < 0:
        j, d = len(SHIFT_CYCLE) - 1, d - timedelta(days=1)
    return d.isoformat(), SHIFT_CYCLE[j]


def _find_requester(blocks, uid):
    for b in blocks or []:
        for idx, t in enumerate(b["targets"]):
            if uid in t["ids"]:
                return b, idx
    return None, None


async def _monitor_takeovers(name):
    if not MONITOR_TAKEOVER_URL or not name:
        return []
    try:
        def _get():
            import requests as _rq
            r = _rq.get(MONITOR_TAKEOVER_URL, params={"chatter": name, "token": MONITOR_TAKEOVER_TOKEN}, timeout=10)
            return (r.json() or {}).get("models") or []
        return await asyncio.to_thread(_get)
    except Exception as e:
        print("[COVER-ASK] monitor takeover fail:", e, flush=True)
        return []


class CoverAskView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _row(self, interaction):
        conn = _sched_db()
        row = conn.execute("SELECT * FROM cover_ask WHERE msg_id=?", (interaction.message.id,)).fetchone()
        conn.close()
        if not row:
            await interaction.response.send_message("❌ Ne nalazim ovaj upit.", ephemeral=True)
            return None
        if interaction.user.id != row["user_id"]:
            await interaction.response.send_message("Ovo pitanje je za vlasnika tiketa.", ephemeral=True)
            return None
        if row["status"] != "open":
            await interaction.response.send_message("Ovaj upit više nije aktivan.", ephemeral=True)
            return None
        return row

    @discord.ui.button(label="DA, mogu", style=discord.ButtonStyle.success, custom_id="covask_yes")
    async def yes(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._row(interaction)
        if not row:
            return
        conn = _sched_db()
        rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (row["req_id"],)).fetchone()
        if not rnd or rnd["status"] != "open":
            conn.close()
            return await interaction.response.send_message("Neko je već preuzeo ovaj cover. Hvala!", ephemeral=True)
        conn.execute("UPDATE cover_round SET status='done', winner=? WHERE req_id=?", (interaction.user.id, row["req_id"]))
        conn.execute("UPDATE cover_ask SET status='won' WHERE id=?", (row["id"],))
        others = conn.execute("SELECT * FROM cover_ask WHERE req_id=? AND id<>? AND status='open'", (row["req_id"], row["id"])).fetchall()
        conn.execute("UPDATE cover_ask SET status='closed' WHERE req_id=? AND id<>? AND status='open'", (row["req_id"], row["id"]))
        conn.commit()
        conn.close()
        await interaction.response.defer()
        for o in others:
            try:
                ch = bot.get_channel(int(o["channel_id"]))
                if ch:
                    await ch.get_partial_message(int(o["msg_id"])).delete()
            except Exception:
                pass
        p = json.loads(rnd["payload"] or "{}")
        models = list(p.get("models") or [])
        extra = await _monitor_takeovers(p.get("req_name"))
        extra = [m for m in extra if m.lower() not in {x.lower() for x in models}]
        acc = "\n".join(f"• {m}" for m in models) or "• (nema naloga u rasporedu — pitaj kolegu)"
        if extra:
            acc += "\n➕ Preuzeto tokom smene:\n" + "\n".join(f"• {m}" for m in extra)
        try:
            await interaction.message.edit(
                content=interaction.message.content + f"\n\n✅ **Preuzeo/la si cover.** Nalozi koje pokrivaš:\n{acc}",
                view=None,
            )
        except Exception as e:
            print("[COVER-ASK] edit fail:", e, flush=True)
        req_ch = bot.get_channel(int(p.get("req_channel") or 0))
        if req_ch:
            try:
                await req_ch.send(f"✅ <@{p.get('req_uid')}> — cover je našao/la {interaction.user.mention} ({p.get('label')}).",
                                  allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            except Exception:
                pass

    @discord.ui.button(label="NE", style=discord.ButtonStyle.secondary, custom_id="covask_no")
    async def no(self, interaction: discord.Interaction, button: discord.ui.Button):
        row = await self._row(interaction)
        if not row:
            return
        conn = _sched_db()
        conn.execute("UPDATE cover_ask SET status='no' WHERE id=?", (row["id"],))
        conn.commit()
        rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (row["req_id"],)).fetchone()
        conn.close()
        await interaction.response.edit_message(content=interaction.message.content + "\n\n👍 Ok, pitam ostale.", view=None)
        if rnd and rnd["status"] == "open" and rnd["phase"] == "team":
            await _cover_ask_expand(row["req_id"])


async def _cover_send_asks(req_id, uids, text, phase):
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    sent = 0
    for uid in uids:
        ch = find_ticket_channel(guild, uid) if guild else None
        if not ch:
            continue
        try:
            m = await ch.send(f"<@{uid}> {text}", view=CoverAskView(),
                              allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False))
            conn = _sched_db()
            conn.execute("INSERT INTO cover_ask (req_id, user_id, channel_id, msg_id, phase, created_at) VALUES (?,?,?,?,?,?)",
                         (req_id, uid, ch.id, m.id, phase, _local_now().isoformat()))
            conn.commit()
            conn.close()
            sent += 1
        except Exception as e:
            print("[COVER-ASK] send fail:", e, flush=True)
        await asyncio.sleep(0.4)
    return sent


async def _cover_ask_expand(req_id):
    conn = _sched_db()
    rnd = conn.execute("SELECT * FROM cover_round WHERE req_id=?", (req_id,)).fetchone()
    if not rnd or rnd["status"] != "open" or rnd["phase"] != "team":
        conn.close()
        return
    conn.execute("UPDATE cover_round SET phase='all' WHERE req_id=?", (req_id,))
    conn.commit()
    asked = {r["user_id"] for r in conn.execute("SELECT user_id FROM cover_ask WHERE req_id=?", (req_id,)).fetchall()}
    conn.close()
    p = json.loads(rnd["payload"] or "{}")
    rest = [u for u in p.get("all_uids", []) if u not in asked]
    n = await _cover_send_asks(req_id, rest, p.get("text", ""), "all")
    print(f"[COVER-ASK] req {req_id}: proširen na sve ({n})", flush=True)


async def cover_ask_start(guild, req):
    """Pozvati posle odobrenja /reqcover."""
    try:
        iso, shift, uid = req["date"], (req.get("shift") or "").lower(), int(req["user_id"])
        shift = {"grave": "graveyard", "after": "afternoon"}.get(shift, shift)
        if shift not in SHIFT_CYCLE:
            print(f"[COVER-ASK] req {req['id']}: nepoznata smena {shift}", flush=True)
            return
        minutes = req.get("minutes") or "?"
        late = req.get("cover_type") == "late"
        cur = _sched_get(iso, shift)
        my_block, my_idx = _find_requester(cur, uid)
        models = (my_block or {}).get("models") or []
        is_cover = bool(my_block) and my_block["targets"][my_idx]["kind"] == "cover"
        # ko je "susedna" smena: kod podeljenog bloka druga/prva polovina iste smene, inače sledeća/prethodna smena
        team_uids, all_uids = [], []
        if my_block and len(my_block["targets"]) > 1 and ((not late and my_idx == 0) or (late and my_idx == 1)):
            other = my_block["targets"][1 if not late else 0]
            team_uids = list(other["ids"])
            for b in cur:
                if len(b["targets"]) > 1:
                    all_uids += b["targets"][1 if not late else 0]["ids"]
        else:
            adj_iso, adj_shift = _adjacent_shift(iso, shift, -1 if late else +1)
            adj = _sched_get(adj_iso, adj_shift) or []
            for b in adj:
                tg = b["targets"]
                pick = tg[0] if not late else tg[-1]   # ko ulazi (prvi deo) / ko izlazi (drugi deo)
                all_uids += pick["ids"]
                if my_block and not is_cover and pick["kind"] == "team" and pick["num"] == my_block["targets"][my_idx]["num"]:
                    team_uids += pick["ids"]
        all_uids = [u for u in dict.fromkeys(all_uids) if u != uid]
        team_uids = [u for u in dict.fromkeys(team_uids) if u != uid]
        if not all_uids:
            print(f"[COVER-ASK] req {req['id']}: nema sačuvanog rasporeda za susednu smenu", flush=True)
            return
        if late:
            text = f"kolega kasni **{minutes} min** na početak smene — da li možeš da **ostaneš duže** {minutes} min?"
        else:
            text = f"kolegi je potreban cover **{minutes} min** pred kraj smene — da li možeš da **uđeš ranije**?"
        member = guild.get_member(uid)
        payload = {
            "models": models, "all_uids": all_uids, "text": text,
            "req_uid": uid, "req_name": (member.display_name if member else ""), "req_channel": req.get("channel_id"),
            "label": f"{'kasniji ulazak' if late else 'raniji izlazak'} {minutes} min, {iso} {shift}",
        }
        first_phase = "team" if (team_uids and not is_cover) else "all"
        conn = _sched_db()
        conn.execute("INSERT OR REPLACE INTO cover_round (req_id, phase, started_at, status, payload) VALUES (?,?,?,?,?)",
                     (req["id"], first_phase, _local_now().isoformat(), "open", json.dumps(payload, ensure_ascii=False)))
        conn.commit()
        conn.close()
        n = await _cover_send_asks(req["id"], team_uids if first_phase == "team" else all_uids, text, first_phase)
        print(f"[COVER-ASK] req {req['id']}: faza {first_phase}, poslato {n}", flush=True)
    except Exception as e:
        print("[COVER-ASK] start fail:", e, flush=True)


@tasks.loop(minutes=1)
async def cover_ask_loop():
    conn = _sched_db()
    rows = conn.execute("SELECT req_id, started_at FROM cover_round WHERE status='open' AND phase='team'").fetchall()
    conn.close()
    now = _local_now()
    for r in rows:
        try:
            st = datetime.fromisoformat(r["started_at"])
            if (now.replace(tzinfo=None) - st.replace(tzinfo=None)).total_seconds() >= COVER_ASK_TEAM_WAIT_MIN * 60:
                await _cover_ask_expand(r["req_id"])
        except Exception as e:
            print("[COVER-ASK] loop fail:", e, flush=True)


@cover_ask_loop.before_loop
async def _before_cover_ask():
    await bot.wait_until_ready()


class ReqDecisionView(discord.ui.View):
    """Persistentna dugmad za odobravanje zahteva (rade i posle restarta)."""

    def __init__(self):
        super().__init__(timeout=None)

    async def _check(self, interaction):
        if not (any(r.id == REQ_MANAGER_ROLE_ID for r in getattr(interaction.user, "roles", [])) or _is_super(interaction.user)):
            await interaction.response.send_message("❌ Samo manager rola može da odobri/odbije.", ephemeral=True)
            return None
        req = await asyncio.to_thread(_req_get_by_msg, interaction.message.id)
        if not req:
            await interaction.response.send_message("❌ Ne nalazim zahtev u bazi.", ephemeral=True)
            return None
        if req["status"] != "pending":
            # self-heal: status je upisan, ali poruka nije ažurirana (npr. istekao Discord interaction) → sredi poruku
            lbl = "✅ **Odobreno**" if req["status"] == "approved" else "❌ **Odbijeno**"
            who = f"<@{req['decided_by']}>" if req.get("decided_by") else ""
            try:
                await interaction.response.edit_message(
                    content=interaction.message.content + f"\n\n{lbl} — {who}", view=None,
                )
                await interaction.channel.send(
                    f"{'✅' if req['status'] == 'approved' else '❌'} <@{req['user_id']}> tvoj zahtev je **{'odobren' if req['status'] == 'approved' else 'odbijen'}**.",
                    allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                )
            except Exception:
                try:
                    await interaction.response.send_message(f"Zahtev je već rešen ({req['status']}).", ephemeral=True)
                except Exception:
                    pass
            return None
        await interaction.response.defer()  # Discord daje 3s — sve ostalo (tiketi, overview) ide posle
        return req

    @discord.ui.button(label="Odobri", emoji="✅", style=discord.ButtonStyle.success, custom_id="lvreq_ok")
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        req = await self._check(interaction)
        if not req:
            return
        d = datetime.strptime(req["date"], "%Y-%m-%d").date()
        when = f"{d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})"
        _partner = None

        if req["kind"] == "shiftchange":
            try:
                sc = json.loads(req.get("reason") or "{}")
            except Exception:
                sc = {}
            _partner = sc.get("partner_id")
            if _partner:
                await _notify_partner_ticket(
                    interaction.guild, _partner,
                    f"✅ <@{_partner}> — zamena smene sa <@{req['user_id']}> za **{when}** je **odobrena** "
                    f"({interaction.user.mention}). Tog dana radiš **{sc.get('my_shift', '?')}**.",
                )
            title = "SHIFT CHANGE (zahtev odobren)"
            detail = (
                f"**Datum:** {when}\n"
                f"<@{req['user_id']}>: {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}\n"
                f"<@{_partner}>: {sc.get('partner_shift', '?')} → {sc.get('my_shift', '?')}"
            )
        elif req["kind"] == "shiftswap":
            try:
                sc = json.loads(req.get("reason") or "{}")
            except Exception:
                sc = {}
            title = "SHIFT SWAP (zahtev odobren)"
            detail = (
                f"**Datum:** {when}\n"
                f"<@{req['user_id']}>: {sc.get('my_shift', '?')} → {sc.get('partner_shift', '?')}"
                + (f"\n**Napomena:** {sc.get('note')}" if sc.get("note") else "")
            )
        elif req["kind"] == "multioff":
            d_end = datetime.strptime(req["reason"], "%Y-%m-%d").date()
            when = f"{d.strftime('%d.%m.%Y')} → {d_end.strftime('%d.%m.%Y')}"
            day = d
            while day <= d_end:
                iso = day.isoformat()
                if not any(e.get("user_id") == req["user_id"] and e.get("date") == iso for e in off_days):
                    off_days.append({
                        "user_id": req["user_id"],
                        "username": req["username"],
                        "date": iso,
                        "shift": req["shift"],
                        "message_id": None,
                        "confirmed": True,
                        "group_id": f"req-{req['id']}",
                        "channel_id": req["channel_id"],
                        "approved_by": interaction.user.id,
                        "needs_cover": 1,
                        "cover_reminder_due": (day - timedelta(days=3)).isoformat(),
                    })
                day += timedelta(days=1)
            await asyncio.to_thread(save_off_days)
            title = "MULTI OFF (zahtev odobren)"
            detail = f"**Period:** {when}\n**Smena:** {req['shift']}\n⚠️ Treba cover za zauzete dane"
        elif req["kind"] == "off":
            if not any(e.get("user_id") == req["user_id"] and e.get("date") == req["date"] for e in off_days):
                off_days.append({
                    "user_id": req["user_id"],
                    "username": req["username"],
                    "date": req["date"],
                    "shift": req["shift"],
                    "message_id": None,
                    "confirmed": True,
                    "group_id": f"req-{req['id']}",
                    "channel_id": req["channel_id"],
                    "approved_by": interaction.user.id,
                    "needs_cover": 1,
                    "cover_reminder_due": (d - timedelta(days=3)).isoformat(),
                })
                await asyncio.to_thread(save_off_days)
            title = "OFF DAY (zahtev odobren)"
            detail = f"**Datum:** {when}\n**Smena:** {req['shift']}\n⚠️ Treba cover"
        else:
            typ = COVER_TYPES.get(req["cover_type"], req["cover_type"])
            title = "COVER (zahtev odobren)"
            detail = f"**Datum:** {when}\n**Smena:** {req['shift']}\n**Cover:** {req['minutes']} min — {typ}"
            if req.get("reason"):
                detail += f"\n**Razlog:** {req['reason']}"

        await asyncio.to_thread(_req_set, req["id"], status="approved", decided_by=interaction.user.id)
        if req.get("kind") == "cover":
            asyncio.create_task(cover_ask_start(interaction.guild, req))
        await interaction.message.edit(
            content=interaction.message.content + f"\n\n✅ **Odobreno** — {interaction.user.mention}",
            view=None,
        )
        try:
            await interaction.channel.send(
                f"✅ <@{req['user_id']}>" + (f" <@{_partner}>" if _partner else "") + f" tvoj zahtev je **odobren**: {when}.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except Exception:
            pass
        channel = bot.get_channel(OFF_DAY_CHANNEL_ID)
        if channel:
            try:
                await channel.send(
                    f"🛡 **{title}**\n{detail}\n"
                    f"**Chatter:** <@{req['user_id']}> ({req['username']})\n"
                    f"**Odobrio:** {interaction.user.mention}"
                )
            except Exception as e:
                print("[REQ] overview send fail:", e, flush=True)

    @discord.ui.button(label="Odbij", emoji="❌", style=discord.ButtonStyle.danger, custom_id="lvreq_no")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        req = await self._check(interaction)
        if not req:
            return
        await asyncio.to_thread(_req_set, req["id"], status="denied", decided_by=interaction.user.id)
        await interaction.message.edit(
            content=interaction.message.content + f"\n\n❌ **Odbijeno** — {interaction.user.mention}",
            view=None,
        )
        try:
            await interaction.channel.send(
                f"❌ <@{req['user_id']}> tvoj zahtev je **odbijen**.",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
        except Exception:
            pass
        if req.get("kind") == "shiftchange":
            try:
                pid = json.loads(req.get("reason") or "{}").get("partner_id")
            except Exception:
                pid = None
            if pid:
                await _notify_partner_ticket(
                    interaction.guild, pid,
                    f"❌ <@{pid}> — zamena smene sa <@{req['user_id']}> za {req['date']} je **odbijena**.",
                )
            ov = bot.get_channel(OFF_DAY_CHANNEL_ID)
            if ov:
                try:
                    await ov.send(f"❌ SHIFT CHANGE <@{req['user_id']}> ⇄ <@{pid}> ({req['date']}) — odbijeno.",
                                  allowed_mentions=discord.AllowedMentions.none())
                except Exception:
                    pass


async def _post_request(interaction, req_id, text):
    msg = await interaction.channel.send(
        text + f"\n\n<@&{REQ_MANAGER_ROLE_ID}> — odobri ili odbij:",
        view=ReqDecisionView(),
        allowed_mentions=discord.AllowedMentions(users=False, roles=True, everyone=False),
    )
    await asyncio.to_thread(_req_set, req_id, msg_id=msg.id)


@tree.command(name="reqoff", description="Zahtev za off dan (i kad je dan zauzet) — samo u tiketu", guild=GUILD_OBJ)
async def reqoff(interaction: discord.Interaction):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    shift = await _require_shift(interaction)
    if not shift:
        return
    taken = taken_dates_for_shift(shift)
    # /reqoff dozvoljava i današnji i sutrašnji dan (/off kreće od prekosutra)
    dates = [_local_now().date(), _local_now().date() + timedelta(days=1)] + build_date_range()

    async def on_pick(i, d):
        iso = d.isoformat()
        if any(e.get("user_id") == i.user.id and e.get("date") == iso for e in off_days):
            return await i.response.send_message("❌ Već imaš off taj dan.", ephemeral=True)
        hc = holiday_conflict(i.user.id, [iso])
        if hc:
            return await i.response.send_message(hc, ephemeral=True)
        others = [
            e for e in off_days
            if e.get("date") == iso and e.get("shift") == shift and e.get("user_id") != i.user.id
        ]
        await i.response.edit_message(content="⏳ Šaljem zahtev menadžerima...", view=None)
        used = count_month_off_days(i.user.id, d.strftime("%Y-%m"))
        req_id = await asyncio.to_thread(
            _req_insert,
            kind="off", user_id=i.user.id, username=i.user.display_name, shift=shift,
            date=iso, status="pending", channel_id=i.channel.id, created_at=_local_now().isoformat(),
        )
        busy = (f"već off: {', '.join(str(e.get('username')) for e in others)}" if others else "dan je slobodan")
        await _post_request(
            i, req_id,
            f"📨 **ZAHTEV ZA OFF DAN**\n"
            f"**Chatter:** {i.user.mention} ({i.user.display_name})\n"
            f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
            f"**Smena:** {shift}\n"
            f"**Stanje:** {busy}\n"
            f"**Off dana u tom mesecu:** {used}/{MAX_OFF_PER_MONTH}",
        )
        await i.edit_original_response(content="✅ Zahtev poslat — čeka odobrenje menadžera.")

    note = ""
    if taken:
        note = "\n\nZauzeti dani u tvojoj smeni su označeni sa „zauzeto” — i njih možeš da tražiš, menadžer odlučuje."
    await interaction.response.send_message(
        f"📨 **Zahtev za off** — izaberi datum:{note}",
        view=OffDayPickerView(taken, dates, on_pick),
        ephemeral=True,
    )


async def reqcover_date_autocomplete(interaction: discord.Interaction, current: str):
    """Samo 3 datuma: danas, sutra, prekosutra."""
    today = _local_now().date()
    labels = ["DANAS", "SUTRA", "PREKOSUTRA"]
    out = []
    for i, lab in enumerate(labels):
        d = today + timedelta(days=i)
        out.append(app_commands.Choice(
            name=f"{lab} — {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})",
            value=d.isoformat(),
        ))
    return out


@tree.command(name="reqcover", description="Zahtev za cover do 4h (kasniji ulazak / raniji izlazak) — samo u tiketu", guild=GUILD_OBJ)
@app_commands.describe(
    datum="Izaberi: danas, sutra ili prekosutra",
    tip="Kasniji ulazak ili raniji izlazak",
    trajanje="Koliko (max 4h)",
    razlog="Kratko objašnjenje (opciono)",
)
@app_commands.choices(
    tip=[
        app_commands.Choice(name="Kasniji ulazak u smenu", value="late"),
        app_commands.Choice(name="Raniji izlazak iz smene", value="early"),
    ],
    trajanje=[
        app_commands.Choice(name="30 min", value=30),
        app_commands.Choice(name="1h", value=60),
        app_commands.Choice(name="1h 30min", value=90),
        app_commands.Choice(name="2h", value=120),
        app_commands.Choice(name="2h 30min", value=150),
        app_commands.Choice(name="3h", value=180),
        app_commands.Choice(name="3h 30min", value=210),
        app_commands.Choice(name="4h", value=240),
    ],
)
@app_commands.autocomplete(datum=reqcover_date_autocomplete)
async def reqcover(interaction: discord.Interaction, datum: str, tip: str, trajanje: int, razlog: str = ""):
    if not _in_ticket(interaction):
        return await _deny_outside_ticket(interaction)
    shift = await _require_shift(interaction)
    if not shift:
        return
    d = parse_date_str(datum)
    if not d:
        return await interaction.response.send_message("❌ Loš datum. Koristi DD.MM.YYYY.", ephemeral=True)
    _today = _local_now().date()
    if not (_today <= d <= _today + timedelta(days=2)):
        return await interaction.response.send_message("❌ Cover može samo za danas, sutra ili prekosutra — izaberi iz menija.", ephemeral=True)
    trajanje = max(1, min(int(trajanje), 240))
    await interaction.response.defer(ephemeral=True)
    req_id = await asyncio.to_thread(
        _req_insert,
        kind="cover", user_id=interaction.user.id, username=interaction.user.display_name, shift=shift,
        date=d.isoformat(), cover_type=tip, minutes=trajanje, reason=(razlog or "").strip()[:300],
        status="pending", channel_id=interaction.channel.id, created_at=_local_now().isoformat(),
    )
    text = (
        f"📨 **ZAHTEV ZA COVER**\n"
        f"**Chatter:** {interaction.user.mention} ({interaction.user.display_name})\n"
        f"**Datum:** {d.strftime('%d.%m.%Y')} ({SR_WEEKDAYS[d.weekday()]})\n"
        f"**Smena:** {shift}\n"
        f"**Cover:** {trajanje} min — {COVER_TYPES[tip]}"
    )
    if (razlog or "").strip():
        text += f"\n**Razlog:** {razlog.strip()[:300]}"
    await _post_request(interaction, req_id, text)
    await interaction.followup.send("✅ Zahtev za cover poslat — čeka odobrenje menadžera.", ephemeral=True)


_req_db_init()


# ========== QC report inbox (desni klik → Apps → "Pošalji u QC") ==========
def _qc_db_init():
    conn = _db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS qc_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id INTEGER UNIQUE,
            channel_id INTEGER,
            chatter TEXT,
            chatter_id INTEGER,
            qc TEXT,
            qc_id INTEGER,
            date TEXT,
            text TEXT,
            sent_by INTEGER,
            created_at TEXT,
            synced INTEGER DEFAULT 0,
            synced_at TEXT
        )
        """
    )
    # ID-evi poruka koje su već prebačene (report se briše, ID ostaje da se ne pošalje opet)
    conn.execute("CREATE TABLE IF NOT EXISTS qc_sent (message_id INTEGER PRIMARY KEY, sent_at TEXT)")
    conn.commit()
    conn.close()


def _qc_guess_chatter(message):
    """Chatter = prvi tagovan član koji nije bot i nije autor; inače prazno (AI prepoznaje iz teksta)."""
    for m in getattr(message, "mentions", []) or []:
        if not m.bot and m.id != message.author.id:
            return (m.display_name or m.name), m.id
    return "", None


@tree.context_menu(name="Pošalji u QC", guild=GUILD_OBJ)
async def qc_send_ctx(interaction: discord.Interaction, message: discord.Message):
    text = (message.content or "").strip()
    if message.attachments:
        text += "\n" + "\n".join(a.url for a in message.attachments)
    if len(text) < 20:
        return await interaction.response.send_message(
            "❌ Poruka je prekratka za QC report (min 20 znakova).", ephemeral=True
        )
    await interaction.response.defer(ephemeral=True)
    chatter, chatter_id = _qc_guess_chatter(message)
    created = message.created_at.astimezone(ZoneInfo("Europe/Belgrade"))

    def _save():
        conn = _db()
        if conn.execute("SELECT 1 FROM qc_sent WHERE message_id=?", (message.id,)).fetchone():
            conn.close()
            return 0
        cur = conn.execute(
            "INSERT OR IGNORE INTO qc_inbox (message_id, channel_id, chatter, chatter_id, qc, qc_id, date, text, sent_by, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                message.id, message.channel.id, chatter, chatter_id,
                message.author.display_name, message.author.id,
                created.date().isoformat(), text[:20000], interaction.user.id,
                _local_now().isoformat(),
            ),
        )
        conn.commit()
        n = cur.rowcount
        conn.close()
        return n

    added = await asyncio.to_thread(_save)
    if not added:
        return await interaction.followup.send("ℹ️ Ova poruka je već poslata u QC.", ephemeral=True)
    try:
        await message.add_reaction("📋")
    except Exception:
        pass
    who = f" • chatter: **{chatter}**" if chatter else " • chatter: AI prepoznaje iz teksta"
    await interaction.followup.send(
        f"✅ QC report sačuvan (QC: **{message.author.display_name}**, {created.strftime('%d.%m.%Y')}{who}).\n"
        "Prebacuje se u QC tabelu pri sledećoj sinhronizaciji (na svakih 12h).",
        ephemeral=True,
    )


def _qc_token_ok(request, data=None):
    tok = request.query.get("token") or (data or {}).get("token") or request.headers.get("X-Bridge-Token")
    return bool(BRIDGE_TOKEN) and tok == BRIDGE_TOKEN


async def handle_qc_inbox(request):
    """GET /qc_inbox?token=...&limit=50 → nesinhronizovani QC reporti."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 200))
    except Exception:
        limit = 50

    def _rows():
        conn = _db()
        rows = conn.execute(
            "SELECT id, message_id, channel_id, chatter, chatter_id, qc, qc_id, date, text, created_at "
            "FROM qc_inbox WHERE synced=0 ORDER BY id LIMIT ?",
            (limit,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]

    items = await asyncio.to_thread(_rows)
    for it in items:
        it["message_id"] = str(it["message_id"])
        it["channel_id"] = str(it["channel_id"])
        it["chatter_id"] = str(it["chatter_id"]) if it["chatter_id"] else None
        it["qc_id"] = str(it["qc_id"]) if it["qc_id"] else None
        if GUILD_ID:
            it["jump_url"] = f"https://discord.com/channels/{GUILD_ID}/{it['channel_id']}/{it['message_id']}"
    return web.json_response({"ok": True, "items": items})


async def handle_reassigns_xlsx(request):
    """GET /reassigns_xlsx?od=DD.MM.YYYY&do=DD.MM.YYYY&status=open → .xlsx kao /exportr."""
    if not _qc_token_ok(request):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    start = parse_date_str(request.query.get("od", ""))
    end = parse_date_str(request.query.get("do", "")) or start
    if not start:
        return web.json_response({"ok": False, "error": "od fali ili nije DD.MM.YYYY"}, status=400)
    if start > end:
        start, end = end, start
    status = request.query.get("status", "open")
    pool = []
    if status in ("open", "all"):
        pool += get_reassigns(done=False)
    if status in ("done", "all"):
        pool += get_reassigns(done=True)
    selected = []
    for r in pool:
        d = parse_date_str(r.get("date"))
        if d and start <= d <= end:
            selected.append(r)
    data, rows = await asyncio.to_thread(build_reassign_xlsx, selected)
    fname = f"reassigns-{start.strftime('%d%m')}-{end.strftime('%d%m')}.xlsx"
    return web.Response(
        body=data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"', "X-Rows": str(rows)},
    )


ALLOWED_RT_ROLES = {f"team {i}" for i in range(1, 14)} | {"cover team", "graveyard", "afternoon", "main"}


async def handle_roles(request):
    """POST /roles {token, changes:[{ime, discord_id, add:[naziv role], remove:[naziv role]}]}"""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    by_name = {r.name.strip().lower(): r for r in guild.roles}
    results = []
    for ch in data.get("changes", []):
        ime = str(ch.get("ime", ""))
        try:
            member = await ensure_member(guild, int(ch.get("discord_id")))
            if not member:
                results.append({"ime": ime, "ok": False, "error": "nije na serveru"})
                continue

            def pick(names):
                out, missing = [], []
                for n in names or []:
                    key = str(n).strip().lower()
                    role = by_name.get(key)
                    if key not in ALLOWED_RT_ROLES:
                        missing.append(f"{n} (nije dozvoljena)")
                    elif role is None:
                        missing.append(f"{n} (nema role)")
                    elif not can_touch_role(guild.me, role):
                        missing.append(f"{n} (bot nema pravo)")
                    else:
                        out.append(role)
                return out, missing

            to_add, miss_a = pick(ch.get("add"))
            to_remove, miss_r = pick(ch.get("remove"))
            if to_remove:
                await member.remove_roles(*to_remove, reason="rteams: promena rasporeda")
            if to_add:
                await member.add_roles(*to_add, reason="rteams: promena rasporeda")
            miss = miss_a + miss_r
            results.append({"ime": ime, "ok": not miss, **({"error": ", ".join(miss)} if miss else {})})
        except Exception as e:
            print("[ROLES] fail:", ime, e, flush=True)
            results.append({"ime": ime, "ok": False, "error": f"{type(e).__name__}"})
    return web.json_response({"ok": True, "results": results})


async def handle_qcmove(request):
    """POST /qcmove {token, qc_categories:[id], moves:[{ime, discord_id, to_category, remove_role, add_role}]}
    Bogy /rteams: chatter promeni tim -> njegov QC kanal (kanal u nekoj QC kategoriji gde chatter ima svoju permisiju)
    ide u QC kategoriju novog tima, bez sync permisija (chatter zadrzava pristup). Ako je QC rola druga:
    nova rola dobija iste permisije koje je imala stara, stara se skida sa kanala. Kategorije se ne diraju."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    qc_cats = [guild.get_channel(int(c)) for c in data.get("qc_categories", [])]
    qc_cats = [c for c in qc_cats if isinstance(c, discord.CategoryChannel)]
    results = []
    for mv in data.get("moves", []):
        ime = str(mv.get("ime", ""))
        tk = await _qcmove_ticket(guild, mv, ime)
        try:
            uid = int(mv.get("discord_id"))
            target = guild.get_channel(int(mv.get("to_category")))
            if not isinstance(target, discord.CategoryChannel):
                results.append({"ime": ime, "ok": False, "error": "nova QC kategorija ne postoji"})
                continue
            found = [
                ch for cat in qc_cats for ch in cat.text_channels
                if any(isinstance(t, (discord.Member, discord.User, discord.Object)) and t.id == uid for t in ch.overwrites)
            ]
            if not found:
                results.append({"ime": ime, "ok": False, "error": "nema QC kanal (nijedan kanal u QC kategorijama sa njegovom permisijom)"})
                continue
            if len(found) > 1:
                results.append({"ime": ime, "ok": False, "error": "vise QC kanala: " + ", ".join("#" + c.name for c in found)})
                continue
            ch = found[0]
            if ch.category_id != target.id:
                await ch.edit(category=target, sync_permissions=False, reason=f"rteams: {ime} promenio tim")
            old_role = guild.get_role(int(mv.get("remove_role")))
            new_role = guild.get_role(int(mv.get("add_role")))
            if not new_role:
                results.append({"ime": ime, "ok": False, "channel": ch.name, "error": "kanal pomeren, ali nova QC rola ne postoji"})
                continue
            if not old_role or old_role.id != new_role.id:
                ow = ch.overwrites_for(old_role) if old_role else discord.PermissionOverwrite()
                if ow.is_empty():
                    ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                     attach_files=True, embed_links=True)
                await ch.set_permissions(new_role, overwrite=ow, reason=f"rteams: QC za {ime}")
                if old_role and old_role in ch.overwrites:
                    await ch.set_permissions(old_role, overwrite=None, reason=f"rteams: QC za {ime}")
            results.append({"ime": ime, "ok": True, "channel": ch.name})
        except discord.Forbidden:
            results.append({"ime": ime, "ok": False, "error": "bot nema pravo (Manage Channels / Manage Roles na kanalu)"})
        except Exception as e:
            print("[QCMOVE] fail:", ime, e, flush=True)
            results.append({"ime": ime, "ok": False, "error": f"{type(e).__name__}"})
        finally:
            if results and results[-1].get("ime") == ime:
                results[-1].update(tk)
    return web.json_response({"ok": True, "results": results})


async def handle_qcteam(request):
    """POST /qcteam {token, changes:[{team, category, remove_role, add_role}]}
    Bogy /qc roster: druga QC osoba preuzima tim -> nova QC rola dobija pristup QC kategoriji tima i SVIM kanalima
    u njoj (iste permisije koje je imala stara rola; ako stara nije imala nista: view/send/history/attach/embed),
    stara QC rola se skida sa kategorije i tih kanala. Druge kategorije i permisije chattera se ne diraju."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    results = []
    for chg in data.get("changes", []):
        team = str(chg.get("team", ""))
        try:
            cat = guild.get_channel(int(chg.get("category")))
            if not isinstance(cat, discord.CategoryChannel):
                results.append({"team": team, "ok": False, "error": "QC kategorija ne postoji"})
                continue
            new_role = guild.get_role(int(chg.get("add_role")))
            old_role = guild.get_role(int(chg["remove_role"])) if chg.get("remove_role") else None
            if not new_role:
                results.append({"team": team, "ok": False, "error": "nova QC rola ne postoji"})
                continue
            reason = f"qc roster: {team} -> {new_role.name}"
            failed, done = [], 0
            for ch in [cat, *cat.channels]:
                try:
                    ow = ch.overwrites_for(old_role) if old_role else discord.PermissionOverwrite()
                    if ow.is_empty():
                        ow = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                                         attach_files=True, embed_links=True)
                    await ch.set_permissions(new_role, overwrite=ow, reason=reason)
                    if old_role and old_role.id != new_role.id and old_role in ch.overwrites:
                        await ch.set_permissions(old_role, overwrite=None, reason=reason)
                    if ch is not cat:
                        done += 1
                except discord.Forbidden:
                    failed.append("#" + ch.name)
            res = {"team": team, "ok": not failed, "channels": done}
            if failed:
                res["error"] = "bot nema pravo (Manage Roles) na: " + ", ".join(failed[:10])
            results.append(res)
        except Exception as e:
            print("[QCTEAM] fail:", team, e, flush=True)
            results.append({"team": team, "ok": False, "error": f"{type(e).__name__}"})
    return web.json_response({"ok": True, "results": results})


async def _qcmove_ticket(guild, mv, ime):
    """Tiket kanal chattera (ticket-*/tiket-* gde chatter ima svoju permisiju) -> tiket kategorija novog tima.
    Permisije se NE diraju (bez sync). Bez ticket_to_category -> nista (prazan dict)."""
    cid = mv.get("ticket_to_category")
    if not cid:
        return {}
    try:
        uid = int(mv.get("discord_id"))
        target = guild.get_channel(int(cid))
        if not isinstance(target, discord.CategoryChannel):
            return {"ticket_ok": False, "ticket_error": "tiket kategorija ne postoji"}
        found = [
            ch for ch in guild.text_channels
            if ch.name.lower().startswith(("ticket-", "tiket-"))
            and any(t.id == uid for t in ch.overwrites if not isinstance(t, discord.Role))
        ]
        if not found:
            return {"ticket_ok": False, "ticket_error": "nema tiket kanal"}
        if len(found) > 1:
            return {"ticket_ok": False, "ticket_error": "vise tiket kanala: " + ", ".join("#" + c.name for c in found)}
        ch = found[0]
        if ch.category_id != target.id:
            await ch.edit(category=target, sync_permissions=False, reason=f"rteams: {ime} promenio tim")
        return {"ticket_ok": True, "ticket_channel": ch.name}
    except discord.Forbidden:
        return {"ticket_ok": False, "ticket_error": "bot nema pravo (Manage Channels)"}
    except Exception as e:
        print("[QCMOVE] ticket fail:", ime, e, flush=True)
        return {"ticket_ok": False, "ticket_error": f"{type(e).__name__}"}


async def _qcleave_ticket(guild, uid, ime):
    """Bogy 2026-12-05: tiket chattera koji je otisao se ZATVARA kao /close: transcript (.txt) u transcript kanal,
    pa se tiket brise. Ako transcript ne uspe tiket se NE brise."""
    try:
        found = [
            ch for ch in guild.text_channels
            if ch.name.lower().startswith(("ticket-", "tiket-"))
            and any(t.id == uid for t in ch.overwrites if not isinstance(t, discord.Role))
        ]
        if not found:
            return {"ticket_ok": False, "ticket_error": "nema tiket kanal"}
        if len(found) > 1:
            return {"ticket_ok": False, "ticket_error": "vise tiket kanala: " + ", ".join("#" + c.name for c in found)}
        ch = found[0]
        transcript_cat = guild.get_channel(TRANSCRIPT_CATEGORY_ID)
        target = None
        try:
            if not transcript_cat:
                raise RuntimeError("nema transcript kategorije")
            messages = [msg async for msg in ch.history(limit=None, oldest_first=True)]
            lines = [
                f"Transcript ticketa: {ch.name}",
                f"Zatvoreno automatski: chatter otisao ({ime})",
                f"Vreme zatvaranja (UTC): {discord.utils.utcnow().strftime('%d.%m.%Y %H:%M')}",
                "=" * 60, "",
            ]
            for msg in messages:
                lines.append(f"[{msg.created_at.strftime('%d.%m.%Y %H:%M')}] {msg.author.display_name}: {msg.content}")
                for e in msg.embeds:
                    if e.title or e.description:
                        lines.append(f"   [embed] {e.title or ''} {e.description or ''}".rstrip())
                if msg.attachments:
                    lines.append(f"   Prilozi: {', '.join(a.url for a in msg.attachments)}")
            target = await transcript_cat.create_text_channel(name=f"transcript-{ch.name.split('-', 1)[1]}"[:95])
            await target.send(
                f"📄 **Transcript:** {ch.name} · chatter otisao ({ime}) · {len(messages)} poruka",
                file=discord.File(io.BytesIO(chr(10).join(lines).encode("utf-8")), filename=f"transcript-{ch.name}.txt"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as e:
            print(f"[QCLEAVE] transcript fail za {ime}: {e}", flush=True)
            target = None
        if target is None:
            # transcript nije sacuvan -> tiket se NE brise (isto kao /close)
            return {"ticket_ok": False, "ticket_channel": ch.name, "ticket_error": "transcript nije uspeo, tiket NIJE obrisan"}
        name = ch.name
        await ch.delete(reason=f"chatter otisao: {ime} (transcript sacuvan)")
        return {"ticket_ok": True, "ticket_closed": True, "ticket_channel": name, "transcript_channel": target.name}
    except discord.Forbidden:
        return {"ticket_ok": False, "ticket_error": "bot nema pravo (Manage Channels)"}
    except Exception as e:
        print("[QCLEAVE] ticket fail:", ime, e, flush=True)
        return {"ticket_ok": False, "ticket_error": f"{type(e).__name__}"}


async def handle_qcleave(request):
    """POST /qcleave {token, qc_categories:[id], ticket_category, kick, people:[{ime, discord_id}]}
    kick=true -> posle kanala chatter se izbacuje sa servera (kick, ne ban).
    Bogy: chatter je otisao (izbacen iz rasporeda + "Da, ugasi") -> njegov QC kanal (kanal u QC kategoriji gde chatter
    ima svoju permisiju) se BRISE, a tiket kanal (ticket-*/tiket-* sa njegovom permisijom) ide u ticket_category,
    bez sync permisija. QC kanal se brise samo kad je nadjen tacno jedan."""
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400)
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return web.json_response({"ok": False, "error": "guild not found"}, status=500)

    qc_cats = [guild.get_channel(int(c)) for c in data.get("qc_categories", [])]
    qc_cats = [c for c in qc_cats if isinstance(c, discord.CategoryChannel)]
    results = []
    for p in data.get("people", []):
        ime = str(p.get("ime", ""))
        res = {"ime": ime}
        # tiket: zatvara se kao /close (transcript pa brisanje), vidi _qcleave_ticket
        try:
            res.update(await _qcleave_ticket(guild, int(p.get("discord_id")), ime))
        except Exception as e:
            res.update({"ticket_ok": False, "ticket_error": f"{type(e).__name__}"})
        try:
            uid = int(p.get("discord_id"))
            found = [
                ch for cat in qc_cats for ch in cat.text_channels
                if any(isinstance(t, (discord.Member, discord.User, discord.Object)) and t.id == uid for t in ch.overwrites)
            ]
            if not found:
                res.update({"ok": False, "error": "nema QC kanal"})
            elif len(found) > 1:
                res.update({"ok": False, "error": "vise QC kanala (nista nije obrisano): " + ", ".join("#" + c.name for c in found)})
            else:
                name = found[0].name
                await found[0].delete(reason=f"chatter otisao: {ime}")
                res.update({"ok": True, "channel": name})
        except discord.Forbidden:
            res.update({"ok": False, "error": "bot nema pravo (Manage Channels)"})
        except Exception as e:
            print("[QCLEAVE] fail:", ime, e, flush=True)
            res.update({"ok": False, "error": f"{type(e).__name__}"})
        # Bogy: chatter koji je otisao se izbacuje sa servera (posle kanala, da bi se kanali nasli po njegovoj permisiji)
        if data.get("kick"):
            try:
                member = await ensure_member(guild, int(p.get("discord_id")))
                if not member:
                    res.update({"kick_ok": True, "kick_note": "nije na serveru"})
                else:
                    await member.kick(reason=f"chatter otisao: {ime}")
                    res.update({"kick_ok": True})
            except discord.Forbidden:
                res.update({"kick_ok": False, "kick_error": "bot nema pravo (Kick Members) ili osoba ima visu rolu"})
            except Exception as e:
                print("[QCLEAVE] kick fail:", ime, e, flush=True)
                res.update({"kick_ok": False, "kick_error": f"{type(e).__name__}"})
        results.append(res)
    return web.json_response({"ok": True, "results": results})


async def handle_qc_ack(request):
    """POST /qc_inbox/ack {token, ids:[...]} → prebačeni reporti se brišu (ID poruke se pamti da se ne pošalje ponovo)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    if not _qc_token_ok(request, data):
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    ids = [int(i) for i in (data.get("ids") or []) if str(i).isdigit()]
    if not ids:
        return web.json_response({"ok": False, "error": "no ids"}, status=400)

    def _ack():
        conn = _db()
        marks = ",".join("?" * len(ids))
        now = _local_now().isoformat()
        for r in conn.execute(f"SELECT message_id FROM qc_inbox WHERE id IN ({marks})", ids).fetchall():
            conn.execute("INSERT OR IGNORE INTO qc_sent (message_id, sent_at) VALUES (?, ?)", (r["message_id"], now))
        cur = conn.execute(f"DELETE FROM qc_inbox WHERE id IN ({marks})", ids)
        conn.commit()
        n = cur.rowcount
        conn.close()
        return n

    n = await asyncio.to_thread(_ack)
    return web.json_response({"ok": True, "acked": n})


_qc_db_init()


# ========== /reqfeature → Notion "Feature requests" ==========
FEATURE_PARENT_PAGE_ID = os.getenv("FEATURE_PARENT_PAGE_ID", "3f6476bd-965e-8095-a4be-e5096f708abb")
FEATURE_DB_TITLE = "Feature requests"
FEATURE_TEAMS = [f"t{i}" for i in range(1, 12)] + ["ct"]
FEATURE_STATUSES = ["Request queue", "Requested"]
FEATURE_DEFAULT_STATUS = "Request queue"
_feature_schema_ok = False


def _feat_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }


def _feat_find_existing_db():
    """Traži već napravljenu bazu u parent stranici (da se ne pravi duplikat)."""
    cursor = None
    while True:
        url = f"https://api.notion.com/v1/blocks/{FEATURE_PARENT_PAGE_ID}/children?page_size=100"
        if cursor:
            url += f"&start_cursor={cursor}"
        r = requests.get(url, headers=_feat_headers(), timeout=30)
        r.raise_for_status()
        data = r.json()
        for b in data.get("results", []):
            if b.get("type") == "child_database" and (b.get("child_database") or {}).get("title") == FEATURE_DB_TITLE:
                return b["id"]
        if data.get("has_more") and data.get("next_cursor"):
            cursor = data["next_cursor"]
        else:
            return None


def ensure_feature_db():
    """Vrati ID Notion baze; napravi je ako ne postoji. Vraća (db_id, greška)."""
    if not NOTION_TOKEN:
        return None, "NOTION_TOKEN nije podešen."
    db_id = get_state("feature_db_id")
    if db_id:
        _feature_migrate_schema(db_id)
        return db_id, None
    try:
        db_id = _feat_find_existing_db()
        if not db_id:
            payload = {
                "parent": {"type": "page_id", "page_id": FEATURE_PARENT_PAGE_ID},
                "title": [{"type": "text", "text": {"content": FEATURE_DB_TITLE}}],
                "properties": {
                    "Feature": {"title": {}},
                    "Opis": {"rich_text": {}},
                    "Chatter": {"rich_text": {}},
                    "Team": {"select": {"options": [{"name": t} for t in FEATURE_TEAMS]}},
                    "Datum": {"date": {}},
                    "Status": {"select": {"options": [{"name": s} for s in FEATURE_STATUSES]}},
                    "Slika": {"files": {}},
                },
            }
            r = requests.post("https://api.notion.com/v1/databases", headers=_feat_headers(), json=payload, timeout=30)
            if r.status_code >= 400:
                return None, f"Notion {r.status_code}: {r.text[:300]}"
            db_id = r.json()["id"]
            print(f"[FEATURE] napravljena Notion baza {db_id}", flush=True)
    except Exception as e:
        return None, f"Notion greška: {e}"
    set_state("feature_db_id", db_id)
    _feature_migrate_schema(db_id)
    return db_id, None


def _feature_migrate_schema(db_id):
    """Jednom po startu: Status opcije Request queue/Requested, ukloni staru kolonu Discord ID."""
    global _feature_schema_ok
    if _feature_schema_ok:
        return
    for props in (
        {"Discord ID": None},
        {"Slika": {"files": {}}},
        {"Status": {"select": {"options": [{"name": s} for s in FEATURE_STATUSES]}}},
    ):
        try:
            r = requests.patch(
                f"https://api.notion.com/v1/databases/{db_id}",
                headers=_feat_headers(), json={"properties": props}, timeout=30,
            )
            if r.status_code >= 400:
                print(f"[FEATURE] schema update ({list(props)[0]}): {r.status_code} {r.text[:200]}", flush=True)
        except Exception as e:
            print(f"[FEATURE] schema update fail: {e}", flush=True)
    _feature_schema_ok = True


_FEAT_STOP = {"the", "and", "for", "that", "with", "this", "kad", "kada", "koji", "koja", "koje",
              "bude", "biti", "neka", "moze", "mozes", "treba", "bi", "da", "se", "na", "za", "od",
              "je", "su", "sto", "kako", "ili", "ali", "ako", "jos", "vise", "nam", "mi", "nas"}


def _feat_words(text):
    import unicodedata
    t = unicodedata.normalize("NFKD", (text or "").lower())
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).replace("đ", "dj")
    return {w for w in re.findall(r"[a-z0-9]+", t) if len(w) >= 3 and w not in _FEAT_STOP}


def _feat_similar(a, b):
    import difflib
    wa, wb = _feat_words(a), _feat_words(b)
    if not wa or not wb:
        return 0.0
    jac = len(wa & wb) / len(wa | wb)
    cover = len(wa & wb) / min(len(wa), len(wb))
    ratio = difflib.SequenceMatcher(None, " ".join(sorted(wa)), " ".join(sorted(wb))).ratio()
    return max(jac, ratio * 0.9, cover * 0.85 if min(len(wa), len(wb)) >= 3 else 0)


def find_requested_feature(db_id, text, threshold=0.6):
    """Vrati naslov već 'Requested' feature-a koji liči na novi predlog, ili None."""
    payload = {"page_size": 100, "filter": {"property": "Status", "select": {"equals": "Requested"}}}
    best, best_score = None, 0.0
    while True:
        r = requests.post(f"https://api.notion.com/v1/databases/{db_id}/query",
                          headers=_feat_headers(), json=payload, timeout=30)
        if r.status_code >= 400:
            return None
        data = r.json()
        for page in data.get("results", []):
            props = page.get("properties", {})
            title = "".join(t.get("plain_text", "") for t in props.get("Feature", {}).get("title", []))
            opis = "".join(t.get("plain_text", "") for t in props.get("Opis", {}).get("rich_text", []))
            score = max(_feat_similar(text, opis or title), _feat_similar(text, title))
            if score > best_score:
                best, best_score = (title or opis[:80]), score
        if data.get("has_more") and data.get("next_cursor"):
            payload["start_cursor"] = data["next_cursor"]
        else:
            break
    return best if best_score >= threshold else None


FEATURE_MAX_IMAGE = 5 * 1024 * 1024


def _feat_upload_image(data, filename, content_type):
    """Notion File Upload API (single part, ≤5MB). Vraća file_upload id ili None."""
    try:
        r = requests.post(
            "https://api.notion.com/v1/file_uploads",
            headers=_feat_headers(),
            json={"filename": filename, "content_type": content_type},
            timeout=30,
        )
        if r.status_code >= 400:
            print(f"[FEATURE] file_upload create: {r.status_code} {r.text[:200]}", flush=True)
            return None
        up_id = r.json()["id"]
        h = {"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": "2022-06-28"}
        r = requests.post(
            f"https://api.notion.com/v1/file_uploads/{up_id}/send",
            headers=h,
            files={"file": (filename, data, content_type)},
            timeout=60,
        )
        if r.status_code >= 400:
            print(f"[FEATURE] file_upload send: {r.status_code} {r.text[:200]}", flush=True)
            return None
        return up_id
    except Exception as e:
        print(f"[FEATURE] file_upload fail: {e}", flush=True)
        return None


FEATURE_SHEET_URL = os.getenv(
    "FEATURE_SHEET_URL",
    "https://script.google.com/macros/s/AKfycby7wttog07dXZ6zsszYvt3Fq_oCT5SXM3X76vX6ln8pgQGZn-g8yV2lTm-CUBIXw24G-A/exec",
)
FEATURE_SHEET_SECRET = os.getenv("FEATURE_SHEET_SECRET", "ACkpXmZNkUEJcNLPtsYWSqI5FebPhRHC")


def _feat_send_sheet(chatter, team, text, image=None):
    """Best-effort kopija u Google Sheet (tab po danu, slika u Drive). Greška ne blokira Notion."""
    if not FEATURE_SHEET_URL:
        return
    import base64
    payload = {
        "secret": FEATURE_SHEET_SECRET,
        "chatter": chatter,
        "team": team,
        "feature": text,
        "status": FEATURE_DEFAULT_STATUS,
    }
    if image and image[0]:
        payload["image_b64"] = base64.b64encode(image[0]).decode()
        payload["image_name"] = image[1]
        payload["image_type"] = image[2]
    try:
        r = requests.post(FEATURE_SHEET_URL, json=payload, timeout=60)
        ok = False
        try:
            ok = bool(r.json().get("ok"))
        except Exception:
            pass
        if not ok:
            print(f"[FEATURE] sheet: HTTP {r.status_code} {r.text[:200]}", flush=True)
    except Exception as e:
        print(f"[FEATURE] sheet fail: {e}", flush=True)


def create_feature_request(chatter, user_id, team, text, image=None):
    db_id, err = ensure_feature_db()
    if err:
        return False, err
    try:
        dup = find_requested_feature(db_id, text)
    except Exception as e:
        print(f"[FEATURE] dup check fail: {e}", flush=True)
        dup = None
    if dup:
        return "dup", dup
    _feat_send_sheet(chatter, team, text, image)
    title = " ".join(text.split())
    if len(title) > 80:
        title = title[:77] + "..."
    props = {
        "Feature": {"title": [{"text": {"content": title}}]},
        "Opis": {"rich_text": [{"text": {"content": text[:1900]}}]},
        "Chatter": {"rich_text": [{"text": {"content": chatter[:200]}}]},
        "Team": {"select": {"name": team}},
        "Datum": {"date": {"start": _local_now().date().isoformat()}},
        "Status": {"select": {"name": FEATURE_DEFAULT_STATUS}},
    }
    children = []
    if image:
        data, filename, ctype, url = image
        up_id = _feat_upload_image(data, filename, ctype)
        if up_id:
            props["Slika"] = {"files": [{"type": "file_upload", "file_upload": {"id": up_id}, "name": filename[:100]}]}
            children.append({"object": "block", "type": "image", "image": {"type": "file_upload", "file_upload": {"id": up_id}}})
        elif url:
            # rezerva: Discord link (može da istekne posle nekog vremena)
            props["Slika"] = {"files": [{"type": "external", "external": {"url": url}, "name": filename[:100]}]}
    body = {"parent": {"database_id": db_id}, "properties": props}
    if children:
        body["children"] = children
    try:
        r = requests.post(
            "https://api.notion.com/v1/pages",
            headers=_feat_headers(),
            json=body,
            timeout=30,
        )
    except Exception as e:
        return False, f"Notion greška: {e}"
    if r.status_code == 404:
        # baza obrisana/premeštena → zaboravi ID, sledeći put napravi novu
        set_state("feature_db_id", "")
        return False, "Notion baza nije nađena — pokušaj ponovo za minut."
    if r.status_code >= 400:
        return False, f"Notion {r.status_code}: {r.text[:300]}"
    return True, None


class FeatureModal(Modal, title="Predlog za novi feature"):
    def __init__(self, team, image=None):
        super().__init__(timeout=None)
        self.team = team
        self.image = image
        self.feature = TextInput(
            label="Šta bi voleo/la da dodamo ili promenimo?",
            style=TextStyle.paragraph,
            placeholder="Opiši ideju što jasnije (šta, zašto, kako bi pomoglo)...",
            required=True,
            min_length=10,
            max_length=1000,
        )
        self.add_item(self.feature)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        chatter = f"{interaction.user.display_name} (@{interaction.user.name})"
        img = None
        if self.image is not None:
            try:
                img = (await self.image.read(), self.image.filename, self.image.content_type or "image/png", self.image.url)
            except Exception as e:
                print(f"[FEATURE] attachment read fail: {e}", flush=True)
                img = (b"", self.image.filename, self.image.content_type or "image/png", self.image.url)
        ok, err = await asyncio.to_thread(
            create_feature_request, chatter, interaction.user.id, self.team, self.feature.value.strip(), img
        )
        if ok == "dup":
            await interaction.followup.send(
                f"ℹ️ Ovaj feature je **već zatražen**: „{err}”.\nHvala na feedbacku — već radimo na tome!",
                ephemeral=True,
            )
        elif ok:
            await interaction.followup.send("✅ Hvala! Predlog je prijavljen.", ephemeral=True)
        else:
            print(f"[FEATURE] fail: {err}", flush=True)
            await interaction.followup.send(f"❌ Predlog nije sačuvan: {err}", ephemeral=True)


@tree.command(name="reqfeature", description="Predloži novi feature / poboljšanje", guild=GUILD_OBJ)
@app_commands.describe(team="Tvoj tim", slika="Slika / screenshot (opciono, max 5MB)")
@app_commands.choices(team=[app_commands.Choice(name=t.upper(), value=t) for t in FEATURE_TEAMS])
async def reqfeature(interaction: discord.Interaction, team: str, slika: discord.Attachment = None):
    if slika is not None:
        if not (slika.content_type or "").startswith("image/"):
            return await interaction.response.send_message("❌ Prilog mora biti slika (png, jpg, gif, webp).", ephemeral=True)
        if slika.size > FEATURE_MAX_IMAGE:
            return await interaction.response.send_message("❌ Slika je veća od 5MB — smanji je pa probaj ponovo.", ephemeral=True)
    await interaction.response.send_modal(FeatureModal(team, slika))


# ========== slobodni off dani — #day-off-team-N, ponedeljak i četvrtak u 12h ==========
DAYOFF_WEEKLY_DAYS = (0, 3)  # ponedeljak, četvrtak
DAYOFF_WEEKLY_HOUR = 12
DAYOFF_WEEKLY_PING_ROLE_ID = 1410962215770656768  # tag na kraju nedeljnog podsetnika (LV chatter)
DAYOFF_CHANNEL_RE = re.compile(r"^day-?off-team-?\d+$")
SHIFT_ORDER = [("graveyard", "GRAVEYARD"), ("afternoon", "AFTERNOON"), ("main", "MAIN")]


def build_free_days_text(today):
    """Slobodni off dani po smeni: od sutra do kraja nedelje (nedelja)."""
    days_left = 6 - today.weekday()
    if days_left < 1:
        days_left = 7
    days = [today + timedelta(days=i) for i in range(1, days_left + 1)]
    first_off = today + timedelta(days=2)  # /off radi od prekosutra
    lines = [
        f"📅 **Slobodni day off dani — {days[0].strftime('%d.%m.')} – {days[-1].strftime('%d.%m.%Y')}**",
        "",
    ]
    for code, label in SHIFT_ORDER:
        taken = taken_dates_for_shift(code)
        free = [d for d in days if d not in taken]
        if free:
            parts = []
            for d in free:
                tag = f"{SR_WEEKDAYS[d.weekday()]} {d.strftime('%d.%m.')}"
                if d < first_off:
                    tag += " (samo /reqoff)"
                parts.append(tag)
            lines.append(f"**{label}:** " + ", ".join(parts))
        else:
            lines.append(f"**{label}:** nema slobodnih dana")
    lines += ["", "Rezervacija: `/off` (od prekosutra) ili `/reqoff` u tiketu (i za sutra).", "", f"<@&{DAYOFF_WEEKLY_PING_ROLE_ID}>"]
    return "\n".join(lines)


DAYOFF_WEEKLY_ENABLED = False  # zamenjeno dnevnim obaveštenjem u tikete (dayoff_daily_ticket_loop)

# ========== slobodno mesto za off SUTRA — svaki dan u 14h, u tikete članova te smene ==========
DAYOFF_DAILY_HOUR = 14
DAYOFF_DAILY_DEADLINE = {"main": "19:00", "afternoon": "21:00", "graveyard": None}  # do kada javljaju (danas)


async def _dayoff_send_shift(guild, code, label, tomorrow, manual_by=None):
    """Pošalji 'slobodno mesto za off' u tikete svih članova smene. Vraća (poslato, bez_tiketa)."""
    t_iso = tomorrow.isoformat()
    t_txt = f"{SR_WEEKDAYS[tomorrow.weekday()]} {tomorrow.strftime('%d.%m.%Y')}"
    role = guild.get_role(SHIFT_ROLES.get(code, 0))
    members = [m for m in (role.members if role else []) if not m.bot]
    dl = DAYOFF_DAILY_DEADLINE.get(code)
    today = _local_now().date()
    if tomorrow == today + timedelta(days=1):
        dl_txt = f"Javi **danas do {dl}**" if dl else "Javi **što pre**"
    else:
        dl_txt = "Javi **što pre**"
    # kada poruka ističe → bot je briše (rok danas u dl, inače na početku tog dana)
    if dl and tomorrow == today + timedelta(days=1):
        hh, mm_ = map(int, dl.split(":"))
        delete_at = datetime.combine(today, datetime.min.time()).replace(hour=hh, minute=mm_)
    else:
        delete_at = datetime.combine(tomorrow, datetime.min.time())
    sent, missing = 0, []
    for m in members:
        if any(e.get("user_id") == m.id and e.get("date") == t_iso for e in off_days):
            continue
        ch = find_ticket_channel(guild, m.id)
        if not ch:
            missing.append(m.display_name)
            continue
        try:
            sent_msg = await ch.send(
                f"🟢 {m.mention} — **{'sutra' if tomorrow == today + timedelta(days=1) else 'za'} ({t_txt}) ima slobodno mesto za off u {label} smeni.**\n"
                f"{dl_txt} — pokreni `/reqoff` ovde u tiketu i izaberi taj datum (prvi koji pošalje ima prednost).",
                allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
            )
            sent += 1
            try:
                c_ = _db()
                c_.execute("CREATE TABLE IF NOT EXISTS dayoff_msgs (channel_id INTEGER, msg_id INTEGER, delete_at TEXT)")
                c_.execute("INSERT INTO dayoff_msgs (channel_id, msg_id, delete_at) VALUES (?,?,?)",
                           (ch.id, sent_msg.id, delete_at.isoformat()))
                c_.commit()
                c_.close()
            except Exception as e:
                print(f"[DAYOFF-DAILY] save msg fail: {e}", flush=True)
        except Exception as e:
            print(f"[DAYOFF-DAILY] {ch.name} fail: {e}", flush=True)
        await asyncio.sleep(0.4)
    print(f"[DAYOFF-DAILY] {label} {t_iso}{' (ručno: ' + str(manual_by) + ')' if manual_by else ''}: poslato {sent}, bez tiketa {missing}", flush=True)
    return sent, missing


@tasks.loop(minutes=1)
async def dayoff_daily_ticket_loop():
    now = _local_now()
    if now.hour != DAYOFF_DAILY_HOUR:
        return
    key = f"dayoff_daily_{now.date().isoformat()}"
    if get_state(key):
        return
    set_state(key, "1")
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return
    tomorrow = now.date() + timedelta(days=1)
    for code, label in SHIFT_ORDER:
        if get_state(f"dayoff_manual_{code}_{tomorrow.isoformat()}"):
            print(f"[DAYOFF-DAILY] {label} {tomorrow} — već poslato ručno (/offnotify), preskačem", flush=True)
            continue
        if tomorrow in taken_dates_for_shift(code):
            print(f"[DAYOFF-DAILY] {label} {tomorrow} zauzeto — ne šaljem", flush=True)
            continue
        await _dayoff_send_shift(guild, code, label, tomorrow)


@tree.command(name="offnotify", description="Manager: odmah pošalji 'slobodno mesto za off' u tikete jedne smene", guild=GUILD_OBJ)
@app_commands.describe(smena="Kojoj smeni šalješ", datum="Za koji dan (prazno = sutra)")
@app_commands.choices(smena=[
    app_commands.Choice(name="GRAVEYARD", value="graveyard"),
    app_commands.Choice(name="AFTERNOON", value="afternoon"),
    app_commands.Choice(name="MAIN", value="main"),
])
@app_commands.autocomplete(datum=shiftchange_date_autocomplete)
@need_off_manager()
async def offnotify(interaction: discord.Interaction, smena: app_commands.Choice[str], datum: str = ""):
    d = parse_date_str(datum) if (datum or "").strip() else (_local_now().date() + timedelta(days=1))
    if not d:
        return await interaction.response.send_message("❌ Izaberi datum iz liste.", ephemeral=True)
    await interaction.response.defer(ephemeral=True, thinking=True)
    code, label = smena.value, smena.name
    set_state(f"dayoff_manual_{code}_{d.isoformat()}", str(interaction.user.id))  # automatska u 14h se preskače
    warn = " ⚠️ (taj dan je već pun po pravilu — poslato svejedno)" if d in taken_dates_for_shift(code) else ""
    sent, missing = await _dayoff_send_shift(interaction.guild, code, label, d, manual_by=interaction.user.display_name)
    await interaction.followup.send(
        f"✅ Poslato u {sent} tiketa ({label}, {d.strftime('%d.%m.%Y')}){warn}. Automatska poruka u 14h za taj dan i smenu se neće slati."
        + (f"\nBez tiketa: {', '.join(missing)}" if missing else ""),
        ephemeral=True,
    )


@tasks.loop(minutes=1)
async def dayoff_msg_cleanup_loop():
    """Briše poruke 'slobodno mesto za off' kad prođe rok (npr. 21:00 za after)."""
    now = _local_now().replace(tzinfo=None)
    conn = _db()
    conn.execute("CREATE TABLE IF NOT EXISTS dayoff_msgs (channel_id INTEGER, msg_id INTEGER, delete_at TEXT)")
    rows = conn.execute("SELECT rowid, channel_id, msg_id FROM dayoff_msgs WHERE delete_at<=?", (now.isoformat(),)).fetchall()
    conn.close()
    for r in rows:
        try:
            ch = bot.get_channel(int(r["channel_id"]))
            if ch:
                await ch.get_partial_message(int(r["msg_id"])).delete()
        except Exception:
            pass
        c_ = _db()
        c_.execute("DELETE FROM dayoff_msgs WHERE rowid=?", (r["rowid"],))
        c_.commit()
        c_.close()
        await asyncio.sleep(0.3)


@dayoff_msg_cleanup_loop.before_loop
async def _before_dayoff_cleanup():
    await bot.wait_until_ready()


@dayoff_daily_ticket_loop.before_loop
async def _before_dayoff_daily():
    await bot.wait_until_ready()


@tasks.loop(minutes=1)
async def dayoff_weekly_loop():
    now = _local_now()
    if not DAYOFF_WEEKLY_ENABLED:
        return
    if now.weekday() not in DAYOFF_WEEKLY_DAYS or now.hour != DAYOFF_WEEKLY_HOUR:
        return
    key = f"dayoff_weekly_{now.date().isoformat()}"
    if get_state(key):
        return
    set_state(key, "1")
    guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
    if not guild:
        return
    text = build_free_days_text(now.date())
    sent = 0
    for ch in guild.text_channels:
        if DAYOFF_CHANNEL_RE.match(ch.name.lower()):
            try:
                await ch.send(text, allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False))
                sent += 1
            except Exception as e:
                print(f"[DAYOFF-WEEKLY] {ch.name} fail: {e}", flush=True)
    print(f"[DAYOFF-WEEKLY] poslato u {sent} kanala", flush=True)


@dayoff_weekly_loop.before_loop
async def _before_dayoff_weekly():
    await bot.wait_until_ready()


CHELP_TEXT = (
    "📖 **LV HANDLER — chatter komande**\n\n"
    "⏱ **CLOCK IN / OUT** (Telegram)\n"
    "`!ci` — clock in za smenu\n"
    "`!co` — clock out; odrađeno vreme se dodaje na ukupno\n"
    "`!username <ime>` — ime koje bot prikazuje za tebe\n"
    "`!team t1 … t13 / ct` — postavi svoj tim\n"
    "`!check ime1, ime2, ...` — ko je od navedenih clockinovan\n\n"
    "👩 **MODELI** (Telegram)\n"
    "`!info <model>` — info o modelu iz Notiona (notes, calls, customs, traffic, MM, jezik)\n"
    "`!custom` — kompletna pravila i format za custom request\n"
    "`!issue` — prazna forma za AI chatbot issue (kopiraj, popuni, pošalji)\n\n"
    "💬 **DISCORD KOMANDE**\n"
    "`/off` — rezerviši slobodan dan (izaberi datum iz menija)\n"
    "`/reqoff` — upit za day off i kad je dan zauzet (samo u tiketu, menadžer odobrava)\n"
    "`/reqcover` — upit za cover do 4h za kašnjenje ili raniji odlazak (samo u tiketu, menadžer odobrava)\n"
    "`/multioff` — više uzastopnih off dana; ako je neki zauzet, šalješ zahtev menadžeru\n"
    "`/shiftchange` — zamena smene sa kolegom za jedan dan (samo u tiketu, menadžer odobrava)\n"
    "`/shiftswap` — promena SVOJE smene za jedan dan, bez kolege (samo u tiketu, odobrava supervisor/manager)\n"
    "`/reassign` — samo za zaostale reassignove iz novembra (za nove datume više ne radi)\n"
    "`/tipreassign` — prijava reassign TIPA, isto kao /reassign (samo u reassign kanalima)\n"
    "`/farm` — forma za farm unos\n"
    "`/test` — pokreće test (45 min, radi se odmah)\n"
    "`/chelp` — ova lista (Telegram: `!chelp`)"
)


@tree.command(name="chelp", description="Lista svih chatter komandi (isto kao !chelp na Telegramu)", guild=GUILD_OBJ)
async def chelp_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(CHELP_TEXT, ephemeral=True)


# ---------- on_ready ----------
@bot.event
async def on_ready():
    try:
        if GUILD_OBJ:
            cmds = await tree.sync(guild=GUILD_OBJ)
            print(f"synced {len(cmds)} slash komandi na server {GUILD_ID}")
        else:
            cmds = await tree.sync()
            print(f"synced {len(cmds)} globalnih slash komandi")
        print(f"✅ logged in as {bot.user}")
        if not off_day_reminder_loop.is_running():
            off_day_reminder_loop.start()
            print("✅ Off day reminder task pokrenut")
        if not farm_reminder_loop.is_running():
            farm_reminder_loop.start()
            print("✅ Farm reminder task pokrenut")
        if not off_confirm_reminder_loop.is_running():
            off_confirm_reminder_loop.start()
            print("✅ Off confirm reminder task pokrenut")
        if not cover_reminder_loop.is_running():
            cover_reminder_loop.start()
            print("✅ Cover reminder task pokrenut")
        if not test_timer_loop.is_running():
            test_timer_loop.start()
        if not dayoff_weekly_loop.is_running():
            dayoff_weekly_loop.start()
        if not dayoff_daily_ticket_loop.is_running():
            dayoff_daily_ticket_loop.start()
        if not dayoff_msg_cleanup_loop.is_running():
            dayoff_msg_cleanup_loop.start()
        if not vuk_away_loop.is_running():
            vuk_away_loop.start()
        if not cover_ask_loop.is_running():
            cover_ask_loop.start()
        if not qc_compliance_loop.is_running():
            qc_compliance_loop.start()
            print("✅ Test timer task pokrenut")
        guild = bot.get_guild(int(GUILD_ID)) if GUILD_ID else None
        if guild:
            await seed_off_days(guild)
        load_reassign_msg_ids()
    except Exception as e:
        print("sync fail:", e)


# ---------- global error logging ----------
@bot.event
async def on_error(event_method, *args, **kwargs):
    import traceback
    print(f"[ERROR] event={event_method}")
    traceback.print_exc()


@tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    import traceback
    print(f"[ERROR] command={interaction.command.name if interaction.command else '?'}")
    traceback.print_exc()


# ---------- RUN ----------
async def _setup_hook():
    # bridge (HTTP port) se diže PRE Discord logina, da Render odmah vidi port
    # i da /as i /announcement vrate jasnu grešku (503) umesto 502 dok bot nije spreman
    await start_bridge_server()
    # persistentna dugmad za /test (rade i posle restarta)
    bot.add_view(TestDoneView())
    bot.add_view(TestReviewView())
    bot.add_view(ReqDecisionView())
    bot.add_view(VukAwayView())
    bot.add_view(CoverAskView())
    bot.add_view(ShiftPickView())
    bot.add_view(TeamPickView())
    bot.add_view(TicketAnswerFullView())

bot.setup_hook = _setup_hook
bot.run(TOKEN)
