"""Exercise the profile voice routes offline; no credentials or provider traffic."""
import asyncio
import base64
import io
import json
import shutil
import sys
import tempfile
import unittest
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.test_live_calls import C, R, SILENCE, SPEECH, V, Identity


def wav(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(pcm)
    return buf.getvalue()


class VoiceModes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = {"voice": {"silence_duration": .06, "instructions": "private profile text"},
                       "tts": {"provider": "selected"}}
        self.settings = Obj(transcription_enabled=True, transcription_provider="selected")
        self.paths = []
        self.media = Obj(settings=lambda: self.settings, transcribe=Mock(side_effect=self.transcribe),
                         synthesize=Mock(return_value=Obj(paths=("clip",))),
                         stream_pcm=Mock(side_effect=lambda text, emit: emit(SPEECH, 16000)))
        self.llm = AsyncMock(return_value=Obj(text="Hi"))
        self.ctx = Obj(media=self.media, llm=Obj(acomplete=self.llm), state=Obj(profile_home=Path.cwd()))
        self.session = Mock()
        self.session.finalize.return_value = dict(success=True, transcript="Hello")
        self.stt = Obj(streaming_available=Mock(return_value=True), Resampler=lambda src, dst: Identity(src),
                       open_streaming_session=Mock(return_value=self.session))
        self.tts = Obj(resolve_streaming_provider=Mock(return_value=True))
        self.live = Obj(resolve_voice_live_status=Mock(return_value=dict(selected="chained", mode="chained")),
                        LiveSessionRequest=lambda name, **kw: (name, kw), create_live_session=Mock())
        self.enterContext(patch.dict(sys.modules, {
            "websockets": Obj(__version__="15.0"), "hermes_constants": Obj(get_hermes_home=Path.cwd),
            "hermes_cli.config": Obj(load_config_readonly=lambda: self.config),
            "speech.voice.live_engines": self.live, "speech.voice.live_policy": Obj(voice_section=lambda: self.config["voice"]),
            "speech.transcription.streaming": self.stt, "speech.synthesis.streaming": self.tts,
        }))
        self.audio, self.out = asyncio.Queue(), C.Playout()

    def transcribe(self, path):
        self.paths.append(Path(path))
        with wave.open(path) as f:
            self.assertEqual(f.getparams()[:3], (1, 2, 16000))
            self.assertEqual(f.readframes(f.getnframes()), SPEECH + SPEECH + SILENCE)
        return Obj(text="Hello")

    def utterance(self):
        for frame in SPEECH, SPEECH, SILENCE:
            self.audio.put_nowait(frame)

    async def until(self, check):
        async with asyncio.timeout(3):
            while not check():
                await asyncio.sleep(.005)

    @asynccontextmanager
    async def talk(self, instructions=""):
        self.out = C.Playout()
        with patch.object(R, "_wav", return_value=wav(SPEECH)), patch.object(V.shutil, "which", return_value="ffmpeg"):
            task = asyncio.create_task(V.converse(self.ctx, V.resolve(self.ctx), self.audio, self.out, instructions))
            try:
                yield
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(self.out.data)

    async def test_all_four_routes_and_no_streaming_imports(self):
        for stt, tts in ((True, True), (False, True), (True, False), (False, False)):
            with self.subTest(stt=stt, tts=tts), patch.dict(sys.modules, {
                "speech.transcription.streaming": self.stt if stt else None,
                "speech.synthesis.streaming": self.tts if tts else None,
            }):
                for mock in (self.media.transcribe, self.media.stream_pcm, self.media.synthesize,
                             self.stt.open_streaming_session, self.llm):
                    mock.reset_mock()
                self.llm.side_effect = ["Hi", "KEEP"]
                async with self.talk():
                    self.utterance()
                    await self.until(lambda: self.llm.await_count == 2)
                    self.assertIsNone(self.out.goodbye_after)
                    self.assertEqual(json.loads(self.llm.await_args.args[0][-1]["content"]),
                                     {"peer": "Hello", "assistant": "Hi"})
                    self.assertEqual(self.out.summary, "Peer: Hello")
                    self.assertEqual(self.out.frame(), SPEECH)
                    self.assertEqual(self.out.frame(), SILENCE)
                    self.assertEqual(self.stt.open_streaming_session.call_count, int(stt))
                    self.assertEqual(self.media.transcribe.call_count, int(not stt))
                    self.assertEqual(self.media.stream_pcm.call_count, int(tts))
                    self.assertEqual(self.media.synthesize.call_count, int(not tts))
                    self.llm.assert_any_await([{"role": "system", "content": V._POLICY},
                                               {"role": "user", "content": "Hello"}], max_tokens=160, timeout=15)
        self.tts.resolve_streaming_provider.assert_called_with(self.config["tts"])
        self.assertTrue(all(not p.exists() for p in self.paths))

    async def test_file_turns_open_once_and_drop_peer_audio_until_drain(self):
        self.stt.streaming_available.return_value = self.tts.resolve_streaming_provider.return_value = False
        async with self.talk("Ask about Tuesday"):
            await self.until(lambda: self.out.data)
            messages = self.llm.await_args.args[0]
            self.assertIn("Ask about Tuesday", messages[0]["content"])
            self.assertIn("No tools", messages[0]["content"])
            self.assertNotIn("private profile text", str(messages))
            self.assertIn("Introduce yourself", messages[1]["content"])
            self.utterance()
            await self.until(self.audio.empty)
            self.media.transcribe.assert_not_called()
            self.assertEqual(self.out.frame(), SPEECH)
            for i in (1, 2):
                self.utterance()
                await self.until(lambda: self.llm.await_count == 1 + i * 2)
                self.assertEqual(self.out.summary.count("Hello"), i)
                self.assertEqual(self.out.frame(), SPEECH)
                self.assertEqual(self.out.frame(), SILENCE)
            self.assertEqual(self.media.transcribe.call_count, 2)

    async def test_no_replay_after_partial_stream_and_fallback_before_audio(self):
        def broken(text, emit):
            emit(SPEECH, 16000)
            raise RuntimeError("private provider error")

        self.media.stream_pcm.side_effect = broken
        with self.assertRaisesRegex(R.GowaError, "^Streaming synthesis failed$"):
            await V._speak(self.media, "Hi", self.out, 0, True)
        self.media.synthesize.assert_not_called()
        self.assertEqual(self.out.frame(), SPEECH)
        self.media.stream_pcm.side_effect = lambda text, emit: False
        self.session.finalize.return_value = {"success": False}
        async with self.talk():
            self.utterance()
            await self.until(lambda: getattr(self.out, "summary", ""))
            self.media.transcribe.assert_called_once()
            self.media.synthesize.assert_called_once_with("Hi")
            self.assertEqual(self.out.frame(), SPEECH)

    async def test_transcribe_failure_deletes_file_and_hides_details(self):
        self.stt.open_streaming_session.return_value = None
        self.media.transcribe.side_effect = RuntimeError("private transcript")
        self.utterance()
        with self.assertRaisesRegex(R.GowaError, "^Live voice session failed$"):
            await asyncio.wait_for(V.converse(self.ctx, "chained", self.audio, self.out), 2)
        self.assertFalse(Path(self.media.transcribe.call_args.args[0]).exists())
        self.llm.assert_not_called()

    def test_disabled_or_unavailable_transcription_never_opens_a_session(self):
        self.settings.transcription_enabled = False
        with self.assertRaises(R.GowaError):
            V.resolve(self.ctx)
        self.settings.transcription_enabled = True
        self.settings.transcription_provider = "none"
        with self.assertRaises(R.GowaError):
            V.resolve(self.ctx)
        self.stt.open_streaming_session.assert_not_called()

    def test_local_model_cache_miss_never_requests_download(self):
        self.stt.streaming_available.return_value = False
        self.settings.transcription_provider = "local"
        lookup = Mock(side_effect=OSError("cache miss"))
        with patch.dict(sys.modules, {"faster_whisper.utils": Obj(download_model=lookup),
                                    "speech.transcription.local": Obj(_normalize_local_model=lambda name: "base")}):
            with self.assertRaisesRegex(R.GowaError, "installed before calling"):
                V.resolve(self.ctx)
        lookup.assert_called_once_with("base", local_files_only=True)
        self.media.transcribe.assert_not_called()

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs FFmpeg for conventional TTS")
    def test_actual_reminder_decoder_and_call_clip_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "speech.wav"
            self.media.synthesize.return_value = Obj(paths=(str(path),))
            path.write_bytes(wav(SPEECH))
            self.assertEqual(V._synthesize(self.media, "Hi"), SPEECH)
            path.write_bytes(wav(SPEECH * 501))
            with self.assertRaises(R.GowaError):
                V._synthesize(self.media, "Hi")

    def test_locked_gemini_grant_refused_before_dial(self):
        self.live.resolve_voice_live_status.return_value = dict(selected="gemini-live", mode="gemini-live",
                                                             engines={"gemini-live": {"available": True}})
        # The installed Hermes request cannot replace the grant's systemInstruction and tools.
        self.live.LiveSessionRequest = lambda engine, no_search=False: (engine, no_search)
        with self.assertRaisesRegex(R.GowaError, "cannot isolate"):
            V.resolve(self.ctx)
        self.live.resolve_voice_live_status.return_value.update(selected="auto", auto_candidates=["gemini-live"])
        self.assertEqual(V.resolve(self.ctx), "chained")
        self.live.create_live_session.assert_not_called()

    async def test_native_setup_replaces_private_context_and_speaks_first(self):
        self.live.create_live_session.return_value = dict(token="test", url="wss://test", session_update={
            "session": {"tools": ["forbidden"], "instructions": "private profile text"}})
        ws = MagicMock()
        ws.recv = AsyncMock(return_value=json.dumps({"type": "session.updated"}))
        ws.send = AsyncMock()
        with patch.object(V, "socket") as connect:
            connect.return_value.__aenter__.return_value = ws
            await V.converse(self.ctx, "grok-live", self.audio, self.out, "Ask about Tuesday")
        setup, greeting = [json.loads(c.args[0]) for c in ws.send.await_args_list]
        self.assertEqual(setup["session"], {"tools": [], "instructions": V._policy("Ask about Tuesday")})
        self.assertEqual(greeting["type"], "response.create")
        self.llm.assert_not_called()

    async def test_grants_with_private_profile_instructions_never_minted(self):
        for engine in ("elevenlabs-live", "gpt-live"):
            with self.assertRaises(R.GowaError):
                await V.converse(self.ctx, engine, self.audio, self.out)
        self.live.create_live_session.assert_not_called()

    async def test_socket_goodbye_only_after_a_complete_spoken_exchange(self):
        self.config["voice"].clear()
        self.live.create_live_session.return_value = dict(token="test", model="demo", ws_url="wss://test",
            url="wss://test", session_update={"session": {}})
        data = base64.b64encode(SPEECH).decode()
        peer = dict(type="conversation.item.input_audio_transcription.completed", transcript="Chau")
        start = dict(type="response.created", response={"id": "r"})
        done = dict(type="response.done", response={"id": "r", "status": "completed"})
        speech = dict(type="input_audio_buffer.speech_started")
        for mode in ("grok-live", "elevenlabs-live", "gemini-live"):
            with self.subTest(mode=mode):
                self.out = C.Playout()
                self.llm.reset_mock()
                self.llm.return_value = "END"
                if mode == "gemini-live":
                    ready = {"setupComplete": {}}
                    def content(**kw):
                        return {"serverContent": kw}
                    blob = {"inlineData": {"data": data, "mimeType": "audio/pcm"}}
                    turn = [content(inputTranscription={"text": "Ch"}), content(inputTranscription={"text": "au"}),
                            content(modelTurn={"parts": [blob]}), content(outputTranscription={"text": "Nos "}),
                            content(outputTranscription={"text": "vemos"}), content(generationComplete=True)]
                    end, cut = content(turnComplete=True), content(interrupted=True)
                    invalid = [*turn, cut, end, *turn, content(turnComplete=True, interactionStatus="IN_PROGRESS"),
                               *turn, content(waitingForInput=True), end,
                               *turn, content(inputTranscription={"text": "Wait"}), end]
                else:
                    ready = {"type": "session.updated"}
                    prefix = "response.audio" if mode == "grok-live" else "response.output_audio"
                    audio = dict(type=prefix + ".delta", delta=data, response_id="r")
                    word = dict(type=prefix + "_transcript.delta", delta="Nos ", response_id="r")
                    turn = [peer, start, audio, word, dict(word, delta="vemos")]
                    if mode == "grok-live":
                        turn.append(dict(type=prefix + "_transcript.done", transcript="Nos vemos"))
                    end, cut = done, speech
                    invalid = [dict(peer, status="in_progress"), start, audio, word, done,
                               *turn, dict(done, response={"status": "cancelled"}), *turn, speech, done,
                               *turn, speech, peer, audio, word, done,
                               peer, start, audio, dict(word, response_id="old"), done,
                               peer, start, audio, dict(word, delta="a" * 4097), word, done,
                               peer, start, word, done, *turn, dict(done, response={"status": "completed",
                                   "output": [{"type": "function_call"}]})]

                async def events():
                    for event in [*invalid, cut, *turn]:
                        yield json.dumps(event)
                    await asyncio.sleep(0)
                    self.llm.assert_not_called()
                    self.assertIsNone(self.out.goodbye_task)
                    yield json.dumps(end)
                    await self.until(lambda: self.out.goodbye_after is not None)
                    now = self.out.goodbye_after
                    self.assertFalse(self.out.sent(self.out.frame(), now + .1))
                    self.assertTrue(self.out.sent(SILENCE, now + 2.2))
                    yield json.dumps(cut)
                    self.assertIsNone(self.out.goodbye_after)

                ws = MagicMock(send=AsyncMock(), recv=AsyncMock(return_value=json.dumps(ready)))
                ws.__aiter__.side_effect = events
                with patch.object(V, "socket") as connect:
                    connect.return_value.__aenter__.return_value = ws
                    await V.converse(self.ctx, mode, self.audio, self.out, "Call purpose")
                self.llm.assert_awaited_once()
                messages = self.llm.await_args.args[0]
                self.assertNotIn("Call purpose", str(messages))
                self.assertEqual(json.loads(messages[-1]["content"]), {"peer": "Chau", "assistant": "Nos vemos"})

    async def test_interruption_invalidates_an_inflight_goodbye(self):
        async def slow(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "END"
        self.llm.side_effect = slow
        V._consider_goodbye(self.ctx, self.out, 5, "Bye", "Bye")
        await self.until(lambda: self.llm.await_count)
        self.out.received(SPEECH, 6)
        self.out.received(SPEECH, 6.06)
        await asyncio.wait_for(self.out.goodbye_task, 1)
        self.assertIsNone(self.out.goodbye_after)

    async def test_mutual_goodbye_waits_for_playout_and_cancels_on_speech(self):
        out = self.out
        self.assertFalse(out.sent(SPEECH, 1))
        self.assertFalse(out.sent(SILENCE, 5))  # Silence alone is not a goodbye.
        self.llm.side_effect = ["KEEP", TimeoutError(), "END"]
        for _ in range(2):
            await V._check_goodbye(self.ctx, out, 6, "Thanks", "Goodbye")
            self.assertIsNone(out.goodbye_after)
        await V._check_goodbye(self.ctx, out, 7, "Nos vemos", "Cuídate")
        self.assertFalse(out.sent(SILENCE, 12))  # The greeting is not the farewell.
        self.assertFalse(out.sent(SPEECH, 13))
        self.assertFalse(out.sent(SILENCE, 15.05))
        out.push(SILENCE + SPEECH)
        self.assertFalse(out.sent(out.frame(), 15.2))
        self.assertFalse(out.sent(out.frame(), 15.26))
        self.assertFalse(out.sent(SILENCE, 17.31))
        self.assertTrue(out.sent(SILENCE, 17.33))
        out.received(SPEECH, 17.34)
        self.assertFalse(out.sent(SILENCE, 17.35))
        self.assertTrue(out.sent(SILENCE, 19.35))
        out.received(SPEECH, 20)
        out.received(SPEECH, 20.06)
        self.assertFalse(out.sent(SILENCE, 24))

    async def test_gpt_wire_isolated_delegation_and_clean_shutdown(self):
        self.config["voice"].clear()
        self.live.release_live_session = Mock()
        instructions = "Ask about Tuesday " + "🎈" * 130
        for protocol in ("live", "frameless_bidi"):
            pc = Mock(createOffer=AsyncMock(), setLocalDescription=AsyncMock(), close=AsyncMock())
            channel = pc.createDataChannel.return_value
            channel.readyState = "open"
            pc.getReceivers.return_value = [Obj(track=Obj(kind="audio", recv=asyncio.Event().wait))]
            self.live.create_live_session.return_value = dict(protocol=protocol, transport={"sdp": "reply"},
                                                              release_id=protocol)

            self.llm.reset_mock()
            self.llm.side_effect = [Obj(text="Hola, soy una IA."), "El martes.", RuntimeError("private error")]
            async def connect(desc):
                receive = channel.on.return_value.call_args.args[0]
                receive('{"type":"session.started"}')
                receive('{"type":"session.started"}')
                initial = channel.send.call_count
                await self.until(lambda: channel.send.call_count > initial)
                key = "item" if protocol == "frameless_bidi" else "delegation"
                kind = "delegation.created" if key == "item" else "session.delegation.created"
                def delegate(id, target="client"):
                    receive(json.dumps({"type": kind, key: {"id": id, "type": "delegation", "target": target}}))
                delegate("ignored", "server")
                receive(json.dumps({"type": kind}))
                delegate("first")
                for part in ("¿Qué", " día?"):
                    receive(json.dumps({"type": "input_transcript.added", "item": {"text": part}} if key == "item"
                                       else {"type": "session.input_transcript.delta", "delta": part}))
                await self.until(lambda: channel.send.call_count > initial + 1)
                delegate("first")
                delegate("second")
                await self.until(lambda: channel.send.call_count > initial + 2)
                if protocol == "frameless_bidi":
                    track = pc.addTrack.call_args.args[0]
                    parts = [bytes([i]) * 640 for i in (1, 2, 3)]
                    self.audio.put_nowait(SILENCE)
                    self.audio.put_nowait(b"".join(parts))
                    async with asyncio.timeout(.5):
                        packets = [await track.recv() for _ in range(4)]
                    self.assertEqual([p.pts for p in packets], [0, 320, 640, 960])
                    self.assertEqual([p.planes[0].update.call_args.args[0] for p in packets], parts + [bytes(640)])
                    with patch.object(self.ctx.llm, "acomplete", AsyncMock(return_value="END")) as classify:
                        for role, text in (("user", "Chau"), ("assistant", "Nos vemos")):
                            receive(json.dumps({"type": "turn.done", "turn": {"role": role, "transcript": text}}))
                        await self.until(lambda: self.out.goodbye_after is not None)
                        self.assertNotIn(instructions, str(classify.await_args))
                        self.assertEqual(self.out.summary, "Peer: Chau")
                        receive('{"type":"input_transcript.added","item":{"text":"Espera"}}')
                        self.assertIsNone(self.out.goodbye_after)
                delegate("cancel-on-close")
                if protocol == "live":
                    receive('{"type":"session.closed"}')
                else:
                    closed = next(c.args[1] for c in channel.on.call_args_list if c.args[0] == "close")
                    async def burst():
                        pc.getReceivers.return_value[0].track.recv = asyncio.Event().wait
                        closed()
                        return [Obj(planes=[pcm], samples=len(pcm) // 2)
                                for pcm in [SILENCE] * 60 + [SPEECH, SILENCE, SPEECH]]
                    pc.getReceivers.return_value[0].track.recv = burst
                    av.AudioResampler.return_value.resample.side_effect = lambda frames: frames

            pc.setRemoteDescription = connect
            rtc = Obj(AudioStreamTrack=object, RTCConfiguration=Mock(), RTCPeerConnection=lambda cfg: pc,
                      RTCSessionDescription=Mock())
            av = Obj(AudioResampler=Mock(), AudioFrame=lambda **kw: Obj(**kw, planes=[Mock()]))
            with patch.dict(sys.modules, {"aiortc": rtc, "av": av}):
                await asyncio.wait_for(V.converse(self.ctx, "gpt-live", self.audio, self.out, instructions), 2)
            *policy, greeting, answer, failure, close = [json.loads(c.args[0]) for c in channel.send.call_args_list]
            self.assertEqual(self.llm.await_count, 3)
            self.assertEqual(self.llm.await_args_list[1].args[0][-1], {"role": "user", "content": "¿Qué día?"})
            self.assertNotIn("private error", str(failure))
            if protocol == "frameless_bidi":
                self.assertEqual(self.out.data, 2 * SILENCE + SPEECH + SILENCE + SPEECH)
                chunks = [event["content"][0]["text"] for event in policy]
                self.assertTrue(all(len(text.encode()) <= 500 for text in chunks))
                self.assertEqual("".join(chunks), V._policy(instructions))
                self.assertEqual(greeting["channel"], "speakable")
                self.assertEqual(greeting["content"][0]["text"], "Hola, soy una IA.")
                self.assertEqual(answer["type"], "delegation.context.append")
                self.assertEqual(answer["delegation_item_id"], "first")
                self.assertEqual(answer["content"][0]["text"], "El martes.")
                self.assertEqual(failure["delegation_item_id"], "second")
            else:
                self.assertEqual(policy[0]["content"], V._policy(instructions))
                self.assertEqual(greeting["type"], "session.commentary.append")
                self.assertEqual(greeting["content"], "Hola, soy una IA.")
                self.assertEqual(answer["delegation_id"], "first")
                self.assertEqual(answer["content"], "El martes.")
                self.assertEqual(failure["delegation_id"], "second")
            self.assertEqual(close["type"], "session.close")
            self.live.release_live_session.assert_called_with("gpt-live", protocol)
            pc.close.assert_awaited_once()
