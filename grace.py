import operations as ops
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import discord
from discord import app_commands
import configuration as cfg
from runtime import SYDNEY_TZ, acknowledge_redirect, bot, conn, cursor, ensure_private_guild, ensure_private_guild_and_timer_channel, format_discord_time, format_remaining, make_error_embed, parse_db_time, parse_duration, record
from beef import gang_name_autocomplete, publish_gang_board, resolve_gang


@bot.tree.command(name="grace", description="Start a grace timer")
@app_commands.autocomplete(gang=gang_name_autocomplete)
@app_commands.describe(
    gang="Gang name",
    start_time="Example: 7:00PM",
    duration="HH:MM:SS format"
)
async def grace_cmd(
    interaction: discord.Interaction,
    gang: str,
    start_time: str,
    duration: str
) -> None:
    if not await ensure_private_guild(interaction):
        return

    guild = interaction.guild
    grace_channel = guild.get_channel(cfg.channels['grace'])
    if not isinstance(grace_channel, discord.TextChannel):
        await interaction.response.send_message(
            embed=make_error_embed("❌ Missing Grace Channel", f"I couldn't find <#{cfg.channels['grace']}>."),
            ephemeral=True
        )
        return

    gang = resolve_gang(gang)
    if gang is None:
        await interaction.response.send_message("Choose a current gang from the beef board.", ephemeral=True)
        return

    try:
        delta = parse_duration(duration)
    except ValueError as e:
        await interaction.response.send_message(
            embed=make_error_embed("❌ Invalid Duration", str(e)),
            ephemeral=True
        )
        return

    try:
        parsed_start = datetime.strptime(start_time.upper(), "%I:%M%p")
    except ValueError:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Invalid Start Time",
                "Use format like `7:00PM` or `11:30AM`."
            ),
            ephemeral=True
        )
        return

    now_sydney = datetime.now(SYDNEY_TZ)

    start_datetime_sydney = now_sydney.replace(
        hour=parsed_start.hour,
        minute=parsed_start.minute,
        second=0,
        microsecond=0
    )

    # A start time in the current minute begins immediately rather than tomorrow.
    if start_datetime_sydney < now_sydney:
        if (now_sydney - start_datetime_sydney).total_seconds() < 60:
            start_datetime_sydney = now_sydney
        else:
            start_datetime_sydney += timedelta(days=1)

    end_datetime_sydney = start_datetime_sydney + delta

    start_datetime = start_datetime_sydney.astimezone(timezone.utc)
    end_datetime = end_datetime_sydney.astimezone(timezone.utc)

    cursor.execute(
        "DELETE FROM grace_timers WHERE guild_id=? AND gang_name=?",
        (guild.id, gang.lower())
    )

    cursor.execute(
        """
        INSERT INTO grace_timers
        (guild_id, gang_name, start_time, end_time, channel_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            guild.id,
            gang.lower(),
            start_datetime.isoformat(),
            end_datetime.isoformat(),
            cfg.channels['grace']
        )
    )
    record(interaction, "Grace", f"{gang}: {start_datetime.isoformat()} for {duration}", gang)
    conn.commit()

    # Refresh immediately when the grace period is already active.
    try:
        await publish_gang_board(guild)
    except Exception as exc:
        ops.report("grace_cmd", exc)
        print(f"Could not refresh gang board after /grace: {exc}")

    embed = discord.Embed(
        title="✅ Grace Started",
        description=(f"Grace period active for **{gang}**." if start_datetime <= datetime.now(timezone.utc) else f"Grace period scheduled for **{gang}**."),
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(name="Duration", value=duration, inline=True)
    embed.add_field(name="Warning", value="No warning", inline=True)
    embed.add_field(name="Starts", value=format_discord_time(start_datetime), inline=False)
    embed.add_field(name="Ends", value=format_discord_time(end_datetime), inline=False)
    embed.set_footer(text=f"Started by {interaction.user.display_name}")

    await grace_channel.send(embed=embed)

    await interaction.response.send_message(
        f"✅ Posted grace timer for **{gang}** in <#{cfg.channels['grace']}>.",
        ephemeral=True
    )


@bot.tree.command(name="timelist", description="Show grace periods")
async def timelist_cmd(interaction: discord.Interaction) -> None:
    guild, timer_channel = await ensure_private_guild_and_timer_channel(interaction)

    if guild is None or timer_channel is None:
        return

    now = datetime.now(timezone.utc)

    embed = discord.Embed(
        title="⏳ Active Grace Timers",
        description="Current grace timers in this server.",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc)
    )

    active_found = False

    cursor.execute(
        "SELECT gang_name, start_time, end_time FROM grace_timers WHERE guild_id=? ORDER BY end_time ASC",
        (guild.id,)
    )
    grace_rows = cursor.fetchall()

    for gang_name, start_time_str, end_time_str in grace_rows:
        start_time_dt = parse_db_time(start_time_str)
        end_time = parse_db_time(end_time_str)
        remaining = end_time - now

        if remaining.total_seconds() > 0:
            active_found = True
            embed.add_field(
                name=f"Grace — {resolve_gang(gang_name) or gang_name}",
                value=(
                    f"Starts: {format_discord_time(start_time_dt)}\n"
                    f"Remaining: **{format_remaining(remaining)}**\n"
                    f"Ends: {format_discord_time(end_time)}"
                ),
                inline=False
            )
        else:
            cursor.execute(
                "DELETE FROM grace_timers WHERE guild_id=? AND gang_name=?",
                (guild.id, gang_name.lower())
            )
            conn.commit()

    if not active_found:
        embed = discord.Embed(
            title="📭 No Active Grace Timers",
            description="There are currently no grace timers running.",
            color=discord.Color.light_grey()
        )

    await timer_channel.send(embed=embed)
    await acknowledge_redirect(interaction, "Posted timer list")
