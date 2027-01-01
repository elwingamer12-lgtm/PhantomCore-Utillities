"""Minecraft (Java: Paper/Spigot/Purpur) features: status, RCON, log bridge, whitelist, linking."""
import asyncio
import json
import os
import random
import re
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from mcstatus import JavaServer

load_dotenv()
ADDRESS = os.getenv("MC_ADDRESS", "")          # what players type, e.g. play.example.com:25565
GUILD_ID = int(os.getenv("MC_GUILD_ID") or 0)  # the ONE Discord server allowed to control Minecraft
RCON_HOST = os.getenv("MC_RCON_HOST") or ADDRESS.split(":")[0]
RCON_PORT = int(os.getenv("MC_RCON_PORT") or 25575)
RCON_PASSWORD = os.getenv("MC_RCON_PASSWORD", "")
SLEEP_WORDS = [w.strip().lower() for w in os.getenv("MC_SLEEP_WORDS", "sleeping,hibernat,asleep").split(",") if w.strip()]
LOG_PATH = os.getenv("MC_LOG_PATH", "")        # usually logs/latest.log
SFTP_HOST = os.getenv("MC_SFTP_HOST", "")      # leave empty if the bot runs on the same machine
SFTP_PORT = int(os.getenv("MC_SFTP_PORT") or 22)
SFTP_USER = os.getenv("MC_SFTP_USER", "")
SFTP_PASSWORD = os.getenv("MC_SFTP_PASSWORD", "")
PANEL_URL = (os.getenv("MC_PANEL_URL") or "").rstrip("/")  # https://panel.play.hosting
PANEL_KEY = os.getenv("MC_PANEL_KEY", "")        # Client API key from your panel account
PANEL_SERVER = os.getenv("MC_PANEL_SERVER", "")  # the short ID in the panel's server address

core = None  # the bot.py module, set by register()
NAME_RE = re.compile(r"\.?\w{2,16}")           # leading dot = Bedrock players via Floodgate
PREFIX = r"^\[\d\d:\d\d:\d\d(?: INFO\]|\] \[(?:Server thread|Async Chat Thread[^\]]*)/INFO\]): "
LINE_RE = re.compile(PREFIX + r"(.*)$")
CHAT_RE = re.compile(r"(?:\[Not Secure\] )?<(\.?\w{2,16})> (.*)")
JOIN_RE = re.compile(r"(\.?\w{2,16}) (joined|left) the game")
CMD_RE = re.compile(r"(\.?\w{2,16}) issued server command: (.*)")
ADV_RE = re.compile(r"(\.?\w{2,16}) has (?:made the advancement|completed the challenge|reached the goal) \[(.+)\]")
DEATH_RE = re.compile(r"\.?\w{2,16} (?:was (?:slain|shot|killed|blown up|fireballed|pummeled|squashed|squished|impaled|"
                      r"skewered|struck|doomed|burn|burnt|frozen|stung|obliterated|poked|pricked|roasted)|drowned|blew up|"
                      r"hit the ground|fell |burned to death|went up in flames|walked into|tried to swim|starved to death|"
                      r"suffocated|withered away|froze to death|experienced kinetic|discovered |died|didn't want to live|"
                      r"left the confines)")
SECRET_CMD = re.compile(r"^/(\S*:)?(login|l|register|reg|changepassword|changepw|msg|tell|w|r)\b", re.I)


def parse_line(line):
    """Turn one log line into (kind, player, text), or None."""
    m = LINE_RE.match(line.rstrip("\r\n"))
    if not m:
        return None
    body = m.group(1)
    if c := CHAT_RE.fullmatch(body):  # chat is checked first so players can't fake other events
        return "chat", c[1], c[2]
    if j := JOIN_RE.fullmatch(body):
        return ("join" if j[2] == "joined" else "leave"), j[1], ""
    if c := CMD_RE.fullmatch(body):
        return "command", c[1], c[2]
    if a := ADV_RE.fullmatch(body):
        return "advancement", a[1], a[2]
    if DEATH_RE.match(body):
        return "death", body.split(" ")[0], body
    return None


def clean(text):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(text))


# ---------- RCON ----------
async def _packet(reader):
    size = int.from_bytes(await reader.readexactly(4), "little")
    body = await reader.readexactly(size)
    return int.from_bytes(body[:4], "little", signed=True), body[8:-2]


