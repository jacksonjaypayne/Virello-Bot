import operations as ops
import sqlite3
from datetime import datetime
from datetime import timezone
import discord
from discord.ext import tasks
from discord import app_commands
import configuration as cfg
from runtime import PRIVATE_GUILD_ID, bot, conn, format_remaining, parse_db_time, record, require_gang_leadership


# =========================
# GANG STATUS BOARD
# =========================
GANG_STATUSES = ["SHOOTING", "NO BEEF", "WAR", "BREACHING"]
GANG_CATEGORIES = ["syndicated", "registered"]

def normalized_gang_name(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())

def build_gang_board() -> str:
    white = "\x1b[1;37m"
    grey = "\x1b[1;30m"
    reset = "\x1b[0m"
    colors = {"SHOOTING": "\x1b[1;33m", "NO BEEF": "\x1b[1;32m", "WAR": "\x1b[1;31m", "BREACHING": "\x1b[1;35m", "GRACE": "\x1b[1;34m"}
    lines = []
    # Fixed column widths keep both sections aligned, including longer gang names.
    gang_width = max(16, min(32, max((len(row[0]) for row in conn.execute(
        "SELECT name FROM gang_statuses").fetchall()), default=0) + 2))
    now = datetime.now(timezone.utc)
    active_grace = {}
    for name, start, end in conn.execute(
            "SELECT gang_name,start_time,end_time FROM grace_timers WHERE guild_id=? ORDER BY end_time",
            (PRIVATE_GUILD_ID,)):
        expiry = parse_db_time(end)
        if parse_db_time(start) <= now < expiry:
            active_grace[normalized_gang_name(name)] = format_remaining(expiry - now)
    status_width = 14 if active_grace else max(map(len, GANG_STATUSES))
    divider = "─" * (gang_width + status_width)
    for category, title in [("syndicated", "SYNDICATED GANGS"), ("registered", "REGISTERED GANGS")]:
        lines.extend([
            f"{white}╔══════════════════════════════╗{reset}",
            f"{white}║{title.center(30)}║{reset}",
            f"{white}╚══════════════════════════════╝{reset}",
            "",
            f"{white}{'Gang':<{gang_width}}Status{reset}",
            f"{grey}{divider}{reset}"
        ])
        rows = conn.execute(
            "SELECT name, status FROM gang_statuses WHERE category=? ORDER BY sort_order, name",
            (category,)
        ).fetchall()
        for name, status in rows:
            remaining = active_grace.get(normalized_gang_name(name))
            if remaining:
                status = "GRACE"
            suffix = f" {remaining}" if remaining else ""
            lines.append(f"{name:<{gang_width}}{colors.get(status, white)}{status}{suffix}{reset}")
        lines.append("")
    result = "```ansi\n" + "\n".join(lines).rstrip() + "\n```"
    if len(result) > 2000:
        raise ValueError("The gang status board exceeds Discord's 2000-character message limit.")
    return result

# Update only when the visible grace state changes, including after restarts.
_last_gang_board_content: str | None = None

@tasks.loop(seconds=15)
async def gang_grace_board_loop() -> None:
    global _last_gang_board_content
    try:
        content = build_gang_board()
        if content == _last_gang_board_content:
            return
        guild = bot.get_guild(PRIVATE_GUILD_ID)
        if guild is None:
            return
        await publish_gang_board(guild)
        _last_gang_board_content = content
    except Exception as exc:
        ops.report("gang_grace_board_loop", exc)
        print(f"Grace status board update failed: {exc}")

def roster():
    return [row[0] for row in conn.execute(
        "SELECT name FROM gang_statuses ORDER BY category DESC, sort_order, name")]


def resolve_gang(value):
    names = roster()
    matches = [n for n in names if normalized_gang_name(n) == normalized_gang_name(value)]
    return next((n for n in matches if n.casefold() == value.strip().casefold()),
                matches[0] if len(matches) == 1 else None)


