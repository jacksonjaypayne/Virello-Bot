"""Deployment boundaries and administrator-managed Discord destinations."""
import os
import time
import discord
from discord import app_commands

PRODUCTION_GUILD = 1391768913632559296
PUBLIC_GUILD = 1360621902674006176
DEFAULTS = {
    "announcements": 1483988010885320705,
    "notes": 1582209591591182478,
    "commands": 1560604669829582860,
    "admin_commands": 1582218162588360945,
    "timers": 1490304994975416451,
    "grace": 1560603781551362098,
    "compound": 1490340715761242292,
    "kos": 1522965909256540190,
    "board": 1503068250248839248,
    "vendor_map": 1565636448290480220,
    "vendor_images": 1565705331076505680,
}
MESSAGES = {"board": 1560593625761579009, "vendor_map": 1565642668271206491}
roles = {}
channels = DEFAULTS.copy()
messages = MESSAGES.copy()


def environment():
    railway = os.getenv("RAILWAY_ENVIRONMENT_NAME")
    mode = os.getenv("VIRELLO_ENV", railway or "development")
    if mode not in ("production", "development", "testing"):
        raise RuntimeError("Set VIRELLO_ENV to production, development or testing")
    if railway == "production" and mode != "production":
        raise RuntimeError("Production must use the production runtime")
    if railway and mode == "production" and railway != "production":
        raise RuntimeError("Refusing production mode outside Railway production")
    if mode == "production" and os.getenv("RAILWAY_GIT_BRANCH", "production") != "production":
        raise RuntimeError("Refusing production credentials from a development branch")
    return mode


def configure(connection, guild_id):
    global db, guild
    db, guild = connection, guild_id
    roles.clear()
    channels.clear()
    channels.update(DEFAULTS)
    messages.update(MESSAGES)
    for key in ("vendor_map", "vendor_images"):
        var = "VENDOR_MAP_CHANNEL_ID" if key == "vendor_map" else "VENDOR_IMAGE_CHANNEL_ID"
        if os.getenv(var) and environment() == "production":
            channels[key] = int(os.environ[var])
    for name, value in db.execute("SELECT setting_key,setting_value FROM bot_settings WHERE setting_key LIKE 'discord:%'"):
        _, kind, key = name.split(":")
        {"channel": channels, "message": messages, "role": roles}[kind][key] = int(value)


def matches(role, name):
    return role.id == roles[name] if name in roles else role.name.casefold() == name


def leader(member):
    return any(matches(role,"leadership") for role in member.roles)


def save(actor, kind, key, value, message=None):
    values = [(kind,key,value)]
    if message:
        values.append(("message",key,message))
    with db:
        for group, name, number in values:
            db.execute("INSERT OR REPLACE INTO bot_settings VALUES (?,?)",
                       (f"discord:{group}:{name}", str(number)))
        db.execute("INSERT INTO leadership_audit(created,actor,action,detail) VALUES(?,?,?,?)",
                   (int(time.time()), actor, "Settings", f"{kind} {key} -> {value}"))
    for group, name, number in values:
        {"channel":channels, "message":messages, "role":roles}[group][name] = number


def protected_notes(channel):
    server = channel.guild
    if channel.overwrites_for(server.default_role).view_channel is not False:
        return False
    for target, overwrite in channel.overwrites.items():
        if overwrite.view_channel is not True or target.id in (server.me.id, server.owner_id):
            continue
        if isinstance(target, discord.Role) and (matches(target,"leadership") or target.permissions.administrator):
            continue
        return False
    return True


@app_commands.command(name="settings", description="Server administrators: inspect or update a channel or role")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(option=[app_commands.Choice(name=k.replace("_"," ").title(), value=k)
                              for k in (*DEFAULTS, "leadership", "member", "releases")])