async def rcon(command):
    if not RCON_PASSWORD:
        raise RuntimeError("RCON isn't set up (MC_RCON_PASSWORD is missing).")
    command = " ".join(command.splitlines())
    if len(command.encode()) > 1400:
        raise RuntimeError("That command is too long.")

    async def run():
        reader, writer = await asyncio.open_connection(RCON_HOST, RCON_PORT)
        try:
            def send(kind, text):
                body = (1).to_bytes(4, "little") + kind.to_bytes(4, "little") + text.encode() + b"\0\0"
                writer.write(len(body).to_bytes(4, "little") + body)

            send(3, RCON_PASSWORD)
            if (await _packet(reader))[0] == -1:
                raise RuntimeError("The RCON password is wrong.")
            send(2, command)
            out = (await _packet(reader))[1]
            while len(out) >= 4096:  # long answers come in several packets
                try:
                    out += (await asyncio.wait_for(_packet(reader), 0.5))[1]
                except asyncio.TimeoutError:
                    break
            return re.sub("§.", "", out.decode(errors="replace"))
        finally:
            writer.close()

    try:
        return await asyncio.wait_for(run(), 8)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        raise RuntimeError("I couldn't reach the server. It may be asleep or offline.")


async def tellraw(target, text, color="white"):
    await rcon(f"tellraw {target} " + json.dumps({"text": text, "color": color}))


# ---------- helpers ----------
def guild():
    g = core.bot.get_guild(GUILD_ID)
    if g:
        core.CUR_GUILD.set(g.id)
    return g


def channel(kind):
    g = guild()
    cid = core.data["channels"].get(kind) if g else None
    return g.get_channel(cid) if cid else None


def allowed(level="everyone"):
    async def predicate(i: discord.Interaction):
        if i.guild_id != GUILD_ID:
            raise app_commands.CheckFailure("Minecraft commands aren't enabled in this server.")
        if level == "staff" and not core.is_staff(i.user):
            raise app_commands.CheckFailure("You need the staff role to use this.")
        if level == "admin" and not i.user.guild_permissions.administrator:
            raise app_commands.CheckFailure("Only administrators can use this.")
        return True
    return app_commands.check(predicate)


async def reply(i, title, desc="", color="info", private=True):
    send = i.followup.send if i.response.is_done() else i.response.send_message
    await send(embed=core.emb(title, desc, core.COLORS[color]), ephemeral=private)


# ---------- status ----------
pending = {"state": None, "count": 0}
LOOK = {"online": ("🟢 Server Online", "success"), "sleeping": ("🌙 Server Sleeping", "warn"),
        "offline": ("🔴 Server Offline", "error")}


async def ping():
    """(state, info). Sleeping hosts usually answer with 0 max players or a 'sleeping' message."""
    try:
        server = await JavaServer.async_lookup(ADDRESS, timeout=5)
        s = await server.async_status()
    except Exception:
        return "offline", {}
    words = f"{s.motd.to_plain()} {s.version.name}".lower()
    if s.players.max == 0 or any(w in words for w in SLEEP_WORDS):
        return "sleeping", {}
    return "online", {"online": s.players.online, "max": s.players.max, "version": s.version.name}


def status_embed(state, info):
    title, color = LOOK[state]
    fields = [("🔗 Address", f"```{ADDRESS}```", False)]
    if info:
        fields += [("👥 Players", f"**{info['online']}/{info['max']}**", True), ("📦 Version", info["version"], True)]
    return core.emb(title, core.T(f"server_{state}"), core.COLORS[color], fields)


@tasks.loop(seconds=30)
async def status_loop():
    try:
        state, info = await ping()
        pending["count"] = pending["count"] + 1 if pending["state"] == state else 1
        pending["state"] = state
        saved = core.data["mc_state"]
        changed = state != saved.get("state") and (pending["count"] >= 2 or not saved)
        if not changed and state != saved.get("state"):
            return  # wait for a second check, so one dropped ping doesn't post "offline"
        ch = channel("status")
        if changed:
            first = not saved
            saved["state"] = state
            core.save_data()
            if ch and not first:
                rid = core.data["session_role"] if state == "online" else None
                await ch.send(content=f"<@&{rid}>" if rid else None, embed=status_embed(state, info),
                              allowed_mentions=discord.AllowedMentions(roles=True))
        key = [state, info.get("online"), ch.id if ch else None]
        if ch and key != saved.get("shown"):  # one live status message that edits itself
            old = core.data["status_msg"]
            try:
                if not old or old[0] != ch.id:
                    raise LookupError
                await ch.get_partial_message(old[1]).edit(embed=status_embed(state, info))
            except (LookupError, discord.NotFound):
                core.data["status_msg"] = [ch.id, (await ch.send(embed=status_embed(state, info))).id]
            saved["shown"] = key
            core.save_data()
    except Exception as ex:
        print("Status check failed:", repr(ex))


