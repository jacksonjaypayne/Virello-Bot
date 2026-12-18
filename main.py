import operations as ops
import discord
import configuration as cfg
import usage
import releases
from runtime import ALLOWED_GUILD_IDS, PRIVATE_GUILD_ID, SPREADSHEET_ID, TOKEN, bot, conn, meeting_commands, mode
import runtime
import rules
import admin
import beef
import guides
import warehouse
import vendors
import meetings
# Import these command modules to register their global decorators.
import alerts
import grace


# =========================
# READY EVENT
# =========================
@bot.event
async def on_ready() -> None:
    ops.start()
    print(f"Logged in as {bot.user}")

    try:
        await guides.publish_command_guide()
    except Exception as e:
        ops.report("on_ready", e)
        print(f"Unable to publish command guide: {type(e).__name__}: {e}")

    if not admin.backup_loop.is_running():
        admin.backup_loop.start()
    if not beef.gang_grace_board_loop.is_running():
        bot.add_view(beef.GangBoard(), message_id=cfg.messages['board'])
        beef.gang_grace_board_loop.start()

    if not warehouse.warehouse_daily_reset_loop.is_running():
        warehouse.warehouse_daily_reset_loop.start()
        print("Warehouse daily reset loop started.")

    try:
        # Keep all standard commands global, but register EV availability
        # directly in the private guild for immediate visibility.
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} global commands: {[c.name for c in synced]}")

        for guild_id in ALLOWED_GUILD_IDS:
            guild = discord.Object(id=guild_id)
            bot.tree.clear_commands(guild=guild)
            if guild_id == PRIVATE_GUILD_ID:
                for command in private_commands:
                    bot.tree.add_command(command, guild=guild)
            guild_synced = await bot.tree.sync(guild=guild)
            print(f"Synced {len(guild_synced)} guild commands for {guild_id}: {[c.name for c in guild_synced]}")
        await releases.announce(bot, conn, PRIVATE_GUILD_ID)
    except Exception as e:
        ops.report("on_ready", e)
        print(f"Sync error: {e}")

# =========================
# RUN
# =========================
operations_commands = ops.configure(
    bot, conn, PRIVATE_GUILD_ID, lambda: warehouse.get_gspread_client().open_by_key(SPREADSHEET_ID)
)

private_commands = (
    warehouse.evavailable_cmd, guides.commandguide_cmd, cfg.settings, usage.aiusage,
    rules.rules, rules.rulesearch, releases.changelog, *meeting_commands, *operations_commands,
    admin.muzzle, admin.auditlog_cmd, admin.storagecheck_cmd,
    beef.gangadd_cmd, beef.gangstatus_cmd, beef.gangremove_cmd, beef.gangstatusrefresh_cmd,
    vendors.vendoradd_cmd, vendors.vendorlist_cmd, vendors.vendorremove_cmd,
    vendors.vendoredit_cmd, vendors.vendorcalibrate_cmd, vendors.vendormap_cmd,
    vendors.vendor_cmd, vendors.findvendor_cmd, vendors.vendorrefresh_cmd,
    vendors.vendorimage_cmd, vendors.vendorimageremove_cmd,
)

if __name__ == "__main__":
    if mode == "production":
        bot.run(TOKEN)
    else:
        guild = discord.Object(id=PRIVATE_GUILD_ID)
        bot.tree.clear_commands(guild=guild)
        for command in private_commands:
            bot.tree.add_command(command, guild=guild)
            command.to_dict(bot.tree)
        print("Offline startup OK. No Discord login or external services.")
