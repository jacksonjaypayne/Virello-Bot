import configuration as cfg
import hashlib
import os
import storage
import operations as ops
import asyncio
import discord
from discord.ext import tasks
from discord import app_commands
from runtime import log_action, PRIVATE_GUILD_ID, DATABASE_PATH, conn, db_info, require_gang_leadership


backup_status = "Pending"


@tasks.loop(hours=1)
async def backup_loop():
    global backup_status
    try:
        backup_status = await asyncio.to_thread(storage.backup, DATABASE_PATH) or "In memory"
        if DATABASE_PATH != ":memory:":
            await ops.backup_result(backup_status)
    except Exception as exc:
        ops.report("backup_loop", exc)
        ops.local_backup = "Failed"
        backup_status = f"Failed: {type(exc).__name__}. Retrying in one hour."
        print(f"SQLite backup failed: {exc}")


@app_commands.command(name="storagecheck", description="Leadership: check database identity and backups")
async def storagecheck_cmd(interaction: discord.Interaction):
    if not await require_gang_leadership(interaction):
        return
    info = db_info
    mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    on_volume = mount and storage.Path(DATABASE_PATH).is_relative_to(storage.Path(mount).resolve())
    await interaction.response.send_message(
        f"Database: {DATABASE_PATH}\nID: {info['database_id']} ? Starts: {info['starts']}\n"
        f"Railway volume: {'path matches' if on_volume else 'unverified'}\n"
        f"Daily backup: {backup_status}\nOff-site: {ops.offsite}\nCompare the ID before and after a redeploy.",
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@app_commands.command(name="auditlog", description="Leadership: recent changes, newest first")
async def auditlog_cmd(interaction: discord.Interaction, page: app_commands.Range[int, 1, 100000] = 1):
    if not await require_gang_leadership(interaction):
        return
    rows = conn.execute("SELECT created,actor,action,detail FROM leadership_audit "
                        "ORDER BY id DESC LIMIT 8 OFFSET ?", ((page-1)*8,))
    lines = [f"<t:{ts}:f> <@{uid}> **{action}** {discord.utils.escape_markdown(' '.join(detail.split()))[:130]}"
             for ts, uid, action, detail in rows]
    await interaction.response.send_message(
        f"Leadership log ? Page {page}\n" + ("\n".join(lines) or "No changes on this page."),
        ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


# Keep the member ID out of the public repository.
MUZZLE_ROLE_ID = 1528306387610763264
MUZZLE_DIGEST = "95b119702b0ab684c794ebe5a3a24bcf443614c9393a258b005f75b7628b1c96"


@app_commands.command(name="muzzle", description="Server mute the designated member in voice")
@app_commands.default_permissions(mute_members=True)
async def muzzle(i: discord.Interaction):
    if i.guild_id != PRIVATE_GUILD_ID or not (
        cfg.leader(i.user) or any(
            role.id == MUZZLE_ROLE_ID or cfg.matches(role, "sergeant") for role in i.user.roles
        )
    ):
        return await i.response.send_message("Your role cannot use /muzzle.", ephemeral=True)
    target = next((m for channel in (*i.guild.voice_channels, *i.guild.stage_channels)
                   for m in channel.members
                   if hashlib.sha256(str(m.id).encode()).hexdigest() == MUZZLE_DIGEST), None)
    voice = target.voice if target else None
    if not voice or not voice.channel:
        return await i.response.send_message("They aren't in voice.", ephemeral=True)
    if not voice.channel.permissions_for(i.user).mute_members:
        return await i.response.send_message("You need Mute Members in their voice channel.", ephemeral=True)
    if voice.mute:
        return await i.response.send_message("Already server muted.", ephemeral=True)
    if not voice.channel.permissions_for(i.guild.me).mute_members:
        return await i.response.send_message("I need Mute Members in their voice channel.", ephemeral=True)
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        await target.edit(mute=True, reason=f"/muzzle by {i.user.id}")
    except discord.HTTPException:
        return await i.followup.send("Mute failed. Check voice connection and bot permissions.", ephemeral=True)
    log_action(i, "Server mute", str(target.id))
    try:
        await i.channel.send(
            f"<@{target.id}> enough talking from you little cub",
            allowed_mentions=discord.AllowedMentions(users=[target], roles=False, everyone=False),
        )
    except discord.HTTPException:
        return await i.followup.send("Server muted, but I couldn't post the mention.", ephemeral=True)
    await i.followup.send("Server muted. Use Discord to unmute.", ephemeral=True)