# ---------- panel (start the server) ----------
async def panel(method, path, **kwargs):
    if not (PANEL_URL and PANEL_KEY and PANEL_SERVER):
        raise RuntimeError("Starting isn't set up. Fill in the MC_PANEL settings in .env.")
    url = f"{PANEL_URL}/api/client/servers/{PANEL_SERVER}/{path}"
    headers = {"Authorization": f"Bearer {PANEL_KEY}", "Accept": "application/json"}
    try:
        async with core.bot.http_session.request(method, url, headers=headers,
                                                 timeout=aiohttp.ClientTimeout(total=15), **kwargs) as r:
            if r.status >= 300:
                body = await r.text()
                if r.headers.get("cf-mitigated") == "challenge" or "Just a moment" in body:
                    why = "Cloudflare is blocking the bot before it reaches the panel. Your key wasn't checked."
                elif "json" in r.content_type:
                    why = "The panel itself said no: " + body[:300]
                else:
                    why = "The answer didn't come from the panel API: " + r.headers.get("server", "unknown server")
                raise RuntimeError(f"Error {r.status}. {why}")
            if r.status == 204:
                return None
            return await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        raise RuntimeError("I couldn't get a proper answer from the panel.")


# ---------- logs -> Discord ----------
link_codes = {}   # code -> (discord user id, expiry)
last_call = {}


async def handle(events):
    lines = {}  # batched per channel to stay under Discord's rate limit
    for kind, player, text in events:
        add = lambda ch, line: lines.setdefault(ch, []).append(line)
        name = clean(player)
        if kind == "chat":
            words = text.split()
            if words[:1] == ["!link"]:
                await finish_link(player, words[1] if len(words) > 1 else "")
                continue
            if words[:1] == ["!staff"]:
                await mod_call(player, text[6:].strip())
                continue
            add("mc_chat", f"**{name}**: {clean(text)}")
        elif kind in ("join", "leave"):
            add("mc_join", f"{'🟢' if kind == 'join' else '🔴'} **{name}** {'joined' if kind == 'join' else 'left'}")
        elif kind == "death":
            add("mc_death", f"💀 {clean(text)}")
        elif kind == "advancement":
            add("mc_chat", f"🏆 **{name}** earned **{clean(text)}**")
        elif kind == "command" and not SECRET_CMD.match(text):
            add("mc_command", f"⌨️ **{name}**: {clean(text)}")
    for kind, items in lines.items():
        ch = channel(kind)
        if ch:
            for part in core.chunks("\n".join(items)):
                await ch.send(part, allowed_mentions=discord.AllowedMentions.none())


async def mod_call(player, reason):
    ch = channel("mc_modcall")
    if not ch or time.time() - last_call.get(player, 0) < 60:
        return
    last_call[player] = time.time()
    rid = core.data["staff_role"]
    await ch.send(content=f"<@&{rid}>" if rid else None, allowed_mentions=discord.AllowedMentions(roles=True),
                  embed=core.emb("📞 Staff Requested", f"**{clean(player)}**: {clean(reason) or 'No reason given'}",
                                 core.COLORS["warn"]))


async def follow(read_size, read_from):
    offset, buffer = await read_size(), b""  # start at the end: don't repost old lines
    while True:
        await asyncio.sleep(5)
        size = await read_size()
        if size < offset:  # the server restarted and started a new log
            offset, buffer = 0, b""
        if size == offset:
            continue
        data = await read_from(offset, min(size - offset, 200_000))
        offset += len(data)
        *full, buffer = (buffer + data).split(b"\n")
        events = [e for line in full if (e := parse_line(line.decode(errors="replace")))]
        try:
            await handle(events)
        except Exception as ex:
            print("Log relay error:", repr(ex))


