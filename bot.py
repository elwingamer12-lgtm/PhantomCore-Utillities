"""
Minecraft Discord Bot
----------------
Features: server status, moderation, full logging, tickets, staff applications,
and Minecraft integration (status, chat bridge, logs, whitelist, linking).

You only need to edit the .env file. Everything else is set up with /setup
commands inside Discord.
"""

import asyncio
import copy
import datetime as dt
import io
import json
import os
import random
import re
import sys
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import aiohttp
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

import dashboard
import minecraft

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")  # optional: free Postgres (e.g. Neon) so data survives restarts

# ---------------------------------------------------------------------------
# DATA STORAGE (a simple JSON file, created automatically)
# ---------------------------------------------------------------------------
DATA_FILE = Path(os.getenv("DATA_PATH", "data.json"))  # on Render: set DATA_PATH=/data/data.json (persistent disk)
DEFAULTS = {
    "channels": {},     # log type -> channel id
    "staff_role": None,
    "session_role": None,
    "warnings": {},     # "guildid:userid" -> list of warnings
    "links": {},        # discord user id -> minecraft name
    "mc_state": {},     # last known server status
    "status_msg": None,
    "ticket_types": [{"name": "General Support", "emoji": "🎫", "category_id": None}],
    "ticket_panels": [],  # [channel_id, message_id] of every posted panel
    "ticket_menu_channel": None,  # channel where the ticket menu is posted
    "applications": [],  # [{"name", "emoji", "description", "questions": [...]}]
    "application_panels": [],  # [channel_id, message_id] of posted application menus
    "application_menu_channel": None,
    "case_counter": 0,        # moderation case numbers
    "ticket_counter": 0,      # ticket numbers
    "texts": {},              # per server: custom message texts (edited in the dashboard)
    "welcome": {"enabled": False, "channel": None, "title": "Welcome!",
                "text": "Welcome {user} to **{server}**! You are member #{count}.\nRead the rules and have fun.",
                "dm": "", "goodbye_enabled": False, "goodbye_channel": None,
                "goodbye_text": "**{name}** left the server. We're now at {count} members.", "autoroles": []},
    "automod": {"enabled": False, "invites": True, "links": False, "allowed_domains": [], "words": [],
                "spam": False, "spam_msgs": 5, "spam_secs": 5, "mentions": 0, "action": "delete",
                "timeout_min": 10, "ignore_staff": True},
    "responses": [],          # per server: auto replies [{"trigger", "reply", "exact"}]
    "audit": [],              # per server: recent dashboard changes
    "leveling": {"enabled": False, "channel": None, "message": "GG {user}, you reached **level {level}**!",
                 "cooldown": 60, "xp_min": 15, "xp_max": 25, "rewards": {}},
    "xp": {},                 # per server: user id -> XP
    "starboard": {"enabled": False, "channel": None, "threshold": 3, "emoji": "⭐", "posted": {}},
    "stickies": {},           # per server: channel id -> {"text", "last"}
    "schedules": [],          # per server: repeating announcements
}


_db_pool = ThreadPoolExecutor(max_workers=1)  # one worker = saves happen in order


def _db_connect():
    import psycopg2
    conn = psycopg2.connect(DATABASE_URL)
    with conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS bot_data (id INT PRIMARY KEY, body TEXT NOT NULL)")
    return conn


def _db_load():
    """Returns the saved data, or None if the database is empty. Raises if it can't connect."""
    conn = _db_connect()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT body FROM bot_data WHERE id = 1")
            row = cur.fetchone()
    finally:
        conn.close()
    return json.loads(row[0]) if row else None


def _db_save(body):
    try:
        conn = _db_connect()
        try:
            with conn, conn.cursor() as cur:
                cur.execute("INSERT INTO bot_data (id, body) VALUES (1, %s) "
                            "ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body", (body,))
        finally:
            conn.close()
    except Exception as ex:
        print("Database save failed:", repr(ex))


# Settings that are separate for every server. Everything else (warnings, counters...) is shared.
PER_GUILD_KEYS = ("channels", "staff_role", "session_role", "ticket_types", "ticket_panels",
                  "ticket_menu_channel", "applications", "application_panels",
                  "application_menu_channel", "status_msg", "texts",
                  "welcome", "automod", "responses", "audit", "leveling", "xp", "starboard", "stickies", "schedules")
PER_GUILD = {k: DEFAULTS[k] for k in PER_GUILD_KEYS}
CUR_GUILD = ContextVar("cur_guild", default=None)  # which server the current command/event belongs to


class Data(dict):
    """data["channels"] etc. automatically mean 'the current server's channels'."""

    def _slot(self):
        gid = CUR_GUILD.get()
        if gid is None:
            return None
        return dict.setdefault(self, "guilds", {}).setdefault(str(gid), {})

    def __getitem__(self, key):
        if key in PER_GUILD:
            slot = self._slot()
            if slot is None:  # no server known (startup): give a harmless default
                return copy.deepcopy(PER_GUILD[key])
            if key not in slot:
                slot[key] = copy.deepcopy(PER_GUILD[key])
            return slot[key]
        return dict.__getitem__(self, key)

    def __setitem__(self, key, value):
        if key in PER_GUILD:
            slot = self._slot()
            if slot is None:
                raise RuntimeError(f"Tried to save '{key}' without knowing which server.")
            slot[key] = value
        else:
            dict.__setitem__(self, key, value)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default


def load_data():
    data = None
    if DATABASE_URL:
        data = _db_load()  # if this fails the bot stops instead of starting with empty data
        if data is not None:
            print("Loaded data from the database.")
    if data is None:
        data = json.loads(DATA_FILE.read_text()) if DATA_FILE.exists() else {}
    data.setdefault("guilds", {})
    legacy = {k: data.pop(k) for k in PER_GUILD_KEYS if k in data}
    if legacy and "_legacy" not in data:
        data["_legacy"] = legacy  # old single-server setup, handed to its server in on_ready
    for key, value in DEFAULTS.items():
        if key not in PER_GUILD_KEYS:
            data.setdefault(key, copy.deepcopy(value))
    return Data(data)


def save_data():
    body = json.dumps(data, indent=2)
    try:
        DATA_FILE.write_text(body)
    except OSError as ex:
        print("Couldn't write data.json:", ex)
    if DATABASE_URL:
        _db_pool.submit(_db_save, body)


data = load_data()

# Every place the bot can send logs. Set with /setup channel
CHANNEL_KINDS = [
    ("Moderation logs (warn/kick/ban/timeout)", "mod_logs"),
    ("Member logs (join/leave/roles/nicknames)", "member_logs"),
    ("Message logs (edits/deletes)", "message_logs"),
    ("Server logs (channels/voice)", "server_logs"),
    ("Server status", "status"),
    ("Ticket category (pick a CATEGORY)", "ticket_category"),
    ("Ticket transcripts", "ticket_logs"),
    ("Staff applications", "applications"),
    ("Minecraft join/leave logs", "mc_join"),
    ("Minecraft chat bridge", "mc_chat"),
    ("Minecraft death logs", "mc_death"),
    ("Minecraft command logs", "mc_command"),
    ("Minecraft staff calls", "mc_modcall"),
    ("Whitelist requests", "whitelist"),
]

# ---------------------------------------------------------------------------
# BOT SETUP
# ---------------------------------------------------------------------------
intents = discord.Intents.default()
intents.members = True          # needed for join/leave logs
intents.message_content = True  # needed to show deleted/edited message text


class GuildTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction):
        CUR_GUILD.set(interaction.guild_id)
        return True


async def _remember_guild(self, interaction: discord.Interaction):
    CUR_GUILD.set(interaction.guild_id)  # buttons, dropdowns and pop-ups know their server too
    return True


discord.ui.View.interaction_check = _remember_guild
discord.ui.Modal.interaction_check = _remember_guild


class ERLCBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents, tree_cls=GuildTree)
        self.http_session: aiohttp.ClientSession | None = None

    async def setup_hook(self):
        self.http_session = aiohttp.ClientSession()
        port = os.getenv("PORT")  # Render web services give us a PORT; answer pings so the service stays awake
        if port:
            site_app = web.Application()
            site_app.router.add_get("/health", lambda request: web.Response(text="Bot is running"))
            missing = [n for n in ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "DASHBOARD_URL")
                       if not os.getenv(n)]
            print("Dashboard: ON" if dashboard.ENABLED else f"Dashboard: OFF (missing: {', '.join(missing)})")
            if dashboard.ENABLED:  # website dashboard (needs DISCORD_CLIENT_ID / SECRET / DASHBOARD_URL)
                dashboard.register(site_app, bot, data, save_data, CHANNEL_KINDS,
                                   refresh_application_panels, refresh_ticket_panels, CUR_GUILD.set, dash_mod, level_of)
            else:
                site_app.router.add_get("/", lambda request: web.Response(text="Bot is running"))
            runner = web.AppRunner(site_app)
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", int(port)).start()
        # Persistent views = buttons that keep working after a restart
        self.add_view(TicketPanel())
        self.add_view(CloseTicketView())
        self.add_view(ApplicationMenu())
        self.add_view(ReviewView())
        minecraft.start()
        await self.tree.sync()
        bg_tick.start()

    async def close(self):
        if self.http_session:
            await self.http_session.close()
        await super().close()


bot = ERLCBot()


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------
COLORS = {
    "success": 0x57F287, "error": 0xED4245, "warn": 0xFEE75C, "info": 0x5865F2,
    "orange": 0xE67E22, "muted": 0x95A5A6, "purple": 0x9B59B6, "blue": 0x3498DB,
}


def avatar_of(obj):
    """Avatar URL of a user/member, or the icon URL of a server (None if it has none)."""
    if obj is None:
        return None
    if hasattr(obj, "display_avatar"):
        return obj.display_avatar.url
    icon = getattr(obj, "icon", None)
    return icon.url if icon else None


def emb(title, desc="", color=0x5865F2, fields=None, *, author=None, thumbnail=None, image=None,
        footer_text=None, footer_icon=None):
    """The bot's standard embed. `author`/`thumbnail` accept a user, member or server."""
    title = title if not title or len(title) <= 256 else title[:255] + "…"
    desc = desc if not desc or len(desc) <= 4096 else desc[:4095] + "…"
    e = discord.Embed(title=title, description=desc, color=color, timestamp=discord.utils.utcnow())
    for name, value, inline in (fields or []):
        e.add_field(name=name, value=str(value)[:1024] or "—", inline=inline)
    if author is not None:
        if isinstance(author, str):
            e.set_author(name=author)
        else:
            e.set_author(name=getattr(author, "display_name", None) or getattr(author, "name", str(author)),
                         icon_url=avatar_of(author))
    thumb = thumbnail if isinstance(thumbnail, str) else avatar_of(thumbnail)
    if thumb:
        e.set_thumbnail(url=thumb)
    if image:
        e.set_image(url=image)
    if footer_text is None and bot.user:
        footer_text = bot.user.name
        footer_icon = footer_icon or bot.user.display_avatar.url
    if footer_text:
        e.set_footer(text=footer_text, icon_url=footer_icon)
    return e


def bar(current, total, width=10):
    """A little progress bar like ▰▰▰▱▱▱▱▱▱▱"""
    total = max(total, 1)
    filled = max(0, min(width, round(width * current / total)))
    return "▰" * filled + "▱" * (width - filled)


def fmt_time(when):
    """'October 25, 2026 4:43 PM' plus '(3 days ago)'."""
    return f"{discord.utils.format_dt(when, 'f')}\n({discord.utils.format_dt(when, 'R')})"


def fmt_duration(delta):
    secs = int(delta.total_seconds())
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = [f"{n}{u}" for n, u in ((d, "d"), (h, "h"), (m, "m")) if n]
    return " ".join(parts) or f"{s}s"


def fmt_minutes(minutes):
    return fmt_duration(dt.timedelta(minutes=minutes))


def quote(text):
    """Turn text into a Discord quote block."""
    lines = (text or "—").splitlines() or ["—"]
    return "\n".join("> " + line for line in lines)[:1000]


def join_limited(items, sep=", ", limit=1000):
    """Join items but stop (with '+N more') before the Discord field limit."""
    out, used = [], 0
    for i, item in enumerate(items):
        extra = len(item) + (len(sep) if out else 0)
        if used + extra > limit - 20:
            out.append(f"… +{len(items) - i} more")
            break
        out.append(item)
        used += extra
    return sep.join(out) if out else "—"


def fill(text, **vars):
    """Replace {placeholders}; unknown ones are left as they are."""
    return re.sub(r"\{(\w+)\}", lambda m: str(vars.get(m.group(1), m.group(0))), text)


def T(key, field="description", **vars):
    """A message text: this server's custom version from the dashboard, or the default."""
    custom = (data["texts"].get(key) or {}).get(field)
    return fill(custom or dashboard.TEXTS[key][field], **vars)


def chunks(text, size=2000):
    """Cut text into pieces that fit in one Discord message."""
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        cut = cut if cut > size // 2 else size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    return out + ([text] if text.strip() else [])


def next_case():
    data["case_counter"] += 1
    save_data()
    return data["case_counter"]


async def send_log(guild, kind, embed, **kwargs):
    """Send an embed to whichever channel is configured for `kind`."""
    CUR_GUILD.set(guild.id)
    cid = data["channels"].get(kind)
    channel = guild.get_channel(cid) if cid else None
    if channel:
        try:
            await channel.send(embed=embed, **kwargs)
        except discord.Forbidden:
            print(f"Missing permission to send in #{channel.name}")


def is_staff(member: discord.Member):
    CUR_GUILD.set(member.guild.id)
    if member.guild_permissions.administrator:
        return True
    rid = data["staff_role"]
    return bool(rid and any(r.id == rid for r in member.roles))


def staff_only():
    async def predicate(interaction: discord.Interaction):
        if is_staff(interaction.user):
            return True
        raise app_commands.CheckFailure("You need the staff role to use this.")
    return app_commands.check(predicate)


def hierarchy_problem(interaction, target):
    if isinstance(target, discord.Member):
        if target.id == interaction.user.id:
            return "You can't do that to yourself."
        if (target.top_role >= interaction.user.top_role
                and interaction.user.id != interaction.guild.owner_id):
            return "That person's highest role is equal to or above yours."
    return None


def bot_problem(interaction, target, permission, action):
    """Check that the bot itself is allowed to do this. Returns a message if not."""
    guild = interaction.guild
    perms = guild.me.guild_permissions
    if not (perms.administrator or getattr(perms, permission)):
        nice = permission.replace("_", " ").title()
        return f"❌ I'm missing the **{nice}** permission. Give my role that permission in Server Settings → Roles."
    if isinstance(target, discord.Member):
        if target.id == guild.owner_id:
            return f"❌ I can't {action} the server owner."
        if target.guild_permissions.administrator and permission == "moderate_members":
            return "❌ Discord doesn't allow timing out members who have the Administrator permission."
        if target.top_role >= guild.me.top_role:
            return (f"❌ I can't {action} {target.mention} because my role is not above theirs. "
                    "In Server Settings → Roles, drag my role higher.")
    return None


async def mod_log(guild, action, target, moderator, reason, color, extra=None, case=True):
    """Post a moderation log. Returns the case number."""
    number = next_case() if case else None
    fields = [
        ("User", f"{target.mention}\n`{target.id}`", True),
        ("Moderator", f"{moderator.mention}\n`{moderator.id}`" if moderator else "Unknown", True),
        ("Reason", quote(reason or "No reason given"), False),
    ]
    created = getattr(target, "created_at", None)
    if created:
        fields.append(("Account created", discord.utils.format_dt(created, "R"), True))
    joined = getattr(target, "joined_at", None)
    if joined:
        fields.append(("Joined server", discord.utils.format_dt(joined, "R"), True))
    fields += extra or []
    title = action + (f"  •  Case #{number}" if number else "")
    await send_log(guild, "mod_logs", emb(title, color=color, fields=fields, author=moderator, thumbnail=target))
    return number


def dm_embed(guild, title, reason, color, extra=None):
    """The DM a member receives when staff take action against them."""
    fields = [("Server", guild.name, True)] + (extra or []) + [("Reason", quote(reason), False)]
    return emb(title, f"A moderation action was taken against you in **{guild.name}**.", color, fields,
               thumbnail=guild, footer_text="If you think this was a mistake, please contact the staff team.")


