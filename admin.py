import os
import storage
import operations as ops
import asyncio
import discord
from discord.ext import tasks
from discord import app_commands
from runtime import DATABASE_PATH, conn, db_info, require_gang_leadership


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
