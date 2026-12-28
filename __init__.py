"""Minimal Hermes tools for GOWA REST features missing from its native MCP."""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

_CTX: Any = None
_MAX_JSON = 2 * 1024 * 1024
_MAX_QR = 1024 * 1024
_PHONE = re.compile(r"^\+?[1-9][0-9]{6,14}$")


class GowaError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_OPENER = build_opener(ProxyHandler({}), _NoRedirect())


def _config(key: str, default: Any) -> Any:
    if _CTX is None:
        raise GowaError("GOWA plugin is not registered")
    return _CTX.get_config(key, default)


def _base_url() -> str:
    return _validate_base(_config("base_url", "http://127.0.0.1:3000"))


def _validate_base(value: str) -> str:
    raw = str(value).strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise GowaError("base_url must be an http(s) origin")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise GowaError("base_url cannot contain credentials, query, or fragment")
    if parsed.scheme == "http" and parsed.hostname.lower() not in {"127.0.0.1", "localhost", "::1"}:
        raise GowaError("plain HTTP is allowed only on loopback; use HTTPS remotely")
    return raw


def _timeout(login: bool = False) -> float:
    if login:
        return 135.0
    try:
        value = float(_config("timeout_seconds", 15))
    except (TypeError, ValueError) as exc:
        raise GowaError("timeout_seconds must be numeric") from exc
    if not 1 <= value <= 60:
        raise GowaError("timeout_seconds must be between 1 and 60")
    return value


def _auth_header() -> str | None:
    from agent.secret_scope import get_secret

    value = (get_secret("GOWA_AUTH_HEADER") or "").strip()
    if not value:
        return None
    if "\n" in value or "\r" in value:
        raise GowaError("GOWA_AUTH_HEADER is invalid")
    if not value.startswith(("Basic ", "Bearer ")):
        raise GowaError("GOWA_AUTH_HEADER must be a complete Basic or Bearer Authorization value")
    return value


def _device_id(value: Any) -> str:
    device_id = str(value or "")
    if not device_id or device_id != device_id.strip() or len(device_id) > 256:
        raise GowaError("device_id must be non-empty, unpadded, and at most 256 characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in device_id):
        raise GowaError("device_id cannot contain control characters")
    return device_id


def _phone_digits(value: Any) -> str | None:
    text = str(value or "").strip()
    if "@" in text:
        user, server = text.rsplit("@", 1)
        if server != "s.whatsapp.net":
            return None
        text = user.split(":", 1)[0]
    candidate = text.removeprefix("+")
    return candidate if _PHONE.fullmatch(candidate) else None


def _device_result(payload: Any) -> dict[str, Any]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, dict):
        raise GowaError("GOWA device response did not include a device record")
    return results


def _find_device_by_phone(payload: Any, phone: str, exclude_id: str) -> str | None:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, dict) or not isinstance(results.get("data"), list):
        raise GowaError("GOWA device list response was invalid")
    for device in results["data"]:
        if not isinstance(device, dict) or str(device.get("id") or "") == exclude_id:
            continue
        if phone in {_phone_digits(device.get("phone_number")), _phone_digits(device.get("jid"))}:
            return str(device.get("id") or "unknown")
    return None


def _ensure_unpaired(device: dict[str, Any], device_id: str) -> None:
    state = str(device.get("state") or "")
    if device.get("jid") or device.get("phone_number") or state in {"connecting", "connected", "logged_in"}:
        raise GowaError(f"device {device_id} is already linked or pairing; use status/reconnect instead")


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return parsed.scheme.lower(), (parsed.hostname or "").lower(), port


def _read(req: Request, timeout: float, limit: int) -> bytes:
    try:
        with _OPENER.open(req, timeout=timeout) as response:
            body = response.read(limit + 1)
    except HTTPError as exc:
        body = exc.read(4097)[:4096]
        message = f"GOWA returned HTTP {exc.code}"
        try:
            payload = json.loads(body.decode("utf-8"))
            detail = payload.get("message") or payload.get("error")
            if detail:
                message += f": {str(detail)[:300]}"
        except Exception:
            pass
        raise GowaError(message, exc.code) from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise GowaError(f"GOWA is unavailable: {type(exc).__name__}") from exc
    if len(body) > limit:
        raise GowaError("GOWA response exceeded the allowed size")
    return body