def mod_reply(title, target, reason, color, case=None, extra=None, moderator=None):
    """The public embed shown in chat after a moderation command."""
    fields = [("User", f"{target.mention}\n`{target.id}`", True)]
    if case:
        fields.append(("Case", f"#{case}", True))
    fields += extra or []
    fields.append(("Reason", quote(reason), False))
    return emb(title, color=color, fields=fields, thumbnail=target, author=moderator)


async def try_dm(user, embed):
    try:
        await user.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        pass


async def recent_audit(guild, action, target_id):
    """Look for a very recent audit log entry (used to detect manual kicks/bans)."""
    try:
        async for entry in guild.audit_logs(limit=6, action=action):
            age = (discord.utils.utcnow() - entry.created_at).total_seconds()
            if entry.target and entry.target.id == target_id and age < 15:
                return entry
    except discord.Forbidden:
        pass
    return None


# ---------------------------------------------------------------------------
# GLOBAL ERROR HANDLER
# ---------------------------------------------------------------------------
@bot.tree.error
async def on_app_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.CommandInvokeError):
        error = error.original
    if isinstance(error, app_commands.CheckFailure):
        msg = str(error) or "You can't use this command."
    elif isinstance(error, discord.Forbidden):
        msg = ("❌ Discord blocked that: I'm missing a permission, or my role is below theirs. "
               "In Server Settings → Roles, drag my role higher and make sure it has the right permission.")
        print("Forbidden:", repr(error))
    else:
        msg = f"Something went wrong: {error}"
        print("Command error:", repr(error))
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


def claim_legacy():
    """The old single-server setup is given to the server it belongs to."""
    leg = dict.get(data, "_legacy")
    if not leg:
        return
    ids = list((leg.get("channels") or {}).values()) + [leg.get("staff_role"), leg.get("session_role")]
    owner = next((g for g in bot.guilds if any(i and (g.get_channel(i) or g.get_role(i)) for i in ids)), None)
    if owner is None and len(bot.guilds) == 1:
        owner = bot.guilds[0]
    if owner and str(owner.id) not in data["guilds"]:
        data["guilds"][str(owner.id)] = {**copy.deepcopy(PER_GUILD), **leg}
        dict.pop(data, "_legacy", None)
        save_data()
        print(f"Moved the old setup to {owner.name}")


@bot.event
async def on_ready():
    claim_legacy()
    print(f"Logged in as {bot.user} — in {len(bot.guilds)} server(s)")
    await bot.change_presence(activity=discord.Activity(
        type=discord.ActivityType.watching, name="the server • /help"))


# ---------------------------------------------------------------------------
# /setup  (admin only)
# ---------------------------------------------------------------------------
setup = app_commands.Group(name="setup", description="Configure the bot",
                           default_permissions=discord.Permissions(administrator=True))


@setup.command(name="channel", description="Choose where a type of log/post goes")
@app_commands.describe(kind="What this channel is for", channel="The channel (or category for tickets)")
@app_commands.choices(kind=[app_commands.Choice(name=n, value=v) for n, v in CHANNEL_KINDS])
async def setup_channel(interaction: discord.Interaction, kind: app_commands.Choice[str],
                        channel: discord.abc.GuildChannel):
    if kind.value == "ticket_category" and not isinstance(channel, discord.CategoryChannel):
        return await interaction.response.send_message(
            "❌ That's a normal channel. Please pick a **category** (the folder icon).", ephemeral=True)
    data["channels"][kind.value] = channel.id
    save_data()
    await interaction.response.send_message(f"✅ **{kind.name}** → {channel.mention}", ephemeral=True)


@setup.command(name="staffrole", description="Set which role counts as staff")
async def setup_staffrole(interaction: discord.Interaction, role: discord.Role):
    data["staff_role"] = role.id
    save_data()
    await interaction.response.send_message(f"✅ Staff role set to {role.mention}", ephemeral=True)


@setup.command(name="sessionrole", description="Set the role pinged when the server is online")
async def setup_sessionrole(interaction: discord.Interaction, role: discord.Role):
    data["session_role"] = role.id
    save_data()
    await interaction.response.send_message(f"✅ Session ping role set to {role.mention}", ephemeral=True)


@setup.command(name="view", description="Show the current setup")
async def setup_view(interaction: discord.Interaction):
    names = {v: n.split(" (")[0] for n, v in CHANNEL_KINDS}
    missing = 0

    def show(key):
        nonlocal missing
        cid = data["channels"].get(key)
        if not cid:
            missing += 1
        return f"<#{cid}>" if cid else "❌ Not set"

    groups = [("📜 Logs", ["mod_logs", "member_logs", "message_logs", "server_logs"]),
              ("🎟️ Tickets & Applications", ["ticket_category", "ticket_logs", "applications"]),
              ("⛏️ Minecraft", ["status", "mc_join", "mc_chat", "mc_death", "mc_command", "mc_modcall", "whitelist"])]
    fields = [(title, "\n".join(f"**{names[k]}:** {show(k)}" for k in keys), False) for title, keys in groups]
    sr, ses = data["staff_role"], data["session_role"]
    missing += (not sr) + (not ses)
    fields.append(("👥 Roles", f"**Staff role:** {f'<@&{sr}>' if sr else '❌ Not set'}\n"
                              f"**Server ping role:** {f'<@&{ses}>' if ses else '❌ Not set'}", False))
    fields.append(("🔌 Minecraft", "✅ Address set" if minecraft.ADDRESS else "❌ Missing in `.env`", True))
    fields.append(("🎫 Ticket types", f"**{len(data['ticket_types'])}**", True))
    fields.append(("📋 Applications", f"**{len(data['applications'])}**", True))
    desc = ("✅ **Everything is set up!**" if not missing and minecraft.ADDRESS
            else f"⚠️ **{missing + (not minecraft.ADDRESS)} item(s) still need setup.**")
    await interaction.response.send_message(embed=emb(
        "⚙️ Bot Setup", desc, COLORS["success"] if not missing and minecraft.ADDRESS else COLORS["warn"],
        fields, thumbnail=interaction.guild), ephemeral=True)


bot.tree.add_command(setup)


DIVIDER = "▬" * 18


def color_bar(current, total, width=10):
    total = max(total, 1)
    filled = max(0, min(width, round(width * current / total)))
    return "🟩" * filled + "⬛" * (width - filled)


# ---------------------------------------------------------------------------
# MODERATION
# ---------------------------------------------------------------------------
@bot.tree.command(name="warn", description="Warn a member")
@staff_only()
async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
    problem = hierarchy_problem(interaction, member)
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    key = f"{interaction.guild.id}:{member.id}"
    entry = {"reason": reason, "mod": interaction.user.id, "time": discord.utils.utcnow().isoformat()}
    data["warnings"].setdefault(key, []).append(entry)
    save_data()
    count = len(data["warnings"][key])
    extra = [("Total warnings", f"**{count}**", True)]
    case = await mod_log(interaction.guild, "⚠️ Member Warned", member, interaction.user, reason,
                         COLORS["warn"], extra)
    entry["case"] = case
    save_data()
    await try_dm(member, dm_embed(interaction.guild, "⚠️ You have been warned", reason, COLORS["warn"],
                                  [("Warnings", f"**{count}**", True)]))
    await interaction.response.send_message(embed=mod_reply(
        "⚠️ Member Warned", member, reason, COLORS["warn"], case, extra, interaction.user))


@bot.tree.command(name="warnings", description="See a member's warnings")
@staff_only()
async def warnings(interaction: discord.Interaction, member: discord.Member):
    items = data["warnings"].get(f"{interaction.guild.id}:{member.id}", [])
    if not items:
        return await interaction.response.send_message(
            embed=emb(f"✅ No warnings — {member.display_name}", f"{member.mention} has a clean record.",
                      COLORS["success"], thumbnail=member), ephemeral=True)
    blocks = []
    for i, w in enumerate(items, 1):
        when = dt.datetime.fromisoformat(w["time"])
        case = f" • Case #{w['case']}" if w.get("case") else ""
        blocks.append(f"**Warning {i}**{case} • {discord.utils.format_dt(when, 'R')}\n"
                      f"{quote(w['reason'])}\n*by <@{w['mod']}>*")
    await interaction.response.send_message(
        embed=emb(f"⚠️ Warnings — {member.display_name}", "\n\n".join(blocks)[:4000], COLORS["warn"],
                  [("Total", f"**{len(items)}**", True), ("User ID", f"`{member.id}`", True)],
                  thumbnail=member), ephemeral=True)


@bot.tree.command(name="clearwarnings", description="Clear all of a member's warnings")
@staff_only()
async def clearwarnings(interaction: discord.Interaction, member: discord.Member):
    removed = len(data["warnings"].pop(f"{interaction.guild.id}:{member.id}", []))
    save_data()
    case = await mod_log(interaction.guild, "🧹 Warnings Cleared", member, interaction.user,
                         f"{removed} warning(s) removed", COLORS["muted"])
    await interaction.response.send_message(embed=mod_reply(
        "🧹 Warnings Cleared", member, f"{removed} warning(s) removed", COLORS["muted"], case,
        moderator=interaction.user), ephemeral=True)


@bot.tree.command(name="kick", description="Kick a member")
@staff_only()
async def kick(interaction: discord.Interaction, member: discord.Member, reason: str = "No reason given"):
    problem = hierarchy_problem(interaction, member) or bot_problem(interaction, member, "kick_members", "kick")
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    await try_dm(member, dm_embed(interaction.guild, "👢 You have been kicked", reason, COLORS["orange"]))
    await member.kick(reason=f"{interaction.user}: {reason}")
    case = await mod_log(interaction.guild, "👢 Member Kicked", member, interaction.user, reason, COLORS["orange"])
    await interaction.response.send_message(embed=mod_reply(
        "👢 Member Kicked", member, reason, COLORS["orange"], case, moderator=interaction.user))


@bot.tree.command(name="ban", description="Ban a user")
@staff_only()
async def ban(interaction: discord.Interaction, user: discord.User, reason: str = "No reason given"):
    problem = hierarchy_problem(interaction, user) or bot_problem(interaction, user, "ban_members", "ban")
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    await try_dm(user, dm_embed(interaction.guild, "🔨 You have been banned", reason, COLORS["error"]))
    await interaction.guild.ban(user, reason=f"{interaction.user}: {reason}", delete_message_seconds=0)
    case = await mod_log(interaction.guild, "🔨 Member Banned", user, interaction.user, reason, COLORS["error"])
    await interaction.response.send_message(embed=mod_reply(
        "🔨 Member Banned", user, reason, COLORS["error"], case, moderator=interaction.user))


@bot.tree.command(name="unban", description="Unban a user by their ID")
@staff_only()
async def unban(interaction: discord.Interaction, user_id: str, reason: str = "No reason given"):
    try:
        user = await bot.fetch_user(int(user_id))
        await interaction.guild.unban(user, reason=f"{interaction.user}: {reason}")
    except (ValueError, discord.NotFound):
        return await interaction.response.send_message("Couldn't find a banned user with that ID.", ephemeral=True)
    case = await mod_log(interaction.guild, "✅ Member Unbanned", user, interaction.user, reason, COLORS["success"])
    await interaction.response.send_message(embed=mod_reply(
        "✅ Member Unbanned", user, reason, COLORS["success"], case, moderator=interaction.user))


@bot.tree.command(name="timeout", description="Timeout (mute) a member")
@app_commands.describe(minutes="How long, in minutes (max 40320 = 28 days)")
@staff_only()
async def timeout(interaction: discord.Interaction, member: discord.Member,
                  minutes: app_commands.Range[int, 1, 40320], reason: str = "No reason given"):
    problem = hierarchy_problem(interaction, member) or bot_problem(interaction, member, "moderate_members", "time out")
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    until = discord.utils.utcnow() + dt.timedelta(minutes=minutes)
    await member.timeout(dt.timedelta(minutes=minutes), reason=f"{interaction.user}: {reason}")
    extra = [("Duration", fmt_minutes(minutes), True), ("Ends", discord.utils.format_dt(until, "R"), True)]
    case = await mod_log(interaction.guild, "🔇 Member Timed Out", member, interaction.user, reason,
                         COLORS["muted"], extra)
    await try_dm(member, dm_embed(interaction.guild, "🔇 You have been timed out", reason, COLORS["muted"], extra))
    await interaction.response.send_message(embed=mod_reply(
        "🔇 Member Timed Out", member, reason, COLORS["muted"], case, extra, interaction.user))


@bot.tree.command(name="untimeout", description="Remove a timeout")
@staff_only()
async def untimeout(interaction: discord.Interaction, member: discord.Member):
    problem = bot_problem(interaction, member, "moderate_members", "remove the timeout of")
    if problem:
        return await interaction.response.send_message(problem, ephemeral=True)
    await member.timeout(None)
    case = await mod_log(interaction.guild, "🔊 Timeout Removed", member, interaction.user,
                         "Timeout removed early", COLORS["success"])
    await interaction.response.send_message(embed=mod_reply(
        "🔊 Timeout Removed", member, "Timeout removed early", COLORS["success"], case,
        moderator=interaction.user))


