import configuration as cfg
import usage
import releases
"""Production operations for the private Virello guild."""
import asyncio
import io
import math
import os
import sqlite3
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks
from nacl.public import PublicKey, SealedBox

import meetings

SYDNEY = ZoneInfo("Australia/Sydney")
QUIET = discord.AllowedMentions.none()
PUBLIC_KEY = bytes.fromhex("28329973300425e32cc205640c5a5076e020f8e61da0d533dc5a04bf18109b71")
started = time.monotonic()
errors = deque(maxlen=40)
recent = {}
private_channel = None
channel_lock = asyncio.Lock()
rsvp_lock = asyncio.Lock()
local_backup = "Pending"
offsite = "Pending"
api_status = "No requests since startup"
last_channel_attempt = 0


def configure(client, connection, guild_id, sheets_probe):
    global bot, db, guild, check_sheets, private_channel, channel_lock, rsvp_lock
    global last_channel_attempt
    last_channel_attempt = 0
    bot, db, guild, check_sheets = client, connection, guild_id, sheets_probe
    private_channel = None
    channel_lock, rsvp_lock = asyncio.Lock(), asyncio.Lock()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS planned_meetings (
            id INTEGER PRIMARY KEY, title TEXT NOT NULL, starts INTEGER NOT NULL,
            host INTEGER NOT NULL, message INTEGER UNIQUE,
            cancelled INTEGER DEFAULT 0, reminder INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS attendance_plans (
            event INTEGER, member INTEGER, answer TEXT NOT NULL,
            PRIMARY KEY(event, member));
        CREATE TABLE IF NOT EXISTS meeting_actions (
            id INTEGER PRIMARY KEY, source INTEGER NOT NULL, task TEXT NOT NULL,
            owner INTEGER, status TEXT NOT NULL, message INTEGER UNIQUE);
        CREATE TABLE IF NOT EXISTS beef_events (
            audit INTEGER PRIMARY KEY, gang TEXT NOT NULL COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS beef_by_name ON beef_events(gang, audit);
    """)
    if "channel_id" not in {row[1] for row in db.execute("PRAGMA table_info(planned_meetings)")}:
        with db:
            db.execute(f"ALTER TABLE planned_meetings ADD COLUMN channel_id INTEGER NOT NULL DEFAULT {cfg.channels['notes']}")
    # Recover names from pre-upgrade audit entries. New events use explicit names.
    if not setting("history_migrated"):
        with db:
            for key, action, detail in db.execute(
                    "SELECT id,action,detail FROM leadership_audit WHERE action IN "
                    "('Gang added','Gang removed','KOS','Status','Grace')"):
                name = detail if action == "Gang removed" else (
                    detail.rsplit(" (", 1)[0] if action == "Gang added" else detail.split(": ", 1)[0])
                index_history(key, name)
            put("history_migrated", "1")
    bot.tree.on_error = command_error
    bot.on_error = event_error
    meetings.save_actions = post_actions
    meetings.report_error = report
    meetings.api_update = update_api
    return (botstatus, beefhistory, meetingschedule, meetingunschedule, meetingtasks, meetingassign)


def setting(key):
    row = db.execute("SELECT setting_value FROM bot_settings WHERE setting_key=?", (key,)).fetchone()
    return row[0] if row else None


def put(key, value):
    db.execute("INSERT OR REPLACE INTO bot_settings VALUES (?,?)", (key, str(value)))


def index_history(key, name):
    db.execute("INSERT OR IGNORE INTO beef_events VALUES (?,?)", (key, name))


def audit(actor, action, detail):
    db.execute("INSERT INTO leadership_audit(created,actor,action,detail) VALUES(?,?,?,?)",
               (int(time.time()), actor, action, detail))


def update_api(status):
    global api_status
    api_status = f"{status} <t:{int(time.time())}:R>"


def report(source, exc):
    # Never send exception messages, command arguments, audio, names or tokens.
    kind = type(exc).__name__
    key = (source, kind)
    if time.monotonic() - recent.get(key, -1000) < 300:
        return
    recent[key] = time.monotonic()
    errors.append(f"<t:{int(time.time())}:f> • {source} • {kind}")
    print(f"Developer alert: {source} ({kind})", flush=True)


async def command_error(i, error):
    if i.command and i.command.name == "rules" and isinstance(error, discord.app_commands.CommandOnCooldown):
        return  # Already handled by the private command response.
    report("/" + (i.command.name if i.command else "command"), getattr(error, "original", error))
    try:
        await meetings.reply(i, "Command failed. The bot logged the error for review.")
    except discord.HTTPException:
        pass


async def event_error(event, *args, **kwargs):
    report(event, sys.exc_info()[1])


def locked(channel):
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild:
        return False
    if channel.overwrites_for(channel.guild.default_role).view_channel is not False:
        return False
    # Reject all explicit access except the bot and server owner.
    allowed = {channel.guild.me.id, channel.guild.owner_id}
    return all(target.id in allowed or overwrite.view_channel is not True
               for target, overwrite in channel.overwrites.items())


async def developer_channel():
    global private_channel, last_channel_attempt
    async with channel_lock:
        server = bot.get_guild(guild)
        if server is None:
            return None
        saved = setting("developer_log")
        if not saved:
            # Recover an already locked log after a volume restore.
            for existing in server.text_channels:
                if (existing.name == "virello-developer-log" and locked(existing)
                        and existing.overwrites_for(server.me).view_channel is True):
                    saved = existing.id
                    with db:
                        put("developer_log", saved)
                    break
        if saved:
            channel = server.get_channel(int(saved))
            if channel is None:
                channel = await bot.fetch_channel(int(saved))
        else:
            if time.monotonic() - last_channel_attempt < 300 and last_channel_attempt:
                return None
            last_channel_attempt = time.monotonic()
            channel = await server.create_text_channel(
                "virello-developer-log",
                overwrites={
                    server.default_role: discord.PermissionOverwrite(view_channel=False),
                    server.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                           attach_files=True, read_message_history=True)},
                topic="Private bot diagnostics and encrypted daily SQLite snapshots.",
                reason="Virello developer alerts and disaster recovery")
            with db:
                put("developer_log", channel.id)
            print(f"Private developer log created: {channel.id}", flush=True)
        if not locked(channel):
            private_channel = None
            raise PermissionError("Private developer log permissions changed")
        private_channel = channel.id
        return channel


def encrypted_file(path):
    return SealedBox(PublicKey(PUBLIC_KEY)).encrypt(Path(path).read_bytes())


async def mirror(path):
    global offsite
    name = Path(path).name
    if setting("last_mirror") == name:
        offsite = f"{name} uploaded"
        return
    channel = await developer_channel()
    if channel is None:
        raise RuntimeError("Private developer channel unavailable")
    payload = await asyncio.to_thread(encrypted_file, path)
    posted = await channel.send("Encrypted SQLite backup • " + name,
                                file=discord.File(io.BytesIO(payload), filename=name+".sealed"),
                                allowed_mentions=QUIET)
    if not posted.attachments or posted.attachments[0].size != len(payload):
        raise IOError("Backup attachment missing")
    if await posted.attachments[0].read() != payload:
        raise IOError("Off-site snapshot does not match the uploaded bytes")
    with db:
        put("last_mirror", name)
    offsite = f"{name} uploaded"
    print("Off-site backup uploaded and read back successfully", flush=True)


async def backup_result(path):
    global local_backup, offsite
    local_backup = Path(path).name
    try:
        await mirror(path)
    except Exception as exc:
        offsite = f"Failed ({type(exc).__name__}) • retrying hourly"
        report("Off-site backup", exc)


async def access(i):
    if meetings.leader(i):
        return True
    await meetings.reply(i, "Leadership only.")
    return False


async def notes_access(i):
    channel = meetings.destination(i)
    if not channel or not channel.permissions_for(i.user).read_message_history:
        await meetings.reply(i, "Leadership and Meeting Notes history access are required.")
        return None
    return channel


async def probes():
    async def sheets():
        try:
            await asyncio.wait_for(asyncio.to_thread(check_sheets), 8)
            return "Connected"
        except Exception as exc:
            return f"Unavailable ({type(exc).__name__})"

    async def openai():
        if not os.getenv("OPENAI_API_KEY"):
            return "Missing API key"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as client:
                # No paid inference and no extra scopes required for a reachability probe.
                async with client.get("https://api.openai.com/v1/models", allow_redirects=False,
                                      headers={"Authorization": "Bearer "+os.environ["OPENAI_API_KEY"]}) as r:
                    return {200: "Connected", 403: "Reachable • model list restricted",
                            401: "Authentication failed"}.get(r.status, f"HTTP {r.status}")
        except Exception as exc:
            return f"Unavailable ({type(exc).__name__})"
    return await asyncio.gather(sheets(), openai())


@app_commands.command(name="botstatus", description="Leadership: deployment, connectivity and backup health")
async def botstatus(i: discord.Interaction):
    if not await access(i):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    sheets, ai = await probes()
    try:
        health = "OK" if db.execute("PRAGMA quick_check").fetchall() == [("ok",)] else "Check failed"
    except sqlite3.Error:
        health = "Unavailable"
    mins = int((time.monotonic()-started)/60)
    ping = f"{bot.latency*1000:.0f} ms" if math.isfinite(bot.latency) else "Reconnecting"
    build = os.getenv("RAILWAY_GIT_COMMIT_SHA", "local")[:8]
    await meetings.reply(i, f"**Virello v{releases.VERSION} • {build}**\nUptime {mins//60}h {mins%60}m • Discord {ping}\n"
                         f"SQLite • {health}\nLocal snapshot • {local_backup}\nOff-site • {offsite}\n"
                         f"Google Sheets • {sheets}\nOpenAI • {ai}\n{usage.summary(usage.month())}\nLast AI request • {api_status}\n"
                         f"Developer log • {'Ready' if private_channel else 'Unavailable'} • {len(errors)} queued")


async def past_gangs(i: discord.Interaction, current: str):
    if not meetings.leader(i):
        return []
    names = db.execute("SELECT name FROM gang_statuses UNION SELECT gang FROM beef_events ORDER BY 1")
    return [app_commands.Choice(name=n, value=n) for n, in names if current.casefold() in n.casefold()][:25]


@app_commands.command(name="beefhistory", description="Leadership: dated status changes, grace and KOS for a gang")
@app_commands.autocomplete(gang=past_gangs)
async def beefhistory(i: discord.Interaction, gang: str, page: app_commands.Range[int, 1, 100000] = 1):
    if not await access(i):
        return
    rows = db.execute("""SELECT a.created,a.actor,a.action,a.detail FROM beef_events b
        JOIN leadership_audit a ON a.id=b.audit WHERE b.gang=? ORDER BY b.audit DESC LIMIT 8 OFFSET ?""",
        (gang.strip(), (page-1)*8))
    lines = [f"<t:{stamp}:f> <@{actor}> **{action}** {discord.utils.escape_markdown(detail)[:125]}"
             for stamp,actor,action,detail in rows]
    await meetings.reply(i, f"**Beef history • page {page}**\n" + ("\n".join(lines) or "No changes on this page."))


def sydney_time(value):
    local = datetime.strptime(value, "%Y-%m-%d %H:%M")
    first = local.replace(tzinfo=SYDNEY)
    if (datetime.fromtimestamp(first.timestamp(), SYDNEY).replace(tzinfo=None) != local
            or first.utcoffset() != first.replace(fold=1).utcoffset()):
        raise ValueError("Ambiguous or missing daylight saving time")
    return int(first.timestamp())


def event_embed(key):
    title, starts, host, cancelled = db.execute(
        "SELECT title,starts,host,cancelled FROM planned_meetings WHERE id=?", (key,)).fetchone()
    totals = dict(db.execute("SELECT answer,count(*) FROM attendance_plans WHERE event=? GROUP BY answer", (key,)))
    label = "Cancelled" if cancelled else "Meeting"
    embed = discord.Embed(title=f"{label} #{key} • {title}", color=0x777777 if cancelled else 0x246C9C,
                          description=f"<t:{starts}:F> • <t:{starts}:R>\nHost <@{host}>")
    embed.set_footer(text="   •   ".join(f"{k} {totals.get(k,0)}" for k in ("Going","Maybe","Declined")))
    return embed


class LoggedView(discord.ui.View):
    async def on_error(self, interaction, error, item):
        report("Button "+str(item.label), error)
        await meetings.reply(interaction, "Unable to update this message. Check /botstatus.")


async def announcements(i):
    if not await access(i):
        return None
    channel = i.guild.get_channel(cfg.channels['announcements'])
    if not isinstance(channel, discord.TextChannel) or channel.guild.id != guild:
        await meetings.reply(i, "Announcements is missing or hidden from the bot.")
        return None
    perms = channel.permissions_for(i.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        await meetings.reply(i, "The bot needs View Channel, Send Messages and Embed Links in Announcements.")
        return None
    return channel


class RSVP(LoggedView):
    def __init__(self):
        super().__init__(timeout=None)

    async def respond(self, i, answer):
        if i.guild_id != guild or i.channel_id != cfg.channels['announcements']:
            return await meetings.reply(i, "Use the original meeting invitation.")
        await i.response.defer(ephemeral=True, thinking=True)
        async with rsvp_lock:
            row = db.execute("SELECT id FROM planned_meetings WHERE message=? AND channel_id=? AND cancelled=0 AND starts>?",
                             (i.message.id, cfg.channels['announcements'], time.time())).fetchone()
            if not row:
                return await meetings.reply(i, "RSVPs have closed.")
            with db:
                db.execute("INSERT OR REPLACE INTO attendance_plans VALUES (?,?,?)", (row[0], i.user.id, answer))
            await i.message.edit(embed=event_embed(row[0]))
        await meetings.reply(i, f"Your RSVP is {answer}.")

    @discord.ui.button(label="Going", style=discord.ButtonStyle.success, custom_id="meeting:yes")
    async def going(self, i, button):
        await self.respond(i, "Going")

    @discord.ui.button(label="Maybe", custom_id="meeting:maybe")
    async def maybe(self, i, button):
        await self.respond(i, "Maybe")

    @discord.ui.button(label="Decline", custom_id="meeting:no")
    async def decline(self, i, button):
        await self.respond(i, "Declined")


@app_commands.command(name="meetingschedule", description="Leadership: post an RSVP invitation in Announcements")
@app_commands.describe(when="Sydney time, YYYY-MM-DD HH:MM (24-hour clock)")
async def meetingschedule(i: discord.Interaction, when: str, title: app_commands.Range[str, 1, 100]):
    channel = await announcements(i)
    if not channel:
        return
    try:
        stamp = sydney_time(when.strip())
        if stamp <= time.time():
            raise ValueError
    except ValueError:
        return await meetings.reply(i, "Choose a future Sydney time, YYYY-MM-DD HH:MM. Avoid the daylight saving changeover hour.")
    await i.response.defer(ephemeral=True, thinking=True)
    with db:
        key = db.execute("INSERT INTO planned_meetings(title,starts,host,reminder,channel_id) VALUES(?,?,?,?,?)",
                         (title,stamp,i.user.id,reminder_stage(stamp-time.time()),cfg.channels['announcements'])).lastrowid
    try:
        message = await channel.send(embed=event_embed(key), view=RSVP(), allowed_mentions=QUIET)
    except Exception:
        with db:
            db.execute("DELETE FROM planned_meetings WHERE id=?", (key,))
        raise
    with db:
        db.execute("UPDATE planned_meetings SET message=? WHERE id=?", (message.id,key))
        audit(i.user.id, "Scheduled meeting", f"#{key} <t:{stamp}:f>")
    await meetings.reply(i, f"Invitation #{key} posted. {message.jump_url}")


@app_commands.command(name="meetingunschedule", description="Leadership: cancel a future invitation and stop reminders")
async def meetingunschedule(i: discord.Interaction, event_id: int):
    channel = await announcements(i)
    if not channel:
        return
    await i.response.defer(ephemeral=True, thinking=True)
    async with rsvp_lock:
        row = db.execute("SELECT message,channel_id FROM planned_meetings WHERE id=? AND cancelled=0 AND starts>?",
                         (event_id,time.time())).fetchone()
        if not row:
            return await meetings.reply(i, "No upcoming meeting with that ID.")
        with db:
            db.execute("UPDATE planned_meetings SET cancelled=1 WHERE id=?", (event_id,))
            audit(i.user.id, "Cancelled invitation", f"#{event_id}")
        try:
            original = i.guild.get_channel(row[1])
            if original and row[0]:
                await original.get_partial_message(row[0]).edit(embed=event_embed(event_id), view=None)
        except discord.NotFound:
            pass
    await meetings.reply(i, "Invitation cancelled and reminders stopped.")


def reminder_stage(remaining):
    if remaining > 3600 or remaining < -120:
        return 0
    return 1 if remaining > 600 else 2 if remaining > 0 else 3


async def move_invitations(channel, now):
    # Rebuild only future invitation cards from the scheduler. Never copy notes or history.
    rows = db.execute("""SELECT id,message FROM planned_meetings WHERE channel_id=?
                      AND cancelled=0 AND starts>? AND message IS NOT NULL""",
                      (cfg.channels['notes'],now)).fetchall()
    for key,old_id in rows:
        posted = await channel.send(embed=event_embed(key), view=RSVP(), allowed_mentions=QUIET)
        with db:
            db.execute("UPDATE planned_meetings SET channel_id=?,message=? WHERE id=?",
                       (cfg.channels['announcements'],posted.id,key))
        print(f"Moved scheduled invitation #{key} to Announcements", flush=True)
        old_channel = bot.get_channel(cfg.channels['notes'])
        if old_channel:
            try:
                await old_channel.get_partial_message(old_id).edit(
                    content=f"Invitation moved to {posted.jump_url}", embed=None, view=None,
                    allowed_mentions=QUIET)
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                report("Retire old invitation", exc)


async def reminders(now):
    channel = bot.get_channel(cfg.channels['announcements'])
    if not channel or channel.guild.id != guild:
        return
    async with rsvp_lock:
        await move_invitations(channel, now)
        rows = db.execute("""SELECT id,title,starts,message,reminder FROM planned_meetings
            WHERE channel_id=? AND cancelled=0 AND message IS NOT NULL AND starts BETWEEN ? AND ? AND reminder<3""",
            (cfg.channels['announcements'],now-120,now+3600)).fetchall()
        for key,title,stamp,message,last in rows:
            stage = reminder_stage(stamp-now)
            if stage <= last:
                continue
            try:
                link = channel.get_partial_message(message)
                await channel.send(f"**{discord.utils.escape_markdown(title)}** • <t:{stamp}:R> • [Invitation]({link.jump_url})",
                                   allowed_mentions=QUIET)
                with db:
                    db.execute("UPDATE planned_meetings SET reminder=? WHERE id=?", (stage,key))
                if stage == 3:
                    await link.edit(view=None)
            except discord.HTTPException as exc:
                report("Meeting reminder", exc)


def task_embed(key):
    task,owner,status,source = db.execute(
        "SELECT task,owner,status,source FROM meeting_actions WHERE id=?", (key,)).fetchone()
    who = f"<@{owner}>" if owner else "Unassigned • Leadership can use /meetingassign"
    link = f"https://discord.com/channels/{guild}/{cfg.channels['notes']}/{source}"
    return discord.Embed(title=f"Action #{key} • {status}", description=f"{task}\n\n{who} • [Minutes]({link})",
                         color=0x3C9674 if status == "Done" else 0x386B9C)


def matched_owner(name, attended):
    if not name:
        return None
    matches = [uid for uid,display in attended.items() if name.strip().casefold() == display.strip().casefold()]
    return matches[0] if len(matches) == 1 else None


async def post_actions(notes, source, actions, attended):
    if notes.guild.id != guild or notes.id != cfg.channels['notes']:
        return
    for action in actions[:8]:
        task = discord.utils.escape_markdown(" ".join(action["task"].split())[:300])
        if not task:
            continue
        owner = matched_owner(action["owner"], attended)
        with db:
            key = db.execute("INSERT INTO meeting_actions(source,task,owner,status) VALUES(?,?,?,?)",
                             (source,task,owner,"Pending")).lastrowid
        await publish_action(notes,key)


async def publish_action(notes,key):
    owner,status,message = db.execute("SELECT owner,status,message FROM meeting_actions WHERE id=?", (key,)).fetchone()
    view = ActionView(status, owner is not None) if status in ("Pending","Approved") else None
    embed = task_embed(key)
    if message:
        try:
            await notes.get_partial_message(message).edit(embed=embed, view=view, allowed_mentions=QUIET)
            return
        except discord.NotFound:
            pass
    sent = await notes.send(embed=embed, view=view, allowed_mentions=QUIET)
    with db:
        db.execute("UPDATE meeting_actions SET message=? WHERE id=?", (sent.id,key))


class ActionView(LoggedView):
    def __init__(self, status=None, assigned=True):
        super().__init__(timeout=None)
        if status == "Pending":
            self.remove_item(self.complete)
            if not assigned:
                self.remove_item(self.approve)
        elif status == "Approved":
            self.remove_item(self.approve)
            self.remove_item(self.reject)

    async def change(self,i,target):
        if i.guild_id != guild or i.channel_id != cfg.channels['notes']:
            return await meetings.reply(i, "Use the original task message.")
        row = db.execute("SELECT id,owner,status FROM meeting_actions WHERE message=?", (i.message.id,)).fetchone()
        if not row:
            return await meetings.reply(i, "Task not found.")
        key,owner,status = row
        if not (i.user.id == owner or (target == "Declined" and meetings.leader(i))):
            return await meetings.reply(i, "Only the assigned member can accept or complete this task.")
        if status != ("Approved" if target == "Done" else "Pending"):
            return await meetings.reply(i, "This task has already changed.")
        with db:
            db.execute("UPDATE meeting_actions SET status=? WHERE id=?", (target,key))
            audit(i.user.id, "Meeting task", f"#{key} {target}")
        await i.response.edit_message(embed=task_embed(key),
                                      view=ActionView(target) if target == "Approved" else None,
                                      allowed_mentions=QUIET)

    @discord.ui.button(label="Accept", style=discord.ButtonStyle.success, custom_id="action:accept")
    async def approve(self,i,button):
        await self.change(i,"Approved")

    @discord.ui.button(label="Decline", custom_id="action:decline")
    async def reject(self,i,button):
        await self.change(i,"Declined")

    @discord.ui.button(label="Mark done", style=discord.ButtonStyle.success, custom_id="action:done")
    async def complete(self,i,button):
        await self.change(i,"Done")


@app_commands.command(name="meetingassign", description="Leadership: assign or correct a pending action by ID")
async def meetingassign(i: discord.Interaction, task_id: int, member: discord.Member):
    notes = await notes_access(i)
    if not notes:
        return
    perms = notes.permissions_for(member)
    if member.bot or not perms.view_channel or not perms.read_message_history:
        return await meetings.reply(i, "Choose a member with Meeting Notes access.")
    with db:
        updated = db.execute("UPDATE meeting_actions SET owner=? WHERE id=? AND status='Pending'",
                             (member.id,task_id)).rowcount
        if updated:
            audit(i.user.id, "Proposed assignment", f"#{task_id} to <@{member.id}>")
    if not updated:
        return await meetings.reply(i, "No pending task with this ID.")
    await i.response.defer(ephemeral=True, thinking=True)
    await publish_action(notes,task_id)
    await meetings.reply(i, "Proposed assignment saved. Only the member can accept.")


@app_commands.command(name="meetingtasks", description="Show pending and accepted meeting actions")
async def meetingtasks(i: discord.Interaction, page: app_commands.Range[int,1,100000]=1):
    notes = i.guild.get_channel(cfg.channels['notes']) if i.guild_id == guild else None
    if not notes or not notes.permissions_for(i.user).view_channel or not notes.permissions_for(i.user).read_message_history:
        return await meetings.reply(i,"Meeting Notes access required.")
    rows = db.execute("""SELECT id,task,owner,status,message FROM meeting_actions
        WHERE status IN ('Pending','Approved') AND (? OR owner=?) ORDER BY id DESC LIMIT 6 OFFSET ?""",
        (meetings.leader(i),i.user.id,(page-1)*6))
    lines = []
    for key,task,owner,status,message in rows:
        who = f"<@{owner}>" if owner else "Unassigned"
        link = f"[#{key}]({notes.get_partial_message(message).jump_url})" if message else f"#{key}"
        lines.append(f"{link} • {status} • {who} • {discord.utils.escape_markdown(task)[:135]}")
    await meetings.reply(i,"\n".join(lines) or "No open tasks on this page.")


@tasks.loop(seconds=30)
async def maintenance():
    try:
        await reminders(int(time.time()))
    except Exception as exc:
        report("Meeting scheduler", exc)
    try:
        channel = await developer_channel()
        if channel and errors:
            batch = list(errors)[:10]
            await channel.send("**Virello diagnostics**\n" + "\n".join(batch), allowed_mentions=QUIET)
            for _ in batch:
                errors.popleft()
    except Exception as exc:
        report("Developer log", exc)


def start():
    channel = bot.get_channel(cfg.channels['announcements'])
    if isinstance(channel, discord.TextChannel) and channel.guild.id == guild:
        perms = channel.permissions_for(channel.guild.me)
        print(f"Announcement routing {channel.id}: can post={perms.view_channel and perms.send_messages and perms.embed_links}", flush=True)
    else:
        print("Announcement routing: channel unavailable", flush=True)
    notes = bot.get_channel(cfg.channels['notes'])
    if isinstance(notes, discord.TextChannel) and notes.guild.id == guild:
        other_access = any(not cfg.matches(role, "leadership") and not role.permissions.administrator
                           and not role.is_bot_managed() and notes.permissions_for(role).view_channel
                           for role in notes.guild.roles)
        print(f"Meeting Notes visible to non-leadership roles={other_access}", flush=True)
    if not maintenance.is_running():
        bot.add_view(RSVP())
        bot.add_view(ActionView())
        maintenance.start()
