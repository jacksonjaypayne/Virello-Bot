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