@bot.tree.command(name="purge", description="Delete recent messages in this channel")
@staff_only()
async def purge(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
    await interaction.response.defer(ephemeral=True)
    deleted = await interaction.channel.purge(limit=amount)
    await send_log(interaction.guild, "mod_logs", emb(
        "🧹 Messages Purged", color=COLORS["muted"],
        fields=[("Moderator", f"{interaction.user.mention}\n`{interaction.user.id}`", True),
                ("Channel", interaction.channel.mention, True),
                ("Messages deleted", f"**{len(deleted)}**", True)],
        author=interaction.user))
    await interaction.followup.send(
        embed=emb("🧹 Messages Purged", f"Deleted **{len(deleted)}** message(s).", COLORS["success"]),
        ephemeral=True)


# ---------------------------------------------------------------------------
# AUTOMATIC LOGS
# ---------------------------------------------------------------------------
@bot.event
async def on_member_join(member: discord.Member):
    age_days = (discord.utils.utcnow() - member.created_at).days
    fields = [("Account created", fmt_time(member.created_at), True),
              ("Member count", f"**{member.guild.member_count}**", True),
              ("User ID", f"`{member.id}`", True)]
    color = COLORS["success"]
    if age_days < 7:
        fields.append(("⚠️ New account", f"This account is only **{age_days} day(s)** old.", False))
        color = COLORS["warn"]
    if member.bot:
        fields.append(("🤖 Bot", "This account is a bot.", True))
    await send_log(member.guild, "member_logs", emb(
        "📥 Member Joined", f"{member.mention} joined the server.", color, fields,
        author=member, thumbnail=member))


@bot.event
async def on_member_remove(member: discord.Member):
    await asyncio.sleep(1.5)  # give the audit log time to update
    kick = await recent_audit(member.guild, discord.AuditLogAction.kick, member.id)
    if kick:
        if kick.user and kick.user.id != bot.user.id:  # manual kick (not via this bot)
            await mod_log(member.guild, "👢 Member Kicked", member, kick.user, kick.reason, COLORS["orange"])
        return
    if await recent_audit(member.guild, discord.AuditLogAction.ban, member.id):
        return  # ban is logged by on_member_ban
    roles = [r.mention for r in reversed(member.roles) if r != member.guild.default_role]
    fields = [("Joined", fmt_time(member.joined_at) if member.joined_at else "Unknown", True),
              ("Member count", f"**{member.guild.member_count}**", True),
              ("User ID", f"`{member.id}`", True),
              ("Roles", join_limited(roles, " ") if roles else "None", False)]
    await send_log(member.guild, "member_logs", emb(
        "📤 Member Left", f"{member.mention} left the server.", COLORS["error"], fields,
        author=member, thumbnail=member))


@bot.event
async def on_member_ban(guild: discord.Guild, user: discord.User):
    await asyncio.sleep(1.5)
    entry = await recent_audit(guild, discord.AuditLogAction.ban, user.id)
    if entry and entry.user and entry.user.id == bot.user.id:
        return  # already logged by /ban
    await mod_log(guild, "🔨 Member Banned", user, entry.user if entry else None,
                  entry.reason if entry else None, COLORS["error"])


@bot.event
async def on_member_unban(guild: discord.Guild, user: discord.User):
    await asyncio.sleep(1.5)
    entry = await recent_audit(guild, discord.AuditLogAction.unban, user.id)
    if entry and entry.user and entry.user.id == bot.user.id:
        return
    await mod_log(guild, "✅ Member Unbanned", user, entry.user if entry else None,
                  entry.reason if entry else None, COLORS["success"])


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.nick != after.nick:
        await send_log(after.guild, "member_logs", emb(
            "✏️ Nickname Changed", f"{after.mention} changed their nickname.", COLORS["blue"],
            [("Before", before.nick or "*none*", True), ("After", after.nick or "*none*", True),
             ("User ID", f"`{after.id}`", True)], author=after, thumbnail=after))
    added = [r.mention for r in after.roles if r not in before.roles]
    removed = [r.mention for r in before.roles if r not in after.roles]
    if added or removed:
        fields = []
        if added:
            fields.append(("➕ Roles added", " ".join(added), False))
        if removed:
            fields.append(("➖ Roles removed", " ".join(removed), False))
        fields.append(("User ID", f"`{after.id}`", True))
        await send_log(after.guild, "member_logs", emb(
            "🎭 Roles Updated", f"Roles changed for {after.mention}.", COLORS["purple"], fields,
            author=after, thumbnail=after))


@bot.event
async def on_message_delete(message: discord.Message):
    if not message.guild or message.author.bot:
        return
    fields = [("Author", f"{message.author.mention}\n`{message.author.id}`", True),
              ("Channel", message.channel.mention, True),
              ("Sent", discord.utils.format_dt(message.created_at, "R"), True)]
    if message.attachments:
        fields.append(("📎 Attachments", join_limited([a.filename for a in message.attachments], "\n"), False))
    await send_log(message.guild, "message_logs", emb(
        "🗑️ Message Deleted", quote(message.content[:1500]) if message.content else "*No text (attachment or embed only)*",
        COLORS["error"], fields, author=message.author, thumbnail=message.author,
        footer_text=f"Message ID: {message.id}"))


@bot.event
async def on_message_edit(before: discord.Message, after: discord.Message):
    if not after.guild or after.author.bot or before.content == after.content:
        return
    await send_log(after.guild, "message_logs", emb(
        "📝 Message Edited", f"[Jump to message]({after.jump_url})", COLORS["warn"],
        [("Author", f"{after.author.mention}\n`{after.author.id}`", True),
         ("Channel", after.channel.mention, True),
         ("Before", quote(before.content[:900]) if before.content else "—", False),
         ("After", quote(after.content[:900]) if after.content else "—", False)],
        author=after.author, thumbnail=after.author, footer_text=f"Message ID: {after.id}"))


def channel_kind(channel):
    return str(channel.type).replace("_", " ").title()


@bot.event
async def on_guild_channel_create(channel):
    fields = [("Name", channel.mention, True), ("Type", channel_kind(channel), True),
              ("Category", channel.category.name if getattr(channel, "category", None) else "None", True),
              ("ID", f"`{channel.id}`", True)]
    await send_log(channel.guild, "server_logs", emb(
        "📁 Channel Created", f"A new channel was created.", COLORS["success"], fields))


@bot.event
async def on_guild_channel_delete(channel):
    fields = [("Name", f"#{channel.name}", True), ("Type", channel_kind(channel), True),
              ("Category", channel.category.name if getattr(channel, "category", None) else "None", True),
              ("ID", f"`{channel.id}`", True)]
    await send_log(channel.guild, "server_logs", emb(
        "📁 Channel Deleted", "A channel was deleted.", COLORS["error"], fields))


@bot.event
async def on_guild_role_create(role):
    await send_log(role.guild, "server_logs", emb(
        "🏷️ Role Created", f"{role.mention} was created.", COLORS["success"],
        [("Name", role.name, True), ("ID", f"`{role.id}`", True)]))


@bot.event
async def on_guild_role_delete(role):
    await send_log(role.guild, "server_logs", emb(
        "🏷️ Role Deleted", f"The role **{role.name}** was deleted.", COLORS["error"],
        [("ID", f"`{role.id}`", True)]))


@bot.event
async def on_voice_state_update(member, before, after):
    if before.channel == after.channel:
        return
    if before.channel is None:
        title, text, color = "🔊 Joined Voice", f"{member.mention} joined {after.channel.mention}.", COLORS["success"]
        fields = [("Channel", after.channel.mention, True)]
    elif after.channel is None:
        title, text, color = "🔇 Left Voice", f"{member.mention} left {before.channel.mention}.", COLORS["error"]
        fields = [("Channel", before.channel.mention, True)]
    else:
        title, text, color = "🔁 Moved Voice", f"{member.mention} moved channels.", COLORS["blue"]
        fields = [("From", before.channel.mention, True), ("To", after.channel.mention, True)]
    fields.append(("User ID", f"`{member.id}`", True))
    await send_log(member.guild, "server_logs", emb(title, text, color, fields, author=member, thumbnail=member))


# ---------------------------------------------------------------------------
# TICKETS
# ---------------------------------------------------------------------------
async def open_ticket(interaction: discord.Interaction, type_name: str):
    guild, user = interaction.guild, interaction.user
    ttype = next((t for t in data["ticket_types"] if t["name"] == type_name), None) \
        or {"name": type_name, "emoji": "🎫", "category_id": None}
    cat_id = ttype.get("category_id") or data["channels"].get("ticket_category")
    category = guild.get_channel(cat_id) if cat_id else None
    if category is None:
        return await interaction.response.send_message(
            "❌ I can't find the ticket category. Either it isn't set, or I can't see it. "
            "Ask an admin to check `/setup view` and my permissions.", ephemeral=True)
    if not isinstance(category, discord.CategoryChannel):
        return await interaction.response.send_message(
            f"❌ The ticket category is set to **#{category.name}**, which is a normal channel, "
            "not a category. Ask an admin to run `/setup channel` again.", ephemeral=True)
    topic = f"ticket:{user.id}:{type_name}"
    existing = discord.utils.get(guild.text_channels, topic=topic)
    if existing:
        return await interaction.response.send_message(
            embed=emb("🎫 You already have a ticket", f"Your open **{type_name}** ticket is {existing.mention}.",
                      COLORS["warn"]), ephemeral=True)
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(view_channel=True, send_messages=True, attach_files=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),
    }
    staff = guild.get_role(data["staff_role"]) if data["staff_role"] else None
    if staff:
        overwrites[staff] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    slug = "".join(c for c in type_name.lower().replace(" ", "-") if c.isalnum() or c == "-") or "ticket"
    channel = await guild.create_text_channel(
        f"{slug}-{user.name}"[:90], category=category, topic=topic, overwrites=overwrites)
    data["ticket_counter"] += 1
    number = data["ticket_counter"]
    save_data()
    emoji = ttype.get("emoji") or "🎫"
    now = discord.utils.utcnow()
    fields = [("Opened by", user.mention, True), ("Type", f"{emoji} {type_name}", True),
              ("Opened", discord.utils.format_dt(now, "R"), True),
              ("Status", "🟢 Open — waiting for staff", False)]
    tv = dict(user=user.mention, type=type_name, number=f"{number:04d}", server=guild.name)
    welcome = emb(
        f"{emoji} {type_name} Ticket  •  #{number:04d}",
        fill(ttype["welcome"], **tv) if ttype.get("welcome") else T("ticket_welcome", **tv),
        COLORS["success"], fields, author=user, thumbnail=user)
    await channel.send(content=f"{user.mention} {staff.mention if staff else ''}",
                       embed=welcome, view=CloseTicketView(),
                       allowed_mentions=discord.AllowedMentions(users=True, roles=True))
    await send_log(guild, "ticket_logs", emb(
        f"🎫 Ticket Opened  •  #{number:04d}", f"{user.mention} opened {channel.mention}.", COLORS["success"],
        [("Type", f"{emoji} {type_name}", True), ("Opened by", f"{user.mention}\n`{user.id}`", True)],
        author=user, thumbnail=user))
    await interaction.response.send_message(
        embed=emb("✅ Ticket created", f"Your ticket is ready: {channel.mention}", COLORS["success"]),
        ephemeral=True)


class TicketSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=t["name"][:100], value=t["name"][:100],
                                        emoji=t.get("emoji") or None,
                                        description=(t.get("description") or "")[:100] or None)
                   for t in data["ticket_types"][:25]]
        if not options:
            options = [discord.SelectOption(label="General Support", value="General Support", emoji="🎫")]
        super().__init__(placeholder="Choose a ticket type...", options=options,
                         custom_id="ticket:select", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        await open_ticket(interaction, self.values[0])
        try:  # reset the dropdown so the same option can be picked again
            await interaction.message.edit(view=TicketPanel())
        except discord.HTTPException:
            pass


class TicketPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketSelect())


def set_ticket_status(embed, text):
    """Change the 'Status' line on a ticket's first message."""
    for i, f in enumerate(embed.fields):
        if f.name == "Status":
            embed.set_field_at(i, name="Status", value=text, inline=False)
            return
    embed.add_field(name="Status", value=text, inline=False)


def ticket_blocked(interaction, claimer, action):
    """A message explaining why this person can't unclaim/close the ticket, or None if they can."""
    if not claimer or claimer == interaction.user.id:
        return None
    if interaction.guild.get_member(claimer) is None:  # the claimer left the server, so don't leave it stuck
        return None
    return f"Only <@{claimer}>, who claimed this ticket, can {action} it."


class CloseTicketView(discord.ui.View):
    """Claim / Unclaim / Close buttons on the first message of every ticket.

    Rules:
    - Only staff can claim, unclaim or close.
    - Only one person can claim a ticket at a time.
    - Once a ticket is claimed, ONLY the person who claimed it can unclaim or close it.
      Administrators get no exception. (If the claimer has left the server, any staff member can.)
    """

    def __init__(self, claimed=False):
        super().__init__(timeout=None)
        self.claim.disabled = claimed        # can't claim a ticket that is already claimed
        self.unclaim.disabled = not claimed  # nothing to unclaim on a free ticket

    @discord.ui.button(label="Claim", emoji="🙋", style=discord.ButtonStyle.blurple, custom_id="ticket:claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Only staff can claim tickets.", ephemeral=True)
        _, claimer = ticket_details(interaction.message)
        if claimer:
            return await interaction.response.send_message(
                f"This ticket is already claimed by <@{claimer}>. They can press **Unclaim** to free it.",
                ephemeral=True)
        embed = interaction.message.embeds[0]
        set_ticket_status(embed, f"🟡 Claimed by {interaction.user.mention}")
        await interaction.response.edit_message(embed=embed, view=CloseTicketView(claimed=True))
        await interaction.channel.send(embed=emb(
            "🙋 Ticket Claimed", f"{interaction.user.mention} will be helping you with this ticket.",
            COLORS["info"], author=interaction.user))

    @discord.ui.button(label="Unclaim", emoji="↩️", style=discord.ButtonStyle.grey, custom_id="ticket:unclaim")
    async def unclaim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Only staff can do that.", ephemeral=True)
        _, claimer = ticket_details(interaction.message)
        if not claimer:
            return await interaction.response.send_message("This ticket isn't claimed.", ephemeral=True)
        blocked = ticket_blocked(interaction, claimer, "unclaim")
        if blocked:
            return await interaction.response.send_message(blocked, ephemeral=True)
        embed = interaction.message.embeds[0]
        set_ticket_status(embed, "🟢 Open — waiting for staff")
        await interaction.response.edit_message(embed=embed, view=CloseTicketView(claimed=False))
        await interaction.channel.send(embed=emb(
            "↩️ Ticket Unclaimed",
            f"{interaction.user.mention} is no longer handling this ticket. Another staff member can claim it now.",
            COLORS["warn"], author=interaction.user))

    @discord.ui.button(label="Close Ticket", emoji="🔒", style=discord.ButtonStyle.red, custom_id="ticket:close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Only staff can close tickets.", ephemeral=True)
        _, claimer = ticket_details(interaction.message)
        blocked = ticket_blocked(interaction, claimer, "close")
        if blocked:
            return await interaction.response.send_message(blocked, ephemeral=True)
        await interaction.response.send_modal(CloseTicketModal(interaction.message))


class CloseTicketModal(discord.ui.Modal, title="Close Ticket"):
    reason = discord.ui.TextInput(label="Reason (optional)", style=discord.TextStyle.paragraph,
                                  required=False, max_length=500, placeholder="e.g. The ticket is done.")

    def __init__(self, welcome):
        super().__init__()
        self.welcome = welcome  # the first message in the ticket (has the ticket number and claim status)

    async def on_submit(self, interaction: discord.Interaction):
        await close_ticket_now(interaction, self.reason.value.strip() or "No reason given", self.welcome)


def ticket_details(message):
    """Read the ticket number and who claimed it from the ticket's first message."""
    number, claimer = None, None
    if message and message.embeds:
        e = message.embeds[0]
        m = re.search(r"#(\d+)", e.title or "")
        if m:
            number = int(m.group(1))
        for f in e.fields:
            if f.name == "Status" and f.value.startswith("🟡"):
                c = re.search(r"<@!?(\d+)>", f.value)
                if c:
                    claimer = int(c.group(1))
    return number, claimer


async def close_ticket_now(interaction: discord.Interaction, reason: str, welcome):
    channel = interaction.channel
    await interaction.response.send_message(embed=emb(
        "🔒 Closing Ticket", "Saving the transcript. This channel will be deleted in 5 seconds.",
        COLORS["error"], author=interaction.user))
    lines, count = [], 0
    async for m in channel.history(limit=None, oldest_first=True):
        count += 1
        stamp = m.created_at.strftime("%Y-%m-%d %H:%M")
        lines.append(f"[{stamp}] {m.author}: {m.content}" + (f" [{len(m.attachments)} attachment(s)]" if m.attachments else ""))
    transcript = discord.File(io.BytesIO("\n".join(lines).encode()), filename=f"{channel.name}.txt")
    parts = (channel.topic or "").split(":", 2)
    opener_id = int(parts[1]) if len(parts) > 2 and parts[1].isdigit() else None
    type_name = parts[2] if len(parts) > 2 else "Unknown"
    opener = interaction.guild.get_member(opener_id) if opener_id else None
    number, claimer = ticket_details(welcome)
    ticket_id = f"#{number:04d}" if number else "Unknown"
    claimed = f"<@{claimer}>" if claimer else "Nobody"
    opened_by = f"<@{opener_id}>" if opener_id else "Unknown"
    now = discord.utils.utcnow()
    fields = [("Ticket", f"#{channel.name}", True), ("Ticket ID", ticket_id, True), ("Type", type_name, True),
              ("Opened by", opened_by, True), ("Closed by", interaction.user.mention, True),
              ("Claimed by", claimed, True),
              ("Opened", discord.utils.format_dt(channel.created_at, "R"), True),
              ("Open for", fmt_duration(now - channel.created_at), True),
              ("Messages", f"**{count}**", True),
              ("Reason", reason, False)]
    await send_log(interaction.guild, "ticket_logs", emb(
        "🔒 Ticket Closed", color=COLORS["error"], fields=fields,
        author=interaction.user, thumbnail=opener), file=transcript)
    if opener:
        await try_dm(opener, emb(
            "Ticket Closed", color=COLORS["success"], author=interaction.guild, footer_text="",
            fields=[("🎫 Ticket ID", ticket_id, True),
                    ("✅ Opened By", opened_by, True),
                    ("🔒 Closed By", interaction.user.mention, True),
                    ("🕒 Open Time", discord.utils.format_dt(channel.created_at, "f"), True),
                    ("🙋 Claimed By", claimed, True),
                    ("❓ Reason", reason, False)]))
    await asyncio.sleep(5)
    await channel.delete(reason=f"Ticket closed by {interaction.user}")


async def refresh_ticket_panels():
    """Re-draw every posted ticket menu so its dropdown matches the current ticket categories."""
    still_there = []
    for channel_id, message_id in data["ticket_panels"]:
        channel = bot.get_channel(channel_id)
        if channel is None:
            continue
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(embed=emb(T("ticket_menu", "title"), T("ticket_menu")), view=TicketPanel())
            still_there.append([channel_id, message_id])
        except discord.NotFound:
            pass  # menu was deleted, forget it
        except discord.HTTPException as ex:
            print("Couldn't update the ticket menu:", ex)
            still_there.append([channel_id, message_id])
    data["ticket_panels"] = still_there
    save_data()