async def gang_name_autocomplete(interaction: discord.Interaction, current: str):
    if interaction.guild_id != PRIVATE_GUILD_ID:
        return []
    return [app_commands.Choice(name=n, value=n) for n in roster()
            if normalized_gang_name(current) in normalized_gang_name(n)][:25]


class GangPicker(discord.ui.View):
    def __init__(self, names, page=0):
        super().__init__(timeout=120)
        self.names, self.page = names, page
        self.previous.disabled = page == 0
        self.more.disabled = (page+1)*25 >= len(names)
        self.choose.options = [discord.SelectOption(label=n) for n in names[page*25:(page+1)*25]]

    @discord.ui.select(placeholder="Choose a gang", row=0)
    async def choose(self, interaction, select):
        if await require_gang_leadership(interaction):
            gang = select.values[0]
            await interaction.response.edit_message(content=f"Set the saved status for {gang}. Active grace stays visible.",
                                                    view=StatusPicker(gang))

    @discord.ui.button(label="Previous", row=1)
    async def previous(self, interaction, button):
        await interaction.response.edit_message(view=GangPicker(self.names, self.page-1))

    @discord.ui.button(label="Next", row=1)
    async def more(self, interaction, button):
        await interaction.response.edit_message(view=GangPicker(self.names, self.page+1))


class StatusPicker(discord.ui.View):
    def __init__(self, gang):
        super().__init__(timeout=120)
        self.gang = gang

    @discord.ui.select(placeholder="Choose a status",
                       options=[discord.SelectOption(label=s) for s in GANG_STATUSES])
    async def choose(self, interaction, select):
        if not await change_status(interaction, self.gang, select.values[0]):
            return
        self.stop()
        await interaction.edit_original_response(content="Selection closed.", view=None)


