import operations as ops
import sqlite3
from datetime import datetime
from datetime import timedelta
from datetime import timezone
import discord
from discord import app_commands
import configuration as cfg
from runtime import bot, conn, ensure_private_guild, format_discord_time, get_compound_status_channel, get_kos_channel, log_action, make_error_embed, parse_duration, record
from beef import gang_name_autocomplete, publish_gang_board, resolve_gang


@bot.tree.command(name="unsafe", description="Mark the compound as unsafe")
async def unsafe_cmd(interaction: discord.Interaction) -> None:
    if not await ensure_private_guild(interaction):
        return

    status_channel = get_compound_status_channel(interaction.guild)

    if status_channel is None:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Missing Status Channel",
                f"I couldn't find <#{cfg.channels['compound']}>."
            ),
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title="🚨 COMPOUND UNSAFE",
        description="Hostiles are currently breaching the compound.",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(
        name="Warning",
        value="Do **not** fly into the compound until further notice.",
        inline=False
    )
    embed.set_footer(text=f"Marked unsafe by {interaction.user.display_name}")

    await status_channel.send(embed=embed)
    log_action(interaction, interaction.command.name, "Compound status")
    await interaction.response.send_message(
        f"✅ Posted unsafe alert in <#{cfg.channels['compound']}>.",
        ephemeral=True
    )


@bot.tree.command(name="safe", description="Mark the compound as safe")
async def safe_cmd(interaction: discord.Interaction) -> None:
    if not await ensure_private_guild(interaction):
        return

    status_channel = get_compound_status_channel(interaction.guild)

    if status_channel is None:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Missing Status Channel",
                f"I couldn't find <#{cfg.channels['compound']}>."
            ),
            ephemeral=True
        )
        return

    embed = discord.Embed(
        title="✅ COMPOUND SAFE",
        description="The compound is now safe for members.",
        color=discord.Color.green(),
        timestamp=datetime.now(timezone.utc)
    )
    embed.add_field(
        name="Status",
        value="Members are clear to fly in.",
        inline=False
    )
    embed.set_footer(text=f"Marked safe by {interaction.user.display_name}")

    await status_channel.send(embed=embed)
    log_action(interaction, interaction.command.name, "Compound status")
    await interaction.response.send_message(
        f"✅ Posted safe alert in <#{cfg.channels['compound']}>.",
        ephemeral=True
    )


@bot.tree.command(name="kos", description="Post a KOS alert with optional grace")
@app_commands.autocomplete(gang=gang_name_autocomplete)
@app_commands.describe(
    gang="Gang name",
    grace="Grace until KOS starts. HH:MM:SS format. Leave blank for no grace"
)
async def kos_cmd(
    interaction: discord.Interaction,
    gang: str,
    grace: str = "00:00:00"
) -> None:
    if not await ensure_private_guild(interaction):
        return

    kos_channel = get_kos_channel(interaction.guild)

    if kos_channel is None:
        await interaction.response.send_message(
            embed=make_error_embed(
                "❌ Missing KOS Channel",
                f"I couldn't find <#{cfg.channels['kos']}>."
            ),
            ephemeral=True
        )
        return

    gang = resolve_gang(gang)
    if gang is None:
        await interaction.response.send_message("Choose a current gang from the beef board.", ephemeral=True)
        return

    try:
        grace_delta = (
            timedelta(seconds=0)
            if grace.strip() == "00:00:00"
            else parse_duration(grace.strip())
        )
    except ValueError as e:
        await interaction.response.send_message(
            embed=make_error_embed("❌ Invalid Grace Time", str(e)),
            ephemeral=True
        )
        return

    starts_at = datetime.now(timezone.utc) + grace_delta

    member_role = next((r for r in interaction.guild.roles if cfg.matches(r, "member")), None)
    role_ping = member_role.mention if member_role else "@Member"

    embed = discord.Embed(
        title="🚨 KILL ON SIGHT",
        description=f"**{gang}** has been placed on **KOS**.",
        color=discord.Color.red(),
        timestamp=datetime.now(timezone.utc)
    )

    embed.add_field(name="Gang", value=gang, inline=False)

    if grace_delta.total_seconds() > 0:
        embed.add_field(name="Grace Until Start", value=grace.strip(), inline=True)
        embed.add_field(name="KOS Starts", value=format_discord_time(starts_at), inline=True)
    else:
        embed.add_field(name="Status", value="KOS starts **now**.", inline=False)

    embed.set_footer(text=f"Called by {interaction.user.display_name}")

    await interaction.response.defer(ephemeral=True)
    await kos_channel.send(
        content=role_ping,
        embed=embed
    )

    result = "No matching gang on the beef board."
    try:
        with conn:
            before = conn.execute("SELECT status FROM gang_statuses WHERE name=?", (gang,)).fetchone()
            updated = conn.execute(
                "UPDATE gang_statuses SET status='NO BEEF' WHERE name=?", (gang,)
            ).rowcount
            record(interaction, "KOS", f"{gang}: " + (f"{before[0]} -> NO BEEF" if updated else "no matching gang"), gang)
    except sqlite3.Error as exc:
        print(f"KOS beef reset failed: {exc}")
        result = "Could not save the beef reset. Use /gangstatus."
    else:
        if updated:
            result = "Beef reset to NO BEEF."
            try:
                await publish_gang_board(interaction.guild)
            except Exception as exc:
                ops.report("kos_cmd", exc)
                print(f"KOS board refresh failed: {exc}")
                result += " Board refresh failed. Use /gangstatusrefresh."

    await interaction.followup.send(
        f"✅ Posted KOS for **{gang}** in <#{cfg.channels['kos']}>. {result}",
        ephemeral=True
    )