def _request(method: str, path: str, body: dict[str, Any] | None = None, *, login: bool = False) -> Any:
    return _rest(method, _base_url() + "/" + path.lstrip("/"), body, timeout=_timeout(login))


def _rest(method: str, url: str, body: dict[str, Any] | bytes | None = None, *,
          headers: dict[str, str] | None = None, timeout: float) -> Any:
    headers = {"Accept": "application/json", **(headers or {})}
    data = body
    if isinstance(body, dict):
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    auth_header = _auth_header()
    if auth_header:
        headers["Authorization"] = auth_header
    req = Request(url, data=data, method=method, headers=headers)
    raw = _read(req, timeout, _MAX_JSON)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GowaError("GOWA returned invalid JSON") from exc


def _download_qr(url: str) -> str:
    base = _base_url()
    if _origin(url) != _origin(base):
        raise GowaError("GOWA returned a QR URL on a different origin")
    headers = {}
    auth_header = _auth_header()
    if auth_header:
        headers["Authorization"] = auth_header
    req = Request(url, method="GET", headers=headers)
    png = _read(req, _timeout(), _MAX_QR)
    if not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise GowaError("GOWA QR response was not a PNG")
    state = getattr(getattr(_CTX, "state", None), "data_dir", None)
    target_dir = Path(state) if state else Path.home() / ".hermes/plugin-data/go-whatsapp"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / "login-qr.png"
    # ponytail: keep one private QR per profile; add per-device files only if concurrent pairing matters.
    fd, temp_name = tempfile.mkstemp(prefix=".login-qr-", dir=target_dir)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(png)
        os.replace(temp_name, target)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        Path(temp_name).unlink(missing_ok=True)
        raise
    return str(target)


def _safe(handler: Callable[[dict[str, Any]], Any]) -> Callable[..., str]:
    def wrapped(args: dict[str, Any] | None = None, **kwargs: Any) -> str:
        try:
            return json.dumps({"ok": True, "data": handler(args or {})}, ensure_ascii=False)
        except GowaError as exc:
            payload: dict[str, Any] = {"ok": False, "error": str(exc)}
            if exc.status is not None:
                payload["http_status"] = exc.status
            return json.dumps(payload, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": f"Unexpected plugin failure: {type(exc).__name__}"})

    return wrapped


def _devices(args: dict[str, Any]) -> Any:
    action = args.get("action")
    if action == "list":
        return _request("GET", "/devices")
    if action == "get":
        device_id = quote(_device_id(args.get("device_id")), safe="")
        return _request("GET", f"/devices/{device_id}")
    raise GowaError("action must be list or get")


def _device_login(args: dict[str, Any]) -> Any:
    action = args.get("action")
    if action not in {"qr", "code"}:
        raise GowaError("action must be qr or code")
    raw_id = _device_id(args.get("device_id"))
    device_id = quote(raw_id, safe="")

    phone = ""
    phone_digits = None
    if action == "code":
        phone = str(args.get("phone") or "")
        if phone != phone.strip() or not _PHONE.fullmatch(phone):
            raise GowaError("phone must be an international number with 7-15 digits and optional leading +")
        phone_digits = phone.removeprefix("+")

    missing = False
    try:
        existing = _device_result(_request("GET", f"/devices/{device_id}"))
    except GowaError as exc:
        if exc.status != 404 or args.get("create_if_missing") is not True:
            raise
        missing = True
    else:
        _ensure_unpaired(existing, raw_id)

    if phone_digits is not None:
        duplicate = _find_device_by_phone(_request("GET", "/devices"), phone_digits, raw_id)
        if duplicate:
            raise GowaError(f"phone {phone} is already linked to device {duplicate}; use that device_id instead")
    if missing:
        _request("POST", "/devices", {"device_id": raw_id})

    if phone_digits is not None:
        payload = _request("POST", f"/devices/{device_id}/login/code", {"phone": phone_digits}, login=True)
        results = payload.get("results") if isinstance(payload, dict) else None
        if (
            not isinstance(results, dict)
            or not isinstance(results.get("pair_code"), str)
            or not results["pair_code"]
        ):
            raise GowaError("GOWA login response did not include pair_code")
        results["sensitive"] = "Use only in the intended WhatsApp account; do not share this pairing code."
        return payload

    payload = _request("GET", f"/devices/{device_id}/login", login=True)
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, dict):
        raise GowaError("GOWA login response did not include results")
    qr_url = results.pop("qr_link", None)
    if not isinstance(qr_url, str) or not qr_url:
        raise GowaError("GOWA login response did not include qr_link")
    results["qr_path"] = _download_qr(qr_url)
    results["sensitive"] = "Scan only from the intended WhatsApp account; do not share this QR."
    return payload


