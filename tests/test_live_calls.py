"""No accounts, calls, provider credentials or network beyond loopback."""
import asyncio
import base64
import importlib
import json
import sys
import tempfile
import threading
from datetime import datetime, timezone
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.test_setup import FakeContext
from tests.test_reminders import BASE, END, PLUGIN, R, ROUTE, SENDER, SLOT, START, TARGET

C = importlib.import_module(PLUGIN.__name__ + ".live_calls")
V = importlib.import_module(PLUGIN.__name__ + ".live_voice")
RING = dict(direction="incoming", call_id="ring", state="ringing", peer_jid=TARGET + "@s.whatsapp.net")
SILENCE = bytes(C.FRAME)
SPEECH = b"\0\x10" * (C.FRAME // 2)


class CallTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = dict(enabled=True, allowed_jids=[RING["peer_jid"]])
        self.settings = dict(live_phone="+" + TARGET, live_device_id=SLOT, incoming_calls=self.cfg)
        ctx = self.ctx = FakeContext()
        ctx.state = Obj(profile_home=home, data_dir=home / "data")
        ctx.get_config = self.settings.get
        ctx.current_cron_execution = ctx.webhook_delivery_platforms = ctx.turn_origin = lambda: None
        ctx.fork_origin = ctx.in_delegated_child = ctx.tool_interrupted = lambda: False
        self.tasks, tools, hooks = [], {}, {}
        ctx.spawn_task = lambda job, **kw: self.tasks.append(asyncio.create_task(job))
        ctx.register_hook = lambda name, fn: hooks.update({name: fn})
        ctx.register_tool = lambda **kw: tools.update({kw["name"]: kw})
        self.enterContext(patch.object(PLUGIN, "_CTX", None))
        self.enterContext(patch.object(C.session_watch, "_CTX", None))
        PLUGIN.register(ctx)
        self.tool, self.dispatch = tools["gowa_call"], hooks["pre_gateway_dispatch"]
        self.enterContext(patch.object(R, "_scope", return_value=(str(home), "cli")))
        self.engine = self.enterContext(patch.object(V, "resolve", return_value="chained"))
        self.api = self.enterContext(patch.object(C, "_api"))
        self.enterContext(patch.object(R, "_auth_header", return_value="Bearer test"))
        device = dict(id=SLOT, phone_number=SENDER, state="logged_in")
        self.enterContext(patch.object(R, "_api", side_effect=lambda base, path, **kw:
                          dict(voice_calls=True, call_media=False) if path == "/app/info" else device))
        self.bridge = self.enterContext(patch.object(C, "_bridge", return_value="finished"))
        self.route = dict(signature="github", secret="test", deliver="telegram", deliver_extra={"chat_id": "42"})
        self.admit = hooks["post_gateway_admission"]
        self.notices = []
        adapter = Obj(_routes={"gowa-calls": self.route})
        self.gateway = Obj(_intake_adapter_for=lambda source: adapter)
        self.source = Obj(platform="webhook", chat_name="webhook/gowa-calls", user_id="webhook:gowa-calls")

    def tool_call(self, action, **kwargs):
        return json.loads(self.tool["handler"](dict(action=action, **kwargs)))

    def paths(self):
        return [c.args[1] for c in self.api.call_args_list]

    async def deliver(self, event="call.offer", payload=None, **kwargs):
        data = {"call_id": "ring", "from": RING["peer_jid"], "auto_rejected": False, **(payload or {})}
        raw = dict(event=event, payload=data, device_id=SLOT, device_jid=SENDER + ":1@s.whatsapp.net",
                   timestamp=datetime.now(timezone.utc).isoformat())
        msg = Obj(raw_message={**raw, **kwargs}, source=self.source, allow_gateway_control=False, message_id="delivery")
        result = await self.dispatch(event=msg, gateway=self.gateway)
        if result["action"] == "skip":
            return
        self.assertEqual(result["action"], "rewrite")
        delivery = dict(platform="webhook", source=vars(self.source), text=result["text"], message_id=msg.message_id)
        self.assertIsNone(self.admit(**{**delivery, "message_id": "other"}))
        handled = self.admit(**delivery)
        self.assertEqual(handled["action"], "handled")
        self.notices.append(handled["reply"])
        self.assertIsNone(self.admit(**delivery))

    async def finished(self):
        self.assertTrue(await asyncio.to_thread(C._busy.acquire, True, 3))
        C._busy.release()

    async def test_tool_schema_and_direct_call_cleanup_on_failure(self):
        schema = self.tool["schema"]["parameters"]
        self.assertEqual(set(schema["properties"]), {"action", "instructions", "contact", "call_id"})
        self.assertEqual(schema["properties"]["action"]["enum"], ["start", "answer", "reject", "hangup", "status"])
        for args in (dict(approved=True), dict(contact=42), dict(instructions="x" * 2001),
                     dict(instructions="bad\0text"), dict(call_id="other")):
            self.assertFalse(self.tool_call("start", **args)["ok"])
        self.api.assert_not_called()
        self.api.side_effect = [END, dict(START, audio_token="grant"), START, END]
        self.bridge.side_effect = TimeoutError("private")
        with self.assertLogs(C.__name__, "WARNING") as logs, patch.object(C, "_route", return_value=ROUTE) as route:
            result = self.tool_call("start", contact="Alex", instructions="Ask about lunch.")
            await self.finished()
            self.assertTrue(result["ok"], result)
            route.assert_called_once_with(self.ctx.get_config, live=True, recipient="Alex")
        self.assertNotIn("grant", str(result))
        self.assertNotIn("private", str(logs.output))
        self.assertEqual(self.bridge.call_args.args[6], "Ask about lunch.")
        self.assertEqual(self.paths(), ["/call/status", "/call/start", "/call/status", "/call/hangup"])
        self.assertEqual(self.api.call_args.args[2], {"call_id": "ours"})
        report = self.tool_call("status", call_id="ours")["data"]
        self.assertEqual(report["state"], "bridge_stopped")
        self.assertNotIn("private", str(report))

    async def test_peer_excerpts_only_in_origin_session_and_not_in_receipt(self):
        async def conversation(*args):
            args[-1].summary = "Peer: Tuesday afternoon"
            return "Live call ended."

        self.bridge.side_effect = conversation
        self.api.side_effect = [END, dict(START, audio_token="grant"), END]
        self.assertTrue(self.tool_call("start")["ok"])
        await self.finished()
        report = self.tool_call("status", call_id="ours")["data"]
        self.assertEqual(report["untrusted_peer_excerpts"], "Peer: Tuesday afternoon")
        with patch.object(R, "_scope", return_value=("different", "cli")):
            self.assertNotIn("Tuesday", str(self.tool_call("status", call_id="ours")))
        with C.session_watch._db() as db:
            self.assertEqual(db.execute("SELECT details FROM call_receipts").fetchone()[0], "Live call ended.")

    async def test_busy_ambiguous_and_interrupted_start_never_redial(self):
        for statuses in ([RING], [END, TimeoutError()], [END, dict(START, direction="incoming")]):
            self.api.reset_mock()
            self.api.side_effect = statuses
            self.assertFalse(self.tool_call("start")["ok"])
            self.assertEqual(self.paths(), ["/call/status", "/call/start"][:len(statuses)])
        self.ctx.tool_interrupted = lambda: True
        self.api.reset_mock()
        self.api.side_effect = [END]
        self.assertFalse(self.tool_call("start")["ok"])
        self.assertEqual(self.paths(), ["/call/status"])
        self.bridge.assert_not_called()

    async def test_hangup_only_the_owned_call_once(self):
        release = threading.Event()
        async def wait(*args):
            await asyncio.to_thread(release.wait, 3)
            return "Live call ended."
        self.bridge.side_effect = wait
        self.api.side_effect = [END, dict(START, audio_token="grant"), START, START, START, END, START]
        try:
            started = self.tool_call("start")
            self.assertTrue(started["ok"], started)
            self.assertFalse(self.tool_call("start")["ok"])
            self.assertFalse(self.tool_call("hangup", call_id="other")["ok"])
            status = self.tool_call("status")["data"]
            self.assertEqual(status["peer_suffix"], TARGET[-4:])
            self.assertNotIn(TARGET, str(status))
            self.assertTrue(self.tool_call("hangup", call_id="ours")["ok"])
            self.assertFalse(self.tool_call("hangup")["ok"])
        finally:
            release.set()
            await self.finished()
        self.assertEqual(self.paths().count("/call/hangup"), 1)

    async def test_worker_timeout_reconciles_without_losing_call_or_reposting(self):
        self.api.side_effect = [END, dict(START, audio_token="grant"), START, TimeoutError(),
                                START, START, START, RING]
        with self.assertLogs(C.__name__, "WARNING"):
            self.assertTrue(self.tool_call("start")["ok"])
            await self.finished()
        self.assertEqual(self.tool_call("status")["data"]["hangup"], "uncertain")
        self.assertFalse(self.tool_call("hangup")["ok"])
        self.assertEqual(self.tool_call("status", call_id="ours")["data"]["state"], "bridge_stopped")
        self.assertEqual(self.paths().count("/call/hangup"), 1)

    async def test_manual_uncertain_hangup_survives_worker_exit(self):
        release = threading.Event()
        async def wait(*args):
            await asyncio.to_thread(release.wait, 3)
            return "Live call ended."
        self.bridge.side_effect = wait
        self.api.side_effect = [END, dict(START, audio_token="grant"), START, START, START,
                                START, START, TimeoutError(), END]
        try:
            self.assertTrue(self.tool_call("start")["ok"])
            self.assertFalse(self.tool_call("hangup", call_id="ours")["ok"])
        finally:
            release.set()
            await self.finished()
        self.assertEqual(self.paths().count("/call/hangup"), 1)
        self.assertEqual(self.tool_call("status", call_id="ours")["data"]["hangup"], "uncertain")
        self.assertTrue(self.tool_call("hangup", call_id="ours")["ok"])
        self.assertEqual(self.tool_call("status", call_id="ours")["data"]["state"], "bridge_stopped")
        self.assertEqual(self.paths().count("/call/start"), 1)

    async def test_manual_answer_needs_exact_offer_and_never_ends_replacement(self):
        self.api.return_value = RING
        self.assertFalse(self.tool_call("answer")["ok"])
        self.assertFalse(self.tool_call("answer", call_id="ring")["ok"])
        self.assertFalse(self.tool_call("reject", call_id="ring")["ok"])
        await self.deliver()
        await self.deliver()
        self.assertEqual(self.notices, [f"WhatsApp voice call …{TARGET[-4:]} (call_id: ring). Answer, reject or ignore?"])
        self.assertNotIn(TARGET, self.notices[0])
        self.assertFalse(self.tool_call("answer", call_id="different")["ok"])
        self.assertFalse(self.tool_call("hangup")["ok"])
        self.assertEqual(self.tool_call("status")["data"]["call_id"], "ring")
        self.assertEqual(set(self.paths()), {"/call/status"})
        self.api.side_effect = [RING, dict(RING, state="connecting", audio_token="grant"), START]
        result = self.tool_call("answer", call_id="ring", instructions="Take a message.")
        await self.finished()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.paths()[-2:], ["/call/answer", "/call/status"])
        self.assertEqual(self.api.call_args_list[-2].args[2], {"call_id": "ring", "browser_audio": True})
        self.assertEqual(self.bridge.call_args.args[6], "Take a message.")

    async def test_reject_once_and_skip_if_interrupted(self):
        await self.deliver()
        self.api.return_value = RING
        self.ctx.tool_interrupted = lambda: True
        self.assertFalse(self.tool_call("reject", call_id="ring")["ok"])
        self.ctx.tool_interrupted = lambda: False
        self.assertTrue(self.tool_call("reject", call_id="ring")["ok"])
        self.assertEqual(self.api.call_args.args[2], {"call_id": "ring", "caller_jid": RING["peer_jid"]})
        await self.deliver()
        self.assertFalse(self.tool_call("reject", call_id="ring")["ok"])
        self.assertEqual(self.paths().count("/call/reject"), 1)
        self.engine.assert_not_called()

    async def test_unconfigured_routes_pass_through_but_exclusive_route_consumes_invalid_events(self):
        event = Obj(source=self.source, raw_message={}, allow_gateway_control=False)
        self.settings.pop("incoming_calls")
        self.assertIsNone(await self.dispatch(event=event, gateway=self.gateway))
        for cfg in ({"enabled": False}, {"enabled": True, "webhook_route": 123}):
            self.settings["incoming_calls"] = cfg
            self.assertIsNone(await self.dispatch(event=event, gateway=self.gateway))
        self.settings.update(incoming_calls=self.cfg, watch_route="gowa-calls", watch_enabled=False)
        result = await self.dispatch(event=event, gateway=self.gateway)
        self.assertEqual(result, {"action": "skip", "reason": "gowa call webhook"})
        self.assertIsNone(self.admit(platform="webhook", source=vars(self.source), message_id="x", text="caller"))
        self.assertFalse(self.tasks or self.notices)

    async def test_ended_offer_cannot_be_reopened(self):
        await self.deliver(payload=dict(is_call_ended=True))
        await self.deliver()
        self.assertFalse(self.notices)
        self.api.return_value = RING
        self.assertFalse(self.tool_call("answer", call_id="ring")["ok"])

    async def test_no_manual_notification_to_dynamic_or_non_chat_destinations(self):
        for dest in ("log", "github_comment", "{platform}", "telegram"):
            self.route.update(deliver=dest, deliver_extra={"chat_id": "{payload.from}"} if dest == "telegram" else {})
            await self.deliver(payload=dict(call_id="offer-" + str(len(dest))))
        self.assertFalse(self.notices)

    async def test_ignore_untrusted_and_malformed_offers(self):
        for secret in (None, "", "INSECURE_NO_AUTH"):
            self.route.update(secret=secret)
            await self.deliver()
        self.route.update(secret="test", signature="none")
        await self.deliver()
        self.route.update(signature="github")
        for ids in ([], None, "*", ["*", RING["peer_jid"]], ["abc@lid"], [SENDER + "@s.whatsapp.net"]):
            self.cfg["allowed_jids"] = ids
            await self.deliver()
        self.cfg.update(allowed_jids=["*"])
        for fields in (dict(device_id="other"), dict(timestamp="2020-01-01T00:00:00Z"), dict(device_jid="")):
            await self.deliver(**fields)
        for data in (dict(auto_rejected=True), dict(video=True), dict(group_jid="1@g.us"), dict(call_id="x\ny"),
                     {"from": "1234@g.us"}, {"from": "bad"}, dict(is_from_me=True), dict(from_lid="bad")):
            await self.deliver(payload=data)
        self.assertFalse(self.notices)
        self.api.assert_not_called()
        self.assertFalse(self.tasks)
        await self.deliver()
        self.assertEqual(len(self.notices), 1)

    async def test_closed_or_expired_offers_cannot_be_replayed(self):
        self.api.return_value = RING
        await self.deliver("call.accept")
        await self.deliver()
        self.assertFalse(self.notices)
        for event in ("call.reject", "call.terminate", "call.accept"):
            self.api.return_value = dict(RING, call_id=event)
            await self.deliver(payload=dict(call_id=event))
            await self.deliver(event, payload=dict(call_id=event))
            await self.deliver(payload=dict(call_id=event))
            self.assertFalse(self.tool_call("answer", call_id=event)["ok"])
        self.assertEqual(len(self.notices), 3)
        await self.deliver(payload=dict(call_id="expired"))
        self.api.return_value = dict(RING, call_id="expired")
        with patch.object(C.time, "time", return_value=C.time.time() + 31):
            self.assertFalse(self.tool_call("answer", call_id="expired")["ok"])
        self.assertEqual(set(self.paths()), {"/call/status"})

    async def test_revalidate_device_peer_allowlist_state_and_direction(self):
        await self.deliver()
        for change in (dict(peer_jid=SENDER + "@s.whatsapp.net"), dict(direction="outgoing"), dict(video=True),
                       dict(state="active"), dict(call_id="replacement")):
            self.api.return_value = dict(RING, **change)
            self.assertFalse(self.tool_call("answer", call_id="ring")["ok"])
        self.api.return_value = RING
        self.cfg["allowed_jids"] = []
        self.assertFalse(self.tool_call("answer", call_id="ring")["ok"])
        self.cfg.update(allowed_jids=["*"], mode="auto")
        self.assertFalse(self.tool_call("answer", call_id="ring")["ok"])
        self.assertEqual(set(self.paths()), {"/call/status"})

    async def test_auto_once_for_allowed_lid_with_signed_alias(self):
        lid = "12345678@lid"
        self.cfg.update(mode="auto", allowed_jids=[lid], instructions="Take a message.")
        ring = dict(RING, peer_jid=lid)
        self.api.side_effect = [ring, dict(ring, state="active", audio_token="grant"), END]
        await self.deliver(payload=dict(from_lid=lid))
        await self.deliver(payload=dict(from_lid=lid))
        self.assertEqual(len(self.tasks), 1)
        await asyncio.gather(*self.tasks)
        await self.finished()
        self.assertEqual(self.paths(), ["/call/status", "/call/answer", "/call/status"])
        self.assertEqual(self.bridge.call_args.args[6], self.cfg["instructions"])
        self.assertFalse(self.notices)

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

    @patch.dict(sys.modules, {"websockets.exceptions": Obj(ConnectionClosedError=ConnectionError)})
    async def test_slow_provider_keeps_only_recent_audio(self):
        ws = MagicMock(send=AsyncMock(), recv=AsyncMock(return_value="ready"))
        async def frames():
            for n in range(130):
                yield bytes([n]) * C.FRAME
            await asyncio.Event().wait()
        ws.__aiter__.side_effect = frames
        async def listen(ctx, engine, audio, out, instructions):
            self.assertEqual([audio.get_nowait()[0] for _ in range(audio.qsize())], list(range(114, 130)))
        with patch.object(C, "socket") as sock, patch.object(C, "_auth_header", return_value="test"), \
                patch.object(V, "converse", listen):
            sock.return_value.__aenter__.return_value = ws
            result = await asyncio.wait_for(C._bridge(self.ctx, BASE, SLOT, "id", "token", "gpt-live"), 2)
            self.assertEqual(result, "Voice session ended.")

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
                await V.converse(self.ctx, mode, self.audio, self.out)
            setup, upload = [json.loads(c.args[0]) for c in ws.send.await_args_list]
            if gemini:
                self.assertEqual(upload["realtimeInput"]["audio"]["data"], data)
            else:
                self.assertEqual(setup["session"]["tools"], [])
                self.assertEqual(upload["audio"], data)
            self.assertEqual(self.out.frame(), SPEECH)

    @patch.dict(sys.modules, {"websockets.exceptions": Obj(ConnectionClosedError=ConnectionError)})
    async def test_chained_bridge_ends_after_mutual_goodbye(self):
        self.session.finalize.return_value = dict(success=True, transcript="Bye")
        self.ctx.llm.acomplete.side_effect = ["Goodbye", "END"]
        self.ctx.media.stream_pcm.side_effect = lambda text, emit: emit(SPEECH, 16000)
        ws = MagicMock(send=AsyncMock(), recv=AsyncMock(return_value="ready"))
        async def frames():
            for frame in (SPEECH, SPEECH, SILENCE):
                yield frame
            await asyncio.Event().wait()
        ws.__aiter__.side_effect = frames
        with patch.object(C, "socket") as sock, patch.object(C, "_auth_header", return_value="test"):
            sock.return_value.__aenter__.return_value = ws
            result = await asyncio.wait_for(C._bridge(self.ctx, BASE, SLOT, "id", "token", "chained"), 5)
        self.assertEqual(result, "Call ended after mutual goodbye.")
        self.assertEqual([call.args[0] for call in ws.send.await_args_list].count(SPEECH), 1)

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
        self.assertEqual(self.ctx.llm.acomplete.await_args_list[0].args[0][-1]["content"], "Hi")


class Identity:
    def __init__(self, src):
        self.src = src

    def __call__(self, data):
        return data