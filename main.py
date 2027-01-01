import os
import sqlite3
import asyncio
import base64
import urllib.parse
from datetime import datetime, timezone
from dotenv import load_dotenv

import aiohttp
import pyotp
import discord
from discord import app_commands
from discord.ext import tasks

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
VRCHAT_USERNAME = os.getenv("VRCHAT_USERNAME")
VRCHAT_PASSWORD = os.getenv("VRCHAT_PASSWORD")
VRCHAT_TOTP_SECRET = os.getenv("VRCHAT_TOTP_SECRET")
BOT_NAME = os.getenv("BOT_NAME", "Chen's Sword")
DB_FILE = os.getenv("DB_FILE", "chens_sword.db")

def _load_vrchat_groups():
    """Configured VRChat groups: VRCHAT_GROUP_ID (+_NAME), VRCHAT_GROUP_ID_2/3 (+_NAME_2/3)."""
    groups = []
    gid = os.getenv("VRCHAT_GROUP_ID")
    if gid:
        groups.append({"id": gid, "name": os.getenv("VRCHAT_GROUP_NAME", "Angel Hoppous")})
    for i in (2, 3):
        gid = os.getenv(f"VRCHAT_GROUP_ID_{i}")
        if gid:
            groups.append({"id": gid, "name": os.getenv(f"VRCHAT_GROUP_NAME_{i}", f"VRChat Group {i}")})
    return groups

VRCHAT_GROUPS = _load_vrchat_groups()
VRCHAT_GROUP_ID = VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else None  # primary group (bans, legacy refs)
VRCHAT_AUTH_COOKIE = os.getenv("VRCHAT_AUTH_COOKIE")
VRCHAT_TFA_COOKIE = os.getenv("VRCHAT_TFA_COOKIE")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")

# FORCE_SYNC_COMMANDS: Set to True ONLY when you add new commands or alter descriptions.
# Leave as False during normal reboots to prevent Discord API rate-limiting blocks.
FORCE_SYNC_COMMANDS = True

# ----------------- SQL DATABASE MANAGEMENT -----------------
def init_db():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 1. Server settings table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS server_settings (
            guild_id TEXT PRIMARY KEY,
            notification_channel_id TEXT
        )
    ''')
    
    # 2. Member ledger table
    # If a legacy VRChat-sync members table exists (vrc_user_id schema), preserve it aside
    existing_tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "members" in existing_tables:
        member_cols = {row[1] for row in cursor.execute("PRAGMA table_info(members)")}
        if "vrc_user_id" in member_cols:
            cursor.execute("ALTER TABLE members RENAME TO members_vrc_legacy")
            print("Legacy VRChat members table preserved as 'members_vrc_legacy'.")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS members (
            discord_id TEXT PRIMARY KEY,
            username TEXT,
            display_name TEXT,
            top_role TEXT,
            status TEXT,
            last_synced TEXT
        )
    ''')
    
    # 3. NEW: Server analytics timeline logs
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS server_analytics (
            timestamp TEXT PRIMARY KEY,
            guild_id TEXT,
            total_members INTEGER,
            online_count INTEGER,
            voice_count INTEGER
        )
    ''')
    
    # 4. Authorized users roster
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS authorized_users (
            user_id TEXT PRIMARY KEY,
            added_at TEXT
        )
    ''')
    
    # 5. Runtime feature toggles
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bot_settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO bot_settings (key, value) VALUES ('background_sync', 'true')
    ''')
    
    # 6. Cross-server announcement relay webhooks (one per source guild)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS announcement_relays (
            guild_id TEXT PRIMARY KEY,
            webhook_url TEXT
        )
    ''')
    
    # 7. VRChat group roster history (multi-group: keyed by group_id + user_id)
    vrc_tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "vrc_members" in vrc_tables:
        vrc_existing_cols = {row[1] for row in cursor.execute("PRAGMA table_info(vrc_members)")}
        if "group_id" not in vrc_existing_cols:
            # Pre-multi-group schema (user_id PRIMARY KEY) — preserve rows under the primary group
            cursor.execute("ALTER TABLE vrc_members RENAME TO vrc_members_pre_group")
            vrc_tables.discard("vrc_members")
            vrc_tables.add("vrc_members_pre_group")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vrc_members (
            group_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            display_name TEXT,
            status TEXT,
            first_seen TEXT,
            last_synced TEXT,
            is_member INTEGER DEFAULT 1,
            vrc_joined_at TEXT,
            last_post_read_at TEXT,
            subscribed_announcements INTEGER DEFAULT 0,
            subscribed_events INTEGER DEFAULT 0,
            PRIMARY KEY (group_id, user_id)
        )
    ''')
    if "vrc_members_pre_group" in vrc_tables:
        primary_gid = VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else ""
        cursor.execute('''
            INSERT INTO vrc_members (group_id, user_id, display_name, status, first_seen, last_synced,
                                     is_member, vrc_joined_at, last_post_read_at,
                                     subscribed_announcements, subscribed_events)
            SELECT ?, user_id, display_name, status, first_seen, last_synced, is_member,
                   vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events
            FROM vrc_members_pre_group
        ''', (primary_gid,))
        cursor.execute("DROP TABLE vrc_members_pre_group")
    # 8. Moderation ban ledger (Discord + VRChat, timed bans)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id TEXT,
            discord_name TEXT,
            vrc_user_id TEXT,
            vrc_name TEXT,
            reason TEXT,
            banned_by TEXT,
            banned_at INTEGER,
            expires_at INTEGER,
            active INTEGER DEFAULT 1
        )
    ''')
    # 9. Pending manual-review ban requests
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS pending_bans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id TEXT,
            discord_name TEXT,
            infraction_codes TEXT,
            reason TEXT,
            duration_key TEXT,
            duration_label TEXT,
            points INTEGER,
            reasoning TEXT,
            requested_by TEXT,
            created_at TEXT,
            status TEXT DEFAULT 'pending'
        )
    ''')
    # 10. Warnings ledger (context for ban reviews)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            discord_id TEXT,
            discord_name TEXT,
            infraction_codes TEXT,
            reason TEXT,
            issued_by TEXT,
            created_at TEXT
        )
    ''')
    # Migrate older vrc_members tables missing engagement columns
    vrc_cols = {row[1] for row in cursor.execute("PRAGMA table_info(vrc_members)")}
    for col, col_type in [
        ("vrc_joined_at", "TEXT"),
        ("last_post_read_at", "TEXT"),
        ("subscribed_announcements", "INTEGER DEFAULT 0"),
        ("subscribed_events", "INTEGER DEFAULT 0"),
    ]:
        if col not in vrc_cols:
            cursor.execute(f"ALTER TABLE vrc_members ADD COLUMN {col} {col_type}")
    conn.commit()
    conn.close()
    print("Database tables checked/initialized successfully.")

def set_notification_channel(guild_id: int, channel_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO server_settings (guild_id, notification_channel_id)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET notification_channel_id = excluded.notification_channel_id
    ''', (str(guild_id), str(channel_id)))
    conn.commit()
    conn.close()

def get_notification_channel(guild_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT notification_channel_id FROM server_settings WHERE guild_id = ?', (str(guild_id),))
    row = cursor.fetchone()
    conn.close()
    return int(row[0]) if row else None

def sync_discord_member_to_db(discord_id: str, username: str, display_name: str, top_role: str, status: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO members (discord_id, username, display_name, top_role, status, last_synced)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(discord_id) DO UPDATE SET 
            username = excluded.username,
            display_name = excluded.display_name,
            top_role = excluded.top_role,
            status = excluded.status,
            last_synced = excluded.last_synced
    ''', (discord_id, username, display_name, top_role, status, now))
    conn.commit()
    conn.close()

def log_server_analytics(guild_id: str, total: int, online: int, voice: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO server_analytics (timestamp, guild_id, total_members, online_count, voice_count)
        VALUES (?, ?, ?, ?, ?)
    ''', (now, guild_id, total, online, voice))
    conn.commit()
    conn.close()

def get_latest_analytics(guild_id: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT total_members, online_count, voice_count, timestamp 
        FROM server_analytics 
        WHERE guild_id = ? 
        ORDER BY timestamp DESC LIMIT 1
    ''', (guild_id,))
    row = cursor.fetchone()
    conn.close()
    return row