@app_commands.describe(option="Leave blank to show all settings", message_id="Existing bot message ID for board or vendor map")
async def settings(i: discord.Interaction, option: str = "", channel: discord.TextChannel = None,
                   role: discord.Role = None, message_id: str = ""):
    async def reply(text):
        send = i.followup.send if i.response.is_done() else i.response.send_message
        await send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    if i.guild_id != guild or not i.user.guild_permissions.administrator:
        return await reply("Server administrator access required.")
    if not option:
        lines = [f"{key} • <#{value}>" for key,value in channels.items()]
        if "releases" not in channels:
            lines.append(f"releases • <#{channels['admin_commands']}> (admin guide)")
        for key in ("leadership","member"):
            lines.append(f"{key} • " + (f"<@&{roles[key]}>" if key in roles else f"role named {key.title()}"))
        return await reply("**Discord settings**\n" + "\n".join(lines))
    if option in ("leadership","member"):
        if (channel or message_id or not role or role.guild.id != guild or role.is_default()
                or role.managed or (i.user.id != i.guild.owner_id and role >= i.user.top_role)):
            return await reply("Choose a regular server role below your own highest role.")
        other = "member" if option == "leadership" else "leadership"
        if matches(role,other):
            return await reply("Leadership and Member must be different roles.")
        save(i.user.id,"role",option,role.id)
        return await reply(f"{option.title()} now uses {role.mention}. Discord channel permissions are unchanged.")
    if (option not in (*DEFAULTS, "releases") or not channel or role or channel.guild.id != guild
            or not channel.permissions_for(i.user).view_channel):
        return await reply("Choose a text channel from this server.")
    perms = channel.permissions_for(i.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.read_message_history):
        return await reply("The bot needs View Channel, Read Message History, Send Messages and Embed Links.")
    if option in ("vendor_map","vendor_images") and not perms.attach_files:
        return await reply("The bot needs Attach Files in this channel.")
    if option == "vendor_images" and channel.permissions_for(i.guild.default_role).view_channel:
        return await reply("Select a private channel for vendor images.")
    if option == "notes" and not protected_notes(channel):
        return await reply("Choose a private Leadership channel with View Channel denied to @everyone.")
    if option != "notes" and channel.id == channels["notes"]:
        return await reply("Meeting Notes is reserved for confidential meeting records.")
    if option == "notes" and any(v == channel.id for k,v in channels.items() if k != "notes"):
        return await reply("Meeting Notes needs a dedicated channel.")
    if option in ("commands","admin_commands") and channel.id == channels["commands" if option=="admin_commands" else "admin_commands"]:
        return await reply("The two command guides must remain separate.")
    if option == "announcements" and db.execute(
            "SELECT 1 FROM planned_meetings WHERE starts>? AND cancelled=0", (time.time(),)).fetchone():
        return await reply("Finish or cancel upcoming invitations before moving Announcements.")
    if option == "notes":
        import meetings
        if meetings.active or db.execute("SELECT 1 FROM meeting_actions WHERE status IN ('Pending','Approved')").fetchone():
            return await reply("Finish current meetings and outstanding actions before moving Meeting Notes.")
    await i.response.defer(ephemeral=True, thinking=True)
    message = None
    if option in MESSAGES:
        if not message_id.isdecimal() or len(message_id)>20:
            return await reply("Include the existing bot message ID for this destination.")
        try:
            target = await channel.fetch_message(int(message_id))
        except discord.HTTPException:
            return await reply("Could not read that message in the selected channel.")
        if target.author.id != i.guild.me.id:
            return await reply("The target must be a message written by this bot.")
        message = target.id
    elif message_id:
        return await reply("Only board and vendor map use a message ID.")
    save(i.user.id,"channel",option,channel.id,message)
    if option in ("commands","admin_commands","board","notes","announcements"):
        import guides
        await guides.publish_command_guide()
    if option == "board":
        import beef
        await beef.publish_gang_board(i.guild)
    await reply(f"{option.replace('_',' ').title()} now uses {channel.mention}. Existing messages stay in their original channel.")
