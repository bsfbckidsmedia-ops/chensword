# Chen's Sword

Discord bot for the Angel Hoppous community — slash commands, VRChat group tracking, AI chat, and cross-server announcement relay. Runs 24/7 on a Google Cloud e2-micro VM via systemd.

## Commands

| Command | Access | Purpose |
|---|---|---|
| `/setup-alerts` | admin + roster | Map VC alert channel (currently unused) |
| `/analytics-summary` | roster | Server member/voice stats from SQLite |
| `/dm-user` | admin + roster | DM a member |
| `/broadcast-role` | admin + roster | Post announcement embed to a channel, relays to webhook if configured |
| `/set-relay` / `/remove-relay` | admin + roster | Forward announcements to another server's webhook |
| `/authorize-user` / `/deauthorize-user` / `/authorized-list` | admin | Manage command access roster |
| `/true` / `/false` | admin + roster | Toggle runtime features (`background-sync`, `vrc-sync`) |
| `/shutdown` | admin + roster | Power down the bot |
| `/vrc-members` | roster | Live VRChat group roster with status (group picker when multiple configured) |
| `/vrc-find` | roster | Look up a member's engagement metrics from DB (optional group filter) |
| `/ask` | roster | Gemini AI chat (per-user memory, `reset:true` clears) |
| `/ban` | ban perm + roster | Ban member from Discord server AND VRChat group; modal for reason, 5–30 day presets, auto-expiry |
| `/unban` | ban perm + roster | Lift an active ban early (Discord + VRChat) |

## Running a second instance (e.g. "Omega")

Same codebase — differentiate via env vars:

```
BOT_NAME=Omega
DB_FILE=omega.db
DISCORD_TOKEN=<omega bot token>
```

Deploy as a second directory (`/opt/omega`) + second systemd service with its own `.env` and database. VRChat/Gemini credentials can be shared. Banned users are blocked from all commands via `tree.interaction_check`; expired bans auto-release Discord + VRChat every 15 min.

## Stack

- `discord.py` 2.7 + `app_commands` (slash commands)
- SQLite (`chens_sword.db`) — members, analytics, authorized roster, settings, VRChat roster
- VRChat API — group roster sync (hourly), TOTP auto-auth
- Google Gemini API — `/ask` chat
- systemd service (`chens_sword.service`) — auto-restart

## Configuration (`.env`, never committed)

```
DISCORD_TOKEN=...
VRCHAT_USERNAME=...
VRCHAT_PASSWORD=...
VRCHAT_GROUP_ID=grp_...
VRCHAT_GROUP_NAME=Angel Hoppous   # optional display name
VRCHAT_GROUP_ID_2=grp_...         # optional second group
VRCHAT_GROUP_NAME_2=The Hoppou of the Stars
VRCHAT_GROUP_ID_3=grp_...         # optional third group
VRCHAT_AUTH_COOKIE=...      # session cookie (auto-refreshed)
VRCHAT_TFA_COOKIE=...       # 2FA token (~30 day expiry, auto-renewed via TOTP)
VRCHAT_TOTP_SECRET=...      # base32 secret for auto 2FA
GEMINI_API_KEY=...
GEMINI_MODEL=gemini-3.5-flash
BOT_NAME=Chen's Sword        # optional, shown in embeds/commands
DB_FILE=chens_sword.db       # optional, for multi-instance deployments
```

## Updating the VM

```bash
cd /opt/chens_sword
git fetch origin && git reset --hard origin/main   # or unzip a deploy package
./venv/bin/pip install -r requirements.txt          # if deps changed
sudo systemctl restart chens_sword
sudo journalctl -u chens_sword -f                   # verify startup + command sync
```

New/changed slash commands require `FORCE_SYNC_COMMANDS = True` in `main.py` for one restart (syncs instantly per-guild), then set back to `False`.

## VRChat 2FA re-pairing (rare — only if TOTP secret is lost)

```bash
py _vrc_pair3.py          # triggers email OTP
py _vrc_pair3.py <code>   # prints fresh cookies for .env
```