# ----------------- AUTHORIZED USERS ROSTER -----------------
def is_authorized_user(user_id: int) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM authorized_users WHERE user_id = ?', (str(user_id),))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_authorized_user(user_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO authorized_users (user_id, added_at)
        VALUES (?, ?)
        ON CONFLICT(user_id) DO NOTHING
    ''', (str(user_id), now))
    conn.commit()
    conn.close()

def remove_authorized_user(user_id: int) -> bool:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM authorized_users WHERE user_id = ?', (str(user_id),))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return removed

def get_authorized_users():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT user_id FROM authorized_users ORDER BY added_at')
    rows = cursor.fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


# ----------------- MODERATION BANS -----------------
def is_banned(discord_id) -> bool:
    """True if the user has an active, unexpired ban record."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT 1 FROM bans
        WHERE discord_id = ? AND active = 1 AND expires_at > ?
        LIMIT 1
    ''', (str(discord_id), int(datetime.now(timezone.utc).timestamp())))
    row = cursor.fetchone()
    conn.close()
    return row is not None

def add_ban(discord_id: str, discord_name: str, reason: str, banned_by: str,
            days: int | None, vrc_user_id: str = "", vrc_name: str = "") -> int:
    """days=None records a permanent ban (expires_at sentinel far in the future)."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = int(datetime.now(timezone.utc).timestamp())
    expires_at = PERMANENT_TS if days is None else now + days * 86400
    cursor.execute('''
        INSERT INTO bans (discord_id, discord_name, vrc_user_id, vrc_name, reason,
                          banned_by, banned_at, expires_at, active)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
    ''', (str(discord_id), discord_name, vrc_user_id, vrc_name, reason,
          str(banned_by), now, expires_at))
    ban_id = cursor.lastrowid
    conn.commit()
    conn.close()
    return ban_id

def get_active_bans():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE active = 1 ORDER BY expires_at')
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_ban_by_discord_id(discord_id) -> dict | None:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE discord_id = ? AND active = 1 ORDER BY id DESC LIMIT 1',
                   (str(discord_id),))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return None
    keys = ["id", "discord_id", "discord_name", "vrc_user_id", "vrc_name",
            "reason", "banned_by", "banned_at", "expires_at", "active"]
    return dict(zip(keys, row))

def get_expired_bans():
    now = int(datetime.now(timezone.utc).timestamp())
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM bans WHERE active = 1 AND expires_at <= ?', (now,))
    rows = cursor.fetchall()
    conn.close()
    keys = ["id", "discord_id", "discord_name", "vrc_user_id", "vrc_name",
            "reason", "banned_by", "banned_at", "expires_at", "active"]
    return [dict(zip(keys, r)) for r in rows]

def deactivate_ban(ban_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('UPDATE bans SET active = 0 WHERE id = ?', (ban_id,))
    conn.commit()
    conn.close()

def count_prior_bans(discord_id) -> int:
    """Total ban records (active or expired) for a user — proxy for prior complaints."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM bans WHERE discord_id = ?', (str(discord_id),))
    n = cursor.fetchone()[0]
    conn.close()
    return n

# ----------------- PENDING BAN REVIEW QUEUE -----------------
def add_pending_ban(discord_id: str, discord_name: str, codes: str, reason: str,
                    duration_key: str, duration_label: str, points: int,
                    reasoning: str, requested_by: str) -> int:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO pending_bans (discord_id, discord_name, infraction_codes, reason,
                                  duration_key, duration_label, points, reasoning,
                                  requested_by, created_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
    ''', (str(discord_id), discord_name, codes, reason, duration_key, duration_label,
          points, reasoning, str(requested_by), now))
    pid = cursor.lastrowid
    conn.commit()
    conn.close()
    return pid

def get_pending_bans():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM pending_bans WHERE status = ? ORDER BY id', ('pending',))
    rows = cursor.fetchall()
    conn.close()
    keys = ["id", "discord_id", "discord_name", "infraction_codes", "reason",
            "duration_key", "duration_label", "points", "reasoning",
            "requested_by", "created_at", "status"]
    return [dict(zip(keys, r)) for r in rows]

def dismiss_pending_ban(ban_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("UPDATE pending_bans SET status = 'dismissed' WHERE id = ?", (ban_id,))
    conn.commit()
    conn.close()

# ----------------- WARNINGS LEDGER -----------------
def add_warning(discord_id: str, discord_name: str, codes: str, reason: str, issued_by: str) -> int:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
        INSERT INTO warnings (discord_id, discord_name, infraction_codes, reason, issued_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', (str(discord_id), discord_name, codes, reason, str(issued_by), now))
    wid = cursor.lastrowid
    conn.commit()
    conn.close()
    return wid

def count_warnings(discord_id) -> int:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT COUNT(*) FROM warnings WHERE discord_id = ?', (str(discord_id),))
    n = cursor.fetchone()[0]
    conn.close()
    return n

def get_warnings(discord_id, limit: int = 15):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT id, discord_name, infraction_codes, reason, issued_by, created_at
        FROM warnings WHERE discord_id = ? ORDER BY id DESC LIMIT ?
    ''', (str(discord_id), limit))
    rows = cursor.fetchall()
    conn.close()
    keys = ["id", "discord_name", "infraction_codes", "reason", "issued_by", "created_at"]
    return [dict(zip(keys, r)) for r in rows]

