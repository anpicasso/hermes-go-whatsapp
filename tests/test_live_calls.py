"""No accounts, calls, provider credentials or network beyond loopback."""
import asyncio
import base64
import importlib
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.test_reminders import BASE, END, PLUGIN, R, ROUTE, SENDER, SLOT, START, TARGET

C = importlib.import_module(PLUGIN.__name__ + ".live_calls")
V = importlib.import_module(PLUGIN.__name__ + ".live_voice")
RING = dict(direction="incoming", call_id="ring", state="ringing", peer_jid=TARGET + "@s.whatsapp.net")
SILENCE = bytes(C.FRAME)
SPEECH = b"\0\x10" * (C.FRAME // 2)


class CallTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(live_operator="discord:42", live_phone="+" + TARGET, live_device_id=SLOT)
        self.ctx = Obj(get_config=self.settings.get, ask_choice=Mock(return_value="Approve once"),
                       current_cron_execution=Mock(return_value=None), webhook_delivery_platforms=lambda: None,
                       tool_interrupted=lambda: False)
        self.route = self.enterContext(patch.object(C, "_route", return_value=ROUTE))
        self.engine = self.enterContext(patch.object(V, "resolve", return_value="chained"))
        self.api = self.enterContext(patch.object(C, "_api"))
        self.bridge = self.enterContext(patch.object(C, "_bridge", return_value="finished"))

    def invoke(self, *results, action="start", user="42"):
        self.api.reset_mock()
        self.api.side_effect = results
        return C.command(self.ctx, action, source=Obj(user_id=user), platform="discord")

    def paths(self):
        return [c.args[1] for c in self.api.call_args_list]

    def test_contact_is_bound_to_the_command_before_and_after_approval(self):
        self.assertIs(C._busy, R._busy)
        for action, state in (("start", END), ("answer", RING)):
            self.route.reset_mock()
            self.invoke(state, state, {}, action=action + " Alex Lee")
            self.assertEqual(self.route.call_count, 2)
            self.route.assert_called_with(self.ctx.get_config, live=True, recipient="Alex Lee")
            self.assertIn("Alex Lee", self.ctx.ask_choice.call_args.args[0])
            self.assertEqual(self.paths()[-1], "/call/" + action)

    def test_disabled_wrong_operator_cron_and_busy(self):
        self.invoke(user="77")
        self.ctx.current_cron_execution.return_value = "job"
        self.invoke()
        self.ctx.current_cron_execution.return_value = None
        with C._busy:
            self.invoke()
        self.settings.clear()
        self.invoke()
        self.route.assert_not_called()
        self.ctx.ask_choice.assert_not_called()
        self.api.assert_not_called()

    def test_cancel_expired_changed_engine_or_slot_never_dial(self):
        for choice in (None, "Cancel", "yes"):
            self.ctx.ask_choice.return_value = choice
            self.invoke(END)
            self.assertEqual(self.paths(), ["/call/status"])
        self.ctx.ask_choice.return_value = "Approve once"
        with patch.object(C.time, "monotonic", side_effect=[1, 32]):
            self.invoke(END)
            self.assertEqual(self.paths(), ["/call/status"])
        self.engine.side_effect = ["chained", "gpt-live", "chained", "chained"]
        self.invoke(END)
        self.assertEqual(self.paths(), ["/call/status"])
        self.route.side_effect = [ROUTE, (BASE, "other", TARGET, SENDER)]
        self.invoke(END)
        self.assertEqual(self.paths(), ["/call/status"])

    def test_approval_cannot_answer_replacement_video_or_already_answered_call(self):
        for change in (dict(call_id="other"), dict(state="active"), dict(peer_jid=SENDER),
                       dict(video=True), dict(direction="outgoing"), dict(peer_jid=TARGET + "@lid")):
            self.invoke(RING, dict(RING, **change), action="answer")
            self.assertEqual(self.paths(), ["/call/status"] * 2)
        self.invoke(RING)
        self.assertEqual(self.paths(), ["/call/status"])
        self.bridge.assert_not_called()

    def test_answer_exact_call_no_hangup_on_replacement(self):
        accepted = dict(RING, state="connecting", audio_token="grant")
        self.assertEqual(self.invoke(RING, RING, accepted, dict(accepted, call_id="other"), action="answer"),
                         "finished")
        self.api.assert_any_call(BASE, "/call/answer", {"call_id": "ring", "browser_audio": True},
                                 slot=SLOT, timeout=25)
        self.bridge.assert_awaited_once_with(self.ctx, BASE, SLOT, "ring", "grant", "chained")
        self.assertNotIn("/call/hangup", self.paths())

    def test_outgoing_scoped_cleanup_even_on_failure(self):
        self.bridge.side_effect = RuntimeError("private-grant")
        result = self.invoke(END, END, dict(START, audio_token="private-grant"), START, END)
        self.assertNotIn("private-grant", result)
        self.api.assert_any_call(BASE, "/call/start", {"target": TARGET, "browser_audio": True},
                                 slot=SLOT, timeout=25)
        self.assertEqual(self.paths(), ["/call/status"] * 2 + ["/call/start", "/call/status", "/call/hangup"])
        self.api.assert_called_with(BASE, "/call/hangup", {"call_id": "ours"}, slot=SLOT)

    def test_ambiguous_start_never_redials_or_claims_other_call(self):
        for result in (TimeoutError(), dict(START, peer_jid=SENDER), dict(START, call_id="")):
            self.invoke(END, END, result)
            self.assertEqual(self.paths(), ["/call/status"] * 2 + ["/call/start"])
        self.invoke(END, END, START, START, END)  # media_token is not an audio_token
        self.assertEqual(self.paths()[-1], "/call/hangup")
        self.bridge.assert_not_called()

    def test_live_does_not_require_file_playback_or_inherit_reminder_route(self):
        device = dict(id=SLOT, phone_number=SENDER, state="logged_in")
        with patch.object(R, "_auth_header", return_value="Bearer test"), patch.object(
            R, "_api", side_effect=[dict(voice_calls=True, call_media=False), device]
        ):
            self.assertEqual(R._route(self.settings.get, live=True), ROUTE)
            with self.assertRaises(R.GowaError):
                R._route(self.settings.get)


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.audio, self.out = asyncio.Queue(), C.Playout()
        self.session = Mock()
        self.session.finalize.return_value = dict(success=True, transcript="Hi")
        self.stt = Obj(open_streaming_session=Mock(return_value=self.session),
                       streaming_available=Mock(return_value=True), Resampler=lambda src, dst: Identity(src))
        self.live = Obj(resolve_voice_live_status=Mock(), create_live_session=Mock(),
                        LiveSessionRequest=lambda name, **kw: (name, kw))
        self.enterContext(patch.dict(sys.modules, {
            "speech.transcription.streaming": self.stt, "speech.voice.live_engines": self.live,
            "speech.synthesis.streaming": Obj(resolve_streaming_provider=lambda cfg: True),
            "speech.voice.live_policy": Obj(voice_section=lambda: {"silence_duration": 0.06}),
            "hermes_constants": Obj(get_hermes_home=Path.cwd), "hermes_cli.config": Obj(load_config_readonly=dict),
        }))
        self.ctx = Obj(state=Obj(profile_home=Path.cwd()), tool_interrupted=lambda: False,
                       media=Obj(settings=lambda: Obj(transcription_enabled=True), stream_pcm=Mock()),
                       llm=Obj(acomplete=AsyncMock(return_value=Obj(text="Hello"))))

    def test_pinned_auto_and_no_streaming(self):
        status = dict(selected="auto", mode="gpt-live", auto_candidates=["gpt-live", "gemini-live"],
                      engines={x: {"available": True} for x in ("gpt-live", "gemini-live")})
        self.live.resolve_voice_live_status.return_value = status
        with patch.dict(sys.modules, {"websockets": Obj(__version__="15.0"), "aiortc": None}):
            self.assertEqual(V.resolve(self.ctx), "gemini-live")
            status["selected"] = "gpt-live"
            with self.assertRaises(R.GowaError):
                V.resolve(self.ctx)
            status.update(selected="auto", auto_candidates=[], mode="chained")
            self.assertEqual(V.resolve(self.ctx), "chained")
            self.stt.streaming_available.assert_called_once_with(purpose="conversation")
            self.stt.streaming_available.return_value = False
            with self.assertRaises(R.GowaError):
                V.resolve(self.ctx)

    def test_stale_and_overlong_pcm(self):
        self.out.push(SPEECH)
        generation = self.out.generation
        self.out.clear()
        self.assertFalse(self.out.push(SPEECH, generation))
        self.assertEqual(self.out.frame(), SILENCE)
        for bad in (b"x", SILENCE * 501):
            with self.assertRaises(ValueError):
                self.out.push(bad)

    async def test_chained_barge_in_and_partial_sample(self):
        first = asyncio.Event()
        loop = asyncio.get_running_loop()
        def speak(text, emit):
            self.assertTrue(emit(SPEECH[:1], 16000) and emit(SPEECH[1:], 16000))
            loop.call_soon_threadsafe(first.set)
            return True
        self.ctx.media.stream_pcm.side_effect = speak
        task = asyncio.create_task(V._chained(self.ctx, self.audio, self.out, {"silence_duration": .06}))
        try:
            for frame in (SPEECH, SPEECH, SILENCE):
                self.audio.put_nowait(frame)
            await asyncio.wait_for(first.wait(), 2)
            self.assertEqual(self.out.data, SPEECH)
            self.audio.put_nowait(SPEECH)
            self.audio.put_nowait(SPEECH)
            await asyncio.sleep(0)
            self.assertEqual(self.out.frame(), SILENCE)
            self.assertEqual(self.stt.open_streaming_session.call_count, 2)
            self.assertFalse(self.ctx.media.stream_pcm.call_args.args[1](SPEECH, 16000))
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.session.cancel.assert_called()

    async def test_native_protocols_without_vendor_access(self):
        data = base64.b64encode(SPEECH).decode()
        for mode in ("gemini-live", "grok-live", "elevenlabs-live"):
            gemini = mode == "gemini-live"
            self.live.create_live_session.return_value = dict(token="test", model="demo", ws_url="wss://test",
                url="wss://test", session_update={"session": {"tools": ["forbidden"]}})
            self.audio.put_nowait(SPEECH)
            ws = MagicMock()
            ws.recv = AsyncMock(return_value=json.dumps({"setupComplete": {}} if gemini else {"type": "session.updated"}))
            ws.send = AsyncMock()
            blob = {"inlineData": {"data": data, "mimeType": "audio/pcm"}}
            ws.__aiter__.return_value = [json.dumps({"serverContent": {"modelTurn": {"parts": [blob]}}}
                if gemini else {"type": "response.audio.delta", "delta": data})]
            with patch.object(V, "socket") as connect:
                connect.return_value.__aenter__.return_value = ws
                await V._realtime(mode, self.audio, self.out)
            setup, upload = [json.loads(c.args[0]) for c in ws.send.await_args_list]
            if gemini:
                self.assertEqual(upload["realtimeInput"]["audio"]["data"], data)
            else:
                self.assertEqual(setup["session"]["tools"], [])
                self.assertEqual(upload["audio"], data)
            self.assertEqual(self.out.frame(), SPEECH)

    async def test_local_websocket_handshake_and_pcm_round_trip(self):
        try:
            import websockets
            from websockets.asyncio.server import serve
        except ImportError:
            self.skipTest("needs websockets 15+")
        if int(websockets.__version__.split(".")[0]) < 15:
            self.skipTest("needs websockets 15+")
        self.ctx.media.stream_pcm.side_effect = lambda text, emit: emit(SPEECH, 16000)
        received = []
        async def peer(ws):
            received.extend([ws.request.path, ws.request.headers["X-Device-Id"],
                             ws.request.headers["Authorization"], await ws.recv()])
            await ws.send("ready")
            received.append(await ws.recv())
            for chunk in (SPEECH, SPEECH, SILENCE):
                await ws.send(chunk)
            while (chunk := await ws.recv()) == SILENCE:
                pass
            received.append(chunk)
            ws.transport.abort()  # GOWA can hang up without a close frame.
        async with serve(peer, "127.0.0.1", 0) as server:
            base = "http://127.0.0.1:%d/prefix" % server.sockets[0].getsockname()[1]
            with patch.object(C, "_auth_header", return_value="Bearer test"):
                result = await asyncio.wait_for(C._bridge(self.ctx, base, SLOT, "id", "secret", "chained"), 3)
                self.assertEqual(result, "GOWA audio disconnected.")
        self.assertEqual(received, ["/prefix/call/audio?device_id=bot&call_id=id", SLOT,
                                    "Bearer test", "secret", SILENCE, SPEECH])
        self.ctx.llm.acomplete.assert_awaited_once()


class Identity:
    def __init__(self, src):
        self.src = src

    def __call__(self, data):
        return data
