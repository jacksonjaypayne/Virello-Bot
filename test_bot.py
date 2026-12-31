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


def load_bot():
    for module in "main runtime rules admin beef guides warehouse vendors alerts grace".split():
        sys.modules.pop(module, None)
    return importlib.import_module("main")


class BotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.volume = Path(temp.name)
        env = patch.dict(os.environ, VIRELLO_ENV="testing", RAILWAY_ENVIRONMENT_NAME="", DATABASE_PATH="", RAILWAY_VOLUME_MOUNT_PATH=temp.name,
                         DISCORD_BOT_TOKEN="dummy", GOOGLE_SERVICE_ACCOUNT_JSON="{}")
        env.start()
        self.addCleanup(env.stop)
        mocks = patch.dict(sys.modules, {key: MagicMock() for key in
                           ("PIL", "dotenv", "gspread", "google.oauth2.service_account", "rapidfuzz")})
        mocks.start()
        self.addCleanup(mocks.stop)
        sys.modules.pop("main", None)
        self.bot = load_bot()
        self.addCleanup(self.bot.cfg.roles.clear)
        self.addCleanup(lambda: self.bot.runtime.conn.close())
        self.bot.beef.publish_gang_board = AsyncMock()
        self.i = MagicMock()
        self.i.guild.id = self.i.guild_id = self.bot.runtime.PRIVATE_GUILD_ID
        self.i.user = MagicMock(spec=discord.Member)
        self.i.user.id = 123
        role = MagicMock()
        role.name = "Leadership"
        self.i.user.roles = [role]
        self.i.response = AsyncMock()
        self.i.response.is_done = MagicMock(return_value=False)
        self.i.followup = AsyncMock()
        self.i.edit_original_response = AsyncMock()

    async def test_deployment_boundary(self):
        cfg = self.bot.cfg
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(cfg.environment(), "development")
            os.environ.update(RAILWAY_ENVIRONMENT_NAME="production", RAILWAY_GIT_BRANCH="development")
            with self.assertRaises(RuntimeError):
                cfg.environment()
            os.environ["RAILWAY_GIT_BRANCH"] = "production"
            self.assertEqual(cfg.environment(), "production")

    async def test_settings_auth_and_persistence(self):
        b, i = self.bot, self.i
        cfg = b.cfg
        channel = MagicMock()
        channel.guild.id, channel.id = i.guild_id, 456
        i.user.guild_permissions.administrator = False
        await cfg.settings.callback(i, "releases", channel)
        self.assertNotIn("releases", cfg.channels)
        i.user.guild_permissions.administrator = True
        await cfg.settings.callback(i, "releases", channel)
        cfg.save(i.user.id, "role", "leadership", 888)
        cfg.configure(b.conn, i.guild_id)
        self.assertEqual(cfg.channels["releases"], 456)
        self.assertFalse(cfg.leader(i.user))
        i.user.roles[0].id = 888
        self.assertTrue(cfg.leader(i.user))
        self.assertEqual(b.conn.execute("SELECT count(*) FROM leadership_audit WHERE action='Settings'").fetchone()[0], 2)

    async def test_notes_reject_public_channel(self):
        cfg, i = self.bot.cfg, self.i
        channel = MagicMock()
        channel.guild.id, channel.id = i.guild_id, 456
        channel.overwrites_for.return_value.view_channel = True
        i.user.guild_permissions.administrator = True
        await cfg.settings.callback(i, "notes", channel)
        self.assertEqual(cfg.channels["notes"], cfg.DEFAULTS["notes"])
        self.assertIn("private", i.response.send_message.await_args.args[0])

    async def test_release_once_per_build(self):
        b, bot = self.bot, MagicMock()
        channel = bot.get_channel.return_value
        channel.guild.id = b.PRIVATE_GUILD_ID
        channel.send = AsyncMock()
        with patch.dict(os.environ, RAILWAY_GIT_COMMIT_SHA="1234abcd"):
            for _ in range(2):
                await b.releases.announce(bot, b.conn, b.PRIVATE_GUILD_ID)
        channel.send.assert_awaited_once()
        self.assertIn(b.releases.entry()[1], channel.send.await_args.args[0])
        self.assertNotEqual(b.releases.entry()[1], "Maintenance update.")
        bot.get_channel.assert_called_once_with(b.cfg.channels["admin_commands"])

    async def test_cost_accounting(self):
        b = self.bot
        with patch.object(b.meetings, "request_api", AsyncMock(return_value={"text": "hello"})):
            await b.meetings.transcribe(bytes(32000))
        u = b.usage
        u.record("gpt-4.1-mini", 0, {"usage": {"input_tokens": 100, "output_tokens": 10,
                                              "input_tokens_details": {"cached_tokens": 50}}})
        u.record("other", 0, {})
        u.record("other", 0, None)
        self.assertAlmostEqual(u.total(u.month()), 0.0045/60 + 41/1_000_000)
        self.assertEqual(tuple(b.conn.execute("SELECT failures,unpriced FROM ai_usage WHERE model='other'").fetchone()), (1, 1))
        with patch.dict(os.environ, AI_MONTHLY_BUDGET_USD="0.005"):
            u.record("gpt-transcribe", 60, {})
            self.assertIn("80%", b.ops.errors[-1])
            u.record("gpt-transcribe", 60, {})
            self.assertIn("100%", b.ops.errors[-1])

    async def test_rules_library(self):
        r = self.bot.rules
        self.assertEqual(len(r.BOOK), len(r.ROWS))
        self.assertGreaterEqual(len(r.BOOK), 180)
        for row in r.ROWS:
            self.assertLessEqual(len(r.lookup(row["id"])[0]), 2000, row["id"])
            self.assertTrue(set(row.get("related", [])) <= r.BOOK.keys())
        self.assertIn("vendor buyout", r.lookup("gg-01")[0])
        self.assertIn("NoNight", r.lookup("F17")[0])
        self.assertIn("GG-06", r.lookup("insider disclosure")[0])
        self.assertIn("VW-17", r.INSTRUCTIONS)
        self.assertIn(r.rules, self.bot.private_commands)
        self.assertIn(r.rulesearch, self.bot.private_commands)

    async def test_rules_verified_answer(self):
        import json
        r, i = self.bot.rules, self.i
        item = "VW-07"
        answer = {"verdict": "Rule breach", "explanation": "Two helicopters on one side exceed the limit.",
                  "evidence": [item]}
        output = {"status": "completed", "output": [{"content": [{"type": "output_text",
                                                                  "text": json.dumps(answer)}]}]}
        with patch.dict(os.environ, OPENAI_API_KEY="dummy"), patch.object(r.meetings, "api", AsyncMock(return_value=output)) as api:
            await r.rules.callback(i, "Can <@123> bring two helicopters to a vendor war?")
            self.assertFalse(api.await_args.kwargs["store"])
            self.assertNotIn("123", api.await_args.kwargs["input"])
        self.assertTrue(i.response.defer.await_args.kwargs["ephemeral"])
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.assertIn("VW-07", i.followup.send.await_args.args[0])
        self.assertIn(r.BOOK[item]["text"], i.followup.send.await_args.args[0])
        answer["evidence"] = ["invented"]
        with self.assertRaises(KeyError):
            r.render(answer)
        answer["evidence"] = ["VW-08"]
        self.assertIn("Grey area", r.render(answer)[0])
        answer["evidence"] = []
        with self.assertRaises(ValueError):
            r.render(answer)

    async def test_complete_rules_and_navigation(self):
        r, i = self.bot.rules, self.i
        blocks = r.lookup("robbing")
        self.assertIn(r.full_rule(r.BOOK["F9"]), blocks)
        self.assertIn(r.full_rule(r.BOOK["GG-01"]), blocks)
        pages = r.paginate(r.lookup("gang"))
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(len(page) <= 1940 for page in pages))
        for row in r.search("gang"):
            self.assertIn(r.original(row), "\\n".join(pages))
        view = r.RulePages(pages)
        self.assertIn(pages[0], view.content())
        self.assertTrue(view.previous.disabled)
        await view.next_page.callback(i)
        self.assertIn(pages[1], i.response.edit_message.await_args.kwargs["content"])
        await view.previous.callback(i)
        self.assertEqual(view.index, 0)
        with patch.dict(os.environ, OPENAI_API_KEY="dummy"), patch.object(
                r.meetings, "api", AsyncMock(side_effect=r.meetings.ServiceError(429))):
            await r.rules.callback(i, "robbing")
        reply = i.followup.send.await_args
        self.assertTrue(reply.kwargs["ephemeral"])
        self.assertIn("No AI verdict", reply.args[0])
        self.assertIn(r.original(r.BOOK["F9"]), reply.args[0])

    async def test_rules_private_and_offline(self):
        r, i = self.bot.rules, self.i
        with patch.object(r.meetings, "api", AsyncMock()) as api:
            await r.rulesearch.callback(i, "O9")
            self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
            i.guild_id = 1
            await r.rules.callback(i, "A question")
            api.assert_not_awaited()

    async def test_muzzle(self):
        b, i = self.bot, self.i
        target = MagicMock(id=987654321)
        i.guild.voice_channels = [MagicMock(members=[MagicMock(id=111), target])]
        digest = b.admin.hashlib.sha256(str(target.id).encode()).hexdigest()
        self.enterContext(patch.object(b.admin, "MUZZLE_DIGEST", digest))
        target.voice.mute = False
        target.edit = AsyncMock()
        i.channel.send = AsyncMock()
        self.assertIn(b.admin.muzzle, b.private_commands)
        await b.admin.muzzle.callback(i)
        target.edit.assert_awaited_once_with(mute=True, reason="/muzzle by 123")
        self.assertEqual(i.channel.send.await_args.args[0],
                         "<@987654321> enough talking from you little cub")
        self.assertEqual(b.conn.execute("SELECT actor FROM leadership_audit WHERE action='Server mute'").fetchone()[0], 123)

    async def test_muzzle_sergeant(self):
        self.i.user.roles[0].name = "Sergeant"
        self.assertFalse(self.bot.cfg.leader(self.i.user))
        await self.test_muzzle()

    async def test_muzzle_role_id(self):
        role = self.i.user.roles[0]
        role.name = "Member"
        role.id = 1528306387610763264
        self.assertFalse(self.bot.cfg.leader(self.i.user))
        await self.test_muzzle()

    async def test_muzzle_denials(self):
        b, i = self.bot, self.i
        target = MagicMock(id=987654321)
        i.guild.voice_channels = [MagicMock(members=[MagicMock(id=111), target])]
        digest = b.admin.hashlib.sha256(str(target.id).encode()).hexdigest()
        self.enterContext(patch.object(b.admin, "MUZZLE_DIGEST", digest))
        target.edit = AsyncMock()
        i.channel.send = AsyncMock()
        target.voice.mute = True
        await b.admin.muzzle.callback(i)
        target.voice.mute = False
        i.user.roles[0].name = "Sergeant"
        target.voice.channel.permissions_for.return_value.mute_members = False
        await b.admin.muzzle.callback(i)
        self.assertIn("Mute Members", i.response.send_message.await_args.args[0])
        target.voice.channel.permissions_for.return_value.mute_members = True
        i.guild_id = b.runtime.PRIVATE_GUILD_ID + 1
        await b.admin.muzzle.callback(i)
        i.guild_id = b.runtime.PRIVATE_GUILD_ID
        target.voice = None
        await b.admin.muzzle.callback(i)
        i.user.roles[0].name = "Member"
        await b.admin.muzzle.callback(i)
        self.assertIn("Your role cannot use /muzzle", i.response.send_message.await_args.args[0])
        self.assertEqual(i.response.send_message.await_count, 5)
        target.edit.assert_not_awaited()
        i.channel.send.assert_not_awaited()

    async def test_picker_and_roster(self):
        b, i = self.bot, self.i
        self.assertTrue(b.beef.GangBoard().is_persistent())
        await b.beef.gangadd_cmd.callback(i, "Example", "registered")
        for cmd in [b.beef.gangstatus_cmd, b.beef.gangremove_cmd, b.alerts.kos_cmd, b.grace.grace_cmd]:
            self.assertTrue(cmd.get_parameter("gang").autocomplete)
        self.assertEqual([c.value for c in await b.beef.gang_name_autocomplete(i, "exam")], ["Example"])
        await b.beef.GangBoard().change.callback(i)
        picker = i.response.send_message.call_args.kwargs["view"]
        self.assertIn("Example", [o.label for o in picker.choose.options])
        status = b.beef.StatusPicker("Example")
        status.choose._values = ["BREACHING"]
        await status.choose.callback(i)
        self.assertIn("BREACHING", b.beef.build_gang_board())
        await b.admin.auditlog_cmd.callback(i)
        self.assertIn("Example: NO BEEF -> BREACHING", i.response.send_message.call_args.args[0])
        self.assertTrue(i.response.send_message.call_args.kwargs["ephemeral"])
        await b.beef.gangremove_cmd.callback(i, "Example")
        self.assertFalse(await b.beef.gang_name_autocomplete(i, "exam"))
        self.assertEqual(b.beef.resolve_gang("la familia"), "LaFamilia")
        self.assertEqual(len(b.beef.GangPicker(list(map(str, range(30))), 1).choose.options), 5)

    async def test_access(self):
        b, i = self.bot, self.i
        i.user.roles = []
        await b.admin.auditlog_cmd.callback(i)
        await b.admin.storagecheck_cmd.callback(i)
        await b.beef.GangBoard().change.callback(i)
        await b.beef.change_status(i, "NOF", "WAR")
        for call in i.response.send_message.call_args_list:
            self.assertIn("Only members", call.args[0])
            self.assertTrue(call.kwargs["ephemeral"])
        self.assertEqual(i.response.send_message.await_count, 4)
        self.assertNotIn("WAR", b.beef.build_gang_board())
        i.guild_id = 1
        self.assertFalse(await b.beef.gang_name_autocomplete(i, ""))

    async def test_redeploy_and_restore(self):
        b = self.bot
        await b.beef.change_status(self.i, "NOF", "WAR")
        db_id = b.runtime.db_info["database_id"]
        self.assertEqual(Path(b.runtime.DATABASE_PATH), self.volume / "timers.db")
        await b.admin.backup_loop()
        snap = Path(b.admin.backup_status)
        self.assertTrue(snap.exists())
        b.runtime.conn.close()
        b = self.bot = load_bot()
        self.assertEqual(b.runtime.db_info["database_id"], db_id)
        self.assertEqual(b.runtime.db_info["starts"], "2")
        self.assertIn("WAR", b.beef.build_gang_board())
        with closing(sqlite3.connect(snap)) as src, closing(sqlite3.connect(":memory:")) as restored:
            src.backup(restored)
            self.assertEqual(restored.execute("SELECT status FROM gang_statuses WHERE name='NOF'").fetchone(), ("WAR",))
            self.assertEqual(restored.execute("SELECT actor FROM leadership_audit").fetchone(), (123,))
        for n in range(17):
            storage.backup(b.runtime.DATABASE_PATH, date.today()+timedelta(days=n))
        self.assertEqual(len(list(snap.parent.glob("*.sqlite3"))), 14)

    async def test_history_and_grace(self):
        from datetime import datetime, timezone
        b, i = self.bot, self.i
        await b.beef.change_status(i, "NOF", "BREACHING")
        await b.ops.beefhistory.callback(i, "nof")
        self.assertIn("SHOOTING -> BREACHING", i.response.send_message.call_args.args[0])
        start = datetime.now(timezone.utc) - timedelta(seconds=1)
        b.runtime.conn.execute("INSERT INTO grace_timers VALUES (?,?,?,?,?)", (
            b.runtime.PRIVATE_GUILD_ID, "nof", start.isoformat(), (start+timedelta(minutes=15)).isoformat(), 1))
        self.assertIn("GRACE 00:14:", b.beef.build_gang_board())
        b.runtime.conn.execute("UPDATE grace_timers SET end_time=?", (start.isoformat(),))
        self.assertIn("BREACHING", b.beef.build_gang_board())
        await b.beef.gangremove_cmd.callback(i, "NOF")
        await b.ops.beefhistory.callback(i, "NOF")
        self.assertIn("Gang removed", i.response.send_message.call_args.args[0])

    async def test_guides_are_separate_and_idempotent(self):
        b = self.bot
        async def empty(**kwargs):
            if False:
                yield
        channels = {}
        for key in (b.cfg.channels['admin_commands'],b.cfg.channels['commands']):
            channel = MagicMock(spec=discord.TextChannel)
            channel.id,channel.guild.id = key,b.runtime.PRIVATE_GUILD_ID
            channel.history = empty
            message = AsyncMock()
            message.id, message.author.id = key+1, 88
            channel.send = AsyncMock(return_value=message)
            channel.fetch_message = AsyncMock(return_value=message)
            channels[key] = channel
        with patch.object(b.guides, "bot") as bot:
            bot.get_channel.side_effect = channels.get
            bot.user.id = 88
            await b.guides.publish_command_guide()
            await b.guides.publish_command_guide()
        for channel in channels.values():
            channel.send.assert_awaited_once()
            channel.send.return_value.edit.assert_awaited_once()
        member = str(b.guides.build_command_guide().to_dict())
        admin = str(b.guides.build_command_guide(True).to_dict())
        self.assertNotIn("/botstatus",member)
        self.assertIn("/botstatus",admin)
        self.assertIn("/findvendor",member)
        self.assertIn("/vendorimage",admin)
        for cmd in (*b.operations_commands, *b.runtime.meeting_commands):
            self.assertIn("/"+cmd.name,admin)

    async def test_schedule_and_rsvp(self):
        from datetime import datetime
        b, i = self.bot, self.i
        o = b.ops
        i.response.is_done = MagicMock(return_value=True)
        i.channel_id = b.cfg.channels['announcements']
        channel = MagicMock(spec=discord.TextChannel)
        channel.guild.id = b.runtime.PRIVATE_GUILD_ID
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
        self.assertEqual(b.runtime.conn.execute("SELECT answer FROM attendance_plans").fetchall(),[("Going",)])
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
        i.channel_id = b.cfg.channels['notes']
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
        status=lambda: b.runtime.conn.execute("SELECT status FROM meeting_actions").fetchone()[0]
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
        channel.guild.id = b.runtime.PRIVATE_GUILD_ID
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
            await b.admin.backup_loop()
            await b.admin.backup_loop()
        channel.send.assert_awaited_once()
        restored = self.volume / "recovered.db"
        recover.recover(sealed,keypath,restored)
        self.assertEqual(restored.read_bytes(),Path(b.admin.backup_status).read_bytes())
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
        with b.runtime.conn:
            b.runtime.conn.executemany("INSERT INTO planned_meetings(title,starts,host,message,cancelled) VALUES (?,?,?,?,?)",
                               [("Next",stamp+7500,1,901,0), ("Past",stamp-7200,1,902,0),
                                ("Cancelled",stamp+7200,1,903,1)])
            b.runtime.conn.execute("INSERT INTO attendance_plans VALUES(1,42,'Going')")
        public, private = MagicMock(spec=discord.TextChannel), MagicMock(spec=discord.TextChannel)
        public.id,private.id = b.cfg.channels['announcements'],b.cfg.channels['notes']
        public.guild.id = private.guild.id = b.runtime.PRIVATE_GUILD_ID
        public.send = AsyncMock(return_value=MagicMock(id=999))
        private.get_partial_message.return_value.edit = AsyncMock()
        with patch.object(o.bot, "get_channel", side_effect={public.id:public,private.id:private}.get):
            await o.reminders(stamp)
            await o.reminders(stamp)
        public.send.assert_awaited_once()
        self.assertIn("Going 1", public.send.call_args.kwargs["embed"].footer.text)
        private.get_partial_message.assert_called_once_with(901)
        private.send.assert_not_called()
        self.assertEqual(b.runtime.conn.execute("SELECT channel_id,message FROM planned_meetings WHERE id=1").fetchone(),
                         (1483988010885320705,999))
        i.guild.get_channel.return_value = public
        public.get_partial_message.return_value.edit = AsyncMock()
        await o.meetingunschedule.callback(i,1)
        public.get_partial_message.assert_called_once_with(999)
        self.assertNotIn(str(private.id),str(b.guides.build_command_guide().to_dict()))
        self.assertIn(str(public.id),str(b.guides.build_command_guide().to_dict()))