def find_vrc_member_by_name(query: str):
    """Best-effort match of a Discord display name against the VRChat roster cache."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT user_id, display_name FROM vrc_members
        WHERE is_member = 1 AND (display_name LIKE ? OR display_name = ?)
        ORDER BY display_name LIMIT 5
    ''', (f"%{query}%", query))
    rows = cursor.fetchall()
    conn.close()
    return rows


# ----------------- ANNOUNCEMENT RELAY -----------------
def set_relay_webhook(guild_id: int, webhook_url: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO announcement_relays (guild_id, webhook_url)
        VALUES (?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET webhook_url = excluded.webhook_url
    ''', (str(guild_id), webhook_url))
    conn.commit()
    conn.close()

def get_relay_webhook_url(guild_id: int):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT webhook_url FROM announcement_relays WHERE guild_id = ?', (str(guild_id),))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None


# ----------------- VRCHAT API -----------------
VRCHAT_API = "https://api.vrchat.cloud/api/1"
VRCHAT_UA = f"{BOT_NAME.replace(chr(39), '').replace(' ', '')}/1.0 (Discord bot; contact: server admin)"

def _vrchat_cookies() -> dict:
    """Return session cookies — env vars take priority, DB is the persistent fallback."""
    cookies = {}
    auth = VRCHAT_AUTH_COOKIE or get_setting("vrc_auth_cookie")
    tfa = VRCHAT_TFA_COOKIE or get_setting("vrc_tfa_cookie")
    if auth:
        cookies["auth"] = auth
    if tfa:
        cookies["twoFactorAuth"] = tfa
    return cookies

def _save_vrchat_cookies(cookies: dict):
    if cookies.get("auth"):
        set_setting("vrc_auth_cookie", cookies["auth"])
    if cookies.get("twoFactorAuth"):
        set_setting("vrc_tfa_cookie", cookies["twoFactorAuth"])

async def _vrchat_reauth(session: aiohttp.ClientSession) -> dict:
    """Full re-login: basic auth + TOTP 2FA verify. Requires VRCHAT_TOTP_SECRET."""
    if not all([VRCHAT_USERNAME, VRCHAT_PASSWORD]):
        raise RuntimeError("VRChat session expired and VRCHAT_USERNAME/VRCHAT_PASSWORD are not in .env — cannot auto re-auth.")
    if not VRCHAT_TOTP_SECRET:
        raise RuntimeError("VRChat session expired and VRCHAT_TOTP_SECRET is not set — cannot auto re-auth.")
    basic = "Basic " + base64.b64encode(
        f"{urllib.parse.quote(VRCHAT_USERNAME)}:{urllib.parse.quote(VRCHAT_PASSWORD)}".encode()
    ).decode()
    headers = {"Authorization": basic, "User-Agent": VRCHAT_UA}
    async with session.get(f"{VRCHAT_API}/auth/user", headers=headers) as r:
        data = await r.json()
        login_cookie = r.cookies.get("auth")
        if r.status != 200 or not login_cookie:
            raise RuntimeError(f"VRChat re-login failed ({r.status}): {str(data)[:200]}")
        rta = data.get("requiresTwoFactorAuth") or []
        if "totp" not in rta:
            raise RuntimeError(f"VRChat wants {rta} 2FA but only TOTP auto-auth is configured.")

    code = pyotp.TOTP(VRCHAT_TOTP_SECRET).now()
    async with session.post(
        f"{VRCHAT_API}/auth/twofactorauth/totp/verify",
        json={"code": code},
        headers={"User-Agent": VRCHAT_UA, "Content-Type": "application/json"},
        cookies={"auth": login_cookie.value},
    ) as r:
        body = await r.text()
        if r.status != 200:
            raise RuntimeError(f"VRChat TOTP verify failed ({r.status}): {body[:200]}")
        tfa = r.cookies.get("twoFactorAuth")
        if not tfa:
            raise RuntimeError("VRChat TOTP verified but no twoFactorAuth cookie returned.")
    cookies = {"auth": login_cookie.value, "twoFactorAuth": tfa.value}
    _save_vrchat_cookies(cookies)
    return cookies

async def fetch_vrchat_group_members(group_id: str = None):
    """Return list of {name, status} for every member of a VRChat group."""
    group_id = group_id or VRCHAT_GROUP_ID
    if not group_id or not _vrchat_cookies():
        raise RuntimeError("VRChat session not paired — set VRCHAT_AUTH_COOKIE (and VRCHAT_TFA_COOKIE) in .env, or VRCHAT_TOTP_SECRET for auto-auth.")
    cookies = _vrchat_cookies()
    members = []
    offset = 0
    reauthed = False
    async with aiohttp.ClientSession() as session:
        while True:
            async with session.get(
                f"{VRCHAT_API}/groups/{group_id}/members",
                params={"n": 100, "offset": offset},
                cookies=cookies,
                headers={"User-Agent": VRCHAT_UA},
            ) as r:
                if r.status == 401 and not reauthed:
                    reauthed = True
                    cookies = await _vrchat_reauth(session)
                    continue
                if r.status != 200:
                    body = await r.text()
                    if "Two-Factor" in body or "twoFactor" in body or r.status == 401:
                        raise RuntimeError("VRChat session expired — re-pair via _vrc_pair3.py or set VRCHAT_TOTP_SECRET.")
                    raise RuntimeError(f"VRChat API error ({r.status}): {body[:200]}")
                batch = await r.json()
            if not batch:
                break
            for m in batch:
                user = m.get("user") or {}
                uid = user.get("id") or ""
                # VRChat offset pagination drifts and returns duplicates — keep first occurrence per user
                if uid and any(x["id"] == uid for x in members):
                    continue
                members.append({
                    "id": user.get("id") or "",
                    "name": user.get("displayName") or user.get("username") or "Unknown",
                    "status": user.get("status") or "offline",
                    "vrc_joined_at": m.get("joinedAt"),
                    "last_post_read_at": m.get("lastPostReadAt"),
                    "sub_announce": bool(m.get("isSubscribedToAnnouncements")),
                    "sub_events": bool(m.get("isSubscribedToEventAnnouncements")),
                })
            if len(batch) < 100:
                break
            offset += 100
    return members

async def fetch_vrchat_self_id(group_id: str = None) -> str:
    """Return the VRChat user ID of the authenticated account (excluded from member lists)."""
    group_id = group_id or VRCHAT_GROUP_ID
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{VRCHAT_API}/groups/{group_id}",
            cookies=cookies,
            headers={"User-Agent": VRCHAT_UA},
        ) as r:
            if r.status != 200:
                return ""
            data = await r.json()
            return (data.get("myMember") or {}).get("userId") or ""


async def _vrchat_write(method: str, path: str, json_body: dict = None):
    """Authenticated VRChat write request with one automatic re-auth retry on 401.
    Returns (status_code, response_text)."""
    if not _vrchat_cookies():
        raise RuntimeError("VRChat session not configured.")
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        for attempt in range(2):
            headers = {"User-Agent": VRCHAT_UA}
            kwargs = {"cookies": cookies, "headers": headers}
            if json_body is not None:
                kwargs["json"] = json_body
                headers["Content-Type"] = "application/json"
            async with session.request(method, f"{VRCHAT_API}{path}", **kwargs) as r:
                if r.status == 401 and attempt == 0:
                    cookies = await _vrchat_reauth(session)
                    continue
                return r.status, await r.text()
    return 0, "request failed"

async def vrchat_ban_user(vrc_user_id: str, group_id: str = None):
    """Ban a user from a VRChat group. Returns (ok, detail)."""
    group_id = group_id or VRCHAT_GROUP_ID
    status, body = await _vrchat_write(
        "POST", f"/groups/{group_id}/bans", {"userId": vrc_user_id}
    )
    if status == 200:
        return True, "banned from VRChat group"
    if status == 400 and "already banned" in body.lower():
        return True, "already banned in VRChat"
    return False, f"VRChat ban failed ({status}): {body[:200]}"

async def vrchat_unban_user(vrc_user_id: str, group_id: str = None):
    """Remove a VRChat group ban. Returns (ok, detail)."""
    group_id = group_id or VRCHAT_GROUP_ID
    status, body = await _vrchat_write(
        "DELETE", f"/groups/{group_id}/bans/{vrc_user_id}"
    )
    if status == 200:
        return True, "unbanned from VRChat group"
    return False, f"VRChat unban failed ({status}): {body[:200]}"


# ----------------- GEMINI AI -----------------
_gemini_histories = {}  # (guild_id, channel_id, user_id) -> list of content turns
GEMINI_SYSTEM_PROMPT = f"You are {BOT_NAME}, an AI assistant embedded in the Hoppous Discord community server. Be concise, friendly, and helpful. Keep answers under 1500 characters when possible."

async def gemini_ask(question: str, history: list) -> str:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    contents = history + [{"role": "user", "parts": [{"text": question}]}]
    payload = {
        "systemInstruction": {"parts": [{"text": GEMINI_SYSTEM_PROMPT}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.7, "maxOutputTokens": 2048},
    }
    async with aiohttp.ClientSession() as session:
        async with session.post(url, params={"key": GEMINI_API_KEY}, json=payload) as r:
            data = await r.json()
            if r.status != 200:
                msg = (data.get("error") or {}).get("message", str(data)[:200])
                raise RuntimeError(f"Gemini API error ({r.status}): {msg}")
            parts = data["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts).strip()


# ----------------- VRCHAT ROSTER SYNC -----------------
def sync_vrc_members_to_db(members: list, self_id: str = "", group_id: str = ""):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    # The API never returns the caller — don't mark our own account as having left
    if self_id:
        cursor.execute('UPDATE vrc_members SET is_member = 0 WHERE group_id = ? AND user_id != ?', (group_id, self_id))
        cursor.execute('UPDATE vrc_members SET is_member = 1 WHERE group_id = ? AND user_id = ?', (group_id, self_id))
    else:
        cursor.execute('UPDATE vrc_members SET is_member = 0 WHERE group_id = ?', (group_id,))
    for m in members:
        if not m.get("id"):
            continue
        cursor.execute('''
            INSERT INTO vrc_members (group_id, user_id, display_name, status, first_seen, last_synced, is_member,
                                     vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(group_id, user_id) DO UPDATE SET
                display_name = excluded.display_name,
                status = excluded.status,
                last_synced = excluded.last_synced,
                is_member = 1,
                vrc_joined_at = excluded.vrc_joined_at,
                last_post_read_at = excluded.last_post_read_at,
                subscribed_announcements = excluded.subscribed_announcements,
                subscribed_events = excluded.subscribed_events
        ''', (group_id, m["id"], m["name"], m["status"], now, now,
              m.get("vrc_joined_at"), m.get("last_post_read_at"),
              int(m.get("sub_announce", False)), int(m.get("sub_events", False))))
    conn.commit()
    conn.close()


# ----------------- RUNTIME SETTINGS -----------------
TOGGLEABLE_SETTINGS = {
    "background-sync": ("background_sync", "Member roster sync & analytics loop"),
    "vrc-sync": ("vrc_sync", "VRChat group roster sync"),
}

def get_setting(key: str, default: str = "false") -> str:
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('SELECT value FROM bot_settings WHERE key = ?', (key,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else default

def set_setting(key: str, value: str):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT INTO bot_settings (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
    ''', (key, value))
    conn.commit()
    conn.close()


# ----------------- DISCORD BOT CONTROLLER -----------------
class ChensSword(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.members = True        
        intents.presences = True      
        intents.voice_states = True   
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

        async def _interaction_gate(interaction: discord.Interaction) -> bool:
            if interaction.user and is_banned(interaction.user.id):
                raise app_commands.CheckFailure("banned")
            return True
        self.tree.interaction_check = _interaction_gate

    async def on_ready(self):
        init_db()
        print(f"{BOT_NAME} is active! Connected to Discord as: {self.user}")

        if not self.auto_sync_discord_roster.is_running():
            self.auto_sync_discord_roster.start()
        if not self.vrc_roster_sync.is_running():
            self.vrc_roster_sync.start()
        if not self.ban_expiry_sweep.is_running():
            self.ban_expiry_sweep.start()
        
        # Optimized Command Synchronization Check
        if FORCE_SYNC_COMMANDS:
            print("📡 Syncing slash commands globally with Discord...")
            try:
                synced = await self.tree.sync()
                print(f"✅ Successfully synced {len(synced)} slash command(s).")
            except Exception as e:
                print(f"⚠️ Slash command sync failed: {e}")
            # Guild-level syncs propagate instantly, bypassing the global cache delay
            for guild in self.guilds:
                try:
                    await self.tree.sync(guild=guild)
                    print(f"✅ Guild commands synced instantly for {guild.name}.")
                except Exception as e:
                    print(f"⚠️ Guild sync failed for {guild.name}: {e}")
        else:
            print("⏩ Skipping command sync (using cached Discord layout to save rate limits).")

    # VC join announcements disabled — no message sent when members join voice.
    # --- AUTOMATIC ROSTER & ANALYTICS LOOP ---
    @tasks.loop(minutes=5)
    async def auto_sync_discord_roster(self):
        if get_setting("background_sync", "true") != "true":
            return
        print(f"{BOT_NAME} is performing an automatic sync and logging analytics...")
        try:
            for guild in self.guilds:
                sync_count = 0
                online_count = 0
                voice_count = 0
                
                async for member in guild.fetch_members(limit=None):
                    if member.bot:
                        continue
                        
                    discord_id = str(member.id)
                    username = member.name
                    display_name = member.display_name
                    top_role = member.top_role.name if member.top_role else "No Role"
                    status = str(member.status) if hasattr(member, "status") else "offline"
                    
                    if status in ["online", "idle", "dnd"]:
                        online_count += 1
                        
                    if member.voice:
                        voice_count += 1
                        
                    sync_discord_member_to_db(
                        discord_id=discord_id,
                        username=username,
                        display_name=display_name,
                        top_role=top_role,
                        status=status
                    )
                    sync_count += 1
                
                # Log global snapshot to analytics ledger
                log_server_analytics(str(guild.id), sync_count, online_count, voice_count)
                print(f"Metrics cached for {guild.name}: {online_count} online, {voice_count} in voice chat.")
                
        except Exception as e:
            print(f"Error encountered during sync loop: {e}")

    # --- VRCHAT GROUP ROSTER SYNC LOOP ---
    @tasks.loop(hours=1)
    async def vrc_roster_sync(self):
        if get_setting("vrc_sync", "true") != "true":
            return
        if not VRCHAT_GROUPS:
            return
        for group in VRCHAT_GROUPS:
            try:
                members = await fetch_vrchat_group_members(group["id"])
                self_id = await fetch_vrchat_self_id(group["id"])
                sync_vrc_members_to_db(members, self_id, group["id"])
                print(f"VRChat roster synced [{group['name']}]: {len(members)} members cached to database.")
            except Exception as e:
                print(f"VRChat roster sync failed [{group['name']}]: {e}")

    # --- BAN EXPIRY SWEEP (Discord unban + VRChat unban) ---
    @tasks.loop(minutes=15)
    async def ban_expiry_sweep(self):
        try:
            expired = get_expired_bans()
        except Exception as e:
            print(f"Ban sweep query failed: {e}")
            return
        for ban in expired:
            discord_id = ban["discord_id"]
            for guild in self.guilds:
                try:
                    await guild.unban(discord.Object(id=int(discord_id)),
                                      reason=f"{BOT_NAME} ban duration expired")
                except (discord.NotFound, discord.Forbidden):
                    pass
                except Exception as e:
                    print(f"Discord unban failed for {discord_id} in {guild.name}: {e}")
            if ban.get("vrc_user_id"):
                for g in VRCHAT_GROUPS:
                    try:
                        ok, detail = await vrchat_unban_user(ban["vrc_user_id"], g["id"])
                        print(f"VRChat unban [{g['name']}] for {ban.get('vrc_name') or ban['vrc_user_id']}: {detail}")
                    except Exception as e:
                        print(f"VRChat unban error [{g['name']}] for {ban['vrc_user_id']}: {e}")
            deactivate_ban(ban["id"])
            print(f"Ban #{ban['id']} expired — {ban.get('discord_name')} ({discord_id}) released.")

bot = ChensSword()

# ----------------- ACCESS CONTROL -----------------
def authorized_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        return is_authorized_user(interaction.user.id)
    return app_commands.check(predicate)

# ----------------- ADMIN COMMANDS (CONFIG & MANAGEMENT) -----------------
@bot.tree.command(name="setup-alerts", description=f"Set the text channel where {BOT_NAME} pings VC joins.")
@app_commands.checks.has_permissions(manage_guild=True)
@authorized_only()
async def setup_alerts(interaction: discord.Interaction, channel: discord.TextChannel):
    set_notification_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(
        f"Configuration Saved! VC alert logs mapped straight to {channel.mention}.", ephemeral=True
    )

# ----------------- ANALYTICS COMMAND PANEL -----------------
@bot.tree.command(name="analytics-summary", description="View the server's current growth and voice performance statistics.")
@authorized_only()
async def analytics_summary(interaction: discord.Interaction):
    stats = get_latest_analytics(str(interaction.guild_id))
    if not stats:
        await interaction.response.send_message("📊 No records logged yet. Please allow the background system a few minutes to complete a cycle.", ephemeral=True)
        return
        
    total, online, voice, timestamp = stats
    embed = discord.Embed(title=f"🗡️ {interaction.guild.name} Analytics", color=discord.Color.red())
    embed.add_field(name="👥 Total Members", value=str(total), inline=True)
    embed.add_field(name="🟢 Currently Online", value=str(online), inline=True)
    embed.add_field(name="🔊 Users in VC", value=str(voice), inline=True)
    embed.set_footer(text=f"Last calculated: {timestamp} UTC")
    
    await interaction.response.send_message(embed=embed)

def search_vrc_members(query: str, limit: int = 10, group_id: str = None):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    sql = '''
        SELECT group_id, user_id, display_name, status, first_seen, last_synced, is_member,
               vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events
        FROM vrc_members
        WHERE display_name LIKE ?
    '''
    params = [f"%{query}%"]
    if group_id:
        sql += " AND group_id = ?"
        params.append(group_id)
    sql += " ORDER BY is_member DESC, display_name LIMIT ?"
    params.append(limit)
    cursor.execute(sql, params)
    rows = cursor.fetchall()
    conn.close()
    return rows


def _vrc_group_name(group_id: str) -> str:
    for g in VRCHAT_GROUPS:
        if g["id"] == group_id:
            return g["name"]
    return "VRChat Group"

_VRC_GROUP_CHOICES = [
    app_commands.Choice(name=g["name"], value=g["id"]) for g in VRCHAT_GROUPS
]

def _maybe_group_choices(func):
    """Apply group dropdown choices only when VRChat groups are configured."""
    if _VRC_GROUP_CHOICES:
        return app_commands.choices(group=_VRC_GROUP_CHOICES)(func)
    return func

# ----------------- VRCHAT GROUP ROSTER -----------------
@bot.tree.command(name="vrc-members", description="View the current roster of a linked VRChat group, with live online status.")
@authorized_only()
@app_commands.describe(group="Which VRChat group to view")
@_maybe_group_choices
async def vrc_members(interaction: discord.Interaction, group: str = None):
    await interaction.response.defer(ephemeral=True)
    group_id = group or (VRCHAT_GROUPS[0]["id"] if VRCHAT_GROUPS else None)
    group_name = _vrc_group_name(group_id)
    try:
        members = await fetch_vrchat_group_members(group_id)
    except Exception as e:
        await interaction.followup.send(f"⚠️ VRChat API error: {e}", ephemeral=True)
        return
    if not members:
        await interaction.followup.send(f"🕶️ No members found in **{group_name}**.", ephemeral=True)
        return

    online = [m for m in members if m["status"] != "offline"]
    offline = [m for m in members if m["status"] == "offline"]

    def status_icon(status):
        return {"active": "🟢", "join me": "🔗", "ask me": "❓", "busy": "🔴"}.get(status, "⚪")

    lines = []
    for m in online:
        lines.append(f"{status_icon(m['status'])} **{m['name']}** — {m['status']}")
    if offline:
        lines.append("\n**Offline:**")
        shown_offline = offline[:25]
        lines.extend(f"⚪ {m['name']}" for m in shown_offline)
        if len(offline) > len(shown_offline):
            lines.append(f"⚪ ... and {len(offline) - len(shown_offline)} more offline")

    description = "\n".join(lines)
    if len(description) > 4000:
        description = description[:4000] + "\n... (list truncated)"

    embed = discord.Embed(
        title=f"🕶️ {group_name} — VRChat Roster",
        description=description,
        color=discord.Color.dark_purple(),
    )
    embed.add_field(name="👥 Total Members", value=str(len(members)), inline=True)
    embed.add_field(name="🟢 Online Now", value=str(len(online)), inline=True)
    embed.set_footer(text="Powered by VRChat API • statuses refresh on each command use")
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-find", description="Look up a VRChat group member and view their engagement metrics.")
@authorized_only()
@app_commands.describe(member="Name or partial name to search for", group="Limit search to one group (blank = all groups)")
@_maybe_group_choices
async def vrc_find(interaction: discord.Interaction, member: str, group: str = None):
    await interaction.response.defer(ephemeral=True)
    rows = search_vrc_members(member.strip(), group_id=group or None)
    if not rows:
        await interaction.followup.send(f"🔍 No VRChat group member matching **{member}** found in the database yet. The roster syncs hourly — try again shortly.", ephemeral=True)
        return

    def fmt_date(value):
        return value[:10] if value else "Unknown"

    for row in rows[:5]:
        (group_id, user_id, name, status, first_seen, last_synced, is_member,
         vrc_joined, last_read, sub_ann, sub_evt) = row
        embed = discord.Embed(title=f"🕶️ {name}", color=discord.Color.dark_purple())
        embed.add_field(name="👥 Group", value=_vrc_group_name(group_id), inline=True)
        embed.add_field(name="🆔 VRChat ID", value=f"`{user_id}`", inline=False)
        embed.add_field(name="📡 Status", value=status or "unknown", inline=True)
        embed.add_field(name="👥 Roster", value="Active member" if is_member else "No longer in roster", inline=True)
        embed.add_field(name="📅 VRChat Joined", value=fmt_date(vrc_joined), inline=True)
        embed.add_field(name="🕐 First Tracked", value=fmt_date(first_seen), inline=True)
        embed.add_field(name="🔄 Last Synced", value=fmt_date(last_synced), inline=True)
        embed.add_field(name="📢 Announcements", value="Subscribed ✅" if sub_ann else "Not subscribed ❌", inline=True)
        embed.add_field(name="🎉 Event Alerts", value="Subscribed ✅" if sub_evt else "Not subscribed ❌", inline=True)
        embed.add_field(name="📰 Last Post Read", value=fmt_date(last_read), inline=True)
        await interaction.followup.send(embed=embed, ephemeral=True)

    if len(rows) > 5:
        await interaction.followup.send(f"ℹ️ {len(rows) - 5} more match(es) found — try a more specific name.", ephemeral=True)

# ----------------- GEMINI CHAT COMMAND -----------------
@bot.tree.command(name="ask", description=f"Ask {BOT_NAME} AI anything (remembers the conversation per user).")
@authorized_only()
@app_commands.describe(question="Your question or message", reset="Set true to clear this conversation's memory")
async def ask(interaction: discord.Interaction, question: str, reset: bool = False):
    if not GEMINI_API_KEY:
        await interaction.response.send_message("⚠️ Gemini API key not configured — set GEMINI_API_KEY in the bot's .env.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    key = (interaction.guild_id, interaction.channel_id, interaction.user.id)
    if reset:
        _gemini_histories.pop(key, None)
        await interaction.followup.send("🧹 Conversation memory cleared.", ephemeral=True)
        return
    history = _gemini_histories.setdefault(key, [])
    try:
        answer = await gemini_ask(question, history)
    except Exception as e:
        await interaction.followup.send(f"⚠️ {e}", ephemeral=True)
        return
    history.append({"role": "user", "parts": [{"text": question}]})
    history.append({"role": "model", "parts": [{"text": answer}]})
    if len(history) > 20:
        _gemini_histories[key] = history[-20:]
    if len(answer) > 1900:
        answer = answer[:1900] + "…"
    embed = discord.Embed(description=answer, color=discord.Color.dark_green())
    embed.set_author(name=f"{BOT_NAME} AI — {interaction.user.display_name}")
    embed.set_footer(text="Context resets on bot restart • /ask reset:true to clear memory")
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- BROADCAST & PERSONALIZED MESSAGE CORE -----------------
@bot.tree.command(name="dm-user", description=f"Transmit a direct messaging notice to a member via {BOT_NAME}.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def dm_user(interaction: discord.Interaction, target: discord.Member, message: str):
    await interaction.response.defer(ephemeral=True)
    try:
        embed = discord.Embed(title=f"⚔️ Notification from {BOT_NAME}", description=message, color=discord.Color.gold())
        embed.set_footer(text=f"Sent from the leadership of {interaction.guild.name}")
        await target.send(embed=embed)
        await interaction.followup.send(f"✅ Secure transmission sent successfully to {target.mention}.", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send(f"❌ Cannot DM {target.name}. They may have direct messages disabled for this server.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"⚠️ Transmission error: {e}", ephemeral=True)

@bot.tree.command(name="broadcast-role", description="Broadcast a warning/update to all members holding a specific role in a channel.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def broadcast_role(interaction: discord.Interaction, role: discord.Role, channel: discord.TextChannel, message: str):
    embed = discord.Embed(title=f"📢 Broadcast Update: {interaction.guild.name}", description=message, color=discord.Color.red())
    embed.set_footer(text=f"Automated dispatch via {BOT_NAME} Core • Targeted role: {role.name}")
    try:
        await channel.send(content=role.mention, embed=embed)
        # Relay the announcement to the configured cross-server webhook (no pings, bot stays out of that server)
        webhook_url = get_relay_webhook_url(interaction.guild_id)
        if webhook_url:
            try:
                webhook = discord.Webhook.from_url(webhook_url, session=bot.http.session)
                await webhook.send(embed=embed)
            except Exception as e:
                print(f"Relay webhook failed for guild {interaction.guild_id}: {e}")
        await interaction.response.send_message(
            f"📋 Broadcast sent to {channel.mention} targeting **{role.name}** ({len([m for m in role.members if not m.bot])} members).",
            ephemeral=True
        )
    except discord.Forbidden:
        await interaction.response.send_message(f"❌ {BOT_NAME} lacks permission to post in {channel.mention}.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"⚠️ Transmission error: {e}", ephemeral=True)

# ----------------- AUTHORIZED ROSTER MANAGEMENT -----------------
@bot.tree.command(name="authorize-user", description=f"Grant a member access to {BOT_NAME} commands.")
@app_commands.checks.has_permissions(administrator=True)
async def authorize_user(interaction: discord.Interaction, target: discord.Member):
    add_authorized_user(target.id)
    await interaction.response.send_message(f"🗡️ **{target.display_name}** has been granted access to {BOT_NAME} commands.", ephemeral=True)

@bot.tree.command(name="deauthorize-user", description=f"Revoke a member's access to {BOT_NAME} commands.")
@app_commands.checks.has_permissions(administrator=True)
async def deauthorize_user(interaction: discord.Interaction, target: discord.Member):
    if remove_authorized_user(target.id):
        await interaction.response.send_message(f"🗡️ **{target.display_name}** has been removed from the authorized roster.", ephemeral=True)
    else:
        await interaction.response.send_message(f"❌ **{target.display_name}** was not on the authorized roster.", ephemeral=True)

@bot.tree.command(name="authorized-list", description="View the current authorized users roster.")
@app_commands.checks.has_permissions(administrator=True)
async def authorized_list(interaction: discord.Interaction):
    user_ids = get_authorized_users()
    if not user_ids:
        await interaction.response.send_message("📜 The authorized roster is empty. Use `/authorize-user` to grant access.", ephemeral=True)
        return
    mentions = []
    for uid in user_ids:
        member = interaction.guild.get_member(uid)
        mentions.append(member.mention if member else f"`{uid}` (not in server)")
    embed = discord.Embed(title="🗡️ Authorized Roster", description="\n".join(mentions), color=discord.Color.dark_red())
    embed.set_footer(text=f"{len(user_ids)} authorized user(s)")
    await interaction.response.send_message(embed=embed, ephemeral=True)

# ----------------- ANNOUNCEMENT RELAY CONFIG -----------------
@bot.tree.command(name="set-relay", description="Forward this server's announcements to a webhook in another server.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def set_relay(interaction: discord.Interaction, webhook_url: str):
    if not webhook_url.startswith("https://discord.com/api/webhooks/"):
        await interaction.response.send_message("❌ That doesn't look like a Discord webhook URL. In the target server: channel settings → Integrations → Webhooks → New Webhook → Copy Webhook URL.", ephemeral=True)
        return
    set_relay_webhook(interaction.guild_id, webhook_url)
    await interaction.response.send_message("📡 Announcements from this server will now be relayed to the configured webhook.", ephemeral=True)

@bot.tree.command(name="remove-relay", description="Stop forwarding this server's announcements to another server.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def remove_relay(interaction: discord.Interaction):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('DELETE FROM announcement_relays WHERE guild_id = ?', (str(interaction.guild_id),))
    removed = cursor.rowcount > 0
    conn.commit()
    conn.close()
    if removed:
        await interaction.response.send_message("📡 Announcement relay disabled for this server.", ephemeral=True)
    else:
        await interaction.response.send_message("❌ No relay was configured for this server.", ephemeral=True)

# ----------------- RUNTIME TOGGLE COMMANDS -----------------
_FEATURE_CHOICES = [
    app_commands.Choice(name=label, value=key)
    for key, (_, label) in TOGGLEABLE_SETTINGS.items()
]

@bot.tree.command(name="true", description=f"Enable a {BOT_NAME} runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to enable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def enable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "true")
    await interaction.response.send_message(f"🟢 **{label}** enabled.", ephemeral=True)

@bot.tree.command(name="false", description=f"Disable a {BOT_NAME} runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to disable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def disable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "false")
    await interaction.response.send_message(f"🔴 **{label}** disabled.", ephemeral=True)

# ----------------- SYSTEM CONTROL -----------------
@bot.tree.command(name="shutdown", description=f"Power down {BOT_NAME} Core.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def shutdown(interaction: discord.Interaction):
    await interaction.response.send_message(f"🗡️ Powering down {BOT_NAME} Core. Goodbye!", ephemeral=True)
    await asyncio.sleep(1)
    await bot.close()

# ----------------- MODERATION COMMANDS -----------------
# Duration ladder for manual overrides; 'auto' = highest-severity infraction recommendation.
BAN_LADDER = [
    ("7",    "1 week"),
    ("14",   "2 weeks"),
    ("21",   "3 weeks"),
    ("30",   "1 month"),
    ("60",   "2 months"),
    ("90",   "3 months suspension"),
    ("perm", "Permanent"),
]
BAN_DURATION_DAYS = {"7": 7, "14": 14, "21": 21, "30": 30, "60": 60, "90": 90, "perm": None}
BAN_DURATION_LABELS = dict(BAN_LADDER)
BAN_DURATION_CHOICES = [
    app_commands.Choice(name="Auto — highest-severity infraction recommendation", value="auto"),
    *[app_commands.Choice(name=lbl, value=k) for k, lbl in BAN_LADDER],
]
PERMANENT_TS = 253402300799  # 9999-12-31 sentinel — permanent bans never hit the expiry sweep

_DURATION_RANK = {"perm": 99, "90": 9, "60": 6, "30": 3, "21": 2, "14": 1, "7": 0}

# Ruleset: infraction code -> (label, recommended duration key).
# "perm" is reserved for hacking/client-integrity infractions only —
# everything else tops out at 3 months suspension; staff may override manually.
INFRACTIONS = {
    "01": ("General harassing of guests", "21"),
    "02": ("Non PG-13 acts in public world", "60"),
    "03": ("Offensive avatars", "21"),
    "04": ("LGBT+ Hate/Discrimination", "90"),
    "05": ("Racism", "90"),
    "06": ("Threatening or engaging in Doxing activities", "90"),
    "07": ("Impersonating a staff member", "60"),
    "08": ("Threatening crashing events", "60"),
    "09": ("Engaging in a crashing activity/being part of it", "60"),
    "10": ("Threatening staff", "90"),
    "11": ("Refusal to remove oversized avatar", "60"),
    "12": ("Identifiable Zoophile", "90"),
    "13": ("Underage player", "90"),
    "14": ("Identifiable grooming activity", "90"),
    "15": ("Avatar/Mic Abuse (Audio, Particle, and/or Shader abuse)", "90"),
    "16": ("Abuse of ticketing system", "60"),
    "17": ("Death threats", "90"),
    "18": ("BOS guest in world", "60"),
    "19": ("Using an alt account whilst on BOS", "60"),
    "20": ("Unwanted advances towards guest", "60"),
    "21": ("Client bypassed the EAC system (Client use)", "perm"),
    "22": ("Anti Furry Hate", "90"),
    "23": ("World Raid", "90"),
    "24": ("Avatar ripping", "90"),
    "25": ("Overly intoxicated/High", "60"),
    "26": ("Sexism", "60"),
    "27": ("Disrespect surrounding suicide", "60"),
    "28": ("Bad user bio, username, and/or representing/affiliated groups", "21"),
    "29": ("Bad or Inappropriate illustrations (Includes VRChat)", "60"),
    "30": ("Staff abusing their position", "90"),
    "31": ("Black listed in lobby", "60"),
    "32": ("User spamming portal in world", "60"),
    "33": ("User taking over event issue", "60"),
    "34": ("Other community conflict issue", "21"),
    "35": ("User causing a disturbance or being overly annoying", "21"),
    "36": ("User in a blacklisted avatar and refusing to remove it", "60"),
    "37": ("Reports made but user blocked / unreachable", "60"),
    "38": ("Sovereign user (persistent arguing / scene causing)", "90"),
    "39": ("Crasher avatar", "90"),
    "40": ("Poaching / Advertising group or product", "60"),
}

def parse_infraction_codes(text: str):
    """Extract valid infraction codes from free text. Returns ({code: (label, duration_key)}, [invalid])."""
    import re
    matched, invalid = {}, []
    for tok in re.findall(r"\d+", text or ""):
        code = tok.zfill(2) if len(tok) <= 2 else tok
        if code in INFRACTIONS:
            matched[code] = INFRACTIONS[code]
        elif tok not in invalid and len(tok) <= 2:
            invalid.append(tok)
    return matched, invalid

def recommend_ban(matched: dict, prior_bans: int = 0, prior_warnings: int = 0):
    """Recommendation = highest-severity duration among matched infractions.
    Prior bans/warnings are shown as context only — staff make the final call.
    Returns (days_or_None, duration_key, label, reasoning_lines)."""
    best_key = max((v[1] for v in matched.values()), key=lambda k: _DURATION_RANK[k])
    days = BAN_DURATION_DAYS[best_key]
    label = BAN_DURATION_LABELS[best_key]

    lines = [f"• {len(matched)} infraction code(s): {', '.join(sorted(matched))}"]
    for c in sorted(matched):
        lbl, dk = matched[c]
        lines.append(f"  └ `{c}` {lbl} → recommends **{BAN_DURATION_LABELS[dk]}**")
    lines.append(f"• Highest severity: **{label}**")
    if prior_bans or prior_warnings:
        lines.append(f"• Context (not scored): {prior_bans} prior ban(s), {prior_warnings} warning(s) on file")
    return days, best_key, label, lines

class BanReasonModal(discord.ui.Modal, title="Ban — Infractions & Notes"):
    infractions = discord.ui.TextInput(
        label="Infraction codes (e.g. 05, 17)",
        style=discord.TextStyle.short,
        placeholder="comma-separated codes from /infractions — 2+ recommended",
        max_length=200,
        required=True,
    )
    notes = discord.ui.TextInput(
        label="Notes / evidence (optional)",
        style=discord.TextStyle.long,
        placeholder="extra context for the ban record...",
        max_length=500,
        required=False,
    )

    def __init__(self, target_id: int, target_name: str, duration_key: str, vrc_name: str,
                 banned_by_id: int, banned_by_name: str):
        super().__init__()
        self.target_id = target_id
        self.target_name = target_name
        self.duration_key = duration_key
        self.vrc_name = vrc_name
        self.banned_by_id = banned_by_id
        self.banned_by_name = banned_by_name

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        matched, invalid = parse_infraction_codes(str(self.infractions))
        if not matched:
            await interaction.followup.send(
                "❌ No valid infraction codes found. Use codes 01–40 (see `/infractions`)."
                + (f" Ignored: {', '.join(invalid)}" if invalid else ""),
                ephemeral=True)
            return

        prior = count_prior_bans(self.target_id)
        prior_warns = count_warnings(self.target_id)
        days, auto_key, auto_label, reasoning = recommend_ban(matched, prior, prior_warns)

        # Manual override beats the ladder, but auto recommendation is still shown
        if self.duration_key == "auto":
            dur_key, dur_label, dur_days = auto_key, auto_label, days
            mode_line = "Auto (highest-severity recommendation)"
        else:
            dur_key = self.duration_key
            dur_days = BAN_DURATION_DAYS[dur_key]
            dur_label = BAN_DURATION_LABELS[dur_key]
            mode_line = f"Manual override (auto would be: {auto_label})"

        code_list = ", ".join(f"{c} {matched[c][0]}" for c in sorted(matched))
        notes = str(self.notes).strip()
        reason = code_list + (f" — {notes}" if notes else "")
        points = len(matched)  # codes only — priors are context, not scored

        # Resolve VRChat identity now so the confirm view carries it
        vrc_user_id, vrc_display = "", ""
        queries = [self.vrc_name] if self.vrc_name else [self.target_name]
        for q in queries:
            if not q:
                continue
            vrc_matches = find_vrc_member_by_name(q)
            exact = [m for m in vrc_matches if m[1].lower() == q.lower()]
            pick = exact[0] if exact else (vrc_matches[0] if len(vrc_matches) == 1 else None)
            if pick:
                vrc_user_id, vrc_display = pick
                break

        payload = {
            "target_id": self.target_id, "target_name": self.target_name,
            "reason": reason, "code_list": code_list, "codes": sorted(matched),
            "invalid": invalid, "points": points, "prior": prior,
            "dur_key": dur_key, "dur_label": dur_label, "dur_days": dur_days,
            "auto_label": auto_label, "mode_line": mode_line,
            "reasoning": reasoning, "vrc_user_id": vrc_user_id, "vrc_display": vrc_display,
            "banned_by_id": self.banned_by_id, "banned_by_name": self.banned_by_name,
        }

        embed = discord.Embed(
            title=f"⚖️ Ban recommendation — {self.target_name}",
            description="\n".join(reasoning),
            color=discord.Color.orange(),
        )
        embed.add_field(name="📋 Infractions", value=code_list[:1024], inline=False)
        if invalid:
            embed.add_field(name="⚠️ Ignored codes", value=", ".join(invalid), inline=True)
        embed.add_field(name="⏳ Proposed duration", value=f"**{dur_label}**\n{mode_line}", inline=True)
        embed.add_field(name="🛡️ Requested by", value=self.banned_by_name, inline=True)
        embed.set_footer(text=f"{BOT_NAME} • proceed to ban now, or queue for manual review")
        await interaction.followup.send(embed=embed, view=BanConfirmView(payload), ephemeral=True)


class BanConfirmView(discord.ui.View):
    def __init__(self, payload: dict):
        super().__init__(timeout=900)  # 15 min to decide
        self.payload = payload

    def _authorized(self, interaction: discord.Interaction) -> bool:
        p = self.payload
        return (interaction.user.id == p["banned_by_id"]
                or interaction.user.guild_permissions.ban_members)

    @discord.ui.button(label="✅ Issue ban now", style=discord.ButtonStyle.success)
    async def proceed(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._authorized(interaction):
            await interaction.response.send_message("❌ Only the requester or a ban-permission moderator can proceed.", ephemeral=True)
            return
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send("🔨 Issuing ban...", ephemeral=True)
        await execute_ban(interaction, self.payload)

    @discord.ui.button(label="📋 Queue for manual review", style=discord.ButtonStyle.secondary)
    async def review(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self._authorized(interaction):
            await interaction.response.send_message("❌ Only the requester or a ban-permission moderator can queue this.", ephemeral=True)
            return
        p = self.payload
        pid = add_pending_ban(
            discord_id=p["target_id"], discord_name=p["target_name"],
            codes=", ".join(p["codes"]), reason=p["reason"],
            duration_key=p["dur_key"], duration_label=p["dur_label"],
            points=p["points"], reasoning="\n".join(p["reasoning"]),
            requested_by=p["banned_by_name"],
        )
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=discord.Embed(
                title=f"📋 Ban queued for review — {p['target_name']}",
                description=f"Request **#{pid}** recorded ({p['dur_label']}, {p['points']} codes). "
                            "Staff can review via `/ban-queue`.",
                color=discord.Color.blurple()),
            view=self)


async def execute_ban(interaction: discord.Interaction, p: dict):
    """Perform the Discord + VRChat bans and record the ledger entry."""
    results = []
    try:
        await interaction.guild.ban(
            discord.Object(id=p["target_id"]),
            reason=f"[{BOT_NAME}] {p['code_list']} ({p['dur_label']})",
            delete_message_seconds=86400,
        )
        results.append("✅ Discord server ban")
    except discord.Forbidden:
        results.append("❌ Discord ban failed — bot lacks Ban Members permission")
    except discord.NotFound:
        results.append("⚠️ Discord ban skipped — user not found / already gone")
    except Exception as e:
        results.append(f"❌ Discord ban error: {e}")

    if p["vrc_user_id"]:
        for g in VRCHAT_GROUPS:
            try:
                ok, detail = await vrchat_ban_user(p["vrc_user_id"], g["id"])
                results.append(f"{'✅' if ok else '❌'} VRChat ({g['name']}): {detail}")
            except Exception as e:
                results.append(f"❌ VRChat ban error ({g['name']}): {e}")
    else:
        results.append("➖ VRChat ban skipped — no matching roster member found")

    add_ban(
        discord_id=p["target_id"], discord_name=p["target_name"],
        reason=p["reason"], banned_by=p["banned_by_name"],
        days=p["dur_days"], vrc_user_id=p["vrc_user_id"], vrc_name=p["vrc_display"],
    )

    expires_str = "Never (permanent)" if p["dur_days"] is None else \
        datetime.fromtimestamp(
            int(datetime.now(timezone.utc).timestamp()) + p["dur_days"] * 86400,
            timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

    embed = discord.Embed(
        title=f"🔨 {p['target_name']} banned — {p['dur_label']}",
        description="\n".join(results),
        color=discord.Color.dark_red(),
    )
    embed.add_field(name="📋 Infractions", value=p["code_list"][:1024], inline=False)
    embed.add_field(name="⏳ Duration", value=f"{p['dur_label']} ({p['mode_line']})", inline=True)
    embed.add_field(name="⏱️ Expires", value=expires_str, inline=True)
    embed.add_field(name="🛡️ Issued by", value=p["banned_by_name"], inline=True)
    if p["vrc_display"]:
        embed.add_field(name="🕶️ VRChat", value=f"{p['vrc_display']} (`{p['vrc_user_id']}`)", inline=False)
    embed.set_footer(text=f"{BOT_NAME} moderation • /unban for early release • /infractions for ruleset")
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="infractions", description=f"View the {BOT_NAME} infraction ruleset.")
@authorized_only()
async def infractions_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    tiers = [("perm", "⛔ Permanent (hacking/client integrity)"), ("90", "3 months suspension"),
             ("60", "2 months"), ("30", "1 month"), ("21", "3 weeks"), ("14", "2 weeks"), ("7", "1 week")]
    groups = {k: [] for k, _ in tiers}
    for code in sorted(INFRACTIONS):
        groups[INFRACTIONS[code][1]].append(f"`{code}` {INFRACTIONS[code][0]}")
    embed = discord.Embed(title="📜 Infraction Ruleset (01–40)", color=discord.Color.dark_red())
    embed.description = ("Each code carries a **recommended duration** — `/ban` auto mode picks the "
                         "highest severity among the codes given. Staff always make the final call; "
                         "prior bans (`/warnings`, ban history) are shown as context only.")
    for key, title in tiers:
        if groups[key]:
            embed.add_field(name=f"{title} ({len(groups[key])})", value="\n".join(groups[key])[:1024], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="ban", description=f"Ban a member from this server and the VRChat group. Duration auto-recommended from infraction severity; staff choose final duration.")
@app_commands.checks.has_permissions(ban_members=True)
@authorized_only()
@app_commands.describe(
    member="Member to ban",
    duration="Auto = highest-severity recommendation; or pick a fixed duration",
    vrc_name="VRChat display name (auto-matched from Discord name if blank)",
)
@app_commands.choices(duration=BAN_DURATION_CHOICES)
async def ban_member(interaction: discord.Interaction, member: discord.Member,
                     duration: str = "auto", vrc_name: str = ""):
    await interaction.response.send_modal(
        BanReasonModal(
            target_id=member.id,
            target_name=member.display_name,
            duration_key=duration,
            vrc_name=vrc_name.strip(),
            banned_by_id=interaction.user.id,
            banned_by_name=interaction.user.display_name,
        )
    )


@bot.tree.command(name="ban-queue", description=f"View pending ban requests awaiting manual review.")
@authorized_only()
async def ban_queue(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    pending = get_pending_bans()
    if not pending:
        await interaction.followup.send("✅ No pending ban requests.", ephemeral=True)
        return
    lines = []
    for b in pending[:20]:
        lines.append(f"**#{b['id']}** {b['discord_name']} — {b['duration_label']} "
                     f"({b['points']} codes: {b['infraction_codes']}) "
                     f"• by {b['requested_by']} • {b['created_at']}")
    embed = discord.Embed(title=f"📋 Pending Ban Reviews ({len(pending)})",
                          description="\n".join(lines)[:4000], color=discord.Color.blurple())
    embed.set_footer(text="Approve by running /ban manually, or dismiss with /ban-queue-dismiss")
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="ban-queue-dismiss", description="Dismiss a pending ban review request.")
@app_commands.checks.has_permissions(ban_members=True)
@authorized_only()
@app_commands.describe(request_id="Pending request ID from /ban-queue")
async def ban_queue_dismiss(interaction: discord.Interaction, request_id: int):
    dismiss_pending_ban(request_id)
    await interaction.response.send_message(f"🗑️ Pending ban request **#{request_id}** dismissed.", ephemeral=True)

@bot.tree.command(name="warn", description=f"Log a formal warning for a member (shown as context in ban reviews).")
@app_commands.checks.has_permissions(moderate_members=True)
@authorized_only()
@app_commands.describe(
    member="Member to warn",
    infractions="Infraction codes, comma-separated (e.g. 05, 17) — optional if reason given",
    reason="Free-text reason if no infraction codes apply",
)
async def warn_member(interaction: discord.Interaction, member: discord.Member,
                      infractions: str = "", reason: str = ""):
    await interaction.response.defer(ephemeral=True)
    matched, invalid = parse_infraction_codes(infractions)
    if not matched and not reason.strip():
        await interaction.followup.send(
            "❌ Provide infraction codes (see `/infractions`) or a reason.", ephemeral=True)
        return
    code_list = ", ".join(f"{c} {matched[c][0]}" for c in sorted(matched))
    full_reason = code_list + ((f" — {reason.strip()}" if reason.strip() else "") if matched
                               else reason.strip())
    wid = add_warning(member.id, member.display_name, ", ".join(sorted(matched)),
                      full_reason, interaction.user.display_name)
    total = count_warnings(member.id)
    embed = discord.Embed(
        title=f"⚠️ Warning #{wid} logged — {member.display_name}",
        color=discord.Color.gold(),
    )
    embed.add_field(name="📋 Infraction(s)", value=code_list or "—", inline=False)
    if reason.strip():
        embed.add_field(name="📝 Reason", value=reason.strip()[:1024], inline=False)
    embed.add_field(name="📊 Warnings on file", value=str(total), inline=True)
    embed.add_field(name="🛡️ Issued by", value=interaction.user.display_name, inline=True)
    embed.set_footer(text=f"Warnings are logged as context for ban reviews ({BOT_NAME})")
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="warnings", description=f"View a member's logged warning history.")
@authorized_only()
@app_commands.describe(member="Member to inspect")
async def warnings_list(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True)
    warns = get_warnings(member.id)
    if not warns:
        await interaction.followup.send(f"✅ **{member.display_name}** has no logged warnings.", ephemeral=True)
        return
    lines = []
    for w in warns:
        detail = w["infraction_codes"] or w["reason"] or "—"
        lines.append(f"**#{w['id']}** {w['created_at']} — {detail[:120]} • by {w['issued_by']}")
    embed = discord.Embed(
        title=f"⚠️ Warnings — {member.display_name} ({len(warns)} total)",
        description="\n".join(lines)[:4000],
        color=discord.Color.gold(),
    )
    embed.set_footer(text=f"{BOT_NAME} • warnings are shown as context during ban reviews")
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="unban", description=f"Lift an active {BOT_NAME} ban early (Discord + VRChat).")
@app_commands.checks.has_permissions(ban_members=True)
@authorized_only()
@app_commands.describe(member="Banned user to release")
async def unban_member(interaction: discord.Interaction, member: discord.User):
    await interaction.response.defer(ephemeral=True)
    ban = get_ban_by_discord_id(member.id)
    if not ban:
        await interaction.followup.send(f"❌ No active {BOT_NAME} ban found for **{member}**.", ephemeral=True)
        return

    results = []
    try:
        for guild in interaction.client.guilds:
            await guild.unban(member, reason=f"[{BOT_NAME}] manual unban by {interaction.user.display_name}")
        results.append("✅ Discord unban")
    except discord.NotFound:
        results.append("⚠️ Discord: user was not banned (already released)")
    except discord.Forbidden:
        results.append("❌ Discord unban failed — bot lacks Ban Members permission")
    except Exception as e:
        results.append(f"❌ Discord unban error: {e}")

    if ban.get("vrc_user_id"):
        for g in VRCHAT_GROUPS:
            try:
                ok, detail = await vrchat_unban_user(ban["vrc_user_id"], g["id"])
                results.append(f"{'✅' if ok else '❌'} VRChat ({g['name']}): {detail}")
            except Exception as e:
                results.append(f"❌ VRChat unban error ({g['name']}): {e}")

    deactivate_ban(ban["id"])
    embed = discord.Embed(
        title=f"🕊️ {member} unbanned",
        description="\n".join(results),
        color=discord.Color.green(),
    )
    embed.add_field(name="📋 Original reason", value=ban["reason"], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- APP COMMAND ERROR HANDLER -----------------
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Command locked: You lack the security clearance required to authorize this command."
    elif isinstance(error, app_commands.CheckFailure):
        if interaction.user and is_banned(interaction.user.id):
            msg = f"⛔ Access denied: you are currently banned from {BOT_NAME}."
        else:
            msg = f"⛔ Access denied: your signature is not on {BOT_NAME}'s authorized roster."
    else:
        print(f"Unhandled app command error: {error}")
        msg = f"⚠️ Command execution error: {error}"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.NotFound:
        pass  # Interaction token expired; nothing we can respond to

# ----------------- ENTRY POINT -----------------
if __name__ == "__main__":
    if not DISCORD_TOKEN:
        print("Error: DISCORD_TOKEN is missing from your .env file!")
    else:
        bot.run(DISCORD_TOKEN)
