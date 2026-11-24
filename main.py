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
VRCHAT_GROUP_ID = os.getenv("VRCHAT_GROUP_ID")
VRCHAT_AUTH_COOKIE = os.getenv("VRCHAT_AUTH_COOKIE")
VRCHAT_TFA_COOKIE = os.getenv("VRCHAT_TFA_COOKIE")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
VRCHAT_TOTP_SECRET = os.getenv("VRCHAT_TOTP_SECRET")

DB_FILE = "chens_sword.db"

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
    
    # 7. VRChat group roster history
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS vrc_members (
            user_id TEXT PRIMARY KEY,
            display_name TEXT,
            status TEXT,
            first_seen TEXT,
            last_synced TEXT,
            is_member INTEGER DEFAULT 1,
            vrc_joined_at TEXT,
            last_post_read_at TEXT,
            subscribed_announcements INTEGER DEFAULT 0,
            subscribed_events INTEGER DEFAULT 0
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
VRCHAT_UA = "ChensSword/1.0 (Discord bot; contact: server admin)"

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

async def fetch_vrchat_group_members():
    """Return list of {name, status} for every member of the configured VRChat group."""
    if not VRCHAT_GROUP_ID or not _vrchat_cookies():
        raise RuntimeError("VRChat session not paired — set VRCHAT_AUTH_COOKIE (and VRCHAT_TFA_COOKIE) in .env, or VRCHAT_TOTP_SECRET for auto-auth.")
    cookies = _vrchat_cookies()
    members = []
    offset = 0
    reauthed = False
    async with aiohttp.ClientSession() as session:
        while True:
            async with session.get(
                f"{VRCHAT_API}/groups/{VRCHAT_GROUP_ID}/members",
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

async def fetch_vrchat_self_id() -> str:
    """Return the VRChat user ID of the authenticated account (excluded from member lists)."""
    cookies = _vrchat_cookies()
    async with aiohttp.ClientSession() as session:
        async with session.get(
            f"{VRCHAT_API}/groups/{VRCHAT_GROUP_ID}",
            cookies=cookies,
            headers={"User-Agent": VRCHAT_UA},
        ) as r:
            if r.status != 200:
                return ""
            data = await r.json()
            return (data.get("myMember") or {}).get("userId") or ""


# ----------------- GEMINI AI -----------------
_gemini_histories = {}  # (guild_id, channel_id, user_id) -> list of content turns
GEMINI_SYSTEM_PROMPT = "You are Chen's Sword, an AI assistant embedded in the Hoppous Discord community server. Be concise, friendly, and helpful. Keep answers under 1500 characters when possible."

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
def sync_vrc_members_to_db(members: list, self_id: str = ""):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    # The API never returns the caller — don't mark our own account as having left
    if self_id:
        cursor.execute('UPDATE vrc_members SET is_member = 0 WHERE user_id != ?', (self_id,))
        cursor.execute('UPDATE vrc_members SET is_member = 1 WHERE user_id = ?', (self_id,))
    else:
        cursor.execute('UPDATE vrc_members SET is_member = 0')
    for m in members:
        if not m.get("id"):
            continue
        cursor.execute('''
            INSERT INTO vrc_members (user_id, display_name, status, first_seen, last_synced, is_member,
                                     vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events)
            VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                display_name = excluded.display_name,
                status = excluded.status,
                last_synced = excluded.last_synced,
                is_member = 1,
                vrc_joined_at = excluded.vrc_joined_at,
                last_post_read_at = excluded.last_post_read_at,
                subscribed_announcements = excluded.subscribed_announcements,
                subscribed_events = excluded.subscribed_events
        ''', (m["id"], m["name"], m["status"], now, now,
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

    async def on_ready(self):
        init_db()
        print(f"Chen's Sword is active! Connected to Discord as: {self.user}")
        
        if not self.auto_sync_discord_roster.is_running():
            self.auto_sync_discord_roster.start()
        if not self.vrc_roster_sync.is_running():
            self.vrc_roster_sync.start()
        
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
        print("Chen's Sword is performing an automatic sync and logging analytics...")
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
        try:
            members = await fetch_vrchat_group_members()
            self_id = await fetch_vrchat_self_id()
            sync_vrc_members_to_db(members, self_id)
            print(f"VRChat roster synced: {len(members)} members cached to database.")
        except Exception as e:
            print(f"VRChat roster sync failed: {e}")

bot = ChensSword()

# ----------------- ACCESS CONTROL -----------------
def authorized_only():
    async def predicate(interaction: discord.Interaction) -> bool:
        return is_authorized_user(interaction.user.id)
    return app_commands.check(predicate)

# ----------------- ADMIN COMMANDS (CONFIG & MANAGEMENT) -----------------
@bot.tree.command(name="setup-alerts", description="Set the text channel where Chen's Sword pings VC joins.")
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

def search_vrc_members(query: str, limit: int = 10):
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute('''
        SELECT user_id, display_name, status, first_seen, last_synced, is_member,
               vrc_joined_at, last_post_read_at, subscribed_announcements, subscribed_events
        FROM vrc_members
        WHERE display_name LIKE ?
        ORDER BY is_member DESC, display_name
        LIMIT ?
    ''', (f"%{query}%", limit))
    rows = cursor.fetchall()
    conn.close()
    return rows


# ----------------- VRCHAT GROUP ROSTER -----------------
@bot.tree.command(name="vrc-members", description="View the current roster of the linked VRChat group, with live online status.")
@authorized_only()
async def vrc_members(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        members = await fetch_vrchat_group_members()
    except Exception as e:
        await interaction.followup.send(f"⚠️ VRChat API error: {e}", ephemeral=True)
        return
    if not members:
        await interaction.followup.send("🕶️ No members found in the configured VRChat group.", ephemeral=True)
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
        title="🕶️ VRChat Group Roster",
        description=description,
        color=discord.Color.dark_purple(),
    )
    embed.add_field(name="👥 Total Members", value=str(len(members)), inline=True)
    embed.add_field(name="🟢 Online Now", value=str(len(online)), inline=True)
    embed.set_footer(text="Powered by VRChat API • statuses refresh on each command use")
    await interaction.followup.send(embed=embed, ephemeral=True)

@bot.tree.command(name="vrc-find", description="Look up a VRChat group member and view their engagement metrics.")
@authorized_only()
@app_commands.describe(member="Name or partial name to search for")
async def vrc_find(interaction: discord.Interaction, member: str):
    await interaction.response.defer(ephemeral=True)
    rows = search_vrc_members(member.strip())
    if not rows:
        await interaction.followup.send(f"🔍 No VRChat group member matching **{member}** found in the database yet. The roster syncs hourly — try again shortly.", ephemeral=True)
        return

    def fmt_date(value):
        return value[:10] if value else "Unknown"

    for row in rows[:5]:
        (user_id, name, status, first_seen, last_synced, is_member,
         vrc_joined, last_read, sub_ann, sub_evt) = row
        embed = discord.Embed(title=f"🕶️ {name}", color=discord.Color.dark_purple())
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
@bot.tree.command(name="ask", description="Ask Chen's Sword AI anything (remembers the conversation per user).")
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
    embed.set_author(name=f"Chen's Sword AI — {interaction.user.display_name}")
    embed.set_footer(text="Context resets on bot restart • /ask reset:true to clear memory")
    await interaction.followup.send(embed=embed, ephemeral=True)

# ----------------- BROADCAST & PERSONALIZED MESSAGE CORE -----------------
@bot.tree.command(name="dm-user", description="Transmit a direct messaging notice to a member via Chen's Sword.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def dm_user(interaction: discord.Interaction, target: discord.Member, message: str):
    await interaction.response.defer(ephemeral=True)
    try:
        embed = discord.Embed(title="⚔️ Notification from Chen's Sword", description=message, color=discord.Color.gold())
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
    embed.set_footer(text=f"Automated dispatch via Chen's Sword Core • Targeted role: {role.name}")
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
        await interaction.response.send_message(f"❌ Chen's Sword lacks permission to post in {channel.mention}.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"⚠️ Transmission error: {e}", ephemeral=True)

# ----------------- AUTHORIZED ROSTER MANAGEMENT -----------------
@bot.tree.command(name="authorize-user", description="Grant a member access to Chen's Sword commands.")
@app_commands.checks.has_permissions(administrator=True)
async def authorize_user(interaction: discord.Interaction, target: discord.Member):
    add_authorized_user(target.id)
    await interaction.response.send_message(f"🗡️ **{target.display_name}** has been granted access to Chen's Sword commands.", ephemeral=True)

@bot.tree.command(name="deauthorize-user", description="Revoke a member's access to Chen's Sword commands.")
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

@bot.tree.command(name="true", description="Enable a Chen's Sword runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to enable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def enable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "true")
    await interaction.response.send_message(f"🟢 **{label}** enabled.", ephemeral=True)

@bot.tree.command(name="false", description="Disable a Chen's Sword runtime feature.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
@app_commands.describe(feature="Feature to disable")
@app_commands.choices(feature=_FEATURE_CHOICES)
async def disable_feature(interaction: discord.Interaction, feature: str):
    db_key, label = TOGGLEABLE_SETTINGS[feature]
    set_setting(db_key, "false")
    await interaction.response.send_message(f"🔴 **{label}** disabled.", ephemeral=True)

# ----------------- SYSTEM CONTROL -----------------
@bot.tree.command(name="shutdown", description="Power down Chen's Sword Core.")
@app_commands.checks.has_permissions(administrator=True)
@authorized_only()
async def shutdown(interaction: discord.Interaction):
    await interaction.response.send_message("🗡️ Powering down Chen's Sword Core. Goodbye!", ephemeral=True)
    await asyncio.sleep(1)
    await bot.close()

# ----------------- APP COMMAND ERROR HANDLER -----------------
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        msg = "❌ Command locked: You lack the security clearance required to authorize this command."
    elif isinstance(error, app_commands.CheckFailure):
        msg = "⛔ Access denied: your signature is not on Chen's Sword's authorized roster."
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
