"""Minecraft (Java: Paper/Spigot/Purpur) features: server status, player list, panel link."""
import asyncio
import os

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv
from mcstatus import JavaServer

load_dotenv()
ADDRESS = os.getenv("MC_ADDRESS", "")          # what players type, e.g. play.example.com:25565
GUILD_ID = int(os.getenv("MC_GUILD_ID") or 0)  # the ONE Discord server allowed to control Minecraft
SLEEP_WORDS = [w.strip().lower() for w in os.getenv("MC_SLEEP_WORDS", "sleeping,hibernat,asleep").split(",") if w.strip()]
PANEL_URL = os.getenv("MC_PANEL_URL") or "https://panel.play.hosting"

core = None  # the bot.py module, set by register()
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


# ---------- commands ----------
server_group = app_commands.Group(name="server", description="Minecraft server")


@server_group.command(name="status", description="Check if the server is running")
@allowed()
async def server_status(i: discord.Interaction):
    await i.response.defer()
    await i.followup.send(embed=status_embed(*await ping()))


@server_group.command(name="players", description="Who is online")
@allowed()
async def server_players(i: discord.Interaction):
    await i.response.defer()
    try:
        server = await JavaServer.async_lookup(ADDRESS, timeout=5)
        players = (await server.async_status()).players
    except Exception:
        return await reply(i, "👥 Players", "I couldn't reach the server.", "error", False)
    names = ", ".join(discord.utils.escape_markdown(p.name) for p in (players.sample or []))
    await reply(i, f"👥 Players: {players.online}/{players.max}", names or "No names to show.", private=False)


@server_group.command(name="start", description="Get the link to start the server (staff)")
@allowed("staff")
async def server_start(i: discord.Interaction):
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Open panel", url=PANEL_URL))
    await i.response.send_message("Open the panel and press **Start**.", view=view, ephemeral=True)


def register(bot_module):
    global core
    core = bot_module
    core.bot.tree.add_command(server_group)


def start():
    if not (ADDRESS and GUILD_ID):
        return print("Minecraft features OFF: set MC_ADDRESS and MC_GUILD_ID.")

    async def wait():
        await core.bot.wait_until_ready()
    status_loop.before_loop(wait)
    status_loop.start()
