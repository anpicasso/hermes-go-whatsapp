"""Exercise the one-shot job and the GOWA v10.9 call contract without placing calls."""
import importlib
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_setup import PLUGIN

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