def _device_remove(args: dict[str, Any]) -> Any:
    if args.get("confirm") is not True:
        raise GowaError("confirm must be true after explicit user approval; deletion is irreversible")
    device_id = quote(_device_id(args.get("device_id")), safe="")
    return _request("DELETE", f"/devices/{device_id}")


DEVICES_SCHEMA = {
    "name": "gowa_devices",
    "description": "List GOWA device slots or retrieve one exact device. Results may contain phone/account metadata; do not store them in memory unless requested.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "get"]},
            "device_id": {"type": "string", "description": "Required for get; exact slot id or JID."},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}

LOGIN_SCHEMA = {
    "name": "gowa_device_login",
    "description": "Begin user-requested WhatsApp pairing for a GOWA device slot. Refuses to re-pair an existing session or phone-code pair a number already linked elsewhere. QR/code outputs are temporary credentials: reveal them only to the requesting user and never save them to memory. Set create_if_missing only when provisioning a new slot.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["qr", "code"]},
            "device_id": {"type": "string", "description": "Exact device slot id."},
            "phone": {"type": "string", "description": "Required for code: international number, 7-15 digits, optional leading +."},
            "create_if_missing": {"type": "boolean", "default": False},
        },
        "required": ["action", "device_id"],
        "additionalProperties": False,
    },
}

REMOVE_SCHEMA = {
    "name": "gowa_device_remove",
    "description": "Permanently purge one exact GOWA device slot and its stored session/data, and request WhatsApp unlinking. Call only after explicit user confirmation in the current conversation.",
    "parameters": {
        "type": "object",
        "properties": {
            "device_id": {"type": "string", "description": "Exact device slot id; no default resolution."},
            "confirm": {"type": "boolean", "description": "Must be true after explicit user confirmation."},
        },
        "required": ["device_id", "confirm"],
        "additionalProperties": False,
    },
}


async def _dispatch(event=None, gateway=None, **kwargs):
    from . import live_calls, session_watch

    directive = await live_calls.webhook(_CTX, event, gateway)
    if directive is not None:
        return directive
    return await session_watch.pre_gateway_dispatch(event=event, gateway=gateway, **kwargs)