class AddTypeModal(discord.ui.Modal, title="Add Ticket Category"):
    type_name = discord.ui.TextInput(label="Name (e.g. Partnership)", max_length=50)
    type_emoji = discord.ui.TextInput(label="Emoji (optional, e.g. 🤝)", required=False, max_length=8)
    type_desc = discord.ui.TextInput(label="Short description (optional)", required=False, max_length=100)

    def __init__(self, setup_view):
        super().__init__()
        self.setup_view = setup_view

    async def on_submit(self, interaction: discord.Interaction):
        name = self.type_name.value.strip()
        emoji = self.type_emoji.value.strip()
        desc = self.type_desc.value.strip()
        if any(t["name"].lower() == name.lower() for t in data["ticket_types"]):
            return await interaction.response.send_message("❌ A category with that name already exists.", ephemeral=True)
        if len(data["ticket_types"]) >= 25:
            return await interaction.response.send_message("❌ Discord allows a maximum of 25 categories.", ephemeral=True)
        if emoji and any(c.isascii() and c.isalnum() for c in emoji):
            return await interaction.response.send_message(
                "❌ Please use a normal emoji like 🤝 (not text or a custom server emoji).", ephemeral=True)
        data["ticket_types"].append({"name": name, "emoji": emoji or "🎫", "description": desc, "category_id": None})
        save_data()
        await refresh_ticket_panels()
        await self.setup_view.refresh(interaction)


class RemoveTypeView(discord.ui.View):
    def __init__(self, setup_view):
        super().__init__(timeout=120)
        self.setup_view = setup_view
        select = discord.ui.Select(
            placeholder="Pick a category to remove",
            options=[discord.SelectOption(label=t["name"][:100], value=t["name"][:100])
                     for t in data["ticket_types"][:25]])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        name = interaction.data["values"][0]
        data["ticket_types"] = [t for t in data["ticket_types"] if t["name"] != name]
        save_data()
        await refresh_ticket_panels()
        await interaction.response.edit_message(content=f"🗑️ Removed **{name}**.", view=None)
        origin = self.setup_view.origin
        if origin:
            await origin.edit_original_response(embed=self.setup_view.make_embed(), view=self.setup_view)


class TicketSetupView(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=900)
        self.owner_id = owner_id
        self.origin = None  # the /ticket setup interaction, set after sending

    async def interaction_check(self, interaction: discord.Interaction):
        CUR_GUILD.set(interaction.guild_id)
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This setup menu belongs to someone else.", ephemeral=True)
            return False
        return True

    def make_embed(self):
        menu_id = data["ticket_menu_channel"]
        cat_id = data["channels"].get("ticket_category")
        staff_id = data["staff_role"]
        types = "\n".join(
            f"{t.get('emoji') or '🎫'} **{t['name']}**" + (f" — {t['description']}" if t.get("description") else "")
            for t in data["ticket_types"]) or "*none yet*"
        lines = [
            f"**1. Ticket categories** ({len(data['ticket_types'])}/25)\n{types}",
            f"**2. Menu channel** (where members pick a ticket)\n{f'<#{menu_id}>' if menu_id else '❌ not set'}",
            f"**3. Ticket category** (where new tickets are created)\n{f'<#{cat_id}>' if cat_id else '❌ not set'}",
            f"**Staff role** (set with `/setup staffrole`)\n{f'<@&{staff_id}>' if staff_id else '⚠️ not set'}",
            "Use the buttons below, then press **Post Ticket Menu**. "
            "Adding or removing categories later updates the posted menu automatically.",
        ]
        return emb("🎫 Ticket Setup", "\n\n".join(lines), 0x5865F2)

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text],
                       placeholder="📍 Where should the ticket menu go?", row=0)
    async def pick_menu_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        data["ticket_menu_channel"] = select.values[0].id
        save_data()
        await self.refresh(interaction)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.category],
                       placeholder="📁 Which category should new tickets be created in?", row=1)
    async def pick_ticket_category(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        data["channels"]["ticket_category"] = select.values[0].id
        save_data()
        await self.refresh(interaction)

    @discord.ui.button(label="Add Category", emoji="➕", style=discord.ButtonStyle.blurple, row=2)
    async def add_type(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddTypeModal(self))

    @discord.ui.button(label="Remove Category", emoji="🗑️", style=discord.ButtonStyle.red, row=2)
    async def remove_type(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not data["ticket_types"]:
            return await interaction.response.send_message("There's nothing to remove yet.", ephemeral=True)
        await interaction.response.send_message("Which category do you want to remove?",
                                                view=RemoveTypeView(self), ephemeral=True)

    @discord.ui.button(label="Post Ticket Menu", emoji="📤", style=discord.ButtonStyle.green, row=2)
    async def post_menu(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        menu_id = data["ticket_menu_channel"]
        channel = guild.get_channel(menu_id) if menu_id else None
        cat_id = data["channels"].get("ticket_category")
        problems = []
        if channel is None:
            problems.append("Pick a **menu channel** first.")
        if not isinstance(guild.get_channel(cat_id) if cat_id else None, discord.CategoryChannel):
            problems.append("Pick a **ticket category** first.")
        if not data["ticket_types"]:
            problems.append("Add at least one **ticket category** first.")
        if problems:
            return await interaction.response.send_message("❌ " + "\n❌ ".join(problems), ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        for cid, mid in data["ticket_panels"]:  # remove the old menu so there's only one
            old_channel = guild.get_channel(cid)
            if old_channel:
                try:
                    await (await old_channel.fetch_message(mid)).delete()
                except discord.HTTPException:
                    pass
        try:
            msg = await channel.send(
                embed=emb(T("ticket_menu", "title"), T("ticket_menu")),
                view=TicketPanel())
        except discord.Forbidden:
            return await interaction.followup.send(f"❌ I can't send messages in {channel.mention}. Check my permissions there.", ephemeral=True)
        except discord.HTTPException as ex:
            return await interaction.followup.send(f"❌ Discord rejected the menu: {ex}", ephemeral=True)
        data["ticket_panels"] = [[channel.id, msg.id]]
        save_data()
        await interaction.followup.send(f"✅ Ticket menu posted in {channel.mention}", ephemeral=True)


ticket_group = app_commands.Group(name="ticket", description="Ticket system",
                                  default_permissions=discord.Permissions(administrator=True))


@ticket_group.command(name="setup", description="Open the ticket setup menu")
async def ticket_setup(interaction: discord.Interaction):
    view = TicketSetupView(interaction.user.id)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)
    view.origin = interaction


bot.tree.add_command(ticket_group)


# ---------------------------------------------------------------------------
# APPLICATIONS  (set up with /application setup)
# ---------------------------------------------------------------------------
QUESTIONS_PER_PAGE = 5   # Discord allows max 5 inputs per pop-up form
MAX_QUESTIONS = None     # no limit (the pop-up form is split in pages of 5)


def get_app(name):
    return next((a for a in data["applications"] if a["name"] == name), None)


def bad_emoji(emoji):
    """True if the text doesn't look like a normal unicode emoji."""
    return bool(emoji) and any(c.isascii() and c.isalnum() for c in emoji)


async def post_application(guild, user, app, answers):
    """Post a finished application (list of (question, answer)) to the submissions channel."""
    cid = data["channels"].get("applications")
    channel = guild.get_channel(cid) if cid else None
    if not channel:
        return False
    member = guild.get_member(user.id)
    now = discord.utils.utcnow()
    info = [f"**Applicant:** {user.mention} (`{user.id}`)",
            f"**Submitted:** {discord.utils.format_dt(now, 'R')}",
            f"**Account created:** {discord.utils.format_dt(user.created_at, 'R')}"]
    if member and member.joined_at:
        info.append(f"**Joined server:** {discord.utils.format_dt(member.joined_at, 'R')}")
    info.append(f"**Questions answered:** {len(answers)}")
    embed = emb(f"📋 {app['name']} Application", "\n".join(info), COLORS["warn"],
                author=user, thumbnail=user)
    embed.set_footer(text=f"applicant:{user.id}:{app['name']}")  # used by the Accept/Deny buttons
    kwargs = {}
    if len(answers) > 12 or sum(len(q) + len(a) for q, a in answers) > 3500:  # too long for one embed -> attach full text
        text = "\n\n".join(f"Q: {q}\nA: {a}" for q, a in answers)
        kwargs["file"] = discord.File(io.BytesIO(text.encode()), filename=f"application-{user.name}.txt")
        embed.description += "\n\n📎 *Answers were long, so the full text is attached.*"
        used = len(embed.description or "")
        for i, (q, a) in enumerate(answers, 1):
            name, value = f"{i}. {q}"[:100], ((a[:250] + "…") if len(a) > 250 else a) or "—"
            # keep room for the "Reviewed by" and "Staff note" fields added later (25 fields / 6000 characters max)
            if i > 21 or used + len(name) + len(value) > 4500:
                embed.add_field(name="…", value=f"{len(answers) - i + 1} more answers are in the attached file.", inline=False)
                break
            used += len(name) + len(value)
            embed.add_field(name=name, value=value, inline=False)
    else:
        for i, (q, a) in enumerate(answers, 1):
            embed.add_field(name=f"{i}. {q}"[:256], value=a or "—", inline=False)
    await channel.send(embed=embed, view=ReviewView(), **kwargs)
    return True


async def submit_application(interaction: discord.Interaction, app, answers):
    """Used by the pop-up form fallback."""
    if not await post_application(interaction.guild, interaction.user, app, answers):
        return await interaction.response.send_message(
            "❌ Applications aren't set up yet. Tell an admin.", ephemeral=True)
    await interaction.response.send_message("✅ Application submitted! Staff will review it soon.", ephemeral=True)


# People who are currently answering an application in DMs (so nobody starts two at once)
active_applications = set()


async def run_dm_application(guild, user, app):
    """Ask the questions one by one in DMs and collect the answers."""
    try:
        questions = list(app["questions"])
        total = len(questions)
        answers = []
        for i, q in enumerate(questions, 1):
            await user.send(embed=emb(f"Question {i} of {total}", f"**{q}**", COLORS["info"],
                                      footer_text=f"{bar(i - 1, total)}  •  type cancel to stop"))
            while True:
                try:
                    msg = await bot.wait_for(
                        "message", timeout=3600,
                        check=lambda m: m.author.id == user.id and isinstance(m.channel, discord.DMChannel))
                except asyncio.TimeoutError:
                    await user.send("⌛ This application timed out because I didn't get a reply for 1 hour. "
                                    "Pick the application again in the server to restart.")
                    return
                text = msg.content.strip()
                if text.lower() == "cancel":
                    await user.send("❌ Application cancelled.")
                    return
                if msg.attachments:
                    text = (text + "\n" + "\n".join(a.url for a in msg.attachments)).strip()
                if not text:
                    await user.send("Please reply with a text message.")
                    continue
                if len(text) > 1000:
                    await user.send(f"That answer is {len(text)} characters long. The limit is 1000, "
                                    "so please shorten it and send it again.")
                    continue
                answers.append((q, text))
                break
        if await post_application(guild, user, app, answers):
            await user.send(embed=emb("✅ Application submitted!",
                                      f"Your **{app['name']}** application was sent to the staff team. "
                                      "You'll get a DM when it has been reviewed.", 0x2ECC71))
        else:
            await user.send("❌ Applications aren't set up properly in the server. Please tell an admin.")
    except (discord.Forbidden, discord.HTTPException) as ex:
        print("DM application failed:", ex)
    finally:
        active_applications.discard(user.id)


class ApplicationModal(discord.ui.Modal):
    """One page (up to 5 questions) of an application."""

    def __init__(self, app, page, answers):
        pages = (len(app["questions"]) + QUESTIONS_PER_PAGE - 1) // QUESTIONS_PER_PAGE
        title = app["name"][:34] + (f" ({page + 1}/{pages})" if pages > 1 else "")
        super().__init__(title=title[:45])
        self.app, self.page, self.answers = app, page, answers
        self.inputs = []
        chunk = app["questions"][page * QUESTIONS_PER_PAGE:(page + 1) * QUESTIONS_PER_PAGE]
        for q in chunk:
            box = discord.ui.TextInput(
                label=q[:45], placeholder=q[:100] if len(q) > 45 else None,
                style=discord.TextStyle.paragraph, max_length=1000, required=True)
            self.inputs.append((q, box))
            self.add_item(box)

    async def on_submit(self, interaction: discord.Interaction):
        answers = self.answers + [(q, box.value) for q, box in self.inputs]
        next_page = self.page + 1
        if next_page * QUESTIONS_PER_PAGE < len(self.app["questions"]):
            await interaction.response.send_message(
                f"✅ Page {self.page + 1} saved. Press the button to continue.",
                view=ContinueView(self.app, next_page, answers), ephemeral=True)
        else:
            await submit_application(interaction, self.app, answers)


class ContinueView(discord.ui.View):
    def __init__(self, app, page, answers):
        super().__init__(timeout=900)
        self.app, self.page, self.answers = app, page, answers

    @discord.ui.button(label="Continue", emoji="➡️", style=discord.ButtonStyle.blurple)
    async def go(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(ApplicationModal(self.app, self.page, self.answers))


class ApplicationSelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=a["name"][:100], value=a["name"][:100],
                                        emoji=a.get("emoji") or None,
                                        description=(a.get("description") or "")[:100] or None)
                   for a in data["applications"][:25]]
        if not options:
            options = [discord.SelectOption(label="No applications available", value="__none__")]
        super().__init__(placeholder="Choose an application...", options=options,
                         custom_id="app:select", min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        app = get_app(self.values[0])
        if app is None or not app["questions"]:
            return await interaction.response.send_message(
                "❌ That application isn't available right now.", ephemeral=True)
        sub_id = data["channels"].get("applications")
        if not (interaction.guild.get_channel(sub_id) if sub_id else None):
            return await interaction.response.send_message(
                "❌ Applications aren't set up yet. Tell an admin.", ephemeral=True)
        user = interaction.user
        if user.id in active_applications:
            return await interaction.response.send_message(
                "You already have an application in progress. Check your DMs, or type `cancel` there to stop it.",
                ephemeral=True)
        active_applications.add(user.id)
        intro = (f"I'll ask you **{len(app['questions'])} question(s)**. Just reply to each one with a message.\n"
                 "• Type `cancel` at any time to stop.\n"
                 "• You have 1 hour to answer each question.\n"
                 "• Each answer can be up to 1000 characters.")
        try:
            await user.send(embed=emb(f"📋 {app['name']} Application", intro, 0xF1C40F))
        except (discord.Forbidden, discord.HTTPException):
            # DMs are closed -> use the pop-up form instead
            active_applications.discard(user.id)
            await interaction.response.send_modal(ApplicationModal(app, 0, []))
        else:
            asyncio.create_task(run_dm_application(interaction.guild, user, app))
            await interaction.response.send_message("📬 Check your DMs! I've sent you the questions.", ephemeral=True)
        try:  # reset the dropdown so the same option can be picked again
            await interaction.message.edit(view=ApplicationMenu())
        except discord.HTTPException:
            pass


class ApplicationMenu(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(ApplicationSelect())


def application_menu_embed(guild=None):
    """The public application menu. Lists every application so it stays up to date."""
    lines, open_count = [], 0
    for a in data["applications"]:
        qs = len(a["questions"])
        emoji = a.get("emoji") or "📋"
        desc = f"\n> {a['description']}" if a.get("description") else ""
        if qs:
            open_count += 1
            lines.append(f"{emoji} **{a['name']}**{desc}\n> 📝 {qs} question(s)")
        else:
            lines.append(f"{emoji} **{a['name']}**{desc}\n> 🚧 Not open yet")
    # a divider line between every application (and above/below the whole list)
    listing = (f"\n{DIVIDER}\n".join(lines)
               or "*No applications are available right now. Check back soon!*")
    text = (T("app_menu") + f"\n{DIVIDER}\n"
            f"**Available applications ({open_count})**\n{DIVIDER}\n"
            f"{listing}\n{DIVIDER}\n"
            "💡 *Make sure your DMs are open so I can message you.*")
    rules = T("app_rules")
    fields = [(T("app_rules", "title"), rules, False)]
    if len(rules) > 1000:  # too long for a field, so it goes into the main text
        text += f"\n{DIVIDER}\n**{T('app_rules', 'title')}**\n{rules}"
        fields = []
    return emb(T("app_menu", "title"), text[:4000], COLORS["info"], fields, thumbnail=guild,
               footer_text=f"{guild.name if guild else 'Applications'} • Updated automatically",
               footer_icon=avatar_of(guild))


async def refresh_application_panels():
    """Re-draw posted application menus (embed + dropdown) so they match the current applications."""
    still_there = []
    for channel_id, message_id in data["application_panels"]:
        channel = bot.get_channel(channel_id)
        if channel is None:
            continue
        try:
            message = await channel.fetch_message(message_id)
            await message.edit(embed=application_menu_embed(channel.guild), view=ApplicationMenu())
            still_there.append([channel_id, message_id])
        except discord.NotFound:
            pass
        except discord.HTTPException as ex:
            print("Couldn't update the application menu:", ex)
            still_there.append([channel_id, message_id])
    data["application_panels"] = still_there
    save_data()


class ReviewModal(discord.ui.Modal):
    note = discord.ui.TextInput(label="Note for the applicant (optional)", required=False,
                                style=discord.TextStyle.paragraph, max_length=800,
                                placeholder="Feedback, next steps, or why it was denied...")

    def __init__(self, accepted, message):
        super().__init__(title="Accept Application" if accepted else "Deny Application")
        self.accepted, self.message = accepted, message

    async def on_submit(self, interaction: discord.Interaction):
        await finish_review(interaction, self.message, self.accepted, self.note.value.strip())


async def finish_review(interaction, message, accepted, note):
    embed = message.embeds[0]
    parts = embed.footer.text.split(":", 2)
    applicant_id = int(parts[1])
    app_name = parts[2] if len(parts) > 2 else "staff"
    submitted = embed.timestamp            # set when the application was posted
    now = discord.utils.utcnow()
    guild = interaction.guild
    color = COLORS["success"] if accepted else COLORS["error"]
    verdict = "Accepted" if accepted else "Denied"

    # update the staff-side message
    embed.color = color
    embed.title = f"{'✅' if accepted else '❌'} {verdict} — {app_name} Application"
    embed.add_field(name="Reviewed by",
                    value=f"{interaction.user.mention}\n{discord.utils.format_dt(now, 'R')}", inline=True)
    if note:
        embed.add_field(name="Staff note", value=quote(note), inline=False)
    await interaction.response.edit_message(embed=embed, view=None)

    # DM the applicant
    user = guild.get_member(applicant_id)
    if user is None:
        try:
            user = await bot.fetch_user(applicant_id)
        except discord.HTTPException:
            return
    key = "app_accept" if accepted else "app_deny"
    head = T(key, application=app_name, server=guild.name)
    nxt = T(key + "_next", application=app_name, server=guild.name)
    fields = [("📋 Application", app_name, True),
              ("📌 Decision", f"{'✅' if accepted else '❌'} **{verdict}**", True),
              ("🛡️ Reviewed by", f"{interaction.user.mention}\n`{interaction.user.display_name}`", True)]
    if submitted:
        fields += [("📨 Submitted", discord.utils.format_dt(submitted, "f"), True),
                   ("🕒 Reviewed", discord.utils.format_dt(now, "f"), True),
                   ("⏱️ Review time", fmt_duration(now - submitted), True)]
    else:
        fields.append(("🕒 Reviewed", discord.utils.format_dt(now, "f"), True))
    fields.append(("💬 Staff note", quote(note) if note else "*No note was left.*", False))
    fields.append(("➡️ What's next?", nxt, False))
    await try_dm(user, emb(f"{'🎉' if accepted else '📋'} Application {verdict}",
                           f"{head}\n{DIVIDER}", color, fields, author=guild, thumbnail=guild,
                           footer_text=f"{guild.name} • Application ID: {applicant_id}",
                           footer_icon=avatar_of(guild)))


class ReviewView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.green, custom_id="app:accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Staff only.", ephemeral=True)
        await interaction.response.send_modal(ReviewModal(True, interaction.message))

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.red, custom_id="app:deny")
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message("Staff only.", ephemeral=True)
        await interaction.response.send_modal(ReviewModal(False, interaction.message))


# ----- setup menu (/application setup) -----
class OwnedView(discord.ui.View):
    """A view that only the person who opened it can use."""

    def __init__(self, owner_id, timeout=900):
        super().__init__(timeout=timeout)
        self.owner_id = owner_id

    async def interaction_check(self, interaction: discord.Interaction):
        CUR_GUILD.set(interaction.guild_id)
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("This menu belongs to someone else.", ephemeral=True)
            return False
        return True


class AddApplicationModal(discord.ui.Modal, title="Add Application"):
    app_name = discord.ui.TextInput(label="Name (e.g. Staff, Police, Partnership)", max_length=50)
    app_emoji = discord.ui.TextInput(label="Emoji (optional, e.g. 👮)", required=False, max_length=8)
    app_desc = discord.ui.TextInput(label="Short description (optional)", required=False, max_length=100)

    def __init__(self, setup_view):
        super().__init__()
        self.setup_view = setup_view

    async def on_submit(self, interaction: discord.Interaction):
        name = self.app_name.value.strip()
        emoji = self.app_emoji.value.strip()
        if any(a["name"].lower() == name.lower() for a in data["applications"]):
            return await interaction.response.send_message("❌ An application with that name already exists.", ephemeral=True)
        if len(data["applications"]) >= 25:
            return await interaction.response.send_message("❌ Discord allows a maximum of 25 applications.", ephemeral=True)
        if bad_emoji(emoji):
            return await interaction.response.send_message(
                "❌ Please use a normal emoji like 👮 (not text or a custom server emoji).", ephemeral=True)
        data["applications"].append({"name": name, "emoji": emoji or "📋",
                                     "description": self.app_desc.value.strip(), "questions": []})
        save_data()
        await refresh_application_panels()
        await self.setup_view.refresh(interaction)


class AddQuestionModal(discord.ui.Modal, title="Add Question"):
    question = discord.ui.TextInput(label="Question", max_length=4000, style=discord.TextStyle.paragraph,
                                    placeholder="e.g. Why do you want to join staff?")

    def __init__(self, manager):
        super().__init__()
        self.manager = manager

    async def on_submit(self, interaction: discord.Interaction):
        app = get_app(self.manager.app_name)
        if app is None:
            return await interaction.response.send_message("❌ That application no longer exists.", ephemeral=True)
        app["questions"].append(self.question.value.strip())
        save_data()
        await refresh_application_panels()
        await interaction.response.edit_message(embed=self.manager.make_embed(), view=self.manager)


class RemoveQuestionView(OwnedView):
    def __init__(self, manager):
        super().__init__(manager.owner_id)
        self.manager = manager
        app = get_app(manager.app_name)
        select = discord.ui.Select(
            placeholder="Pick a question to remove", row=0,
            options=[discord.SelectOption(label=f"{i + 1}. {q}"[:100], value=str(i))
                     for i, q in enumerate(app["questions"][:25])])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        app = get_app(self.manager.app_name)
        idx = int(interaction.data["values"][0])
        if app and 0 <= idx < len(app["questions"]):
            app["questions"].pop(idx)
            save_data()
            await refresh_application_panels()
        await interaction.response.edit_message(embed=self.manager.make_embed(), view=self.manager)

    @discord.ui.button(label="Cancel", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.manager.make_embed(), view=self.manager)


class QuestionManagerView(OwnedView):
    def __init__(self, owner_id, setup_view, app_name):
        super().__init__(owner_id)
        self.setup_view, self.app_name = setup_view, app_name

    def make_embed(self):
        app = get_app(self.app_name)
        qs = app["questions"] if app else []
        lines = "\n".join(f"**{i + 1}.** {q}" for i, q in enumerate(qs)) or "*No questions yet. Press Add Question.*"
        return emb(f"✏️ Questions — {self.app_name}",
                   f"{lines[:3800]}\n\n{len(qs)} questions. Applicants answer {QUESTIONS_PER_PAGE} per page.",
                   0x5865F2)

    @discord.ui.button(label="Add Question", emoji="➕", style=discord.ButtonStyle.blurple, row=0)
    async def add_q(self, interaction: discord.Interaction, button: discord.ui.Button):
        app = get_app(self.app_name)
        if MAX_QUESTIONS and app and len(app["questions"]) >= MAX_QUESTIONS:
            return await interaction.response.send_message(f"❌ Maximum of {MAX_QUESTIONS} questions.", ephemeral=True)
        await interaction.response.send_modal(AddQuestionModal(self))

    @discord.ui.button(label="Remove Question", emoji="➖", style=discord.ButtonStyle.red, row=0)
    async def remove_q(self, interaction: discord.Interaction, button: discord.ui.Button):
        app = get_app(self.app_name)
        if not app or not app["questions"]:
            return await interaction.response.send_message("There are no questions to remove.", ephemeral=True)
        await interaction.response.edit_message(view=RemoveQuestionView(self))

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.setup_view.make_embed(), view=self.setup_view)


class PickApplicationView(OwnedView):
    """Choose which application's questions to edit."""

    def __init__(self, setup_view):
        super().__init__(setup_view.owner_id)
        self.setup_view = setup_view
        select = discord.ui.Select(
            placeholder="Pick an application", row=0,
            options=[discord.SelectOption(label=a["name"][:100], value=a["name"][:100],
                                          emoji=a.get("emoji") or None)
                     for a in data["applications"][:25]])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        manager = QuestionManagerView(self.owner_id, self.setup_view, interaction.data["values"][0])
        await interaction.response.edit_message(embed=manager.make_embed(), view=manager)

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.setup_view.make_embed(), view=self.setup_view)


