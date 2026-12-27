"""One approved time, one pre-rendered clip, one outbound call. No inbound controls."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import time
import wave
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from . import GowaError, _PHONE, _auth_header, _phone_digits, _rest, _validate_base

SCHEMA = {
    "name": "gowa_call_reminder",
    "description": (
        "Schedule one outgoing WhatsApp reminder call to the profile's fixed recipient. "
        "Only for an explicit user request for a phone call, never for ordinary reminders or inbound text. "
        "Speak the approved message once and hang up. Manage the returned job with cronjob_manage."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "at": {"type": "string", "description": "Future ISO 8601 timestamp with UTC offset, to the second."},
            "message": {"type": "string", "minLength": 1, "maxLength": 1000, "description": "Exact text to speak."},
            "confirm": {"type": "boolean", "description": "True only for a user-approved call, time and message."},
        },
        "required": ["at", "message", "confirm"],
        "additionalProperties": False,
    },
}

# Hermes runs a script path without arguments. Only a digest goes into the launcher, never user text or tokens.
_RUNNER = '''from importlib import import_module
from pathlib import Path
import signal
import sys
signal.signal(signal.SIGTERM, signal.default_int_handler)
script = Path(__file__).resolve()
sys.path.insert(0, str(script.parents[2] / "plugins"))
import_module("go-whatsapp.reminders").run(script, "{digest}")
'''
_MAX_BYTES = 8 << 20
_LATE_SECONDS = 120


def _api(base, path, body=None, *, slot=None, headers=None, timeout=10):
    headers = headers or {}
    if slot:
        headers["X-Device-Id"] = slot
    try:
        response = _rest("GET" if body is None else "POST", base + path, body, headers=headers, timeout=timeout)
    except GowaError as exc:
        # Never forward a server's error body: it may echo the media token or recipient.
        if path.startswith("/call/"):
            raise GowaError(f"GOWA {path} request failed; do not redial", exc.status) from None
        raise GowaError("Could not verify GOWA capabilities or sender", exc.status) from None
    if not isinstance(response, dict) or not isinstance(response.get("results"), dict):
        raise GowaError("Invalid GOWA response")
    return response["results"]


def _route(get, *, live=False):
    kind = "live" if live else "reminder"
    slot = get(f"{kind}_device_id", "")
    phone = get(f"{kind}_phone", "")
    if not isinstance(slot, str) or not slot or not isinstance(phone, str) or not _PHONE.fullmatch(phone):
        raise GowaError(f"Configure {kind}_device_id and {kind}_phone to enable {kind} calls")
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", slot):
        raise GowaError("Invalid calling device slot")
    base = _validate_base(get("base_url", "http://127.0.0.1:3000"))
    if not _auth_header():
        raise GowaError("Calls require authenticated GOWA REST")
    info = _api(base, "/app/info")
    if info.get("voice_calls") is not True:
        raise GowaError("GOWA voice_calls unavailable; VoIP was not changed")
    if not live and info.get("call_media") is not True:
        raise GowaError("GOWA voice_calls and call_media must be available; VoIP was not changed")
    device = _api(base, "/devices/" + slot)
    senders = {_phone_digits(device.get(k)) for k in ("phone_number", "jid")} - {None}
    target = phone.removeprefix("+")
    if device.get("id") != slot or device.get("state") != "logged_in" or len(senders) != 1 or target in senders:
        raise GowaError("Use a paired dedicated calling slot distinct from the recipient")
    return base, slot, target, senders.pop()


def _clip(media, message):
    try:
        paths = media.synthesize(message).paths
    except Exception:
        raise GowaError("Hermes TTS failed; check the profile's speech provider") from None
    if len(paths) != 1:
        raise GowaError("Reminder must fit in one TTS clip")
    with Path(paths[0]).open("rb") as source:
        audio = source.read(_MAX_BYTES + 1)
    if not 12 <= len(audio) <= _MAX_BYTES:
        raise GowaError("Empty or oversized TTS clip (8 MiB maximum)")
    # Decode before scheduling, not after dialing. Never let the decoder open a path or URL from a playlist.
    try:
        pcm = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "pipe", "-i", "pipe:0",
            "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-t", "121", "-f", "s16le", "pipe:1",
        ], input=audio, capture_output=True, timeout=15, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise GowaError("Local FFmpeg could not decode the TTS clip") from None
    if not 0 < len(pcm) <= 120 * 32000:
        raise GowaError("Reminder audio must be nonempty and at most 120 seconds")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(pcm)
    return buf.getvalue()


def _digest(route, due, audio):
    return hashlib.sha256(json.dumps([route, due]).encode() + audio).hexdigest()


def schedule(ctx, args):
    if set(args) != {"at", "message", "confirm"} or args.get("confirm") is not True:
        raise GowaError("Provide only at, message and confirm=true after explicit approval")
    message = args["message"]
    if not isinstance(message, str) or not message.strip() or len(message) > 1000 or not message.isprintable():
        raise GowaError("Expected 1-1000 characters of plain speech")
    try:
        at = datetime.fromisoformat(args["at"])
        if at.tzinfo is None or at.microsecond or at.timestamp() <= time.time():
            raise ValueError
    except (TypeError, ValueError, OverflowError, OSError):
        raise GowaError("Use a future ISO timestamp with UTC offset and whole seconds") from None
    if not callable(getattr(ctx, "call_tool", None)) or not hasattr(ctx, "media"):
        raise GowaError("This Hermes version lacks checked tool calls or plugin TTS")
    if ctx.current_cron_execution() is not None or ctx.webhook_delivery_platforms() is not None:
        raise GowaError("Schedule reminder calls from a user conversation, not a cron or webhook")
    route = _route(ctx.get_config)
    due = int(at.timestamp())
    home = Path(ctx.state.profile_home).resolve()
    if (home / "plugins/go-whatsapp/reminders.py").resolve() != Path(__file__).resolve():
        raise GowaError("Install go-whatsapp in this profile's plugins/go-whatsapp directory")
    folder = home / "scripts/gowa-reminders"
    if folder.resolve() != folder:
        raise GowaError("Refusing a redirected reminder script directory")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # ponytail: cron owns cancellation; prune expired files on use instead of adding a janitor job.
    for old in folder.glob("call-*.*"):
        match = re.fullmatch(r"call-(\d+)\.(py|wav|pending)", old.name)
        if match and int(match[1]) + _LATE_SECONDS < time.time():
            old.unlink(missing_ok=True)
    script = folder / f"call-{due}.py"
    clip = script.with_suffix(".wav")
    pending = script.with_suffix(".pending")
    try:
        fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise GowaError("A call already reserved this instant; check Hermes cron instead of duplicating it") from None
    with ExitStack() as rollback:
        rollback.callback(script.unlink, missing_ok=True)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            audio = _clip(ctx.media, message)
            handle.write(_RUNNER.format(digest=_digest(route, due, audio)))
        if time.time() >= due or clip.exists() or clip.is_symlink():
            raise GowaError("Reminder time passed or the slot is already reserved")
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        rollback.callback(pending.unlink, missing_ok=True)
        with os.fdopen(fd, "wb") as handle:
            handle.write(audio)
        result = ctx.call_tool("cronjob_manage", {
            "action": "create", "schedule": at.isoformat(), "repeat": 1, "no_agent": True,
            "script": f"gowa-reminders/{script.name}", "deliver": "local",
            "name": f"WhatsApp reminder call to •••{route[2][-4:]}",
        })
        if not isinstance(result, dict) or result.get("success") is not True or not result.get("job_id"):
            raise GowaError("Cron did not confirm scheduling; call not armed. Check cron before trying again")
        try:
            scheduled_at = datetime.fromisoformat(result.get("next_run_at"))
        except (ValueError, TypeError):
            scheduled_at = None
        if time.time() >= due or scheduled_at != at:
            raise GowaError("Scheduled time changed or passed; not armed. Check Hermes cron")
        # The runner cannot dial until cron confirms and the complete clip is published.
        pending.replace(clip)
        rollback.pop_all()
        notices = {k: result[k] for k in ("gateway_running", "warning", "tell_user") if k in result}
        return {"job_id": result["job_id"], "at": at.isoformat(), "status": "scheduled", **notices}


def _play(base, slot, call_id, token, audio):
    boundary = secrets.token_hex(24)
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="call_id"\r\n\r\n{call_id}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="action"\r\n\r\nplay\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; filename="reminder.wav"\r\n'
        'Content-Type: audio/wav\r\n\r\n'
    ).encode() + audio + f"\r\n--{boundary}--\r\n".encode()
    return _api(base, "/call/media", body, slot=slot, timeout=15, headers={
        "Content-Type": f"multipart/form-data; boundary={boundary}", "X-Call-Token": token,
    })


def _call(route, audio, due):
    base, slot, target, _ = route
    if _api(base, "/call/status", slot=slot).get("state") not in {"idle", "ended"}:
        raise GowaError("Device busy or unknown; no call placed")
    if not 0 <= time.time() - due <= _LATE_SECONDS:
        raise GowaError("Outside reminder window; no call placed")
    # Never retry /start or infer ownership from /status after a lost response.
    started = _api(base, "/call/start", {"target": target, "media_control": True}, slot=slot, timeout=25)
    call_id = started.get("call_id")
    if (started.get("direction") != "outgoing" or _phone_digits(started.get("peer_jid")) != target
            or not isinstance(call_id, str) or not re.fullmatch(r"[!-~]{1,128}", call_id)
            or started.get("state") not in {"calling", "connecting", "active"}):
        raise GowaError("No live outgoing call confirmed; do not redial")
    owned = True
    try:
        token = started.get("media_token")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,256}", token):
            raise GowaError("Missing or invalid call media token")
        queued = _play(base, slot, call_id, token, audio)
        if queued.get("call_id") != call_id or queued.get("playing") is not True:
            raise GowaError("Playback was not queued")
        deadline = time.monotonic() + 60 + 120
        while time.monotonic() < deadline:
            time.sleep(0.5)
            status = _api(base, "/call/status", slot=slot)
            state = status.get("state")
            if status.get("call_id") != call_id or status.get("direction") != "outgoing" or state == "ended":
                owned = False
                raise GowaError("Call ended or changed before playback completed")
            if state not in {"calling", "connecting", "active"}:
                raise GowaError("Unexpected outgoing call state")
            # GOWA omits false flags. The queue drains only after acceptance.
            if state != "calling" and status.get("playing", False) is False:
                time.sleep(0.2)  # Let the final 60 ms frame leave the sender.
                return
        raise GowaError("Reminder call timed out")
    finally:
        if owned:
            ended = _api(base, "/call/hangup", {"call_id": call_id}, slot=slot)
            if ended.get("call_id") != call_id:
                raise GowaError("GOWA did not confirm hangup for the reminder call")


def run(script, digest):
    """Called only by Hermes' script-only cron subprocess, never by an agent tool."""
    from agent.secret_scope import build_profile_secret_scope, set_secret_scope
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()
    if script.parent != home / "scripts/gowa-reminders":
        raise SystemExit("Wrong reminder profile")
    due = int(script.stem.removeprefix("call-"))
    if time.time() < due:
        raise SystemExit("Reminder is not due")
    clip = script.with_suffix(".wav")
    try:
        with clip.open("rb") as handle:
            audio = handle.read(_MAX_BYTES + 1)
        clip.unlink()  # Exclusive consumption: a concurrent second reader cannot also unlink and dial.
        set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        plugins = load_config_readonly()["plugins"]
        if "go-whatsapp" not in plugins["enabled"] or "go-whatsapp" in plugins.get("disabled", []):
            raise GowaError("Reminder plugin disabled")
        route = _route(plugins["entries"]["go-whatsapp"]["settings"].get)
        if _digest(route, due, audio) != digest:
            raise GowaError("Reminder audio, account or destination changed; no call placed")
        _call(route, audio, due)
    except GowaError as exc:
        raise SystemExit(str(exc)) from None
    except (Exception, KeyboardInterrupt):
        raise SystemExit("Reminder failed or already consumed; do not redial") from None
    print("GOWA finished reminder playback; receipt is not verified.")
