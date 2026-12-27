"""One human-approved, bounded conversation on a dedicated GOWA slot."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
import time
from urllib.parse import urlencode, urlsplit

from . import GowaError, _auth_header, _phone_digits
from .reminders import _api, _busy, _route

FRAME = 1920  # 60 ms, 16 kHz mono s16le
_LIMIT = 300


def _identity(status, target, direction):
    cid = status.get("call_id")
    if (status.get("direction") != direction or status.get("video", False) is not False
            or _phone_digits(status.get("peer_jid")) != target
            or not isinstance(cid, str) or not re.fullmatch(r"[!-~]{1,128}", cid)):
        raise GowaError("Cannot verify call identity; no further action")
    return cid


def _pending(route, action):
    base, slot, target, _ = route
    status = _api(base, "/call/status", slot=slot)
    if action == "start" and status.get("state") in {"idle", "ended"}:
        return None
    if action == "answer" and status.get("state") == "ringing":
        return _identity(status, target, "incoming")
    raise GowaError("Device busy or no matching ringing call; no action taken")


def command(ctx, raw_args="", *, source=None, platform=""):
    """Sync slash command only: Hermes binds ask_choice to the requesting user here."""
    action, _, recipient = raw_args.strip().partition(" ")
    recipient = recipient.strip() or None
    if action not in {"start", "answer"}:
        return "Usage: /gowa-call start|answer [contact]"
    user = getattr(source, "user_id", None)
    operator = f"{platform}:{user}"
    if (not user or not platform or platform in {"cron", "webhook"}
            or ctx.get_config("live_operator", "") != operator
            or ctx.current_cron_execution() is not None or ctx.webhook_delivery_platforms() is not None):
        return "Live calls disabled or caller not authorized."
    if not _busy.acquire(blocking=False):
        return "A call or approval is already in progress."
    try:
        from .live_voice import resolve

        route = _route(ctx.get_config, live=True, recipient=recipient)
        engine = resolve(ctx)
        pending = _pending(route, action)
        _, slot, target, sender = route
        tag = hashlib.sha256(pending.encode()).hexdigest()[:10] if pending else "new"
        expires = time.monotonic() + 30
        choice = ctx.ask_choice(
            f"{action.title()} one WhatsApp voice call ({tag}) on {slot} …{sender[-4:]} "
            f"with {recipient or 'fixed contact'} …{target[-4:]}? {engine}: audio or speech text goes to the profile's providers "
            "(possibly external and billed). Confirm peer consent. Max 5 minutes.",
            ["Cancel", "Approve once"],
        )
        if choice != "Approve once" or time.monotonic() >= expires:
            return "No live call approved."
        if (ctx.get_config("live_operator", "") != operator or resolve(ctx) != engine
                or _route(ctx.get_config, live=True, recipient=recipient) != route or _pending(route, action) != pending
                or time.monotonic() >= expires or ctx.tool_interrupted()):
            return "Approval expired or call changed; no action taken."
        return _call(ctx, route, pending, engine)
    except GowaError as exc:
        return str(exc)
    except Exception:
        # Provider and transport errors can contain transcripts, SDP or secrets.
        return "Live call failed; check the device before retrying."
    finally:
        _busy.release()


def _call(ctx, route, pending, engine):
    base, slot, target, _ = route
    path, body = ("answer", {"call_id": pending}) if pending else ("start", {"target": target})
    started = _api(base, "/call/" + path, {**body, "browser_audio": True}, slot=slot, timeout=25)
    direction = "incoming" if pending else "outgoing"
    cid = _identity(started, target, direction)
    if (pending and cid != pending) or started.get("state") not in (
            {"connecting", "active"} if pending else {"calling", "connecting", "active"}):
        raise GowaError("Call not confirmed; do not retry automatically")
    try:
        token = started.get("audio_token")
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{1,128}", token):
            raise GowaError("No valid GOWA audio token")
        return asyncio.run(_bridge(ctx, base, slot, cid, token, engine))
    finally:
        # Socket closure usually ends the call. Never control its replacement.
        status = _api(base, "/call/status", slot=slot)
        if (status.get("call_id") == cid and status.get("state") in {"calling", "connecting", "active"}
                and _identity(status, target, direction) == cid):
            ended = _api(base, "/call/hangup", {"call_id": cid}, slot=slot)
            if ended.get("call_id") != cid:
                raise GowaError("Live call hangup not confirmed; check the device")


def socket(url, **options):
    from websockets.asyncio.client import connect

    class Direct(connect):
        def process_redirect(self, exc):
            return exc  # Neither authorization headers nor one-use grants may follow redirects.

    return Direct(url, proxy=None, compression=None, open_timeout=6, close_timeout=1,
                  logger=logging.Logger("gowa.audio", logging.CRITICAL + 1), **options)


async def race(*jobs):
    tasks = [asyncio.create_task(job) for job in jobs]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return next(task.result() for task in tasks if task in done)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class Playout:
    """Bounded PCM buffer. A late chunk from an interrupted TTS worker must not play."""
    def __init__(self):
        self.lock = threading.Lock()
        self.data = bytearray()
        self.generation = 0

    def clear(self):
        with self.lock:
            self.generation += 1
            self.data.clear()

    def push(self, pcm, generation=None):
        with self.lock:
            if generation is not None and generation != self.generation:
                return False
            if len(pcm) % 2 or len(self.data) + len(pcm) > 30 * 32000:
                raise ValueError("Invalid or excessive PCM")
            self.data.extend(pcm)
            return True

    def frame(self):
        with self.lock:
            chunk = self.data[:FRAME]
            del self.data[:FRAME]
        return bytes(chunk).ljust(FRAME, b"\0")


async def _bridge(ctx, base, slot, cid, token, engine):
    from websockets.exceptions import ConnectionClosedError
    from .live_voice import converse

    url = urlsplit(base + "/call/audio")
    url = url._replace(scheme="wss" if url.scheme == "https" else "ws",
                       query=urlencode({"device_id": slot, "call_id": cid})).geturl()
    auth = _auth_header()
    if not auth:
        raise GowaError("GOWA authorization unavailable")
    headers = {"Authorization": auth, "X-Device-Id": slot}
    audio, out = asyncio.Queue(maxsize=120), Playout()
    async with socket(url, additional_headers=headers, max_size=FRAME) as ws:
        await asyncio.wait_for(ws.send(token), 4)
        if await asyncio.wait_for(ws.recv(), 5) != "ready":
            raise GowaError("GOWA audio handshake failed")
        connected = asyncio.Event()

        async def receive():
            async for frame in ws:
                if not isinstance(frame, bytes) or len(frame) != FRAME:
                    raise GowaError("Invalid GOWA audio frame")
                audio.put_nowait(frame)
                connected.set()  # GOWA only forwards peer audio after acceptance.
            return "Live call ended." if connected.is_set() else "Call ended before peer audio."

        async def speak():
            tick = time.monotonic()
            while not ctx.tool_interrupted():
                await ws.send(out.frame())
                tick += 0.060
                now = time.monotonic()
                if tick <= now:
                    tick = now + 0.060  # No catch-up burst after a stalled socket.
                await asyncio.sleep(tick - now)
            return "Live call interrupted."

        async def talk():
            await asyncio.wait_for(connected.wait(), 60)
            await converse(ctx, engine, audio, out)
            return "Voice session ended."

        try:
            return await asyncio.wait_for(race(receive(), speak(), talk()), _LIMIT)
        except ConnectionClosedError as exc:
            # GOWA can close the TCP socket without sending a WebSocket close frame.
            if exc.rcvd is not None or ws.close_code != 1006:
                raise
            return "GOWA audio disconnected." if connected.is_set() else "Call ended before peer audio."
        finally:
            out.clear()
