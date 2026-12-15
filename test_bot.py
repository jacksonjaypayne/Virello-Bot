"""Offline tests. Run python -m unittest test_bot with discord.py and tzdata installed."""
import importlib
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import storage


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.volume = Path(temp.name)
        env = patch.dict(os.environ, DATABASE_PATH="", RAILWAY_VOLUME_MOUNT_PATH=temp.name,
                         DISCORD_BOT_TOKEN="dummy", GOOGLE_SERVICE_ACCOUNT_JSON="{}")
        env.start()
        self.addCleanup(env.stop)
        mocks = patch.dict(sys.modules, {key: MagicMock() for key in
                           ("PIL", "dotenv", "gspread", "google.oauth2.service_account", "rapidfuzz")})
        mocks.start()
        self.addCleanup(mocks.stop)
        sys.modules.pop("main", None)
        self.bot = importlib.import_module("main")
        self.addCleanup(lambda: self.bot.conn.close())
        self.bot.publish_gang_board = AsyncMock()
        self.i = MagicMock()
        self.i.guild.id = self.i.guild_id = self.bot.PRIVATE_GUILD_ID
        self.i.user = MagicMock(spec=discord.Member)
        self.i.user.id = 123
        role = MagicMock()
        role.name = "Leadership"
        self.i.user.roles = [role]
        self.i.response = AsyncMock()
        self.i.response.is_done = MagicMock(return_value=False)
        self.i.followup = AsyncMock()
        self.i.edit_original_response = AsyncMock()

    async def test_picker_and_roster(self):
        b, i = self.bot, self.i
        self.assertTrue(b.GangBoard().is_persistent())
        await b.gangadd_cmd.callback(i, "Example", "registered")
        for cmd in [b.gangstatus_cmd, b.gangremove_cmd, b.kos_cmd, b.grace_cmd]:
            self.assertTrue(cmd.get_parameter("gang").autocomplete)
        self.assertEqual([c.value for c in await b.gang_name_autocomplete(i, "exam")], ["Example"])
        await b.GangBoard().change.callback(i)
        picker = i.response.send_message.call_args.kwargs["view"]
        self.assertIn("Example", [o.label for o in picker.choose.options])
        status = b.StatusPicker("Example")
        status.choose._values = ["BREACHING"]
        await status.choose.callback(i)
        self.assertIn("BREACHING", b.build_gang_board())
        await b.auditlog_cmd.callback(i)
        self.assertIn("Example: NO BEEF -> BREACHING", i.response.send_message.call_args.args[0])
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        await b.gangremove_cmd.callback(i, "Example")
        self.assertFalse(await b.gang_name_autocomplete(i, "exam"))
        self.assertEqual(b.resolve_gang("la familia"), "LaFamilia")
        self.assertEqual(len(b.GangPicker(list(map(str, range(30))), 1).choose.options), 5)

    async def test_access(self):
        b, i = self.bot, self.i
        i.user.roles = []
        await b.auditlog_cmd.callback(i)
        await b.storagecheck_cmd.callback(i)
        await b.GangBoard().change.callback(i)
        await b.change_status(i, "NOF", "WAR")
        for call in i.response.send_message.call_args_list:
            self.assertIn("Only members", call.args[0])
            self.assertTrue(call.kwargs["ephemeral"])
        self.assertEqual(i.response.send_message.await_count, 4)
        self.assertNotIn("WAR", b.build_gang_board())
        i.guild_id = 1
        self.assertFalse(await b.gang_name_autocomplete(i, ""))

    async def test_redeploy_and_restore(self):
        b = self.bot
        await b.change_status(self.i, "NOF", "WAR")
        db_id = b.db_info["database_id"]
        self.assertEqual(Path(b.DATABASE_PATH), self.volume / "timers.db")
        await b.backup_loop()
        snap = Path(b.backup_status)
        self.assertTrue(snap.exists())
        b.conn.close()
        importlib.reload(b)
        self.assertEqual(b.db_info["database_id"], db_id)
        self.assertEqual(b.db_info["starts"], "2")
        self.assertIn("WAR", b.build_gang_board())
        with closing(sqlite3.connect(snap)) as src, closing(sqlite3.connect(":memory:")) as restored:
            src.backup(restored)
            self.assertEqual(restored.execute("SELECT status FROM gang_statuses WHERE name='NOF'").fetchone(), ("WAR",))
            self.assertEqual(restored.execute("SELECT actor FROM leadership_audit").fetchone(), (123,))
        for n in range(17):
            storage.backup(b.DATABASE_PATH, date.today()+timedelta(days=n))
        self.assertEqual(len(list(snap.parent.glob("*.sqlite3"))), 14)

    async def test_history_and_grace(self):
        from datetime import datetime, timezone
        b, i = self.bot, self.i
        await b.change_status(i, "NOF", "BREACHING")
        await b.ops.beefhistory.callback(i, "nof")
        self.assertIn("SHOOTING -> BREACHING", i.response.send_message.call_args.args[0])
        start = datetime.now(timezone.utc) - timedelta(seconds=1)
        b.conn.execute("INSERT INTO grace_timers VALUES (?,?,?,?,?)", (
            b.PRIVATE_GUILD_ID, "nof", start.isoformat(), (start+timedelta(minutes=15)).isoformat(), 1))
        self.assertIn("GRACE 00:14:", b.build_gang_board())
        b.conn.execute("UPDATE grace_timers SET end_time=?", (start.isoformat(),))
        self.assertIn("BREACHING", b.build_gang_board())
        await b.gangremove_cmd.callback(i, "NOF")
        await b.ops.beefhistory.callback(i, "NOF")
        self.assertIn("Gang removed", i.response.send_message.call_args.args[0])

    async def test_guides_are_separate_and_idempotent(self):
        b = self.bot
        async def empty(**kwargs):
            if False:
                yield
        channels = {}
        for key in (b.ADMIN_GUIDE_CHANNEL_ID,b.COMMAND_GUIDE_CHANNEL_ID):
            channel = MagicMock(spec=discord.TextChannel)
            channel.id,channel.guild.id = key,b.PRIVATE_GUILD_ID
            channel.history = empty
            message = AsyncMock()
            message.id, message.author.id = key+1, 88
            channel.send = AsyncMock(return_value=message)
            channel.fetch_message = AsyncMock(return_value=message)
            channels[key] = channel
        with patch.object(b, "bot") as bot:
            bot.get_channel.side_effect = channels.get
            bot.user.id = 88
            await b.publish_command_guide()
            await b.publish_command_guide()
        for channel in channels.values():
            channel.send.assert_awaited_once()
            channel.send.return_value.edit.assert_awaited_once()
        member = str(b.build_command_guide().to_dict())
        admin = str(b.build_command_guide(True).to_dict())
        self.assertNotIn("/botstatus",member)
        self.assertIn("/botstatus",admin)
        self.assertIn("/findvendor",member)
        self.assertIn("/vendorimage",admin)
        for cmd in (*b.operations_commands, *b.meeting_commands):
            self.assertIn("/"+cmd.name,admin)

    async def test_schedule_and_rsvp(self):
        from datetime import datetime
        b, i = self.bot, self.i
        o = b.ops
        i.response.is_done = MagicMock(return_value=True)
        i.channel_id = o.ANNOUNCEMENTS_ID
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild.id = b.PRIVATE_GUILD_ID
        channel.id = i.channel_id
        i.guild.get_channel.return_value = channel
        i.message = AsyncMock()
        i.message.id = 998
        channel.send = AsyncMock(return_value=i.message)
        channel.get_partial_message.return_value = i.message
        when = (datetime.now(o.SYDNEY)+timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
        await o.meetingschedule.callback(i,when,"Weekly meeting")
        i.guild.get_channel.assert_called_with(1483988010885320705)
        stamp = o.sydney_time(when)
        self.assertTrue(o.RSVP().is_persistent())
        await o.RSVP().respond(i,"Maybe")
        await o.RSVP().respond(i,"Going")
        self.assertEqual(b.conn.execute("SELECT answer FROM attendance_plans").fetchall(),[("Going",)])
        with patch.object(o.bot, "get_channel", return_value=channel):
            for offset in [3601,3600,3599,599,590,0,-1]:
                await o.reminders(stamp-offset)
        self.assertEqual(channel.send.await_count,4)
        with self.assertRaises(ValueError):
            o.sydney_time("2026-10-04 02:30")
        with self.assertRaises(ValueError):
            o.sydney_time("2026-04-05 02:30")

    async def test_ai_actions_require_owner_approval(self):
        b, i = self.bot, self.i
        o = b.ops
        i.channel_id = b.meetings.NOTES_ID
        i.message.id = 1111
        notes = MagicMock(id=i.channel_id)
        notes.guild.id = i.guild_id
        notes.send = AsyncMock(return_value=i.message)
        fake = {"status":"completed","output":[{"content":[{"type":"output_text",
                "text":'{"minutes":"Meeting","actions":[{"owner":"Sam","task":"Book room"}]}'}]}]}
        with patch.object(b.meetings,"api",return_value=fake):
            summary,actions = await b.meetings.summarize(["Sam: I will book the room."])
        self.assertEqual(summary,"Meeting")
        self.assertIsNone(o.matched_owner("sam",{1:"Sam",2:"Sam"}))
        await o.post_actions(notes,12,actions,{123:"Sam"})
        view = o.ActionView()
        self.assertTrue(view.is_persistent())
        i.user.id=456
        await view.change(i,"Approved")
        status=lambda: b.conn.execute("SELECT status FROM meeting_actions").fetchone()[0]
        self.assertEqual(status(),"Pending")
        i.user.id=123
        await view.change(i,"Approved")
        self.assertEqual(status(),"Approved")
        await view.change(i,"Done")
        self.assertEqual(status(),"Done")

    async def test_backup_mirror_and_private_log(self):
        import recover
        from nacl.public import PrivateKey
        b = self.bot
        o = b.ops
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild.id = b.PRIVATE_GUILD_ID
        channel.overwrites_for.return_value.view_channel = True
        self.assertFalse(o.locked(channel))
        channel.overwrites_for.return_value.view_channel = False
        channel.overwrites = {}
        self.assertTrue(o.locked(channel))
        key = PrivateKey.generate()
        keypath = self.volume / "private.key"
        keypath.write_bytes(bytes(key))
        sealed = self.volume / "backup.sealed"
        async def send(*args,**kwargs):
            blob = kwargs["file"].fp.read()
            sealed.write_bytes(blob)
            return MagicMock(attachments=[MagicMock(size=len(blob), read=AsyncMock(return_value=blob))])
        channel.send = AsyncMock(side_effect=send)
        with patch.object(o,"PUBLIC_KEY",bytes(key.public_key)), patch.object(o,"developer_channel",return_value=channel):
            await b.backup_loop()
            await b.backup_loop()
        channel.send.assert_awaited_once()
        restored = self.volume / "recovered.db"
        recover.recover(sealed,keypath,restored)
        self.assertEqual(restored.read_bytes(),Path(b.backup_status).read_bytes())
        with self.assertRaises(FileExistsError):
            recover.recover(sealed,keypath,restored)
        o.report("Test",ValueError("private meeting text"))
        self.assertNotIn("private meeting text",str(o.errors))

    async def test_botstatus_redaction_and_restrictions(self):
        b, i = self.bot, self.i
        i.response.is_done = MagicMock(return_value=True)
        with patch.object(b.ops, "probes", return_value=("Connected", "Ready")):
            await b.ops.botstatus.callback(i)
        text = i.followup.send.call_args.args[0]
        self.assertIn("SQLite", text)
        self.assertIn("OpenAI", text)
        self.assertNotIn("dummy", text)
        self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
        i.user.roles = []
        await b.ops.botstatus.callback(i)
        self.assertIn("Leadership only", i.followup.send.call_args.args[0])

    async def test_future_invitations_move_once_and_keep_rsvps(self):
        b, i = self.bot, self.i
        o = b.ops
        stamp = int(o.time.time())
        with b.conn:
            b.conn.executemany("INSERT INTO planned_meetings(title,starts,host,message,cancelled) VALUES (?,?,?,?,?)",
                               [("Next",stamp+7500,1,901,0), ("Past",stamp-7200,1,902,0),
                                ("Cancelled",stamp+7200,1,903,1)])
            b.conn.execute("INSERT INTO attendance_plans VALUES(1,42,'Going')")
        public, private = MagicMock(spec=discord.TextChannel), MagicMock(spec=discord.TextChannel)
        public.id,private.id = o.ANNOUNCEMENTS_ID,b.meetings.NOTES_ID
        public.guild.id = private.guild.id = b.PRIVATE_GUILD_ID
        public.send = AsyncMock(return_value=MagicMock(id=999))
        private.get_partial_message.return_value.edit = AsyncMock()
        with patch.object(o.bot, "get_channel", side_effect={public.id:public,private.id:private}.get):
            await o.reminders(stamp)
            await o.reminders(stamp)
        public.send.assert_awaited_once()
        self.assertIn("Going 1", public.send.call_args.kwargs["embed"].footer.text)
        private.get_partial_message.assert_called_once_with(901)
        private.send.assert_not_called()
        self.assertEqual(b.conn.execute("SELECT channel_id,message FROM planned_meetings WHERE id=1").fetchone(),
                         (1483988010885320705,999))
        i.guild.get_channel.return_value = public
        public.get_partial_message.return_value.edit = AsyncMock()
        await o.meetingunschedule.callback(i,1)
        public.get_partial_message.assert_called_once_with(999)
        self.assertNotIn(str(private.id),str(b.build_command_guide().to_dict()))
        self.assertIn(str(public.id),str(b.build_command_guide().to_dict()))
