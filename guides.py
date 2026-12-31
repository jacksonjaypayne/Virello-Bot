import operations as ops
import asyncio
import discord
from discord import app_commands
import configuration as cfg
from runtime import PRIVATE_GUILD_ID, bot, conn, ensure_private_guild


# =========================
# Each guide uses a different message ID and can recover independently.
guide_lock = asyncio.Lock()


def build_command_guide(admin=False):
    if not admin:
        embed = discord.Embed(title="📖 Virello Bot — Command Guide", color=0x32865F,
                              description="Member commands • Some commands require a specific channel.")
        sections = {
            "FDG rules": "/rules checks a scenario privately via OpenAI. Leave out names. /rulesearch finds the original wording by keyword or ID.",
            "Meetings": f"RSVP with **Going**, **Maybe** or **Decline** in <#{cfg.channels['announcements']}>. Meeting reminders appear there too.",
            "Gang operations": "`/grace` schedules a grace period. `/timelist` lists active and upcoming periods.\n"
                               "`/kos` announces KOS and resets the gang to NO BEEF.\n"
                               "`/safe` and `/unsafe` announce the compound status.",
            "Warehouse": "In the public price category, use `/pricelist` for current prices and `/warehousecost` for a quote.",
            "Vendor locations": "`/vendormap` opens the map. `/vendorlist` lists locations.\n"
                                "`/vendor` shows a door and coordinates. `/findvendor` searches by door or area."
        }
    else:
        embed = discord.Embed(title="Virello Bot — Admin Commands", color=0x5662B6,
                              description="Leadership and administration • Command access depends on your roles.")
        sections = {
            "Plan a meeting": f"`/meetingschedule` posts an invitation in <#{cfg.channels['announcements']}>. Enter Sydney time as YYYY-MM-DD HH:MM.\n"
                              "`/meetingunschedule` cancels by invitation number.",
            "Run a meeting": "`/meeting` requests everyone's consent in voice chat. `/meetingpause` and `/meetingresume` control recording.\n"
                             "`/meetingover` publishes minutes. `/meetingcancel` discards the meeting.",
            "Review minutes": f"Leadership notes and actions stay in <#{cfg.channels['notes']}>.\n`/meetinghistory`, `/meetingattendance` and `/meetingsearch` retrieve notes.\n"
                              "`/meetingtasks` lists open actions. `/meetingassign` proposes an owner by task number.",
            "Beef board": f"Use **Change status** on <#{cfg.channels['board']}> or `/gangstatus`. "
                          "`/gangadd` and `/gangremove` edit the roster.\n"
                          "`/beefhistory` shows past changes. `/gangstatusrefresh` redraws the board.",
            "Warehouse and vendors": "`/evavailable` controls access to prices. `/warehousereset` resets daily counts.\n"
                                      "`/vendoradd`, `/vendoredit` and `/vendorremove` manage records.\n"
                                      "`/vendorimage` and `/vendorimageremove` manage photos. "
                                      "`/vendorcalibrate` sets reference points. `/vendorrefresh` redraws the map.",
            "Bot administration": "`/muzzle` lets Leadership, Sergeant or <@&1528306387610763264> mute the designated member in voice with Mute Members permission.\n"
                                  "/settings manages roles and channels. /aiusage tracks estimated costs. /changelog shows releases.\n"
                                  "`/botstatus` checks uptime, integrations and backups. `/storagecheck` shows the database ID.\n"
                                  "`/auditlog` shows changes. `/commandguide` updates both guides."
        }
    for name, value in sections.items():
        embed.add_field(name=name, value=value, inline=False)
    embed.set_footer(text="Updated automatically by Virello")
    return embed


async def publish_command_guide():
    results = []
    async with guide_lock:
        for admin, channel_id, key in (
            (False, cfg.channels['commands'], "command_guide_message_id"),
            (True, cfg.channels['admin_commands'], "admin_guide_message_id"),
        ):
            try:
                channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
                if not isinstance(channel, discord.TextChannel) or channel.guild.id != PRIVATE_GUILD_ID:
                    raise ValueError("Wrong command channel")
                embed = build_command_guide(admin)
                message = None
                saved = ops.setting(key)
                if saved:
                    try:
                        current = await channel.fetch_message(int(saved))
                        if current.author.id == bot.user.id:
                            message = current
                    except (discord.NotFound, ValueError):
                        pass
                if not message:
                    async for current in channel.history(limit=100):
                        if current.author.id == bot.user.id and any(e.title == embed.title for e in current.embeds):
                            message = current
                            break
                if message:
                    await message.edit(embed=embed)
                else:
                    message = await channel.send(embed=embed)
                with conn:
                    ops.put(key, message.id)
                results.append(f"Updated <#{channel_id}>")
                print(f"Guide updated in {channel_id} message {message.id}", flush=True)
            except Exception as exc:
                ops.report("Admin guide" if admin else "Member guide", exc)
                results.append(f"Failed in <#{channel_id}> ({type(exc).__name__})")
    return "\n".join(results)


@app_commands.command(name="commandguide", description="Publish or refresh the bot command guide (Leadership only)")
@app_commands.guilds(discord.Object(id=PRIVATE_GUILD_ID))
async def commandguide_cmd(interaction: discord.Interaction) -> None:
    if not await ensure_private_guild(interaction):
        return
    member = interaction.user
    if not isinstance(member, discord.Member) or not any(
        cfg.matches(role, "leadership") for role in member.roles
    ):
        await interaction.response.send_message("❌ Leadership role required.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    try:
        result = await publish_command_guide()
        await interaction.followup.send(result, ephemeral=True)
    except Exception as exc:
        ops.report("commandguide_cmd", exc)
        print(f"Command guide manual publish failed: {type(exc).__name__}: {exc}")
        await interaction.followup.send(
            f"❌ Could not publish command guide: `{type(exc).__name__}: {exc}`",
            ephemeral=True,
        )
