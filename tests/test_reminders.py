"""Exercise the one-shot job and the GOWA v10.9 call contract without placing calls."""
import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_setup import PLUGIN, FakeContext

R = importlib.import_module(PLUGIN.__name__ + ".reminders")
BASE, SLOT, TARGET, SENDER = ROUTE = ("http://127.0.0.1:3000", "bot", "15555550102", "15555550101")
OWN = {"direction": "outgoing", "call_id": "ours"}
START = dict(OWN, state="calling", media_token="media-secret", peer_jid=TARGET + "@s.whatsapp.net")
QUEUE = dict(OWN, state="calling", playing=True)
END = dict(OWN, state="ended")


class ReminderCallTests(unittest.TestCase):
    def setUp(self):
        self.rest = self.enterContext(patch.object(R, "_rest"))
        self.enterContext(patch.object(R.time, "sleep"))

    def call(self, *responses, delay=0):
        self.rest.reset_mock()
        self.rest.side_effect = [r if isinstance(r, Exception) else {"results": r} for r in responses]
        R._call(ROUTE, b"sample-audio", time.time() - delay)

    def paths(self):
        return [c.args[1].removeprefix(BASE + "/call/") for c in self.rest.call_args_list]

    def test_one_clip_waits_for_acceptance_and_drain_then_scoped_hangup(self):
        self.call(END, START, QUEUE, dict(OWN, state="calling"), dict(OWN, state="connecting", playing=True),
                  dict(OWN, state="active"), END)  # GOWA omits playing=false.
        self.assertEqual(self.paths(), ["status", "start", "media", "status", "status", "status", "hangup"])
        calls = self.rest.call_args_list
        for i, c in enumerate(calls):
            self.assertEqual(c.kwargs["headers"]["X-Device-Id"], SLOT)
            if i != 2:
                self.assertNotIn("media-secret", repr(c))
        self.assertEqual(calls[1].args[2], {"target": TARGET, "media_control": True})
        self.assertEqual(calls[2].kwargs["headers"]["X-Call-Token"], "media-secret")
        for value in (b'"call_id"\r\n\r\nours', b'"action"\r\n\r\nplay', b'filename="reminder.wav"', b'sample-audio'):
            self.assertIn(value, calls[2].args[2])
        self.assertEqual(calls[-1].args[2], {"call_id": "ours"})

    def test_busy_incoming_unknown_and_late_do_not_dial(self):
        for state, delay in [("ringing", 0), ("active", 0), (None, 0), ("idle", 121), ("idle", -10)]:
            with self.assertRaises(R.GowaError):
                self.call({"state": state}, delay=delay)
            self.assertEqual(self.paths(), ["status"])

    def test_ambiguous_start_never_redials_or_hangs_up(self):
        for reply in (R.GowaError("lost response"), dict(START, direction="incoming"), dict(START, peer_jid=SENDER), {}):
            with self.assertRaises(R.GowaError):
                self.call(END, reply)
            self.assertEqual(self.paths(), ["status", "start"])

    def test_replacement_or_remote_end_is_not_touched(self):
        for reply in (END, dict(OWN, state="ringing", direction="incoming"), dict(OWN, state="active", call_id="other")):
            with self.assertRaises(R.GowaError):
                self.call(END, START, QUEUE, reply)
            self.assertEqual(self.paths(), ["status", "start", "media", "status"])

    def test_media_error_or_timeout_cleans_up_only_our_call(self):
        with self.assertRaisesRegex(R.GowaError, "/call/media") as failure:
            self.call(END, START, R.GowaError("media-secret", 403), END)
        self.assertNotIn("media-secret", str(failure.exception))
        self.assertEqual(self.paths(), ["status", "start", "media", "hangup"])
        with patch.object(R.time, "monotonic", side_effect=[0, 181]), self.assertRaisesRegex(R.GowaError, "timed out"):
            self.call(END, START, QUEUE, END)
        self.assertEqual(self.rest.call_args.args[2], {"call_id": "ours"})

    def test_opt_in_capability_and_account_checks(self):
        settings = {"reminder_device_id": SLOT, "reminder_phone": "+" + TARGET}
        with self.assertRaises(R.GowaError):
            R._route({}.get)
        self.rest.assert_not_called()
        device = dict(id=SLOT, state="logged_in", phone_number=SENDER)
        info = dict(voice_calls=True, call_media=True)
        with patch.object(R, "_auth_header", return_value="Bearer fixture"), patch.object(R, "_api") as api:
            api.return_value = dict(info, call_media=False)
            with self.assertRaisesRegex(R.GowaError, "call_media"):
                R._route(settings.get)
            for invalid in (dict(id="other"), dict(phone_number=TARGET), dict(jid=TARGET + "@s.whatsapp.net"),
                            dict(state="disconnected")):
                api.side_effect = [info, device | invalid]
                with self.assertRaises(R.GowaError):
                    R._route(settings.get)
            api.side_effect = [info, device]
            self.assertEqual(R._route(settings.get), ROUTE)


class ReminderJobTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.due = int(time.time()) + 600
        self.script = home / f"scripts/gowa-reminders/call-{self.due}.py"
        self.at = datetime.fromtimestamp(self.due, timezone.utc).isoformat()
        self.args = dict(at=self.at, message="Exact reminder", confirm=True)
        self.ctx = SimpleNamespace(state=SimpleNamespace(profile_home=home), media=Mock(), get_config={}.get,
                                   current_cron_execution=lambda: None, webhook_delivery_platforms=lambda: None,
                                   call_tool=Mock(return_value=dict(success=True, job_id="test", next_run_at=self.at)))
        self.enterContext(patch.object(R, "__file__", str(home / "plugins/go-whatsapp/reminders.py")))
        self.route = self.enterContext(patch.object(R, "_route", return_value=ROUTE))
        self.clip = self.enterContext(patch.object(R, "_clip", return_value=b"voice"))
        config = {"plugins": {"enabled": ["go-whatsapp"], "entries": {"go-whatsapp": {"settings": {}}}}}
        self.enterContext(patch.dict(sys.modules, {
            "hermes_constants": SimpleNamespace(get_hermes_home=lambda: home),
            "hermes_cli.config": SimpleNamespace(load_config_readonly=lambda: config),
            "agent.secret_scope": SimpleNamespace(build_profile_secret_scope=Mock(), set_secret_scope=Mock()),
        }))

    def test_dispatch_preserves_fixed_schedule_only(self):
        with patch.object(R, "schedule") as schedule:
            for extra in ({}, {"action": "schedule"}):
                R.dispatch(self.ctx, self.args | extra)
                schedule.assert_called_with(self.ctx, self.args)
        with self.assertRaises(R.GowaError):
            R.dispatch(self.ctx, dict(self.args, action="schedule", recipient="Alex"))
        self.route.assert_not_called()

    def test_requires_explicit_fixed_call_in_user_conversation(self):
        for change in (dict(confirm=1), dict(phone=TARGET), dict(at="2030-01-01T14:30"), dict(message=" ")):
            with self.assertRaises(R.GowaError):
                R.schedule(self.ctx, self.args | change)
        self.ctx.current_cron_execution = lambda: {}
        with self.assertRaises(R.GowaError):
            R.schedule(self.ctx, self.args)
        self.clip.assert_not_called()
        self.ctx.call_tool.assert_not_called()

    def test_failed_tts_or_unconfirmed_schedule_leaves_no_runner_or_audio(self):
        self.clip.side_effect = R.GowaError("no TTS")
        with self.assertRaises(R.GowaError):
            R.schedule(self.ctx, self.args)
        self.ctx.call_tool.assert_not_called()
        self.clip.side_effect = None
        for reply in (dict(success=False), dict(success=True, job_id="changed", next_run_at="2020-01-01T00:00:00Z")):
            self.ctx.call_tool.return_value = reply
            with self.assertRaises(R.GowaError):
                R.schedule(self.ctx, self.args)
            self.assertFalse(list(self.script.parent.iterdir()))

    def test_private_one_shot_no_agent_and_no_replay(self):
        self.assertEqual(R.schedule(self.ctx, self.args)["job_id"], "test")
        with self.assertRaises(R.GowaError):
            R.schedule(self.ctx, self.args)
        self.clip.assert_called_once_with(self.ctx.media, self.args["message"])
        tool, job = self.ctx.call_tool.call_args.args
        self.assertEqual((tool, job["repeat"], job["no_agent"], job["deliver"]), ("cronjob_manage", 1, True, "local"))
        self.assertEqual(job["script"], "gowa-reminders/" + self.script.name)
        script = self.script.read_text()
        digest = R._digest(ROUTE, self.due, b"voice")
        self.assertIn(digest, script)
        for private in (self.args["message"], TARGET, SENDER):
            self.assertNotIn(private, script + repr(job))
        if os.name == "posix":
            self.assertEqual(self.script.with_suffix(".wav").stat().st_mode & 0o777, 0o600)
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            with patch("builtins.print"):
                R.run(self.script, digest)
            with self.assertRaises(SystemExit):
                R.run(self.script, digest)
            dial.assert_called_once_with(ROUTE, b"voice", self.due)

    def test_changed_account_cannot_retarget_a_scheduled_call(self):
        R.schedule(self.ctx, self.args)
        self.route.return_value = (BASE, SLOT, TARGET, "15555550103")
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            with self.assertRaisesRegex(SystemExit, "changed"):
                R.run(self.script, R._digest(ROUTE, self.due, b"voice"))
            dial.assert_not_called()


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = dict(reminder_operator="discord:42", reminder_device_id=SLOT, call_contacts=True)
        self.env = dict(HERMES_SESSION_PLATFORM="discord", HERMES_SESSION_ACTOR_ID="42", HERMES_SESSION_ID="session")
        self.approve = Mock(return_value="accept")
        self.session = Mock(return_value="key")
        self.enterContext(patch.dict(sys.modules, {
            "gateway.session_context": SimpleNamespace(bound_session_env=self.env.get, bound_session_key=lambda: "key"),
            "approval.context": SimpleNamespace(get_current_session_key=self.session),
            "approval.prompt": SimpleNamespace(request_elicitation_consent=self.approve),
        }))
        self.ctx = ctx = FakeContext()
        ctx.state = SimpleNamespace(profile_home=self.home, data_dir=self.home / "plugin-data/go-whatsapp")
        ctx.media = Mock()
        ctx.current_cron_execution = ctx.webhook_delivery_platforms = ctx.turn_origin = lambda: None
        ctx.in_delegated_child = ctx.fork_origin = ctx.tool_interrupted = lambda: False
        ctx.get_config = self.settings.get
        tools = {}
        ctx.register_tool = lambda **kw: tools.update({kw["name"]: kw})
        self.enterContext(patch.object(PLUGIN, "_CTX", ctx))
        PLUGIN.register(ctx)
        self.tool = tools["gowa_call_reminder"]
        self.assertEqual(len(tools), 5)
        self.enterContext(patch.object(R, "_auth_header", return_value="Bearer fixture"))
        self.enterContext(patch.object(R.time, "sleep"))
        self.clip = self.enterContext(patch.object(R, "_clip", return_value=b"one original preview"))
        self.contact = dict(full_name="Álex Lee", jid=TARGET + "@s.whatsapp.net")
        self.book = dict(data=[self.contact], pagination=dict(offset=0, total=1))
        self.calls = []
        self.results = iter([END, START, QUEUE, dict(OWN, state="active"), END])
        self.enterContext(patch.object(R, "_rest", side_effect=self.respond))
        self.prepare = dict(action="prepare", recipient="Alex", message="One test message")

    def respond(self, method, url, body, *, headers, **kwargs):
        path = url.removeprefix(BASE)
        if path == "/app/info":
            result = dict(voice_calls=True, call_media=True)
        elif path == "/devices/" + SLOT:
            result = dict(id=SLOT, state="logged_in", phone_number=SENDER)
        elif path == "/user/my/contacts/detailed":
            self.assertEqual(headers["X-Device-Id"], SLOT)
            result = self.book
        else:
            self.calls.append((path, body))
            result = next(self.results)
        return {"results": result}

    def invoke(self, **args):
        return json.loads(self.tool["handler"](args))

    def test_registered_schema_preview_and_single_use_playback(self):
        params = self.tool["schema"]["parameters"]
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(params["properties"]["action"]["enum"], ["prepare", "call", "schedule"])
        self.assertEqual(set(params["properties"]), {"action", "recipient", "voice", "message", "at", "confirm", "draft_id"})
        draft = self.invoke(**self.prepare)["data"]
        preview = Path(draft["audio_path"])
        self.assertEqual(preview.read_bytes(), self.clip.return_value)
        self.assertNotIn(TARGET, preview.with_suffix(".json").read_text())
        self.assertFalse(self.calls or self.approve.called)
        args = dict(action="call", draft_id=draft["draft_id"])
        self.assertEqual(self.invoke(**args)["data"]["status"], "playback_finished")
        self.assertFalse(self.invoke(**args)["ok"])
        self.clip.assert_called_once_with(self.ctx.media, self.prepare["message"])
        self.approve.assert_called_once()
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start", "/call/media", "/call/status", "/call/hangup"])
        self.assertIn(self.clip.return_value, self.calls[2][1])
        self.assertFalse(preview.exists())

    def test_refuse_untrusted_names_partial_book_ambiguous_or_pinned_peer(self):
        for bad in (TARGET, "Alex\nLee", "", None):
            self.assertFalse(self.invoke(**dict(self.prepare, recipient=bad))["ok"])
        for update in (dict(call_contacts=False), dict(reminder_phone=SENDER)):
            with patch.dict(self.settings, update):
                self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.book["pagination"]["total"] = 2
        self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.book["data"].append(dict(full_name="Alex", jid=SENDER + "@s.whatsapp.net"))
        self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.contact["jid"] = TARGET + "@lid"
        self.assertFalse(self.invoke(**dict(self.prepare, recipient="Alex Lee"))["ok"])
        self.clip.assert_not_called()
        self.assertFalse(self.calls)

    def test_scope_expiry_tamper_and_incompatible_fields(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        for change in (dict(voice="hermes"), dict(confirm=True), dict(recipient="Bob"), dict(draft_id="../x")):
            self.assertFalse(self.invoke(**args | change)["ok"])
        self.session.return_value = "wrong-approver-session"
        self.assertFalse(self.invoke(**args)["ok"])
        self.session.return_value = "key"
        for key in ("HERMES_SESSION_ACTOR_ID", "HERMES_SESSION_ID"):
            with patch.dict(self.env, {key: "other"}):
                self.assertFalse(self.invoke(**args)["ok"])
        with patch.object(R.time, "time", return_value=draft["expires_at"]):
            self.assertFalse(self.invoke(**args)["ok"])
        Path(draft["audio_path"]).write_bytes(b"replacement")
        self.assertFalse(self.invoke(**args)["ok"])
        self.assertFalse(self.calls or self.approve.called)

    def test_decline_busy_or_changed_destination(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        with R._busy:
            self.assertFalse(self.invoke(**args)["ok"])
        self.approve.assert_not_called()
        self.approve.return_value = "decline"
        self.assertFalse(self.invoke(**args)["ok"])
        self.approve.return_value = "accept"
        self.contact["jid"] = "15555550103@s.whatsapp.net"
        self.assertFalse(self.invoke(**args)["ok"])
        self.assertFalse(self.calls)

    def test_busy_or_expired_approval_keeps_preview_but_requires_new_consent(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        self.results = iter([dict(state="ringing"), END, END, START, QUEUE, dict(OWN, state="active"), END])
        self.assertIn("busy", self.invoke(**args)["error"])
        with patch.object(R.time, "monotonic", side_effect=[0, 59, 61]):
            self.assertIn("expired", self.invoke(**args)["error"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/status"])
        self.assertTrue(self.invoke(**args)["ok"])
        self.assertEqual(self.approve.call_count, 3)
        self.clip.assert_called_once()

    def test_lost_start_does_not_allow_second_dial(self):
        self.settings.update(reminder_phone=TARGET, call_contacts=False)
        draft = self.invoke(action="prepare", message="Test")["data"]
        self.results = iter([END, {}])
        for _ in range(2):
            self.assertFalse(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start"])
        self.approve.assert_called_once()

    def test_alias_is_operator_selected_never_a_path_or_silent_fallback(self):
        self.settings.update(reminder_voice="demo")
        for voice in ("../demo", "other", "demo", None):
            self.assertFalse(self.invoke(**self.prepare, voice=voice)["ok"])
        self.clip.assert_not_called()
        script = self.home / "data/demo/speak.py"
        script.parent.mkdir(parents=True)
        script.write_text("import sys, pathlib\npathlib.Path(sys.argv[2]).write_bytes(sys.stdin.buffer.read())\n")
        with patch.object(R, "_wav", side_effect=lambda path: path.read_bytes()):
            draft = self.invoke(**self.prepare, voice="demo")["data"]
        self.assertEqual(Path(draft["audio_path"]).read_bytes(), self.prepare["message"].encode())
        self.assertFalse(self.calls)
