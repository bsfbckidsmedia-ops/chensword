import os
import sqlite3
import asyncio
from datetime import datetime, timezone
from dotenv import load_dotenv

import discord
from discord import app_commands
from discord.ext import tasks

load_dotenv()
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")

DB_FILE = "chens_sword.db"

# FORCE_SYNC_COMMANDS: Set to True ONLY when you add new commands or alter descriptions.
# Leave as False during normal reboots to prevent Discord API rate-limiting blocks.
FORCE_SYNC_COMMANDS = False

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


# ----------------- RUNTIME SETTINGS -----------------
TOGGLEABLE_SETTINGS = {
    "background-sync": ("background_sync", "Member roster sync & analytics loop"),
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