async def log_task():
    await core.bot.wait_until_ready()
    while not core.bot.is_closed():
        try:
            if SFTP_HOST:
                import asyncssh
                async with asyncssh.connect(SFTP_HOST, port=SFTP_PORT, username=SFTP_USER,
                                            password=SFTP_PASSWORD, known_hosts=None) as conn:
                    async with conn.start_sftp_client() as sftp:
                        async def size():
                            return (await sftp.stat(LOG_PATH)).size

                        async def read(offset, n):
                            async with sftp.open(LOG_PATH, "rb") as f:
                                return await f.read(n, offset)
                        await follow(size, read)
            else:
                async def size():
                    return os.path.getsize(LOG_PATH)

                async def read(offset, n):
                    with open(LOG_PATH, "rb") as f:
                        f.seek(offset)
                        return f.read(n)
                await follow(size, read)
        except Exception as ex:
            print("Can't read the server log, retrying in 30s:", repr(ex))
            await asyncio.sleep(30)


# ---------- Discord chat -> game ----------
async def chat_to_game(message: discord.Message):
    if not message.guild or message.guild.id != GUILD_ID or message.author.bot:
        return
    ch = channel("mc_chat")
    if not ch or message.channel.id != ch.id or not message.clean_content:
        return
    await asyncio.sleep(1.5)  # give AutoMod time to delete it
    try:
        await message.channel.fetch_message(message.id)
        await tellraw("@a", f"[Discord] {message.author.display_name}: {message.clean_content[:250]}", "aqua")
    except discord.NotFound:
        pass
    except (RuntimeError, discord.HTTPException):
        try:
            await message.add_reaction("⚠️")
        except discord.HTTPException:
            pass


# ---------- linking ----------
def save_link(user_id, name):
    links = core.data["links"]
    for uid in [u for u, n in links.items() if n.lower() == name.lower()]:
        del links[uid]
    links[str(user_id)] = name
    core.save_data()


async def finish_link(player, code):
    entry = link_codes.pop(code, None)
    if entry and entry[1] > time.time():
        save_link(entry[0], player)
        text = "Your Discord account is now linked."
    else:
        text = "That code is wrong or expired. Run /link in Discord again."
    try:
        await tellraw(player, text, "yellow")
    except RuntimeError:
        pass


# ---------- commands ----------
server_group = app_commands.Group(name="server", description="Minecraft server")
wl_group = app_commands.Group(name="whitelist", description="Minecraft whitelist")


@server_group.command(name="status", description="Check if the server is running")
@allowed()
async def server_status(i: discord.Interaction):
    await i.response.defer()
    await i.followup.send(embed=status_embed(*await ping()))


@server_group.command(name="players", description="Who is online")
@allowed()
async def server_players(i: discord.Interaction):
    await i.response.defer()
    await reply(i, "👥 Players", clean(await rcon("list")), private=False)


@server_group.command(name="start", description="Start the server (staff)")
@app_commands.checks.cooldown(1, 60, key=lambda i: i.guild_id)
@allowed("staff")
async def server_start(i: discord.Interaction):
    await i.response.defer()
    state = (await panel("GET", "resources"))["attributes"]["current_state"]
    if state != "offline":
        return await reply(i, "Nothing to start", f"The panel says the server is **{state}**.", "warn", False)
    await panel("POST", "power", json={"signal": "start"})
    await reply(i, "🚀 Starting the server", f"{i.user.mention} started it. This can take a few minutes. "
                "The status channel updates when it's online.", "success", False)


@app_commands.command(name="mc", description="Run a server console command")
@app_commands.default_permissions(administrator=True)
@allowed("admin")
async def mc_command(i: discord.Interaction, command: str):
    await i.response.defer(ephemeral=True)
    command = command.lstrip("/")
    out = await rcon(command)
    ch = channel("mc_command")
    if ch:
        await ch.send(f"⌨️ {i.user.mention} ran `{command[:500].replace('`', '')}`",
                      allowed_mentions=discord.AllowedMentions.none())
    await reply(i, "✅ Command sent", clean(out[:3500]) or "No output.", "success")


async def whitelist(action, name):
    if not NAME_RE.fullmatch(name):
        raise RuntimeError("That isn't a valid Minecraft name.")
    return await rcon(f"whitelist {action} {name}")