class RemoveApplicationView(OwnedView):
    def __init__(self, setup_view):
        super().__init__(setup_view.owner_id)
        self.setup_view = setup_view
        select = discord.ui.Select(
            placeholder="Pick an application to delete", row=0,
            options=[discord.SelectOption(label=a["name"][:100], value=a["name"][:100],
                                          emoji=a.get("emoji") or None)
                     for a in data["applications"][:25]])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        name = interaction.data["values"][0]
        data["applications"] = [a for a in data["applications"] if a["name"] != name]
        save_data()
        await refresh_application_panels()
        await interaction.response.edit_message(embed=self.setup_view.make_embed(), view=self.setup_view)

    @discord.ui.button(label="Cancel", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=self.setup_view.make_embed(), view=self.setup_view)


class ApplicationSetupView(OwnedView):
    def make_embed(self):
        menu_id = data["application_menu_channel"]
        sub_id = data["channels"].get("applications")
        apps = "\n".join(
            f"{a.get('emoji') or '📋'} **{a['name']}** — {len(a['questions'])} question(s)"
            + ("" if a["questions"] else " ⚠️ add questions")
            for a in data["applications"]) or "*none yet*"
        text = "\n\n".join([
            f"**1. Applications** ({len(data['applications'])}/25)\n{apps}",
            f"**2. Menu channel** (where members choose an application)\n{f'<#{menu_id}>' if menu_id else '❌ not set'}",
            f"**3. Submissions channel** (where finished applications go for staff)\n{f'<#{sub_id}>' if sub_id else '❌ not set'}",
            "Add applications, then use **Manage Questions** to give each one its questions. "
            "Finish with **Post Application Menu**.",
        ])
        return emb("📋 Application Setup", text, 0x5865F2)

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text],
                       placeholder="📍 Where should the application menu go?", row=0)
    async def pick_menu_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        data["application_menu_channel"] = select.values[0].id
        save_data()
        await self.refresh(interaction)

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text],
                       placeholder="📥 Where should submitted applications go?", row=1)
    async def pick_submissions_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        data["channels"]["applications"] = select.values[0].id
        save_data()
        await self.refresh(interaction)

    @discord.ui.button(label="Add Application", emoji="➕", style=discord.ButtonStyle.blurple, row=2)
    async def add_app(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddApplicationModal(self))

    @discord.ui.button(label="Remove Application", emoji="🗑️", style=discord.ButtonStyle.red, row=2)
    async def remove_app(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not data["applications"]:
            return await interaction.response.send_message("There's nothing to remove yet.", ephemeral=True)
        await interaction.response.edit_message(
            embed=emb("🗑️ Remove Application", "Pick the application to delete."), view=RemoveApplicationView(self))

    @discord.ui.button(label="Manage Questions", emoji="✏️", style=discord.ButtonStyle.grey, row=3)
    async def manage_questions(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not data["applications"]:
            return await interaction.response.send_message("Add an application first.", ephemeral=True)
        await interaction.response.edit_message(
            embed=emb("✏️ Manage Questions", "Pick the application whose questions you want to edit."),
            view=PickApplicationView(self))

    @discord.ui.button(label="Post Application Menu", emoji="📤", style=discord.ButtonStyle.green, row=3)
    async def post_menu(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = interaction.guild
        menu_id = data["application_menu_channel"]
        channel = guild.get_channel(menu_id) if menu_id else None
        sub_id = data["channels"].get("applications")
        problems = []
        if channel is None:
            problems.append("Pick a **menu channel** first.")
        if not (guild.get_channel(sub_id) if sub_id else None):
            problems.append("Pick a **submissions channel** first.")
        if not data["applications"]:
            problems.append("Add at least one **application** first.")
        empty = [a["name"] for a in data["applications"] if not a["questions"]]
        if empty:
            problems.append("These applications have no questions yet: " + ", ".join(f"**{n}**" for n in empty))
        if problems:
            return await interaction.response.send_message("❌ " + "\n❌ ".join(problems), ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        for cid, mid in data["application_panels"]:  # remove the old menu so there's only one
            old_channel = guild.get_channel(cid)
            if old_channel:
                try:
                    await (await old_channel.fetch_message(mid)).delete()
                except discord.HTTPException:
                    pass
        try:
            msg = await channel.send(embed=application_menu_embed(guild), view=ApplicationMenu())
        except discord.Forbidden:
            return await interaction.followup.send(f"❌ I can't send messages in {channel.mention}. Check my permissions there.", ephemeral=True)
        except discord.HTTPException as ex:
            return await interaction.followup.send(f"❌ Discord rejected the menu: {ex}", ephemeral=True)
        data["application_panels"] = [[channel.id, msg.id]]
        save_data()
        await interaction.followup.send(f"✅ Application menu posted in {channel.mention}", ephemeral=True)


application_group = app_commands.Group(name="application", description="Staff application system",
                                       default_permissions=discord.Permissions(administrator=True))


@application_group.command(name="setup", description="Open the application setup menu")
async def application_setup(interaction: discord.Interaction):
    view = ApplicationSetupView(interaction.user.id)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)


bot.tree.add_command(application_group)


# ---------------------------------------------------------------------------
# EMBED BUILDER  (/embed create, /embed edit)
# ---------------------------------------------------------------------------
COLOR_NAMES = {
    "red": 0xE74C3C, "green": 0x2ECC71, "blue": 0x3498DB, "yellow": 0xF1C40F,
    "orange": 0xE67E22, "purple": 0x9B59B6, "pink": 0xFF69B4, "white": 0xFFFFFF,
    "black": 0x010101, "gray": 0x95A5A6, "grey": 0x95A5A6, "teal": 0x1ABC9C,
    "blurple": 0x5865F2, "gold": 0xFFD700,
}


def new_embed_state():
    return {
        "content": "", "title": "", "description": "", "url": "", "color": None,
        "author_name": "", "author_icon": "", "author_url": "",
        "footer_text": "", "footer_icon": "",
        "thumbnail": "", "image": "", "timestamp": False, "fields": [],
        "big_title": True,  # show the title as a big heading inside the text (like a clean rules post)
    }


def parse_color(text):
    text = text.strip().lower()
    if not text:
        return None
    if text in COLOR_NAMES:
        return COLOR_NAMES[text]
    h = text.lstrip("#")
    if len(h) == 6:
        try:
            return int(h, 16)
        except ValueError:
            pass
    raise ValueError("Use a hex code like #FF0000 or a color name like red, green, blue, yellow, "
                     "orange, purple, pink, white, black.")


def clean_url(value):
    value = value.strip()
    if value and not value.lower().startswith(("http://", "https://")):
        raise ValueError("Links must start with http:// or https://")
    return value


def build_embed(s):
    e = discord.Embed(color=s["color"] if s["color"] is not None else 0x5865F2)
    desc = s["description"]
    if s["title"]:
        if s.get("big_title", True):
            head = f"# [{s['title']}]({s['url']})" if s["url"] else f"# {s['title']}"
            desc = head + ("\n" + desc if desc else "")
        else:
            e.title = s["title"]
            if s["url"]:
                e.url = s["url"]
    if desc:
        e.description = desc
    if s["author_name"]:
        e.set_author(name=s["author_name"], url=s["author_url"] or None, icon_url=s["author_icon"] or None)
    if s["footer_text"]:
        e.set_footer(text=s["footer_text"], icon_url=s["footer_icon"] or None)
    if s["thumbnail"]:
        e.set_thumbnail(url=s["thumbnail"])
    if s["image"]:
        e.set_image(url=s["image"])
    if s["timestamp"]:
        e.timestamp = discord.utils.utcnow()
    for f in s["fields"]:
        e.add_field(name=f["name"], value=f["value"], inline=f["inline"])
    return e


def embed_is_empty(s):
    return not (s["title"] or s["description"] or s["author_name"] or s["footer_text"]
                or s["thumbnail"] or s["image"] or s["fields"])


def state_from_message(message):
    """Turn an existing message (and its first embed) back into builder settings."""
    s = new_embed_state()
    s["content"] = message.content or ""
    if message.embeds:
        e = message.embeds[0]
        s["title"], s["description"], s["url"] = e.title or "", e.description or "", e.url or ""
        s["big_title"] = False
        if not e.title and s["description"].startswith("# "):
            first, _, rest = s["description"].partition("\n")
            link = re.fullmatch(r"# \[(.+)\]\((https?://[^)]+)\)", first)
            s["title"], s["url"] = (link.group(1), link.group(2)) if link else (first[2:], "")
            s["description"], s["big_title"] = rest.lstrip("\n"), True
        s["color"] = e.color.value if e.color else None
        if e.author:
            s["author_name"], s["author_icon"], s["author_url"] = e.author.name or "", e.author.icon_url or "", e.author.url or ""
        if e.footer:
            s["footer_text"], s["footer_icon"] = e.footer.text or "", e.footer.icon_url or ""
        if e.thumbnail:
            s["thumbnail"] = e.thumbnail.url or ""
        if e.image:
            s["image"] = e.image.url or ""
        s["timestamp"] = e.timestamp is not None
        s["fields"] = [{"name": f.name, "value": f.value, "inline": f.inline} for f in e.fields]
    return s


def text_input(label, value, max_length, paragraph=False, required=False, placeholder=None):
    return discord.ui.TextInput(
        label=label, default=value or None, max_length=max_length, required=required,
        placeholder=placeholder,
        style=discord.TextStyle.paragraph if paragraph else discord.TextStyle.short)


# ----- colors, templates & shortcuts -----
COLOR_CHOICES = [
    ("Blurple", "🟦", 0x5865F2), ("Blue", "🔵", 0x3498DB), ("Teal", "🧊", 0x1ABC9C),
    ("Green", "🟢", 0x2ECC71), ("Yellow", "🟡", 0xF1C40F), ("Gold", "⭐", 0xFFD700),
    ("Orange", "🟠", 0xE67E22), ("Red", "🔴", 0xE74C3C), ("Pink", "💗", 0xFF69B4),
    ("Purple", "🟣", 0x9B59B6), ("White", "⚪", 0xFFFFFF), ("Dark (blends in)", "⚫", 0x2B2D31),
]


def color_label(value):
    if value is None:
        return "🟦 Blurple (default)"
    for name, emoji, v in COLOR_CHOICES:
        if v == value:
            return f"{emoji} {name}"
    return f"🎨 #{value:06X}"


def resolve_image(value, guild):
    """A link, or a shortcut: 'server' = server icon, 'banner' = server banner, 'me' = bot avatar."""
    v = value.strip()
    key = v.lower()
    if key in ("server", "guild", "icon"):
        if guild and guild.icon:
            return guild.icon.url
        raise ValueError("This server doesn't have an icon.")
    if key == "banner":
        if guild and guild.banner:
            return guild.banner.url
        raise ValueError("This server doesn't have a banner.")
    if key in ("me", "bot"):
        return bot.user.display_avatar.url
    return clean_url(v)


EMBED_TEMPLATES = {
    "rules": ("📜", "Rules", "Sections with numbered rules", {
        "title": "Server Rules & Regulations",
        "description": (
            "Welcome! By staying in this server, you agree to all community rules and the official "
            "Discord TOS. Ignorance of the rules is not an excuse.\n\n"
            "**Section 1: General**\n\n"
            "1.1 Respect: Treat everyone with basic respect. Keep drama out of public chats.\n\n"
            "1.2 No Advertising: No server invites, personal social links, or promos.\n\n"
            "1.3 Channel Usage: Keep conversations relevant to the channel topic.\n\n"
            "**Section 2: Community Conduct**\n\n"
            "2.1 Spam: No spamming text, reaction flooding or wall-of-text messages.\n\n"
            "2.2 Staff: Listen to staff at all times. Do not argue with their decisions in public."),
        "color": 0x3498DB}),
    "announcement": ("📢", "Announcement", "Big news for the whole server", {
        "title": "Announcement",
        "description": (
            "Hey everyone! We have something to share.\n\n"
            "**What's new?**\n\nWrite your update here.\n\n"
            "**What does this mean for you?**\n\nExplain what members need to know or do."),
        "color": 0x5865F2}),
    "info": ("ℹ️", "Information", "An info post with sections", {
        "title": "Server Information",
        "description": (
            "Everything you need to know in one place.\n\n"
            "**About**\n\nTell people what this server is about.\n\n"
            "**Sessions**\n\nSay when sessions usually happen.\n\n"
            "**Support**\n\nOpen a ticket if you need help."),
        "color": 0x3498DB}),
    "welcome": ("👋", "Welcome", "Greet new members", {
        "title": "Welcome!",
        "description": (
            "Glad to have you here!\n\n"
            "**Get started**\n\n"
            "1. Read the rules\n2. Say hi in chat\n3. Ask staff if you need anything"),
        "color": 0x2ECC71}),
    "alert": ("🚨", "Important Alert", "A red, attention-grabbing notice", {
        "title": "Important Notice",
        "description": "**Please read carefully.**\n\nWrite the important message here.",
        "color": 0xED4245}),
    "event": ("🎉", "Event", "When / where / host details", {
        "title": "Special Event",
        "description": (
            "Something fun is coming up. Don't miss it!\n\n"
            "**When:** Date and time\n**Where:** Location\n**Host:** Who is hosting\n\n"
            "**Details**\n\nExplain what is happening and how to join."),
        "color": 0xFFD700}),
}


# ----- pop-up forms -----
class EmbedTextModal(discord.ui.Modal):
    def __init__(self, builder):
        super().__init__(title="✏️ Edit Text")
        self.builder = builder
        s = builder.state
        self.title_in = text_input("Title (shows as a big heading)", s["title"], 256,
                                   placeholder="e.g. 📢 Server Announcement")
        self.desc_in = text_input("Description (main text)", s["description"], 4000, paragraph=True,
                                  placeholder="**bold section headers**, *italic*, > quote, [link](https://...)")
        self.author_in = text_input("Author (small text above the title)", s["author_name"], 256)
        self.footer_in = text_input("Footer (small text at the bottom)", s["footer_text"], 2048)
        self.url_in = text_input("Make the title a link (optional URL)", s["url"], 300,
                                 placeholder="https://...")
        for item in (self.title_in, self.desc_in, self.author_in, self.footer_in, self.url_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        def change(s):
            s["title"] = self.title_in.value.strip()
            s["description"] = self.desc_in.value.strip()
            s["author_name"] = self.author_in.value.strip()
            s["footer_text"] = self.footer_in.value.strip()
            s["url"] = clean_url(self.url_in.value)
        await self.builder.apply(interaction, change)


class EmbedImagesModal(discord.ui.Modal):
    def __init__(self, builder):
        super().__init__(title="🖼️ Images")
        self.builder = builder
        s = builder.state
        tip = "Image link, or type: server"
        self.thumb_in = text_input("Thumbnail (small, top right)", s["thumbnail"], 400, placeholder=tip)
        self.image_in = text_input("Big image (bottom of the embed)", s["image"], 400,
                                   placeholder="Image link, or type: banner")
        self.aicon_in = text_input("Author icon (tiny, next to author)", s["author_icon"], 400, placeholder=tip)
        self.ficon_in = text_input("Footer icon (tiny, next to footer)", s["footer_icon"], 400, placeholder=tip)
        for item in (self.thumb_in, self.image_in, self.aicon_in, self.ficon_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild

        def change(s):
            s["thumbnail"] = resolve_image(self.thumb_in.value, guild) if self.thumb_in.value.strip() else ""
            s["image"] = resolve_image(self.image_in.value, guild) if self.image_in.value.strip() else ""
            s["author_icon"] = resolve_image(self.aicon_in.value, guild) if self.aicon_in.value.strip() else ""
            s["footer_icon"] = resolve_image(self.ficon_in.value, guild) if self.ficon_in.value.strip() else ""
        await self.builder.apply(interaction, change)


class EmbedColorModal(discord.ui.Modal):
    def __init__(self, builder):
        super().__init__(title="🎨 Custom Color")
        self.builder = builder
        current = builder.state["color"]
        self.color_in = text_input("Hex code or color name", f"#{current:06X}" if current is not None else "", 20,
                                   placeholder="#FF0000 or red (empty = default blurple)")
        self.add_item(self.color_in)

    async def on_submit(self, interaction: discord.Interaction):
        def change(s):
            s["color"] = parse_color(self.color_in.value)
        await self.builder.apply(interaction, change)


class EmbedFieldModal(discord.ui.Modal):
    def __init__(self, builder):
        super().__init__(title="➕ Add Field")
        self.builder = builder
        self.name_in = text_input("Field title", "", 256, required=True, placeholder="e.g. 📅 When")
        self.value_in = text_input("Field text", "", 1024, paragraph=True, required=True,
                                   placeholder="e.g. Saturday at 8 PM")
        self.inline_in = text_input("Side by side with other fields? (yes / no)", "yes", 3, required=True)
        for item in (self.name_in, self.value_in, self.inline_in):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        def change(s):
            if len(s["fields"]) >= 25:
                raise ValueError("An embed can have a maximum of 25 fields.")
            s["fields"].append({"name": self.name_in.value.strip(), "value": self.value_in.value.strip(),
                                "inline": self.inline_in.value.strip().lower() not in ("no", "n", "false")})
        await self.builder.apply(interaction, change)


class EmbedContentModal(discord.ui.Modal):
    def __init__(self, builder):
        super().__init__(title="💬 Message Text")
        self.builder = builder
        self.content_in = text_input("Text above the embed (pings go here)", builder.state["content"], 2000,
                                     paragraph=True, placeholder="e.g. @everyone or <@&roleid>")
        self.add_item(self.content_in)

    async def on_submit(self, interaction: discord.Interaction):
        def change(s):
            s["content"] = self.content_in.value.strip()
        await self.builder.apply(interaction, change)


class RemoveFieldView(OwnedView):
    def __init__(self, builder):
        super().__init__(builder.owner_id)
        self.builder = builder
        select = discord.ui.Select(
            placeholder="Pick a field to remove", row=0,
            options=[discord.SelectOption(label=f"{i + 1}. {f['name']}"[:100], value=str(i))
                     for i, f in enumerate(builder.state["fields"][:25])])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        idx = int(interaction.data["values"][0])
        if 0 <= idx < len(self.builder.state["fields"]):
            self.builder.state["fields"].pop(idx)
        await self.builder.refresh(interaction)

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.builder.refresh(interaction)


class TemplateView(OwnedView):
    def __init__(self, builder):
        super().__init__(builder.owner_id)
        self.builder = builder
        select = discord.ui.Select(
            placeholder="📑 Pick a template", row=0,
            options=[discord.SelectOption(label=name, value=key, emoji=emoji, description=desc)
                     for key, (emoji, name, desc, _) in EMBED_TEMPLATES.items()])
        select.callback = self.on_pick
        self.add_item(select)

    async def on_pick(self, interaction: discord.Interaction):
        preset = EMBED_TEMPLATES[interaction.data["values"][0]][3]
        state = new_embed_state()
        state.update(copy.deepcopy(preset))
        if state["thumbnail"] == "{icon}":
            state["thumbnail"] = avatar_of(interaction.guild) or ""
        state["content"] = self.builder.state["content"]
        self.builder.state = state
        await self.builder.refresh(interaction)

    @discord.ui.button(label="Back", emoji="⬅️", style=discord.ButtonStyle.grey, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.builder.refresh(interaction)


# ----- the builder itself -----
class EmbedBuilderView(OwnedView):
    def __init__(self, owner_id, channel_id=None, state=None, edit_target=None):
        super().__init__(owner_id, timeout=1800)
        self.state = state or new_embed_state()
        self.channel_id = channel_id
        self.edit_target = edit_target  # (channel_id, message_id) when editing an existing message
        self.update_labels()
        if edit_target:
            self.pick_channel.disabled = True
            self.send_btn.label = "Save Changes"
            self.send_btn.emoji = "💾"

    def update_labels(self):
        s = self.state
        self.timestamp_btn.label = f"Timestamp: {'On' if s['timestamp'] else 'Off'}"
        self.timestamp_btn.style = discord.ButtonStyle.green if s["timestamp"] else discord.ButtonStyle.grey
        self.remove_field_btn.disabled = not s["fields"]
        self.title_btn.label = f"Title: {'Big' if s.get('big_title', True) else 'Small'}"
        self.send_btn.disabled = embed_is_empty(s) and not s["content"]

    def header(self):
        s = self.state
        lines = ["### 🛠️ Embed Builder"]
        if self.edit_target:
            lines.append("✏️ Editing an existing message. Press **💾 Save Changes** when you're done.")
        else:
            ch = f"<#{self.channel_id}>" if self.channel_id else "*pick one below*"
            lines.append(f"📍 **Sending to:** {ch}")
        lines.append(f"🎨 **Color:** {color_label(s['color'])}  •  "
                     f"🕒 **Timestamp:** {'On' if s['timestamp'] else 'Off'}  •  "
                     f"➕ **Fields:** {len(s['fields'])}/25")
        if s["content"]:
            lines.append(f"💬 **Message text:** {s['content'][:100]}")
        if embed_is_empty(s):
            lines.append("\n**Getting started:** press **📑 Templates** for a ready-made layout, "
                         "or **✏️ Text** to write your own.")
        else:
            lines.append("\n*The embed below is a live preview. Happy with it? Press* **Send**.")
        return "\n".join(lines)

    def preview(self):
        if embed_is_empty(self.state):
            return discord.Embed(
                title="Your embed preview",
                description=("This is where your embed will appear.\n\n"
                             "**1.** Pick a **template** or press **Text**\n"
                             "**2.** Choose a **color** and **channel**\n"
                             "**3.** Press **Send**"),
                color=0x2B2D31)
        return build_embed(self.state)

    async def refresh(self, interaction: discord.Interaction):
        self.update_labels()
        await interaction.response.edit_message(content=self.header(), embed=self.preview(), view=self)

    async def apply(self, interaction: discord.Interaction, mutate):
        """Change the settings; undo and show an error if something is invalid."""
        backup = copy.deepcopy(self.state)
        try:
            mutate(self.state)
            built = build_embed(self.state)
            if len(built) > 6000:
                raise ValueError("That would push the embed over Discord's 6000 character limit.")
            if built.description and len(built.description) > 4096:
                raise ValueError("The text is too long. The title and description together can be 4096 characters.")
        except ValueError as ex:
            self.state = backup
            return await interaction.response.send_message(f"❌ {ex}", ephemeral=True)
        await self.refresh(interaction)

    # row 0: color
    @discord.ui.select(
        placeholder="🎨 Pick a color", row=0,
        options=[discord.SelectOption(label=n, value=str(v), emoji=e) for n, e, v in COLOR_CHOICES]
        + [discord.SelectOption(label="Custom hex code…", value="custom", emoji="🎨")])
    async def pick_color(self, interaction: discord.Interaction, select: discord.ui.Select):
        value = select.values[0]
        if value == "custom":
            return await interaction.response.send_modal(EmbedColorModal(self))
        await self.apply(interaction, lambda s: s.__setitem__("color", int(value)))

    # row 1: channel
    @discord.ui.select(cls=discord.ui.ChannelSelect,
                       channel_types=[discord.ChannelType.text, discord.ChannelType.news],
                       placeholder="📍 Which channel should I send it to?", row=1)
    async def pick_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.channel_id = select.values[0].id
        await self.refresh(interaction)

    # row 2: content
    @discord.ui.button(label="Text", emoji="✏️", style=discord.ButtonStyle.blurple, row=2)
    async def text_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedTextModal(self))

    @discord.ui.button(label="Images", emoji="🖼️", style=discord.ButtonStyle.blurple, row=2)
    async def images_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedImagesModal(self))

    @discord.ui.button(label="Add Field", emoji="➕", style=discord.ButtonStyle.blurple, row=2)
    async def add_field_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if len(self.state["fields"]) >= 25:
            return await interaction.response.send_message("❌ Maximum of 25 fields.", ephemeral=True)
        await interaction.response.send_modal(EmbedFieldModal(self))

    @discord.ui.button(label="Remove Field", emoji="➖", style=discord.ButtonStyle.grey, row=2)
    async def remove_field_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.state["fields"]:
            return await interaction.response.send_message("There are no fields to remove.", ephemeral=True)
        await interaction.response.edit_message(
            content="### ➖ Remove a field\nPick the field you want to delete.", view=RemoveFieldView(self))

    # row 3: extras
    @discord.ui.button(label="Message Text", emoji="💬", style=discord.ButtonStyle.grey, row=3)
    async def content_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedContentModal(self))

    @discord.ui.button(label="Timestamp: Off", emoji="🕒", style=discord.ButtonStyle.grey, row=3)
    async def timestamp_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.apply(interaction, lambda s: s.__setitem__("timestamp", not s["timestamp"]))

    @discord.ui.button(label="Templates", emoji="📑", style=discord.ButtonStyle.grey, row=3)
    async def templates_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="### 📑 Templates\nPick a ready-made layout, then change the text to whatever you want.\n"
                    "**This replaces your current embed.**",
            view=TemplateView(self))

    @discord.ui.button(label="Reset", emoji="🧹", style=discord.ButtonStyle.grey, row=3)
    async def reset_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.state = new_embed_state()
        await self.refresh(interaction)

    # row 4: finish
    @discord.ui.button(label="Title: Big", emoji="🔠", style=discord.ButtonStyle.grey, row=4)
    async def title_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.apply(interaction, lambda s: s.__setitem__("big_title", not s.get("big_title", True)))

    @discord.ui.button(label="Send Embed", emoji="📤", style=discord.ButtonStyle.green, row=4)
    async def send_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        s = self.state
        embed = None if embed_is_empty(s) else build_embed(s)
        content = s["content"] or None
        if embed is None and content is None:
            return await interaction.response.send_message("❌ The embed is empty. Add something first.", ephemeral=True)
        guild = interaction.guild
        try:
            if self.edit_target:
                channel = guild.get_channel_or_thread(self.edit_target[0])
                message = await channel.fetch_message(self.edit_target[1])
                await message.edit(content=content, embed=embed)
                return await interaction.response.send_message(f"✅ Message updated: {message.jump_url}", ephemeral=True)
            channel = guild.get_channel_or_thread(self.channel_id) if self.channel_id else None
            if channel is None:
                return await interaction.response.send_message("❌ Pick a channel first.", ephemeral=True)
            message = await channel.send(content=content, embed=embed, allowed_mentions=discord.AllowedMentions.all())
        except discord.Forbidden:
            return await interaction.response.send_message("❌ I don't have permission to do that in that channel.", ephemeral=True)
        except (discord.NotFound, AttributeError):
            return await interaction.response.send_message("❌ I can't find that message or channel anymore.", ephemeral=True)
        except discord.HTTPException as ex:
            return await interaction.response.send_message(f"❌ Discord rejected the embed: {ex}", ephemeral=True)
        await interaction.response.send_message(f"✅ Sent: {message.jump_url}", ephemeral=True)

    @discord.ui.button(label="Close", emoji="✖️", style=discord.ButtonStyle.red, row=4)
    async def close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Embed builder closed.", embed=None, view=None)
        self.stop()


embed_group = app_commands.Group(name="embed", description="Build and send custom embeds",
                                 default_permissions=discord.Permissions(administrator=True))


@embed_group.command(name="create", description="Open the embed builder")
@staff_only()
async def embed_create(interaction: discord.Interaction):
    view = EmbedBuilderView(interaction.user.id, channel_id=interaction.channel_id)
    await interaction.response.send_message(content=view.header(), embed=view.preview(), view=view, ephemeral=True)


@embed_group.command(name="edit", description="Edit an embed the bot already sent")
@app_commands.describe(message_link="Right-click the message → Copy Message Link")
@staff_only()
async def embed_edit(interaction: discord.Interaction, message_link: str):
    match = re.search(r"channels/(\d+)/(\d+)/(\d+)", message_link)
    if not match or int(match.group(1)) != interaction.guild.id:
        return await interaction.response.send_message(
            "❌ That doesn't look like a message link from this server.", ephemeral=True)
    channel = interaction.guild.get_channel_or_thread(int(match.group(2)))
    if channel is None:
        return await interaction.response.send_message("❌ I can't see that channel.", ephemeral=True)
    try:
        message = await channel.fetch_message(int(match.group(3)))
    except (discord.NotFound, discord.Forbidden):
        return await interaction.response.send_message("❌ I can't find that message.", ephemeral=True)
    if message.author.id != bot.user.id:
        return await interaction.response.send_message("❌ I can only edit messages that I sent.", ephemeral=True)
    view = EmbedBuilderView(interaction.user.id, state=state_from_message(message),
                            edit_target=(channel.id, message.id))
    await interaction.response.send_message(content=view.header(), embed=view.preview(), view=view, ephemeral=True)


bot.tree.add_command(embed_group)


# ---------------------------------------------------------------------------
# INFO COMMANDS  (/help, /userinfo, /serverinfo)
# ---------------------------------------------------------------------------
@bot.tree.command(name="help", description="Show everything the bot can do")
async def help_command(interaction: discord.Interaction):
    fields = [
        ("⛏️ Minecraft", "`/server status` `players` `/link` `/unlink` `/whois`\n"
                         "`/whitelist request` `add` `remove` `/mc`", False),
        ("🛡️ Moderation", "`/warn` `/warnings` `/clearwarnings` `/kick` `/ban` `/unban`\n"
                          "`/timeout` `/untimeout` `/purge`", False),
        ("🎟️ Tickets", "`/ticket setup` — build the ticket menu and categories", False),
        ("📋 Applications", "`/application setup` — build applications and questions", False),
        ("🧩 Embeds", "`/embed create` `/embed edit`", False),
        ("⚙️ Setup", "`/setup channel` `staffrole` `sessionrole` `view`", False),
        ("🎉 Fun", "`/fun 8ball` `coinflip` `dice` `choose` `rps` `ship` `rate` `compliment` `joke` `fact`\n"
                  "`/fun interact` `avatar` `poll` `trivia` `say`", False),
        ("🏆 Levels", "`/rank` `/leaderboard`", False),
        ("ℹ️ Info", "`/help` `/userinfo` `/serverinfo`", False),
    ]
    await interaction.response.send_message(embed=emb(
        f"📖 {bot.user.name} — Commands", "Here's everything I can do. Most staff commands need the staff role.",
        COLORS["info"], fields, thumbnail=bot.user.display_avatar.url), ephemeral=True)


@bot.tree.command(name="userinfo", description="Show info about a member")
async def userinfo(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    guild = interaction.guild
    roles = [r.mention for r in reversed(member.roles) if r != guild.default_role]
    fields = [("Account created", fmt_time(member.created_at), True),
              ("Joined server", fmt_time(member.joined_at) if member.joined_at else "Unknown", True),
              ("User ID", f"`{member.id}`", True),
              ("Highest role", member.top_role.mention if member.top_role != guild.default_role else "None", True)]
    if is_staff(interaction.user):
        warns = len(data["warnings"].get(f"{guild.id}:{member.id}", []))
        fields.append(("Warnings", f"**{warns}**", True))
    if member.is_timed_out():
        fields.append(("🔇 Timed out until", discord.utils.format_dt(member.timed_out_until, "R"), True))
    fields.append((f"Roles ({len(roles)})", join_limited(roles, " ") if roles else "None", False))
    await interaction.response.send_message(embed=emb(
        str(member), member.mention, member.color.value or COLORS["info"], fields,
        author=member, thumbnail=member))


@bot.tree.command(name="serverinfo", description="Show info about this server")
async def serverinfo(interaction: discord.Interaction):
    g = interaction.guild
    bots = sum(1 for m in g.members if m.bot)
    fields = [("Owner", f"<@{g.owner_id}>", True),
              ("Created", fmt_time(g.created_at), True),
              ("Server ID", f"`{g.id}`", True),
              ("Members", f"**{g.member_count}** total\n{g.member_count - bots} people • {bots} bots", True),
              ("Channels", f"💬 {len(g.text_channels)} text\n🔊 {len(g.voice_channels)} voice\n📁 {len(g.categories)} categories", True),
              ("Roles", f"**{len(g.roles) - 1}**", True),
              ("Boosts", f"Level **{g.premium_tier}** • {g.premium_subscription_count} boosts", True)]
    await interaction.response.send_message(embed=emb(
        g.name, g.description or "", COLORS["info"], fields, thumbnail=g,
        image=g.banner.url if g.banner else None))


# ---------------------------------------------------------------------------
# WELCOME, AUTOROLES, AUTOMOD, AUTO REPLIES, DASHBOARD MODERATION (all set up in the dashboard)
# ---------------------------------------------------------------------------
INVITE_RE = re.compile(r"(?:discord\.gg|discord(?:app)?\.com/invite)/\w+", re.I)
LINK_RE = re.compile(r"https?://\S+", re.I)
spam_log = {}  # (server id, user id) -> recent message times


def member_vars(member):
    g = member.guild
    return dict(user=member.mention, name=member.display_name, server=g.name, count=g.member_count)


@bot.listen("on_member_join")
async def welcome_join(member: discord.Member):
    CUR_GUILD.set(member.guild.id)
    w, v = data["welcome"], member_vars(member)
    for rid in w["autoroles"]:
        role = member.guild.get_role(rid)
        if role and role < member.guild.me.top_role:
            try:
                await member.add_roles(role, reason="Autorole")
            except discord.HTTPException:
                pass
    channel = member.guild.get_channel(w["channel"]) if w["channel"] else None
    if w["enabled"] and channel:
        try:
            await channel.send(content=member.mention, embed=emb(
                fill(w["title"], **v), fill(w["text"], **v), COLORS["success"], thumbnail=member,
                footer_text=member.guild.name, footer_icon=avatar_of(member.guild)))
        except discord.HTTPException:
            pass
    if w["dm"]:
        await try_dm(member, emb(f"Welcome to {member.guild.name}", fill(w["dm"], **v), COLORS["info"],
                                 thumbnail=member.guild))


@bot.listen("on_member_remove")
async def goodbye_leave(member: discord.Member):
    CUR_GUILD.set(member.guild.id)
    w = data["welcome"]
    channel = member.guild.get_channel(w["goodbye_channel"]) if w["goodbye_channel"] else None
    if w["goodbye_enabled"] and channel:
        try:
            await channel.send(embed=emb("Goodbye", fill(w["goodbye_text"], **member_vars(member)),
                                         COLORS["error"], thumbnail=member))
        except discord.HTTPException:
            pass


async def automod_punish(message, reason):
    a, m = data["automod"], message.author
    try:
        await message.delete()
    except discord.HTTPException:
        pass
    if a["action"] in ("warn", "timeout"):
        data["warnings"].setdefault(f"{message.guild.id}:{m.id}", []).append(
            {"reason": f"AutoMod: {reason}", "mod": bot.user.id, "time": discord.utils.utcnow().isoformat()})
        save_data()
    if a["action"] == "timeout":
        try:
            await m.timeout(dt.timedelta(minutes=a["timeout_min"]), reason=f"AutoMod: {reason}")
        except discord.HTTPException:
            pass
    await mod_log(message.guild, "🤖 AutoMod", m, bot.user, f"{reason} (action: {a['action']})", COLORS["orange"])
    try:
        await message.channel.send(f"{m.mention}, that isn't allowed here ({reason.lower()}).", delete_after=6)
    except discord.HTTPException:
        pass


@bot.listen("on_message")
async def message_rules(message: discord.Message):
    if not message.guild or message.author.bot or not message.content:
        return
    CUR_GUILD.set(message.guild.id)
    m, text = message.author, message.content
    low, a = text.lower(), data["automod"]
    if a["enabled"] and not (a["ignore_staff"] and is_staff(m)):
        reason = None
        if a["invites"] and INVITE_RE.search(text):
            reason = "Posted a Discord invite"
        elif a["links"] and any(not any(d in u.lower() for d in a["allowed_domains"]) for u in LINK_RE.findall(text)):
            reason = "Posted a link"
        elif any(w in low for w in a["words"]):
            reason = "Used a banned word"
        elif a["mentions"] and len(message.mentions) >= a["mentions"]:
            reason = "Mass mentions"
        elif a["spam"]:
            now, key = discord.utils.utcnow().timestamp(), (message.guild.id, m.id)
            times = [t for t in spam_log.get(key, []) if now - t < a["spam_secs"]] + [now]
            spam_log[key] = times
            if len(times) >= a["spam_msgs"]:
                spam_log[key], reason = [], "Spamming"
        if reason:
            return await automod_punish(message, reason)
    for r in data["responses"]:
        t = r["trigger"].lower()
        if (low.strip() == t) if r.get("exact") else (t in low):
            for part in chunks(fill(r["reply"], **member_vars(m))):
                await message.channel.send(part, allowed_mentions=discord.AllowedMentions(users=[m]))
            return


async def dash_mod(guild, moderator_id, action, target_id, reason, minutes=0):
    """Moderation from the dashboard. Raises ValueError with a readable message when not allowed."""
    CUR_GUILD.set(guild.id)
    mod, target = guild.get_member(moderator_id), guild.get_member(target_id)
    if mod is None:
        raise ValueError("You aren't in this server.")
    if target is None and action != "ban":
        raise ValueError("That member isn't in the server.")
    if target is not None:
        if target.id == mod.id:
            raise ValueError("You can't do that to yourself.")
        if target.top_role >= mod.top_role and mod.id != guild.owner_id:
            raise ValueError("Their highest role is equal to or above yours.")
        if action != "warn" and (target.id == guild.owner_id or target.top_role >= guild.me.top_role):
            raise ValueError("My role must be above theirs. Move my role higher in Server Settings.")
    reason = reason or "No reason given"
    who = target or await bot.fetch_user(target_id)
    if action == "warn":
        entry = {"reason": reason, "mod": mod.id, "time": discord.utils.utcnow().isoformat()}
        key = f"{guild.id}:{who.id}"
        data["warnings"].setdefault(key, []).append(entry)
        entry["case"] = await mod_log(guild, "⚠️ Member Warned", who, mod, reason, COLORS["warn"])
        save_data()
        await try_dm(who, dm_embed(guild, "⚠️ You have been warned", reason, COLORS["warn"]))
    elif action == "timeout":
        if not 1 <= minutes <= 40320:
            raise ValueError("Timeout minutes must be between 1 and 40320.")
        await target.timeout(dt.timedelta(minutes=minutes), reason=f"{mod}: {reason}")
        extra = [("Duration", fmt_minutes(minutes), True)]
        await mod_log(guild, "🔇 Member Timed Out", target, mod, reason, COLORS["muted"], extra)
        await try_dm(target, dm_embed(guild, "🔇 You have been timed out", reason, COLORS["muted"], extra))
    elif action == "kick":
        await try_dm(target, dm_embed(guild, "👢 You have been kicked", reason, COLORS["orange"]))
        await target.kick(reason=f"{mod}: {reason}")
        await mod_log(guild, "👢 Member Kicked", target, mod, reason, COLORS["orange"])
    else:
        await try_dm(who, dm_embed(guild, "🔨 You have been banned", reason, COLORS["error"]))
        await guild.ban(who, reason=f"{mod}: {reason}", delete_message_seconds=0)
        await mod_log(guild, "🔨 Member Banned", who, mod, reason, COLORS["error"])


# ---------------------------------------------------------------------------
# LEVELING, STARBOARD, STICKY MESSAGES, SCHEDULED POSTS (set up in the dashboard)
# ---------------------------------------------------------------------------
dirty = {"v": False}  # busy data (XP, stickies) is saved every 30 seconds instead of on every message
xp_times = {}


def xp_needed(level):
    return 5 * level ** 2 + 50 * level + 100


def level_of(xp):
    """(level, xp into the current level)"""
    level = 0
    while xp >= xp_needed(level):
        xp -= xp_needed(level)
        level += 1
    return level, xp


async def give_xp(message):
    lv, m = data["leveling"], message.author
    now, key = discord.utils.utcnow().timestamp(), (message.guild.id, message.author.id)
    if not lv["enabled"] or now - xp_times.get(key, 0) < lv["cooldown"]:
        return
    xp_times[key] = now
    uid = str(m.id)
    before = level_of(data["xp"].get(uid, 0))[0]
    data["xp"][uid] = data["xp"].get(uid, 0) + random.randint(lv["xp_min"], lv["xp_max"])
    after = level_of(data["xp"][uid])[0]
    dirty["v"] = True
    if after <= before:
        return
    for lvl, rid in lv["rewards"].items():
        role = message.guild.get_role(rid)
        if role and int(lvl) <= after and role not in m.roles and role < message.guild.me.top_role:
            try:
                await m.add_roles(role, reason=f"Reached level {lvl}")
            except discord.HTTPException:
                pass
    channel = (message.guild.get_channel(lv["channel"]) if lv["channel"] else None) or message.channel
    try:
        for part in chunks(fill(lv["message"], user=m.mention, name=m.display_name, level=after)):
            await channel.send(part, allowed_mentions=discord.AllowedMentions(users=[m]))
    except discord.HTTPException:
        pass


@bot.listen("on_message")
async def engagement_message(message: discord.Message):
    if not message.guild or message.author.bot:
        return
    CUR_GUILD.set(message.guild.id)
    await give_xp(message)
    st = data["stickies"].get(str(message.channel.id))
    if st:
        try:
            if st.get("last"):
                await message.channel.get_partial_message(st["last"]).delete()
        except discord.HTTPException:
            pass
        try:
            sent = await message.channel.send(embed=emb("📌 Pinned message", st["text"], COLORS["info"],
                                                        footer_text=message.guild.name))
            st["last"], dirty["v"] = sent.id, True
        except discord.HTTPException:
            pass


@bot.tree.command(name="rank", description="Show your level and XP")
async def rank(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    xp = data["xp"].get(str(member.id), 0)
    level, into = level_of(xp)
    place = 1 + sum(1 for v in data["xp"].values() if v > xp)
    await interaction.response.send_message(embed=emb(
        member.display_name, f"{bar(into, xp_needed(level))}\n**{into}/{xp_needed(level)}** XP to the next level",
        COLORS["info"], [("Level", f"**{level}**", True), ("Total XP", f"**{xp}**", True), ("Rank", f"**#{place}**", True)],
        thumbnail=member))


@bot.tree.command(name="leaderboard", description="Show the top members by XP")
async def leaderboard(interaction: discord.Interaction):
    top = sorted(data["xp"].items(), key=lambda kv: -kv[1])[:10]
    lines = [f"**{i}.** <@{uid}> level {level_of(xp)[0]} ({xp} XP)" for i, (uid, xp) in enumerate(top, 1)]
    await interaction.response.send_message(embed=emb(
        "🏆 Leaderboard", "\n".join(lines) or "Nobody has earned XP yet. Start chatting!", COLORS["warn"],
        thumbnail=interaction.guild), allowed_mentions=discord.AllowedMentions.none())


@bot.listen("on_raw_reaction_add")
async def starboard_add(payload):
    if not payload.guild_id:
        return
    CUR_GUILD.set(payload.guild_id)
    sb = data["starboard"]
    if not (sb["enabled"] and sb["channel"]) or str(payload.emoji) != sb["emoji"]:
        return
    guild = bot.get_guild(payload.guild_id)
    source, target = guild.get_channel(payload.channel_id), guild.get_channel(sb["channel"])
    if not source or not target or source.id == target.id:
        return
    try:
        msg = await source.fetch_message(payload.message_id)
        reaction = discord.utils.get(msg.reactions, emoji=sb["emoji"])
        count = len([u async for u in reaction.users() if u.id != msg.author.id and not u.bot]) if reaction else 0
        if count < sb["threshold"]:
            return
        image = next((a.url for a in msg.attachments if (a.content_type or "").startswith("image")), None)
        embed = emb("", msg.content[:1500] or "*No text*", COLORS["warn"],
                    [("Original", f"[Jump to message]({msg.jump_url})", False)], author=msg.author, image=image)
        text, old = f"{sb['emoji']} **{count}** {source.mention}", sb["posted"].get(str(msg.id))
        if old:
            await (await target.fetch_message(old)).edit(content=text, embed=embed)
        else:
            sb["posted"][str(msg.id)] = (await target.send(content=text, embed=embed)).id
            dirty["v"] = True
    except discord.HTTPException:
        pass


@tasks.loop(seconds=30)
async def bg_tick():
    """Saves busy data and posts scheduled announcements."""
    if dirty["v"]:
        dirty["v"] = False
        save_data()
    now = discord.utils.utcnow().timestamp()
    for slot in list(dict.get(data, "guilds", {}).values()):
        for sc in slot.get("schedules", []):
            if now < sc["next"]:
                continue
            sc["next"], dirty["v"] = now + sc["every"] * 60, True
            channel = bot.get_channel(sc["channel"])
            if channel:
                try:
                    await channel.send(embed=emb(sc["title"] or "📣 Announcement", sc["text"], COLORS["info"],
                                                 footer_text=channel.guild.name))
                except discord.HTTPException:
                    pass


@bg_tick.before_loop
async def before_bg_tick():
    await bot.wait_until_ready()


# ---------------------------------------------------------------------------
# FUN COMMANDS  (/fun ...)
# ---------------------------------------------------------------------------
fun = app_commands.Group(name="fun", description="Fun commands for everyone")

EIGHT_BALL = ["It is certain.", "Without a doubt.", "Yes, definitely.", "Most likely.", "Signs point to yes.",
              "Ask again later.", "I can't tell you right now.", "Don't count on it.", "My sources say no.",
              "Very doubtful.", "Absolutely not.", "The villagers say yes."]
JOKES = ["Why don't skeletons fight each other? They don't have the guts.",
         "I told my dog a joke about a stolen car. He was a-paws-ed... then the cops arrived.",
         "Why did the police officer go to the bakery? Someone was selling stolen goods: doughnuts.",
         "What do you call a fish wearing a bowtie? Sofishticated.",
         "Why can't you trust stairs? They're always up to something.",
         "I'm reading a book about anti-gravity. It's impossible to put down.",
         "Why did the scarecrow get promoted? He was outstanding in his field.",
         "What's a firefighter's favourite type of music? Heavy metal... and hose-pipe blues."]
FACTS = ["Honey never spoils. Edible honey has been found in ancient tombs.",
         "Octopuses have three hearts and blue blood.",
         "Bananas are berries, but strawberries aren't.",
         "A day on Venus is longer than a year on Venus.",
         "Sharks are older than trees.",
         "Wombat droppings are shaped like cubes.",
         "The Eiffel Tower grows a few centimetres taller in hot summers.",
         "Scotland's national animal is the unicorn."]
COMPLIMENTS = ["You make the server a better place.", "You'd be the best builder on any server.",
               "Your vibe is unmatched.", "You always know how to make people laugh.",
               "You're the reason the server is fun.", "Someone like you makes a team stronger."]
INTERACT = {"hug": ["{a} gives {b} a big warm hug! 🤗", "{a} hugs {b} tightly. Aww! 💖"],
            "slap": ["{a} slaps {b} with a wet fish. 🐟", "{a} playfully slaps {b}. Rude! 👋"],
            "highfive": ["{a} and {b} share an epic high five! 🙌", "{a} high-fives {b} so hard it echoes. ✋"]}
TRIVIA = [("What is the capital of Australia?", ["Canberra", "Sydney", "Melbourne", "Perth"], 0),
          ("Which planet is the biggest?", ["Jupiter", "Saturn", "Neptune", "Earth"], 0),
          ("What is the capital of Sweden?", ["Stockholm", "Gothenburg", "Malmö", "Uppsala"], 0),
          ("How many hearts does an octopus have?", ["3", "1", "2", "8"], 0),
          ("Which mob explodes?", ["Creeper", "Zombie", "Cow", "Villager"], 0),
          ("What is the smallest prime number?", ["2", "1", "3", "0"], 0),
          ("What is the chemical symbol for gold?", ["Au", "Ag", "Go", "Gd"], 0),
          ("Which is the largest ocean?", ["Pacific", "Atlantic", "Indian", "Arctic"], 0)]
NUMS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣"]


@fun.command(name="8ball", description="Ask the magic 8-ball a question")
async def f_8ball(interaction: discord.Interaction, question: app_commands.Range[str, 3, 200]):
    await interaction.response.send_message(embed=emb(
        "🎱 Magic 8-Ball", color=COLORS["purple"], fields=[("Question", quote(question), False),
                                                         ("Answer", f"**{random.choice(EIGHT_BALL)}**", False)]))


@fun.command(name="coinflip", description="Flip a coin")
async def f_coin(interaction: discord.Interaction):
    await interaction.response.send_message(embed=emb(
        "🪙 Coin flip", f"It landed on **{random.choice(['Heads', 'Tails'])}**!", COLORS["warn"]))


@fun.command(name="dice", description="Roll one or more dice")
async def f_dice(interaction: discord.Interaction, sides: app_commands.Range[int, 2, 1000] = 6,
                 count: app_commands.Range[int, 1, 10] = 1):
    rolls = [random.randint(1, sides) for _ in range(count)]
    await interaction.response.send_message(embed=emb(
        f"🎲 {count}d{sides}", f"Rolled: **{', '.join(map(str, rolls))}**" + (f"\nTotal: **{sum(rolls)}**" if count > 1 else ""),
        COLORS["blue"]))


@fun.command(name="choose", description="Let the bot pick for you (separate options with commas)")
async def f_choose(interaction: discord.Interaction, options: app_commands.Range[str, 3, 300]):
    items = [o.strip() for o in options.split(",") if o.strip()]
    if len(items) < 2:
        return await interaction.response.send_message("Give me at least two options, separated by commas.", ephemeral=True)
    await interaction.response.send_message(embed=emb("🤔 I choose...", f"**{random.choice(items)}**", COLORS["info"]))


@fun.command(name="rps", description="Play rock paper scissors against the bot")
@app_commands.choices(choice=[app_commands.Choice(name="Rock 🪨", value="rock"),
                              app_commands.Choice(name="Paper 📄", value="paper"),
                              app_commands.Choice(name="Scissors ✂️", value="scissors")])
async def f_rps(interaction: discord.Interaction, choice: app_commands.Choice[str]):
    mine = random.choice(["rock", "paper", "scissors"])
    beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
    result, color = (("It's a tie!", COLORS["warn"]) if mine == choice.value else
                     ("You win! 🎉", COLORS["success"]) if beats[choice.value] == mine else ("I win! 😎", COLORS["error"]))
    await interaction.response.send_message(embed=emb(
        "Rock Paper Scissors", f"You chose **{choice.value}**, I chose **{mine}**.\n### {result}", color))


@fun.command(name="ship", description="Check how compatible two members are")
async def f_ship(interaction: discord.Interaction, first: discord.Member, second: discord.Member = None):
    second = second or interaction.user
    pct = (first.id ^ second.id) % 101
    note = ("Just friends 😅" if pct < 25 else "There's something there 👀" if pct < 50 else
            "Looking good! 💕" if pct < 80 else "Meant to be! 💘")
    await interaction.response.send_message(embed=emb(
        "💞 Compatibility", f"{first.mention} + {second.mention}\n{color_bar(pct, 100)}\n**{pct}%** — {note}",
        0xFF69B4), allowed_mentions=discord.AllowedMentions.none())


@fun.command(name="rate", description="Get a totally scientific rating of anything")
async def f_rate(interaction: discord.Interaction, thing: app_commands.Range[str, 1, 100]):
    score = random.randint(0, 10)
    await interaction.response.send_message(embed=emb(
        "⭐ Rating", f"I rate **{discord.utils.escape_mentions(thing)}** a **{score}/10**\n{color_bar(score, 10)}", COLORS["warn"]))


@fun.command(name="compliment", description="Give someone a compliment")
async def f_compliment(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    await interaction.response.send_message(f"{member.mention} {random.choice(COMPLIMENTS)} 💖",
                                            allowed_mentions=discord.AllowedMentions(users=[member]))


@fun.command(name="joke", description="Hear a joke")
async def f_joke(interaction: discord.Interaction):
    await interaction.response.send_message(embed=emb("😂 Joke", random.choice(JOKES), COLORS["warn"]))


@fun.command(name="fact", description="Learn a random fact")
async def f_fact(interaction: discord.Interaction):
    await interaction.response.send_message(embed=emb("🧠 Did you know?", random.choice(FACTS), COLORS["blue"]))


@fun.command(name="interact", description="Hug, slap or high five someone")
@app_commands.choices(action=[app_commands.Choice(name="Hug 🤗", value="hug"),
                              app_commands.Choice(name="Slap 🐟", value="slap"),
                              app_commands.Choice(name="High five 🙌", value="highfive")])
async def f_interact(interaction: discord.Interaction, action: app_commands.Choice[str], member: discord.Member):
    line = random.choice(INTERACT[action.value]).format(a=interaction.user.mention, b=member.mention)
    await interaction.response.send_message(line, allowed_mentions=discord.AllowedMentions(users=[member]))


@fun.command(name="avatar", description="Show someone's profile picture")
async def f_avatar(interaction: discord.Interaction, member: discord.Member = None):
    member = member or interaction.user
    await interaction.response.send_message(embed=emb(
        f"{member.display_name}'s avatar", color=COLORS["info"], image=member.display_avatar.url))


@fun.command(name="poll", description="Start a quick poll (members vote with reactions)")
async def f_poll(interaction: discord.Interaction, question: app_commands.Range[str, 3, 200],
                 option1: app_commands.Range[str, 1, 100], option2: app_commands.Range[str, 1, 100],
                 option3: app_commands.Range[str, 1, 100] = None, option4: app_commands.Range[str, 1, 100] = None):
    options = [o for o in (option1, option2, option3, option4) if o]
    await interaction.response.send_message(embed=emb(
        f"📊 {question}", "\n".join(f"{NUMS[i]} {o}" for i, o in enumerate(options)), COLORS["info"],
        author=interaction.user, footer_text="React with a number to vote"))
    message = await interaction.original_response()
    for i in range(len(options)):
        await message.add_reaction(NUMS[i])


class TriviaButton(discord.ui.Button):
    def __init__(self, index, label):
        super().__init__(label=label[:80], style=discord.ButtonStyle.blurple)
        self.index = index

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if view.done:
            return await interaction.response.send_message("Someone already answered this one!", ephemeral=True)
        view.done = True
        for b in view.children:
            b.disabled = True
            if b.index == view.answer:
                b.style = discord.ButtonStyle.green
            elif b is self:
                b.style = discord.ButtonStyle.red
        await interaction.response.edit_message(view=view)
        right = self.index == view.answer
        await interaction.followup.send(
            f"{'✅' if right else '❌'} {interaction.user.mention} "
            + ("got it right!" if right else f"guessed wrong. The answer was **{view.children[view.answer].label}**."),
            allowed_mentions=discord.AllowedMentions(users=[interaction.user]))


@fun.command(name="trivia", description="Answer a trivia question (first to answer counts)")
async def f_trivia(interaction: discord.Interaction):
    question, options, answer = random.choice(TRIVIA)
    order = list(range(len(options)))
    random.shuffle(order)
    view = discord.ui.View(timeout=60)
    view.done, view.answer = False, order.index(answer)
    for i, o in enumerate(order):
        view.add_item(TriviaButton(i, options[o]))
    await interaction.response.send_message(embed=emb("❓ Trivia", f"### {question}", COLORS["purple"],
                                                      footer_text="You have 60 seconds"), view=view)


@fun.command(name="say", description="Make the bot say something (staff only)")
@staff_only()
async def f_say(interaction: discord.Interaction, message: app_commands.Range[str, 1, 1500]):
    await interaction.response.send_message("Sent!", ephemeral=True)
    await interaction.channel.send(message, allowed_mentions=discord.AllowedMentions.none())


bot.tree.add_command(fun)


minecraft.register(sys.modules[__name__])

# ---------------------------------------------------------------------------
# RUN
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is missing. Copy env_template.txt to .env and fill it in.")
    bot.run(TOKEN)