def register(ctx: Any) -> None:
    global _CTX
    _CTX = ctx
    from . import live_calls, reminders, session_watch

    session_watch.configure(ctx)
    live_calls._stop.clear()
    if callable(getattr(ctx, "on_unload", None)):
        ctx.on_unload(session_watch.shutdown)
        ctx.on_unload(live_calls.shutdown)
    ctx.register_hook("pre_gateway_dispatch", _dispatch)
    ctx.register_hook("post_gateway_admission", live_calls.manual_notice)
    ctx.register_command(
        "gowa-watch",
        session_watch.command,
        description="Arm, inspect, or stop one same-session GOWA webhook watch (WAIT/REPORT).",
        args_hint="start|status|stop",
    )
    for name, schema, handler, description, emoji in (
        ("gowa_devices", DEVICES_SCHEMA, _devices, "List or inspect GOWA WhatsApp device slots", "📱"),
        ("gowa_device_login", LOGIN_SCHEMA, _device_login, "Provision and pair a GOWA WhatsApp device", "🔗"),
        ("gowa_device_remove", REMOVE_SCHEMA, _device_remove, "Irreversibly remove a GOWA WhatsApp device", "🗑️"),
        ("gowa_call_reminder", reminders.SCHEMA, lambda args: reminders.dispatch(ctx, args),
         "Prepare, call, schedule, list or cancel WhatsApp voice reminders", "☎️"),
        ("gowa_call", live_calls.SCHEMA, lambda args: live_calls.dispatch(ctx, args),
         "Start, answer, reject, end or check WhatsApp voice calls", "📞"),
    ):
        ctx.register_tool(name=name, toolset="gowa", schema=schema, handler=_safe(handler), description=description, emoji=emoji)
    ctx.register_tool(name="gowa_watch", toolset="gowa", schema=session_watch.WATCH_SCHEMA,
                      handler=session_watch.tool, description="Follow a WhatsApp chat in this session", emoji="👂")
    from . import installer

    ctx.register_cli_command(
        name="gowa",
        help="Install pinned GOWA locally or connect an existing v10 server",
        setup_fn=installer.register_cli,
        handler_fn=installer.cli_handler,
        description=f"Configure GOWA REST/MCP and device tools; optionally install {installer.GOWA_VERSION} as a user service.",
    )


def _demo() -> None:
    """One stdlib-only end-to-end check against a fake REST server."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    devices: set[str] = set()
    server: ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

        def send_json(self, payload: Any, status: int = 200) -> None:
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == "/devices":
                return self.send_json({"results": {"data": [{"id": item} for item in sorted(devices)]}})
            if path == "/devices/demo":
                return self.send_json({"results": {"id": "demo"}}) if "demo" in devices else self.send_json({"message": "not found"}, 404)
            if path == "/devices/demo/login":
                return self.send_json({"results": {"device_id": "demo", "qr_link": f"http://127.0.0.1:{server.server_port}/statics/qrcode/demo.png", "qr_duration": 30}})
            if path == "/statics/qrcode/demo.png":
                raw = b"\x89PNG\r\n\x1a\nself-check"
                self.send_response(200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return None
            return self.send_json({"message": "not found"}, 404)

        def do_POST(self) -> None:
            if self.path == "/devices":
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                devices.add(body["device_id"])
                return self.send_json({"results": {"id": body["device_id"]}})
            return self.send_json({"message": "not found"}, 404)

        def do_DELETE(self) -> None:
            if self.path == "/devices/demo":
                devices.discard("demo")
                return self.send_json({"message": "Device removed"})
            return self.send_json({"message": "not found"}, 404)

    old_ctx = globals()["_CTX"]
    old_auth_header = globals()["_auth_header"]
    with tempfile.TemporaryDirectory() as tmp:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        class FakeCtx:
            state = SimpleNamespace(data_dir=Path(tmp))

            def get_config(self, key: str, default: Any = None) -> Any:
                return f"http://127.0.0.1:{server.server_port}" if key == "base_url" else default

        globals()["_CTX"] = FakeCtx()
        globals()["_auth_header"] = lambda: None
        try:
            login = json.loads(_safe(_device_login)({"action": "qr", "device_id": "demo", "create_if_missing": True}))
            assert login["ok"] and Path(login["data"]["results"]["qr_path"]).is_file(), login
            refused = json.loads(_safe(_device_remove)({"device_id": "demo", "confirm": False}))
            assert not refused["ok"] and "irreversible" in refused["error"], refused
            removed = json.loads(_safe(_device_remove)({"device_id": "demo", "confirm": True}))
            assert removed["ok"] and "demo" not in devices, removed
        finally:
            server.shutdown()
            server.server_close()
            globals()["_CTX"] = old_ctx
            globals()["_auth_header"] = old_auth_header
    print("go-whatsapp plugin self-check OK")


if __name__ == "__main__":
    _demo()