class GangBoard(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Change status", custom_id="virello:gang:status", style=discord.ButtonStyle.primary)
    async def change(self, interaction, button):
        if not await require_gang_leadership(interaction):
            return
        names = roster()
        if not names:
            await interaction.response.send_message("Use /gangadd first.", ephemeral=True)
            return
        await interaction.response.send_message("Select a gang.", view=GangPicker(names), ephemeral=True)


async def publish_gang_board(guild: discord.Guild) -> discord.Message:
    channel = guild.get_channel(cfg.channels['board'])
    if not isinstance(channel, discord.TextChannel):
        channel = await bot.fetch_channel(cfg.channels['board'])
    if not isinstance(channel, discord.TextChannel):
        raise ValueError("Gang status channel is not a text channel.")
    content = build_gang_board()
    # Always edit the existing, fixed message. Never post a replacement.
    try:
        message = await channel.fetch_message(cfg.messages['board'])
    except discord.NotFound as exc:
        raise ValueError(
            f"Gang board message {cfg.messages['board']} was not found in this channel. "
            "The bot will not create a replacement."
        ) from exc
    await message.edit(content=content, view=GangBoard())
    return message

@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.default_permissions(manage_guild=True)
@bot.tree.command(name="gangadd", description="Add a syndicated or registered gang")
@app_commands.choices(category=[app_commands.Choice(name="Syndicated", value="syndicated"), app_commands.Choice(name="Registered", value="registered")],
                      status=[app_commands.Choice(name=value.title(), value=value) for value in GANG_STATUSES])
async def gangadd_cmd(interaction: discord.Interaction, name: str, category: str, status: str = "NO BEEF"):
    if not await require_gang_leadership(interaction): return
    name = name.strip()
    if not name or len(name) > 16 or any(c in name for c in "\n\r\x1b`"):
        await interaction.response.send_message("❌ Gang name must be 1–16 characters with no newlines or formatting codes.", ephemeral=True)
        return
    if not normalized_gang_name(name) or any(normalized_gang_name(name) == normalized_gang_name(n) for n in roster()):
        await interaction.response.send_message("❌ That gang already exists.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        with conn:
            conn.execute("INSERT INTO gang_statuses VALUES (?, ?, ?, ?)", (name, category, status,
                conn.execute("SELECT COALESCE(MAX(sort_order), -1)+1 FROM gang_statuses").fetchone()[0]))
            record(interaction, "Gang added", f"{name} ({category}): {status}", name)
            build_gang_board()
    except (ValueError, sqlite3.Error) as exc:
        await interaction.followup.send(f"Could not add gang: {exc}", ephemeral=True)
        return
    try:
        msg = await publish_gang_board(interaction.guild)
        await interaction.followup.send(f"✅ Added **{name}** ({category}, {status}). Updated {msg.jump_url}", ephemeral=True)
    except Exception as e:
        ops.report("gangadd_cmd", e)
        await interaction.followup.send(f"❌ Saved gang, but could not update board: {e}", ephemeral=True)

@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.default_permissions(manage_guild=True)
@bot.tree.command(name="gangstatus", description="Change a gang's beef status")
@app_commands.autocomplete(gang=gang_name_autocomplete)
@app_commands.choices(status=[app_commands.Choice(name=value.title(), value=value) for value in GANG_STATUSES])
async def gangstatus_cmd(interaction: discord.Interaction, gang: str, status: str):
    await change_status(interaction, gang, status)


async def change_status(interaction, gang, status):
    if not await require_gang_leadership(interaction): return
    gang = resolve_gang(gang)
    if not gang:
        await interaction.response.send_message("❌ Gang not found.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    with conn:
        row = conn.execute("SELECT status FROM gang_statuses WHERE name=?", (gang,)).fetchone()
        if row and status in GANG_STATUSES:
            conn.execute("UPDATE gang_statuses SET status=? WHERE name=?", (status, gang))
            record(interaction, "Status", f"{gang}: {row[0]} -> {status}", gang)
    if not row or status not in GANG_STATUSES:
        await interaction.followup.send("Selection expired. Try again.", ephemeral=True)
        return
    try:
        msg = await publish_gang_board(interaction.guild)
        await interaction.followup.send(f"✅ **{gang}** is now **{status}**. Updated {msg.jump_url}", ephemeral=True)
    except Exception as e:
        ops.report("change_status", e)
        await interaction.followup.send(f"❌ Status saved, but board update failed: {e}", ephemeral=True)
    return True


@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.default_permissions(manage_guild=True)
@bot.tree.command(name="gangremove", description="Remove a gang from the status board")
@app_commands.autocomplete(gang=gang_name_autocomplete)
async def gangremove_cmd(interaction: discord.Interaction, gang: str):
    if not await require_gang_leadership(interaction): return
    gang = resolve_gang(gang)
    if not gang:
        await interaction.response.send_message("❌ Gang not found.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    with conn:
        if conn.execute("DELETE FROM gang_statuses WHERE name=?", (gang,)).rowcount:
            record(interaction, "Gang removed", gang, gang)
    try:
        msg = await publish_gang_board(interaction.guild)
        await interaction.followup.send(f"✅ Removed **{gang}**. Updated {msg.jump_url}", ephemeral=True)
    except Exception as e:
        ops.report("gangremove_cmd", e)
        await interaction.followup.send(f"❌ Gang removed, but board update failed: {e}", ephemeral=True)

@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
@app_commands.default_permissions(manage_guild=True)
@bot.tree.command(name="gangstatusrefresh", description="Refresh the existing gang status board")
async def gangstatusrefresh_cmd(interaction: discord.Interaction):
    if not await require_gang_leadership(interaction): return
    await interaction.response.defer(ephemeral=True)
    try:
        msg = await publish_gang_board(interaction.guild)
        await interaction.followup.send(f"✅ Refreshed {msg.jump_url}", ephemeral=True)
    except Exception as e:
        ops.report("gangstatusrefresh_cmd", e)
        await interaction.followup.send(f"❌ {e}", ephemeral=True)