@wl_group.command(name="add", description="Add a player (staff)")
@allowed("staff")
async def wl_add(i: discord.Interaction, username: str):
    await i.response.defer(ephemeral=True)
    await reply(i, "Whitelist", clean(await whitelist("add", username)), "success")


@wl_group.command(name="remove", description="Remove a player (staff)")
@allowed("staff")
async def wl_remove(i: discord.Interaction, username: str):
    await i.response.defer(ephemeral=True)
    await reply(i, "Whitelist", clean(await whitelist("remove", username)), "success")


class WhitelistReview(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def decide(self, i: discord.Interaction, approve):
        if i.guild_id != GUILD_ID or not core.is_staff(i.user):
            return await i.response.send_message("Staff only.", ephemeral=True)
        embed = i.message.embeds[0]
        _, user_id, name = embed.footer.text.split(":")
        await i.response.defer()
        if approve:
            try:
                await whitelist("add", name)
            except RuntimeError as ex:  # buttons stay, so staff can retry once the server is awake
                return await i.followup.send(f"❌ {ex}", ephemeral=True)
            save_link(int(user_id), name)
        verdict = "approved" if approve else "denied"
        embed.title = f"{'✅' if approve else '❌'} Whitelist {verdict}"
        embed.add_field(name="Reviewed by", value=i.user.mention)
        await i.message.edit(embed=embed, view=None)
        member = i.guild.get_member(int(user_id))
        if member:
            await core.try_dm(member, core.emb(f"Whitelist {verdict}", f"Your request for **{clean(name)}** "
                                               f"in **{i.guild.name}** was {verdict}."))

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.green, custom_id="wl:yes")
    async def yes(self, i, button):
        await self.decide(i, True)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.red, custom_id="wl:no")
    async def no(self, i, button):
        await self.decide(i, False)


@wl_group.command(name="request", description="Ask to be whitelisted")
@app_commands.checks.cooldown(1, 300)
@allowed()
async def wl_request(i: discord.Interaction, username: str):
    ch = channel("whitelist")
    if not ch or not NAME_RE.fullmatch(username):
        return await reply(i, "❌ Can't send that", "Check the username. Staff also need to set the "
                           "whitelist channel with `/setup channel`.", "error")
    e = core.emb("📝 Whitelist Request", f"{i.user.mention} wants to join as **{clean(username)}**.",
                 core.COLORS["warn"])
    e.set_footer(text=f"wl:{i.user.id}:{username}")
    await ch.send(embed=e, view=WhitelistReview())
    await reply(i, "✅ Request sent", "Staff will review it soon.", "success")


@app_commands.command(name="link", description="Link your Minecraft account")
@allowed()
async def link(i: discord.Interaction):
    if not LOG_PATH:
        return await reply(i, "❌ Linking is off", "The server log isn't set up.", "error")
    code = str(random.SystemRandom().randint(100000, 999999))
    link_codes[code] = (i.user.id, time.time() + 600)
    await reply(i, "🔗 Link your account", f"Join the server and type this in chat within 10 minutes:\n```!link {code}```")


@app_commands.command(name="unlink", description="Remove your Minecraft link")
@allowed()
async def unlink(i: discord.Interaction):
    core.data["links"].pop(str(i.user.id), None)
    core.save_data()
    await reply(i, "✅ Unlinked")


@app_commands.command(name="whois", description="Show a member's Minecraft name")
@allowed()
async def whois(i: discord.Interaction, member: discord.Member):
    name = core.data["links"].get(str(member.id))
    await reply(i, "🔎 Who is", f"{member.mention}: **{clean(name)}**" if name else f"{member.mention} isn't linked.")


def register(bot_module):
    global core
    core = bot_module
    for cmd in (server_group, wl_group, mc_command, link, unlink, whois):
        core.bot.tree.add_command(cmd)
    core.bot.add_listener(chat_to_game, "on_message")


_tasks = []


def start():
    core.bot.add_view(WhitelistReview())
    if not (ADDRESS and GUILD_ID):
        return print("Minecraft features OFF: set MC_ADDRESS and MC_GUILD_ID.")

    async def wait():
        await core.bot.wait_until_ready()
    status_loop.before_loop(wait)
    status_loop.start()
    if LOG_PATH:
        _tasks.append(asyncio.create_task(log_task()))
