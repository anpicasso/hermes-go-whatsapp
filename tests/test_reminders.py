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

    def test_only_reject_post_accepts_success_without_results(self):
        for reply in ({"code": "SUCCESS"}, {"code": "SUCCESS", "results": None}):
            self.rest.return_value = reply
            self.assertEqual(R._api(BASE, "/call/reject", {"call_id": "ours"}, slot=SLOT), {})
            for path, body in (("/call/reject", None), ("/call/start", {}), ("/call/hangup", {})):
                with self.assertRaises(R.GowaError):
                    R._api(BASE, path, body)
        for reply in ({}, {"code": "ERROR"}, {"code": "ERROR", "results": {}}, {"code": "SUCCESS", "results": []}):
            self.rest.return_value = reply
            with self.assertRaises(R.GowaError):
                R._api(BASE, "/call/reject", {})

    def test_live_device_requires_a_verified_sender_but_not_an_outbound_peer(self):
        get = {"live_device_id": SLOT}.get
        with patch.object(R, "_auth_header", return_value="Bearer fixture"):
            self.rest.side_effect = [{"results": dict(voice_calls=True)},
                                     {"results": dict(id=SLOT, state="logged_in", phone_number=SENDER)}]
            self.assertEqual(R._device(get, live=True), (BASE, SLOT, SENDER))
            with self.assertRaises(R.GowaError):
                R._route(get, live=True)


def direct_context(home):
    ctx = FakeContext()
    ctx.state = SimpleNamespace(profile_home=home, data_dir=home / "plugin-data/go-whatsapp")
    ctx.current_cron_execution = ctx.webhook_delivery_platforms = ctx.turn_origin = lambda: None
    ctx.in_delegated_child = ctx.fork_origin = ctx.tool_interrupted = lambda: False
    ctx.session_key = Mock(return_value="")
    ctx.session_id = Mock(return_value="session")
    ctx.session_surface = Mock(return_value="")
    ctx.media, ctx.call_tool, ctx.get_config = Mock(), Mock(), {}.get
    return ctx


class ReminderJobTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.due = int(time.time()) + 600
        self.lock = home / f"scripts/gowa-reminders/call-{self.due}.lock"
        self.at = datetime.fromtimestamp(self.due, timezone.utc).isoformat()
        self.args = dict(at=self.at, message="Exact reminder", action="schedule")
        self.ctx = direct_context(home)
        self.job_id = "abcdef123456"
        self.job = dict(job_id=self.job_id, name=f"WhatsApp reminder call to •••{TARGET[-4:]}",
                        script=f"gowa-reminders/call-{self.due}.py", no_agent=True, repeat="once", deliver="local",
                        next_run_at=self.at, state="scheduled", enabled=True)
        self.set_script(self.job["script"])
        self.created = dict(success=True, job_id=self.job_id, next_run_at=self.at, job=self.job)
        self.removed = dict(success=True, removed_job={"id": self.job_id, "name": self.job["name"]})
        self.cron = self.ctx.call_tool
        self.cron.side_effect = self.create
        self.cron.return_value = self.created
        self.enterContext(patch.object(R, "__file__", str(home / "plugins/go-whatsapp/reminders.py")))
        self.real_route = R._route
        self.route = self.enterContext(patch.object(R, "_route", return_value=ROUTE))
        self.clip = self.enterContext(patch.object(R, "_clip", return_value=b"voice"))
        self.plugins = {"enabled": ["go-whatsapp"], "entries": {"go-whatsapp": {"settings": {}}}}
        self.enterContext(patch.dict(sys.modules, {
            "hermes_constants": SimpleNamespace(get_hermes_home=lambda: home),
            "hermes_cli.config": SimpleNamespace(load_config_readonly=lambda: {"plugins": self.plugins}),
            "agent.secret_scope": SimpleNamespace(build_profile_secret_scope=Mock(), set_secret_scope=Mock()),
        }))

    def set_script(self, path):
        self.job["script"] = path
        self.script = self.ctx.state.profile_home / "scripts" / path
        self.wav = self.script.with_suffix(".wav")
        self.ticket = self.script.with_suffix(".json")

    def create(self, tool, args):
        if args["action"] == "list":
            return self.listed()
        self.set_script(args["script"])
        self.cron.side_effect = None
        return self.cron.return_value

    def start(self, **kwargs):
        return R.dispatch(self.ctx, self.args | kwargs)

    def digest(self):
        return self.script.read_text().split('run(script, "')[1].split('"')[0]

    @staticmethod
    def listed(*jobs):
        return dict(success=True, count=len(jobs), jobs=list(jobs), warning="unrelated private text")

    def cancel(self, job_id=None):
        return R.dispatch(self.ctx, dict(action="cancel", job_id=job_id or self.job_id))

    def test_explicit_schedule_only_valid_inputs_in_user_conversation(self):
        for change in (dict(action=None), dict(confirm=True), dict(approved=True), dict(recipient="Alex"),
                       dict(phone=TARGET), dict(contact=None), dict(at="2030-01-01T14:30"), dict(message=" "),
                       dict(at="2000-01-01T14:30Z"), dict(at="2050-01-01T14:30:00.5Z"),
                       dict(at="2050-01-01T14:30:00+01:00:00.5"), dict(at="2050-01-01x14:30Z")):
            with self.subTest(change=change), self.assertRaises(R.GowaError):
                self.start(**change)
        self.ctx.current_cron_execution = lambda: {}
        for args in (self.args, dict(action="list"), dict(action="cancel", job_id=self.job_id)):
            with self.assertRaises(R.GowaError):
                R.dispatch(self.ctx, args)
        self.route.assert_not_called()
        self.clip.assert_not_called()
        self.cron.assert_not_called()

    def test_failed_tts_or_unconfirmed_schedule_leaves_no_runner_or_audio(self):
        self.clip.side_effect = R.GowaError("no TTS")
        with self.assertRaisesRegex(R.GowaError, "no TTS"):
            self.start()
        self.cron.assert_called_once_with("cronjob_manage", {"action": "list", "include_disabled": True})
        self.assertFalse(list(self.lock.parent.iterdir()))
        self.clip.side_effect = None
        nonce = "a" * 24
        self.enterContext(patch.object(R.secrets, "token_hex", return_value=nonce))
        self.set_script(f"gowa-reminders/call-{self.due}-{nonce}.py")
        for update in (dict(success=1), dict(error="private"), dict(job_id="changed"), dict(job_id="123456789abc"),
                       dict(next_run_at="2020-01-01T00:00:00Z"), dict(job=None), dict(deliver="origin"),
                       dict(job_saved=False), dict(scheduler_registered=False), dict(job=dict(self.job, no_agent=False)),
                       dict(job=dict(self.job, script="unrelated.py")), dict(job=dict(self.job, repeat="forever"))):
            self.cron.side_effect = self.create
            self.cron.return_value = self.created | update
            with self.subTest(update=update), self.assertRaisesRegex(R.GowaError, "Do not retry") as failure:
                self.start()
            self.assertNotIn("private", str(failure.exception))
            self.assertTrue(self.lock.exists())
            for path in self.lock.parent.iterdir():
                self.assertIn(path.suffix, (".lock", ".disarmed"))
                path.unlink()

    def test_interrupted_after_create_leaves_only_a_verified_cancellation_receipt(self):
        with patch.object(self.ctx, "tool_interrupted", side_effect=[False, False, False, True]), \
                self.assertRaisesRegex(R.GowaError, self.job_id):
            self.start(contact="Alex Lee")
        self.assertEqual([call.args[1]["action"] for call in self.cron.call_args_list], ["list", "create"])
        receipt = self.script.with_suffix(".disarmed")
        self.assertEqual(set(self.lock.parent.iterdir()), {self.lock, receipt})
        self.assertNotIn("Alex Lee", receipt.read_text())
        with self.assertRaisesRegex(R.GowaError, "reserved"):
            self.start()
        self.clip.assert_called_once()
        clone = dict(self.job, job_id="111111111111")
        self.cron.return_value = self.listed(clone, self.job)
        self.assertEqual(R.dispatch(self.ctx, {"action": "list"}), {
            "count": 1, "jobs": [{"job_id": self.job_id, "at": self.at, "last4": TARGET[-4:], "status": "disarmed"}]})
        with self.assertRaises(R.GowaError):
            self.cancel(clone["job_id"])
        self.cron.side_effect = [self.listed(self.job), self.removed]
        self.assertEqual(self.cancel(), {"status": "cancelled", "job_id": self.job_id})
        self.assertFalse(list(self.script.parent.iterdir()))

    def test_scheduler_registration_failure_pins_the_saved_id_without_arming(self):
        self.cron.return_value = dict(success=False, job_saved=True, job_id=self.job_id, error="private",
                                      scheduler_registered=False, retry_create=False)
        with self.assertRaisesRegex(R.GowaError, self.job_id) as failure:
            self.start()
        self.assertNotIn("private", str(failure.exception))
        self.assertFalse(self.wav.exists() or self.script.exists())
        self.cron.return_value = self.listed(dict(self.job, no_agent=False))
        with self.assertRaises(R.GowaError):
            self.cancel()
        self.cron.return_value = self.listed(self.job)
        self.assertEqual(R.dispatch(self.ctx, {"action": "list"})["jobs"][0]["status"], "disarmed")
        self.script.with_suffix(".disarmed").write_bytes(b"changed")
        with self.assertRaises(R.GowaError):
            self.cancel()
        self.assertNotIn("remove", repr(self.cron.call_args_list))

    def test_interruption_at_publication_does_not_leave_a_callable_clip(self):
        link = os.link

        def interrupted(source, target):
            link(source, target)
            raise KeyboardInterrupt

        with patch.object(R.os, "link", side_effect=interrupted), self.assertRaisesRegex(R.GowaError, "Do not retry"):
            self.start()
        self.assertEqual(set(self.lock.parent.iterdir()), {self.lock, self.script.with_suffix(".disarmed")})

    def test_lost_create_reply_never_adopts_or_duplicates_a_job_by_script(self):
        self.cron.side_effect = [self.listed(), TimeoutError("private")]
        with self.assertRaisesRegex(R.GowaError, "check Hermes cron") as failure:
            self.start()
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(list(self.lock.parent.iterdir()), [self.lock])
        self.set_script(self.cron.call_args.args[1]["script"])
        self.cron.side_effect = None
        self.cron.return_value = self.listed(self.job)
        with self.assertRaisesRegex(R.GowaError, "reserved"):
            self.start()
        with self.assertRaises(R.GowaError):
            self.cancel()
        self.assertEqual(R.dispatch(self.ctx, {"action": "list"})["jobs"], [])
        self.assertEqual([c.args[1]["action"] for c in self.cron.call_args_list], ["list", "create", "list", "list"])

    def test_existing_legacy_cron_without_files_already_reserves_the_instant(self):
        self.cron.side_effect = None
        self.cron.return_value = self.listed(self.job)
        with self.assertRaisesRegex(R.GowaError, "reserved"):
            self.start()
        self.cron.assert_called_once_with("cronjob_manage", {"action": "list", "include_disabled": True})
        self.clip.assert_not_called()
        self.assertFalse(list(self.lock.parent.iterdir()))

    def test_cancel_then_rebook_never_reuses_an_old_launcher_or_digest(self):
        self.start()
        old, digest = self.script, self.digest()
        self.cron.side_effect = [self.listed(self.job), self.removed]
        self.cancel()
        self.job["job_id"] = self.created["job_id"] = "111111111111"
        self.cron.side_effect = self.create
        self.start()
        self.assertNotEqual(self.script, old)
        self.assertNotEqual(self.digest(), digest)
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            for path in (old, self.script):
                with self.assertRaises(SystemExit):
                    R.run(path, digest)
            dial.assert_not_called()
            self.assertTrue(self.wav.exists() and self.ticket.exists())

    def test_private_one_shot_no_agent_and_no_replay(self):
        self.assertEqual(self.start()["job_id"], self.job_id)
        with self.assertRaises(R.GowaError):
            self.start()
        self.clip.assert_called_once_with(self.ctx.media, self.args["message"])
        tool, job = self.cron.call_args.args
        self.assertEqual((tool, job["repeat"], job["no_agent"], job["deliver"]), ("cronjob_manage", 1, True, "local"))
        self.assertEqual(job["script"], self.job["script"])
        digest = self.digest()
        self.assertEqual(self.script.read_text(), R._RUNNER.format(digest=digest))
        for private in (self.args["message"], TARGET, SENDER):
            self.assertNotIn(private, self.script.read_text() + self.ticket.read_text() + repr(job))
        if os.name == "posix":
            for path in (self.wav, self.script, self.ticket, self.lock):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            with patch("builtins.print"):
                R.run(self.script, digest)
            with self.assertRaises(SystemExit):
                R.run(self.script, digest)
            dial.assert_called_once_with(ROUTE, b"voice", self.due)
            self.assertFalse(self.ticket.exists())

    def test_scheduled_contact_and_alias_are_prerendered_then_peer_is_rechecked(self):
        with patch.object(R, "_render", return_value=b"local voice") as render:
            self.start(contact="Alex Lee", voice="demo")
            render.assert_called_once_with(self.ctx, self.args["message"], "demo", self.script.parent)
        self.assertEqual(self.wav.read_bytes(), b"local voice")
        self.assertNotIn("Alex Lee", repr(self.cron.call_args) + self.script.read_text())
        self.route.return_value = (BASE, SLOT, "15555550103", SENDER)
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            with self.assertRaisesRegex(SystemExit, "changed"):
                R.run(self.script, self.digest())
            self.assertEqual(self.route.call_args.kwargs, {"recipient": "Alex Lee"})
            dial.assert_not_called()
        self.clip.assert_not_called()

    def test_changed_account_cannot_retarget_a_scheduled_call(self):
        self.start()
        self.route.return_value = (BASE, SLOT, TARGET, "15555550103")
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due):
            with self.assertRaisesRegex(SystemExit, "changed"):
                R.run(self.script, self.digest())
            dial.assert_not_called()
            self.assertTrue(self.wav.exists() and self.ticket.exists())

    def test_worker_matches_sdk_key_precedence_before_consuming_the_clip(self):
        self.start()
        self.route.side_effect = self.real_route
        self.plugins["go-whatsapp"] = dict(reminder_phone=SENDER, reminder_device_id=SLOT, call_contacts=True)
        entry = self.plugins["entries"]["go-whatsapp"]
        entry["config"] = dict(reminder_phone=TARGET, call_contacts=False)
        with patch.object(R, "_device", return_value=(BASE, SLOT, SENDER)), patch.object(R, "_call") as dial, \
                patch.object(R.time, "time", return_value=self.due), patch("builtins.print"):
            for value in (None, "", SENDER):
                entry["settings"] = dict(reminder_phone=value)
                with self.assertRaises(SystemExit):
                    R.run(self.script, self.digest())
                self.assertTrue(self.wav.exists() and self.ticket.exists())
            entry["settings"] = {}
            with patch.dict(self.plugins, disabled=["go-whatsapp"]), self.assertRaisesRegex(SystemExit, "disabled"):
                R.run(self.script, self.digest())
            dial.assert_not_called()
            R.run(self.script, self.digest())
            get = self.route.call_args.args[0]
            self.assertEqual(get("reminder_device_id"), SLOT)
            self.assertIs(get("call_contacts"), False)
            dial.assert_called_once_with(ROUTE, b"voice", self.due)

    def test_flat_config_without_entries_and_lost_start_never_redials(self):
        self.start()
        self.plugins.pop("entries")
        self.plugins["go-whatsapp"] = dict(reminder_phone=TARGET, reminder_device_id=SLOT)
        self.route.side_effect = self.real_route
        with patch.object(R, "_device", return_value=(BASE, SLOT, SENDER)), patch.object(R.time, "time", return_value=self.due), \
                patch.object(R, "_rest", side_effect=[{"results": END}, R.GowaError("lost")]) as rest:
            for _ in range(2):
                with self.assertRaisesRegex(SystemExit, "do not redial"):
                    R.run(self.script, self.digest())
            self.assertEqual([c.args[1] for c in rest.call_args_list], [BASE + "/call/status", BASE + "/call/start"])
            self.assertFalse(self.wav.exists() or self.ticket.exists())

    def test_list_cancel_and_run_share_the_inclusive_late_window(self):
        self.start()
        self.cron.return_value = self.listed(self.job)
        self.route.reset_mock()
        with patch.object(R.time, "time", return_value=self.due + 120):
            self.assertEqual(R.dispatch(self.ctx, {"action": "list"})["count"], 1)
        with patch.object(R.time, "time", return_value=self.due + 120.01):
            self.assertEqual(R.dispatch(self.ctx, {"action": "list"}), {"count": 0, "jobs": []})
            with self.assertRaises(R.GowaError):
                self.cancel()
            with self.assertRaisesRegex(SystemExit, "window"):
                R.run(self.script, self.digest())
        self.route.assert_not_called()
        self.assertNotIn("remove", repr(self.cron.call_args_list))

    def test_cancellation_wins_while_worker_rechecks_the_route(self):
        self.start()
        self.cron.side_effect = [self.listed(self.job), self.removed]

        def cancel_during_lookup(*args, **kwargs):
            self.cancel()
            return ROUTE

        self.route.side_effect = cancel_during_lookup
        with patch.object(R.time, "time", return_value=self.due), patch.object(R, "_call") as dial:
            with self.assertRaises(SystemExit):
                R.run(self.script, self.digest())
            dial.assert_not_called()
        self.assertFalse(list(self.lock.parent.iterdir()))

    def test_legacy_fixed_script_runs_but_has_no_verifiable_management_receipt(self):
        self.script.parent.mkdir(parents=True)
        digest = R._digest(ROUTE, self.due, b"old audio")
        self.script.write_text(R._RUNNER.format(digest=digest))
        self.wav.write_bytes(b"old audio")
        self.cron.side_effect = None
        self.cron.return_value = self.listed(self.job)
        with self.assertRaises(R.GowaError):
            self.cancel()
        self.assertEqual(self.cron.call_count, 1)
        with patch.object(R, "_call") as dial, patch.object(R.time, "time", return_value=self.due), patch("builtins.print"):
            R.run(self.script, digest)
            dial.assert_called_once_with(ROUTE, b"old audio", self.due)

    def test_list_and_cancel_only_the_exact_receipted_job(self):
        self.start()
        clone = dict(self.job, job_id="111111111111")
        other = dict(job_id="222222222222", name="unrelated", script="x.py", prompt_preview="private")
        self.cron.return_value = self.listed(clone, other, dict(self.job, last_error="private"))
        self.assertEqual(R.dispatch(self.ctx, {"action": "list"}), {
            "count": 1, "jobs": [{"job_id": self.job_id, "at": self.at, "last4": TARGET[-4:]}]})
        for job_id in (clone["job_id"], other["job_id"], "333333333333", "../x", "unrelated"):
            with self.assertRaisesRegex(R.GowaError, "^(?!.*private)"):
                self.cancel(job_id)
        self.assertTrue(self.wav.exists())
        self.assertNotIn("remove", repr(self.cron.call_args_list))
        digest = self.digest()

        def respond(tool, args):
            if args["action"] == "list":
                return self.listed(other, self.job)
            self.assertEqual((tool, args), ("cronjob_manage", {"action": "remove", "job_id": self.job_id}))
            self.assertFalse(self.wav.exists())
            with patch.object(R.time, "time", return_value=self.due), self.assertRaises(SystemExit):
                R.run(self.script, digest)
            return dict(success=True, removed_job={"id": self.job_id, "name": self.job["name"]}, message="private")

        self.cron.side_effect = respond
        self.assertEqual(self.cancel(), {"status": "cancelled", "job_id": self.job_id})
        self.assertFalse(list(self.script.parent.iterdir()))

    def test_cancellation_refuses_tamper_ambiguous_ids_and_malformed_cron_replies(self):
        self.start()
        self.cron.reset_mock()
        for reply in (None, {"error": "private"}, dict(self.listed(self.job), count=2), self.listed(None),
                      self.listed(self.job, self.job), self.listed(self.job, {"name": self.job_id.upper()}),
                      self.listed(dict(self.job, no_agent=False)), self.listed(dict(self.job, deliver="origin")),
                      self.listed(dict(self.job, script="gowa-reminders/../other.py")),
                      self.listed(dict(self.job, next_run_at="2020-01-01T00:00:00Z"))):
            self.cron.return_value = reply
            with self.subTest(reply=reply), self.assertRaises(R.GowaError):
                self.cancel()
        self.cron.return_value = self.listed(self.job)
        for path in (self.ticket, self.script, self.wav, self.lock):
            content = path.read_bytes()
            path.write_bytes(b"changed")
            with self.assertRaises(R.GowaError):
                self.cancel()
            self.assertEqual(R.dispatch(self.ctx, {"action": "list"})["jobs"], [])
            path.write_bytes(content)
        self.wav.unlink()  # Another worker won the claim.
        with self.assertRaises(R.GowaError):
            self.cancel()
        self.assertNotIn("remove", repr(self.cron.call_args_list))

    def test_unconfirmed_remove_never_rearms_or_exposes_cron_data(self):
        self.start()
        self.cron.side_effect = [self.listed(self.job), dict(success=True, removed_job={"id": "unrelated"}, error_detail="private")]
        with self.assertRaisesRegex(R.GowaError, "disarmed") as error:
            self.cancel()
        self.assertNotIn("private", str(error.exception))
        self.assertFalse(self.wav.exists())
        self.cron.side_effect = None
        self.cron.return_value = self.listed(self.job)
        self.assertEqual(R.dispatch(self.ctx, {"action": "list"})["jobs"][0]["status"], "disarmed")
        with self.assertRaisesRegex(R.GowaError, "reserved"):
            self.start()


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = dict(reminder_device_id=SLOT, call_contacts=True)
        self.ctx = ctx = direct_context(self.home)
        ctx.session_surface.return_value = "discord"
        ctx.session_key.return_value = "key"
        ctx.get_config = self.settings.get
        tools = {}
        ctx.register_tool = lambda **kw: tools.update({kw["name"]: kw})
        self.enterContext(patch.object(PLUGIN, "_CTX", ctx))
        PLUGIN.register(ctx)
        self.tool = tools["gowa_call_reminder"]
        self.enterContext(patch.object(R, "_auth_header", return_value="Bearer fixture"))
        self.enterContext(patch.object(R.time, "sleep"))
        self.clip = self.enterContext(patch.object(R, "_clip", return_value=b"one original preview"))
        self.contact = dict(full_name="Álex Lee", jid=TARGET + "@s.whatsapp.net")
        self.book = dict(data=[self.contact], pagination=dict(offset=0, total=1))
        self.calls = []
        self.results = iter([END, START, QUEUE, dict(OWN, state="active"), END])
        self.enterContext(patch.object(R, "_rest", side_effect=self.respond))
        self.prepare = dict(action="prepare", contact="Alex", message="One test message")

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
        self.assertEqual(params["required"], ["action"])
        self.assertEqual(params["properties"]["action"]["enum"], ["prepare", "call", "schedule", "list", "cancel"])
        self.assertEqual(set(params["properties"]), {"action", "contact", "voice", "message", "at", "job_id", "draft_id"})
        draft = self.invoke(**self.prepare)["data"]
        self.assertEqual(set(draft), {"audio_path", "draft_id"})
        preview = Path(draft["audio_path"])
        self.assertEqual(preview.read_bytes(), self.clip.return_value)
        self.assertNotIn(TARGET, preview.with_suffix(".json").read_text())
        self.assertFalse(self.calls)
        self.ctx.call_tool.assert_not_called()
        args = dict(action="call", draft_id=draft["draft_id"])
        self.assertEqual(self.invoke(**args)["data"]["status"], "playback_finished")
        self.assertFalse(self.invoke(**args)["ok"])
        self.clip.assert_called_once_with(self.ctx.media, self.prepare["message"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start", "/call/media", "/call/status", "/call/hangup"])
        self.assertIn(self.clip.return_value, self.calls[2][1])
        self.assertFalse(preview.exists())

    def test_immediate_call_does_not_publish_a_draft_or_require_a_second_turn(self):
        result = self.invoke(action="call", message="Speak now", contact="Alex Lee", voice="hermes")
        self.assertEqual(result, {"ok": True, "data": {"status": "playback_finished"}})
        self.clip.assert_called_once_with(self.ctx.media, "Speak now")
        self.ctx.call_tool.assert_not_called()
        self.assertFalse(list(self.ctx.state.data_dir.rglob("*.wav")))
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start", "/call/media", "/call/status", "/call/hangup"])
        self.assertIn(self.clip.return_value, self.calls[2][1])

    def test_no_platform_route_or_user_needed_for_cli_with_bound_session_id(self):
        del self.ctx.session_key, self.ctx.session_id, self.ctx.session_surface
        env = {"HERMES_SESSION_ID": "cli-session"}
        session = SimpleNamespace(bound_session_env=env.get, bound_session_key=lambda: "")
        with patch.dict(sys.modules, {"gateway.session_context": session}):
            draft = self.invoke(**self.prepare)["data"]
            with patch.dict(env, {"HERMES_SESSION_ID": "other"}):
                self.assertFalse(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])
            self.assertTrue(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])

    def test_sdk_identity_and_classic_cli_worker_key(self):
        del self.ctx.session_key, self.ctx.session_id
        self.ctx.session_surface.return_value = "cli"
        self.ctx.in_delegated_child = Mock(return_value=False)
        self.ctx.sessions = SimpleNamespace(identity=lambda: {"platform": "", "key": ""}, kanban_task=lambda: None)
        worker = Mock(return_value="worker-session")
        with patch.dict(sys.modules, {
            "gateway.session_context": SimpleNamespace(bound_session_env=lambda key: ""),
            "approval.context": SimpleNamespace(get_current_session_key=worker),
        }):
            draft = self.invoke(**self.prepare)["data"]
            self.ctx.in_delegated_child.assert_called_with(include_subprocesses=True)
            worker.return_value = "default"
            self.assertFalse(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])
            worker.return_value = "worker-session"
            self.assertTrue(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])

    def test_indirect_missing_and_spoofed_contexts_are_refused(self):
        for field, value in (("session_surface", "cron"), ("session_surface", "webhook"), ("session_id", ""),
                             ("current_cron_execution", {}), ("webhook_delivery_platforms", ()),
                             ("turn_origin", "process_notification"), ("in_delegated_child", True),
                             ("fork_origin", "plugin_fork:test"), ("tool_interrupted", True)):
            with self.subTest(field=field), patch.object(self.ctx, field, return_value=value):
                self.assertFalse(self.invoke(**self.prepare)["ok"])
                self.assertFalse(self.invoke(action="call", message="Speak", contact="Alex")["ok"])
        for extra in (dict(session_id="x"), dict(user_id="x"), dict(confirm=True), dict(approved=True),
                      dict(recipient="Bob"), dict(message="x\n"), dict(phone=TARGET), dict(at="now"), dict(draft_id="1"*32)):
            self.assertFalse(self.invoke(**self.prepare | extra)["ok"])
        self.clip.assert_not_called()
        self.assertFalse(self.calls)

    def test_direct_call_refuses_changed_route_or_session_after_rendering(self):
        def change(*args):
            self.contact["jid"] = "15555550103@s.whatsapp.net"
            return b"clip"

        self.clip.side_effect = change
        self.assertFalse(self.invoke(action="call", contact="Alex", message="Speak")["ok"])
        self.assertFalse(self.calls)
        self.clip.side_effect = None
        self.ctx.session_id.side_effect = ["session", "other"]
        self.assertFalse(self.invoke(action="call", contact="Alex", message="Speak")["ok"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status"])

    def test_refuse_untrusted_names_partial_book_ambiguous_or_pinned_peer(self):
        for bad in (TARGET, "Alex\nLee", "", None):
            self.assertFalse(self.invoke(**dict(self.prepare, contact=bad))["ok"])
        for update in (dict(call_contacts=False), dict(reminder_phone=SENDER)):
            with patch.dict(self.settings, update):
                self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.book["pagination"]["total"] = 2
        self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.book["data"].append(dict(full_name="Alex", jid=SENDER + "@s.whatsapp.net"))
        self.assertFalse(self.invoke(**self.prepare)["ok"])
        self.contact["jid"] = TARGET + "@lid"
        self.assertFalse(self.invoke(**dict(self.prepare, contact="Alex Lee"))["ok"])
        self.clip.assert_not_called()
        self.assertFalse(self.calls)

    def test_decomposed_contact_accents_match_but_do_not_bypass_ambiguity(self):
        self.assertEqual(R._contact(BASE, SLOT, "A\u0301lex Lee"), TARGET)
        self.contact["full_name"] = "A\u0301lex Lee"
        self.assertEqual(R._contact(BASE, SLOT, "Álex"), TARGET)
        self.book["data"].append(dict(full_name="Alex Lee", jid=SENDER + "@s.whatsapp.net"))
        self.book["pagination"]["total"] = 2
        with self.assertRaisesRegex(R.GowaError, "unique"):
            R._contact(BASE, SLOT, "A\u0301lex Lee")

    def test_scope_expiry_tamper_and_incompatible_fields(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        for change in (dict(voice="hermes"), dict(confirm=True), dict(contact="Bob"), dict(message="replacement"),
                       dict(draft_id="../x"), dict(draft_id=1), dict(at="now")):
            self.assertFalse(self.invoke(**args | change)["ok"])
        for field in ("session_surface", "session_key", "session_id"):
            with patch.object(self.ctx, field, return_value="other"):
                self.assertFalse(self.invoke(**args)["ok"])
        with patch.object(self.ctx.state, "profile_home", self.home.parent):
            self.assertFalse(self.invoke(**args)["ok"])
        with patch.object(R.time, "time", return_value=time.time() + R._DRAFT_TTL + 1):
            self.assertFalse(self.invoke(**args)["ok"])
        Path(draft["audio_path"]).write_bytes(b"replacement")
        self.assertFalse(self.invoke(**args)["ok"])
        self.assertFalse(self.calls)

    def test_busy_or_changed_destination_never_dials(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        with R._busy:
            self.assertFalse(self.invoke(**args)["ok"])
            self.assertFalse(self.invoke(action="call", contact="Alex", message="Speak")["ok"])
        self.contact["jid"] = "15555550103@s.whatsapp.net"
        self.assertFalse(self.invoke(**args)["ok"])
        self.assertFalse(self.calls)

    def test_busy_or_interrupted_before_start_keeps_preview(self):
        draft = self.invoke(**self.prepare)["data"]
        args = dict(action="call", draft_id=draft["draft_id"])
        self.results = iter([dict(state="ringing"), END, END, START, QUEUE, dict(OWN, state="active"), END])
        self.assertIn("busy", self.invoke(**args)["error"])
        with patch.object(self.ctx, "tool_interrupted", side_effect=[False, True]):
            self.assertFalse(self.invoke(**args)["ok"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/status"])
        self.assertTrue(self.invoke(**args)["ok"])
        self.clip.assert_called_once()

    def test_lost_start_does_not_allow_second_dial(self):
        self.settings.update(reminder_phone=TARGET, call_contacts=False)
        draft = self.invoke(action="prepare", message="Test")["data"]
        self.results = iter([END, {}])
        for _ in range(2):
            self.assertFalse(self.invoke(action="call", draft_id=draft["draft_id"])["ok"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start"])

    def test_immediate_fixed_call_with_lost_start_is_not_retried(self):
        self.settings.update(reminder_phone=TARGET, call_contacts=False)
        self.results = iter([END, {}])
        failure = self.invoke(action="call", message="Test")
        self.assertIn("do not redial", failure["error"])
        self.assertEqual([p for p, _ in self.calls], ["/call/status", "/call/start"])
        self.assertFalse(R._busy.locked())

    def test_alias_is_profile_selected_never_a_path_or_silent_fallback(self):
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
