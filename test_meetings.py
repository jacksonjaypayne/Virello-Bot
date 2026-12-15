import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import meetings as m


class MeetingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        m.private_id = 123
        self.room = MagicMock(spec=discord.VoiceChannel)
        self.room.voice_states = {1: None, 2: None}
        self.room.send = AsyncMock(return_value=AsyncMock())
        self.room.guild.get_member.side_effect = lambda uid: SimpleNamespace(
            id=uid, bot=False, display_name=f"member{uid}")
        self.voice = MagicMock(channel=self.room)
        self.voice.disconnect = AsyncMock()
        self.room.connect = AsyncMock(return_value=self.voice)
        self.notes = MagicMock(spec=discord.TextChannel)
        self.notes.send = AsyncMock(return_value=SimpleNamespace(jump_url="notes-link"))
        self.host = SimpleNamespace(mention="<@1>", id=1, roles=[SimpleNamespace(name="Leadership")])
        self.session = m.active = m.Meeting(self.host, self.room, self.notes)

    def tearDown(self):
        m.active = None

    def interaction(self, uid=1):
        i = MagicMock(guild_id=123)
        i.user = self.host if uid == 1 else SimpleNamespace(id=uid, roles=[])
        i.response = AsyncMock()
        i.response.is_done = MagicMock(return_value=False)
        i.followup = AsyncMock()
        i.guild.voice_client = None
        i.guild.get_channel.return_value = self.notes
        return i

    async def test_consent_pause_and_join(self):
        s = self.session
        await s.update()
        await s.vote(self.interaction(), True)
        self.room.connect.assert_not_called()
        await s.vote(self.interaction(2), True)
        self.assertEqual(s.sink.allowed, {1, 2})
        await m.control(self.interaction(2), "pause")
        self.assertTrue(s.recording)
        await m.control(self.interaction(), "pause")
        self.assertFalse(s.recording)
        await m.control(self.interaction(), "resume")
        self.assertTrue(s.recording)
        self.room.voice_states[3] = None
        member = self.room.guild.get_member(3)
        member.guild = self.room.guild
        await m.voice_change(member, SimpleNamespace(channel=None), SimpleNamespace(channel=self.room))
        self.assertFalse(s.sink.allowed)
        await s.vote(self.interaction(3), True)
        self.assertTrue(s.recording)
        await s.vote(self.interaction(2), False)
        self.assertFalse(s.sink.allowed)
        await s.finish(discard=True)
        self.notes.send.assert_not_called()

    async def test_opus_gate_and_minutes(self):
        s = self.session
        s.consent.update([1, 2])
        await s.update()
        sink = s.sink
        sink._voice_client = self.voice
        self.voice._get_id_from_ssrc.return_value = 1
        state = self.voice._connection
        state.dave_protocol_version = 1
        state.dave_session.decrypt.return_value = bytes([248, 255, 254])
        packet = SimpleNamespace(packet=SimpleNamespace(ssrc=4), opus=b"test")
        sink.write(self.room.guild.get_member(3), packet)
        state.dave_session.decrypt.assert_not_called()
        for _ in range(20):
            sink.write(self.room.guild.get_member(1), packet)
        self.assertEqual(sink.errors, 0)
        self.assertGreater(sink.size, 6400)
        with patch.object(m, "transcribe", return_value="Agreed on Friday.") as stt, \
                patch.object(m, "summarize", return_value=("Meet on Friday.", [])) as summary:
            await m.control(self.interaction(), "finish")
            stt.assert_awaited_once()
            summary.assert_awaited_once()
        self.voice.disconnect.assert_awaited_once()
        self.notes.send.assert_awaited_once()
        self.assertNotIn("notes-link",self.room.send.call_args.args[0])
        self.assertEqual(self.notes.send.call_args.kwargs["embed"].description, "Meet on Friday.")
        self.assertIsNone(m.active)
        self.assertFalse(s.lines)
        self.assertFalse(sink.buffers)

    async def test_channel_and_configuration(self):
        m.active = None
        i = self.interaction()
        i.user.voice = SimpleNamespace(channel=self.room)
        with patch.dict(m.os.environ, OPENAI_API_KEY=""):
            await m.meeting.callback(i)
        i.guild.get_channel.assert_called_once_with(1582209591591182478)
        self.assertIn("OPENAI_API_KEY", i.response.send_message.call_args.args[0])
        self.assertIsNone(m.active)
        self.room.connect.assert_not_called()
        self.assertIsNone(m.destination(self.interaction(2)))

    async def test_empty_audio(self):
        await self.session.update()
        self.assertIn("never started", await self.session.finish())
        self.notes.send.assert_not_called()

    async def test_padded_transport_and_uncached_speaker(self):
        from discord.ext.voice_recv import rtp
        from discord.ext.voice_recv.reader import PacketDecryptor
        from discord.ext.voice_recv.opus import VoiceData
        import nacl.secret
        import struct
        key = bytes(range(32))
        nonce = bytes(24)
        header = struct.pack(">BBHII", 0xA0, 120, 100, 960, 4)
        body = b"protected-frame" + bytes([0, 0, 0, 4])
        encrypted = nacl.secret.Aead(key).encrypt(body, header, nonce).ciphertext
        packet = rtp.decode_rtp(header + encrypted + nonce[:4])
        transport = PacketDecryptor("aead_xchacha20_poly1305_rtpsize", key)
        packet.decrypted_data = transport.decrypt_rtp(packet)
        self.assertEqual(packet.decrypted_data, body)
        sink = self.session.sink
        sink._voice_client = self.voice
        self.voice._get_id_from_ssrc.return_value = 1
        decrypt = self.voice._connection.dave_session.decrypt
        decrypt.return_value = bytes((248, 255, 254))
        sink.gate([2])
        sink.write(None, VoiceData(packet, None))
        decrypt.assert_not_called()
        sink.gate([1])
        sink.write(None, VoiceData(packet, None))
        decrypt.assert_called_once_with(1, m.davey.MediaType.audio, b"protected-frame")
        self.assertGreater(sink.size, 0)

    async def test_capture_failures_do_not_look_like_silence(self):
        s = self.session
        s.consent.update([1, 2])
        await s.update()
        self.assertIn("No usable", s.no_audio_reason())
        s.sink.stats["decryption"] = 1
        self.assertIn("decryption failed", s.no_audio_reason())
        s.sink.buffers[1] = bytearray(32000)
        with patch.object(m, "transcribe", side_effect=m.ServiceError(403)):
            await s.flush()
        self.assertIn("403", s.no_audio_reason())
        self.assertFalse(s.recording)
        self.assertFalse(s.sink.allowed)

    async def test_welcome_activates_initial_voice_keys(self):
        import asyncio
        ws = m.MeetingSocket(MagicMock(), asyncio.get_running_loop())
        ws._connection = state = MagicMock(dave_protocol_version=1)
        ws.send_transition_ready = AsyncMock()
        await ws.received_binary_message(bytes([0, 8, ws.MLS_WELCOME, 0, 0]) + b"welcome")
        state.dave_session.process_welcome.assert_called_once_with(b"welcome")
        state.dave_session.prepare_transition.assert_called_once_with(0, 1)
        ws.send_transition_ready.assert_not_awaited()
        self.assertEqual(ws.seq_ack, 8)

    async def test_key_rotation_waits_for_discord(self):
        import asyncio
        ws = m.MeetingSocket(MagicMock(), asyncio.get_running_loop())
        ws._connection = state = object.__new__(m.MeetingConnection)
        state.dave_session = MagicMock()
        state.dave_protocol_version = 1
        state.dave_downgraded = False
        state.dave_pending_transitions = {}
        ws.send_transition_ready = AsyncMock()
        frame = bytes([0, 9, ws.MLS_ANNOUNCE_COMMIT_TRANSITION, 0, 5]) + b"commit"
        await ws.received_binary_message(frame)
        state.dave_session.prepare_transition.assert_called_once_with(5, 1)
        state.dave_session.execute_transition.assert_not_called()
        ws.send_transition_ready.assert_awaited_once_with(5)
        await ws.received_message({"op": ws.DAVE_EXECUTE_TRANSITION, "d": {"transition_id": 5}})
        state.dave_session.execute_transition.assert_called_once_with(5)
        self.assertFalse(state.dave_pending_transitions)
