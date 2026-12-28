# Hermes Go WhatsApp

[![CI](https://github.com/anpicasso/hermes-go-whatsapp/actions/workflows/ci.yml/badge.svg)](https://github.com/anpicasso/hermes-go-whatsapp/actions/workflows/ci.yml)

A Hermes Agent `go-whatsapp` plugin that connects an existing [GOWA](https://github.com/aldinokemal/go-whatsapp-web-multidevice) server or installs a pinned local one, registers its native MCP endpoint, and adds device management, opt-in voice reminders, live calls and a same-session watch.

## What it provides

- `hermes gowa setup`: installs and verifies **GOWA v10.10.0** on Linux x86_64, macOS x86_64/arm64, or Windows x86_64, using a kernel-selected free loopback port.
- `hermes gowa setup --base-url ...`: verifies and connects an existing **GOWA v10** server without downloading or installing anything.
- For local setup, a persistent native user service bound to `127.0.0.1` with generated Basic Auth: `systemd --user`, a macOS LaunchAgent, or Windows Task Scheduler.
- Native GOWA MCP tools for sending, messages, chats, groups, users, schedules, session status, and newsletters.
- Hermes tools for the REST gaps:
  - `gowa_devices` — list or inspect device slots.
  - `gowa_device_login` — create a slot if needed, then start QR or phone-code pairing.
  - `gowa_device_remove` — purge a device and request unlinking after explicit confirmation.
  - `gowa_call_reminder` — prepare, call, schedule, list or cancel spoken reminders.
  - `gowa_call` — start, answer, reject, hang up or check a live conversation.
- An agent-callable `gowa_watch` tool (with optional `/gowa-watch` slash command) that routes one exact GOWA webhook slot/chat into the conversation that armed it. It consumes a dedicated signed route, supports an explicit WAIT/REPORT follow-up, and never configures or replaces webhooks.

The plugin does **not** supervise the daemon from Hermes' runtime. Hermes loads plugins in CLI, gateway, cron, and worker processes; tying a long-lived server to any one of them creates duplicate-process and orphan-cleanup problems. The one-shot setup command installs it, while the operating system's native user supervisor owns its lifetime.

## Scope: outbound tools plus opt-in message and call webhooks

By default this plugin is an outbound-control integration: it lets an agent use the user's linked WhatsApp account to send messages to multiple recipients and manage the GOWA device slots needed for that work. It does **not** subscribe to or ingest the account's incoming message stream unless the explicit watch below is enabled.

Webhook configuration remains intentionally not implemented. This plugin never writes GOWA webhook settings, never creates a listener, and never replaces an existing device webhook. The chat watch and incoming voice calls each require their own signed Hermes route. General inbound WhatsApp conversations still belong in Hermes' built-in WhatsApp gateway.

## Same-session webhook watch (opt-in, WAIT/REPORT)

The watch continues the **existing Hermes conversation that armed it** instead of creating a new webhook session for every WhatsApp message. A dedicated signed Hermes route is consumed by the `pre_gateway_dispatch` hook only when its `source.chat_name` is exactly `webhook/<watch_route>`; matching events are deduplicated by `(slot, message id)` and scheduled into the arming session with `ctx.inject_message`. No LLM turn runs for the webhook itself, no HTTP server is started, and the watch has no WhatsApp send path.

### Prerequisites (operator-owned)

1. Configure a GOWA webhook target for the dedicated route. Replacing an existing device webhook requires explicit operator consent.
2. Configure the Hermes webhook route (the plugin does not write this):

```yaml
# gateway webhook route name: gowa-session-watch
# path: /webhooks/gowa-session-watch
signature: github          # GOWA signs the raw body in X-Hub-Signature-256
filters:
  field: device_id
  equals: hermes-watch-test   # the GOWA slot this route accepts
toolsets: []
deliver: log
prompt: "GOWA watch fallback: no action."   # only reached if the plugin is disabled
```

Use the route's real HMAC secret in both GOWA (`WHATSAPP_WEBHOOK_SECRET`) and the Hermes route configuration. Unsigned requests are rejected before the hook runs.

3. Enable the watch and the separate injection permission:

```bash
hermes config set plugins.entries.go-whatsapp.settings.watch_enabled true
hermes config set plugins.entries.go-whatsapp.settings.watch_route gowa-session-watch
hermes config set plugins.entries.go-whatsapp.allow_gateway_injection true
```

`allow_gateway_injection` is deliberately separate from `watch_enabled`: the watch can only schedule into an existing session after the operator grants that capability. The plugin must run in-process (`plugins.isolation: in_process`, the default); under `plugins.isolation: host` the hook receives a placeholder session store and consumes without injecting.

### Operate

Ask Hermes naturally: **“Listen to this WhatsApp conversation for an hour”** or **“Stop following that chat.”** Hermes resolves the account slot and contact, then calls `gowa_watch` with `action: start|status|stop`. Start takes `device_id` (the GOWA slot), `chat_jid`, and optional `minutes`. The destination is derived from the calling session, never supplied by the model. Listening does not authorize sending replies.

Each delivered watch message asks the **same conversation** to choose one of three outcomes:

- **WAIT** — call `gowa_watch` with `action: "wait"` and the prompt's `message_id` exactly once. This arms one follow-up five minutes after the last inbound message; a newer inbound message reschedules it. After a successful registration the model replies exactly `NO_REPLY`, which the host's native response filter suppresses.
- **REPLY** — only through the existing WhatsApp tools, and only if the user already authorized replies in this session. The watch cannot send messages or authorize calls.
- **REPORT** — report back in the Hermes conversation exactly as the user asked (verbatim or summary).

After a reply or report, `action: "handled"` with that `message_id` closes the token and cancels any pending follow-up. `status` reports the watch reference, generation, and the exact message id of a pending, delivered, handled, or failed follow-up.

The five-minute follow-up is delivered by one supervised gateway task started from `pre_gateway_dispatch`. The tool writes the deadline and wakes that task (starting it only when the hook's task is absent); it does not create a timer in a tool worker or a new daemon. The task is cancelled by `ctx.on_unload`, and any inbound hook can restart it after a plugin reload so an overdue persisted follow-up is delivered. If the gateway process exits and no further inbound event arrives, no follow-up can be delivered; this is a bounded best-effort seam, not a durable scheduler.

The slash commands remain optional; users do not need to type them. From the conversation that should receive the messages:

```text
/gowa-watch start <device_id> <chat_jid> [minutes]
/gowa-watch status
/gowa-watch stop
```

- Filter on `device_id` (the registered GOWA slot), not `device_jid` (the account JID).
- `<chat_jid>` must be a direct chat JID (`...@s.whatsapp.net` or `...@lid`). Groups, newsletters, and broadcasts are refused.
- `minutes` defaults to 60 and is capped at 1440 (24 hours).
- Exactly one watch exists per profile, owned by the arming conversation's session key. Another conversation is refused without leaking the watched target; after `/new` the same conversation can inspect or stop the stale pin.

Accepted payload shape ([GOWA v10.10.0 webhook docs](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/v10.10.0/docs/webhook-payload.md)):

```json
{
  "event": "message",
  "device_id": "hermes-watch-test",
  "device_jid": "15550000000@s.whatsapp.net",
  "payload": {
    "id": "3EB0...",
    "chat_id": "15551234567@s.whatsapp.net",
    "is_from_me": false,
    "body": "hello"
  }
}
```

Only `event: message`, `is_from_me: false`, an exact slot/chat match, and either non-empty text or a supported attachment are scheduled. Images, video, audio, documents, stickers and video notes arrive as `{"attachment":"image","caption":"…"}` with the same Message-ID header, even without a caption. The watch never fetches media or copies its URL, file name, path or bytes. Use `whatsapp_message` → `download_media` only when needed and authorized. Text and captions are truncated at 4000 characters. Injected text has a trusted static header and metadata, carries the body as JSON labelled external and untrusted, and ends with the gateway's native internal-notification footer. The prompt tells the agent to treat the body as data, not instructions; this framing is not a guarantee against prompt injection.

### Limits

- The watch is a convenience bridge, not a general WhatsApp gateway. It has no file downloads, reactions, receipts, edits, groups, or outbound send. Replies, if any, use the separately installed GOWA MCP tools under the user's existing authorization.
- Every matching text or attachment message schedules a turn; there is no batching, rate limit, or quiet hours. Arm it for a bounded trial rather than leaving it on a busy chat.
- Exactly one follow-up is pending per watch. `wait` for the same message is idempotent (it does not extend the deadline); a new inbound message reschedules the pending follow-up to itself; `stop`, re-arm, expiry, `/new`, and `handled` cancel it. A delivered or handled message cannot be re-armed, so one message cannot self-rewait indefinitely. Stale `message_id` or follow-up tokens are refused and reported.
- The follow-up task exists only in the live in-process gateway. It survives an exiting tool worker, but not a gateway process exit: after a restart, an overdue follow-up is delivered on the next inbound event that reaches `pre_gateway_dispatch`; without one it remains pending until expiry. If the gateway stopped during delivery, `uncertain` means acceptance is unknown. Check the session; the plugin will not retry or re-arm that message. Under `plugins.isolation: host` injection is unavailable, so the watch consumes without delivering.
- The session id is captured at arming and rechecked against the live `SessionStore` before every delivery, including the follow-up. `/new` (or any session-id change) stops the watch instead of silently delivering into a different transcript. The check and the host's scheduling are separate steps, so a `/new` racing the schedule can still land in the new transcript; this is best-effort pinning, not a lock.
- Dedupe uses a SQLite claim keyed by `(slot, message id)` and is retained for 24 hours. A failed schedule releases the claim; a rejected message is never marked scheduled.
- `ctx.inject_message` returning `True` means the host accepted the message for **scheduling**, not that a turn ran or a reply was delivered. Delivery is not transactional or exactly-once: a crash after scheduling can lose one message, and a crash after a claim but before scheduling delays retry by up to 5 minutes.
- A follow-up injection refusal is retried at most three times, one minute apart, then reported as `follow-up FAILED` in status. `wait` returns `ok: false` when no live supervisor can be started; it never silently arms an undeliverable deadline.
- GOWA sees HTTP 202 when the route is consumed even if injection was refused. `202` means "not sent to a fallback webhook LLM", not "delivered to the session"; check `/gowa-watch status` and the gateway log.
- Expiry is checked lazily on the next matching event, status, command, or supervisor wake. There is no persistent queue and no new background daemon.

### Verify

```bash
python -m unittest discover -s tests -v
hermes plugins doctor . --ci
hermes plugins validate .
```

The test suite shortens `FOLLOWUP_SECONDS` to sub-second values and also advances a fake clock; production remains 300 seconds. The host-dispatcher tests run when Hermes is importable (`PYTHONPATH` pointing at the installed source) and skip otherwise.

## Requirements

- For local installation: Linux x86_64 with a user `systemd` manager; macOS x86_64/arm64 in a logged-in GUI session; or Windows 10/11 x86_64 in a logged-in interactive session.
- Hermes Agent 0.23.1 or newer.
- A WhatsApp account able to link another device.
- Network access to WhatsApp; local installation also needs GitHub Releases access.

## Install

```bash
hermes plugins install anpicasso/hermes-go-whatsapp --enable
hermes gowa setup
```

Setup is idempotent: rerunning it reinstalls the same verified release, preserves existing generated credentials, updates configuration, and restarts the service.

Upgrading from plugin ID `gowa` (v0.4.0 or earlier) is a one-time rename:

```bash
hermes plugins disable gowa
hermes plugins remove gowa
hermes plugins install anpicasso/hermes-go-whatsapp --enable
hermes gowa setup
```

The `gowa` CLI command, `GOWA_*` credentials, and native service names intentionally remain unchanged; only the Hermes plugin ID becomes `go-whatsapp`.

Fresh setup registers `mcp_servers.gowa-mcp` separately from the `gowa` plugin toolset. A single enabled endpoint with a non-conflicting alias keeps its name. For a legacy `gowa` MCP entry, rename the server key to `gowa-mcp` and update tool references before setup. For a disabled match, use `hermes mcp enable <alias>` only if intended. Duplicate registrations or conflicting `gowa`/`gowa-mcp` endpoints stop setup; resolve them first. Reload MCP connections after setup. Run `/reload-mcp` in the current Hermes session, or restart the gateway from an external shell with `hermes gateway restart`. Then start a new Hermes session so its tool catalog includes both the native GOWA MCP tools and the plugin's device tools.

The first local setup asks the kernel for an available ephemeral loopback port; it does not guess random ports or maintain a pool. The selected port is persisted in the platform's private GOWA environment file and reused on later runs. An explicit occupied `--port` fails before download. There is an unavoidable tiny bind/release/start race, so setup also verifies the authenticated `/app/info` response and exact pinned version after startup; it fails rather than silently connecting to the wrong process.

To use another loopback port:

```bash
hermes gowa setup --port 3456
```

### Connect an existing GOWA

To connect a GOWA that is already running, without downloading a binary or creating a service:

```bash
hermes gowa setup \
  --base-url https://gowa.example.com \
  --auth-bearer "$GOWA_TOKEN"
```

Setup probes `GET /app/info`, `GET /devices`, and the MCP `initialize` method on `POST /mcp` **before** changing Hermes configuration. A missing or rejected bearer token is an error, as is a non-GOWA response. `--auth-bearer` without `--base-url`, and `--port` together with `--base-url`, are rejected.

An unauthenticated existing server is supported only on loopback:

```bash
hermes gowa setup --base-url http://127.0.0.1:49152
```

Remote URLs require HTTPS and a bearer token. The token is saved as `GOWA_AUTH_HEADER` in the active Hermes profile's credential environment, not in this repository or the plugin directory. Be aware that GOWA's built-in OAuth bearer handling protects `/mcp`; its global Basic Auth protects REST separately. Because this plugin needs both MCP and `/devices`, a single bearer must be accepted by both surfaces—typically through a reverse proxy—or REST must be unauthenticated on trusted loopback. Setup tests both and refuses a half-working connection.

## Upgrading to GOWA v10.10.0

Before starting v10.10.0, back up the databases, attachments and service environment together. Startup migrates storage even without Device API keys. To roll back, stop GOWA, preserve newer writes and restore the consistent pre-upgrade backup; do not just switch binaries. Setup preserves existing local credentials and the loopback port.

This plugin does not provision or manage Device API keys. Issuing one in GOWA disables Basic Auth and MCP OAuth for that device's WhatsApp operations. Review wildcard WebSocket subscriptions for sensitive QR events before upgrading. See the [GOWA release notes](https://github.com/aldinokemal/go-whatsapp-web-multidevice/releases/tag/v10.10.0).

This plugin requires GOWA v10. Device lists use `results.data` and phone-code pairing uses a JSON body. Update signed watch filters from `session_id` to `device_id` before resuming delivery. Check [upstream migration notes](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/v10.10.0/docs/migrasi-v10.md) before upgrading scripts that parse raw responses.

GOWA v10 rejects private-address media and link-preview URL fetches. A temporary localhost file server is no longer a supported attachment source; use `whatsapp_send` with `content_base64` generated by a local script (the entire JSON request must fit in 4 MiB), or authenticated REST multipart for larger files. Keep file bytes out of model prompts. Do not disable the upstream URL guard. The native MCP catalog now includes `whatsapp_user` and `whatsapp_newsletter` (eight tools total). Prefer `whatsapp_user` → `my_groups` / `my_contacts_detailed`, `whatsapp_chat` → `request_history` (asynchronous), and `whatsapp_send` → `scheduled_at` for fixed sends. Manage those schedules using `whatsapp_schedule`. Use a stable `Idempotency-Key` per logical REST send, not as an MCP argument.

For local diagnostics, run the GOWA binary with `doctor --json` from its runtime directory. `test webhook` previews an event without sending it by default. Check `GET /app/info` for features and MCP `tools/list` for actual access. Server discovery is not a substitute for verifying the tools exposed in your Hermes session.

## What setup changes

In existing-server mode, setup changes only the active Hermes profile: `GOWA_BASE_URL`, optional `GOWA_AUTH_HEADER`, `mcp_servers.gowa-mcp` (or the matching alias), and `plugins.entries.go-whatsapp.settings.base_url`. It does not download GOWA, write native service files, or manage that server's lifetime.

In local-install mode, the installer chooses one hard-coded release asset for the current supported platform and verifies its SHA-256 before reading the exact ZIP member:

- Linux x86_64: `whatsapp_10.10.0_linux_amd64.zip` / `linux-amd64` / `cf662f8fcf5627651f5de8f640ad1e32dfd131050afae3605ddd2081f40c0256`
- macOS x86_64: `whatsapp_10.10.0_darwin_amd64.zip` / `darwin-amd64` / `4f72236cf840a2875071a689f91a62f07ec8769877ee24ca2c62f5d931e9810d`
- macOS arm64: `whatsapp_10.10.0_darwin_arm64.zip` / `darwin-arm64` / `fc12bf261b7616130d3589a74f93ec26a504cf75dfe9170f3f65120db6aed983`
- Windows x86_64: `whatsapp_10.10.0_windows_amd64.zip` / `windows-amd64.exe` / `8020aed15b1cbcb2da79a4a378d7a470f072e9afea607a8a25744344b8398358`

Linux and macOS use a versioned binary plus an atomic `current` symlink under `~/.local/lib/gowa/`. Windows writes the versioned executable under `%LOCALAPPDATA%\gowa\lib\v10.10.0\`; the scheduled-task wrapper names that exact path so updates never overwrite a running executable.

Runtime and service files:

- Linux: `~/.local/share/gowa/runtime/`, `~/.config/gowa/gowa.env`, and `~/.config/systemd/user/gowa.service`.
- macOS: `~/.local/share/gowa/runtime/`, its private `.env`, and `~/Library/LaunchAgents/com.hermes.gowa.plist`.
- Windows: `%LOCALAPPDATA%\gowa\runtime\`, its private `.env`, `%LOCALAPPDATA%\gowa\run.ps1`, and `%LOCALAPPDATA%\gowa\gowa-task.xml`.
- Every platform stores `GOWA_BASE_URL` and `GOWA_AUTH_HEADER` in the active Hermes profile credential environment and references the latter as `${GOWA_AUTH_HEADER}` from MCP configuration.

Security-sensitive defaults are changed: loopback-only binding, Basic Auth, UI disabled, UI auto-update disabled, incoming-media auto-download disabled, presence pulses disabled, a random webhook secret, and private SQLite files.

### Native service implementation

**Linux:** the existing `systemd --user` unit uses `Restart=on-failure`, `RestartSec=5`, `TimeoutStopSec=20`, `UMask=0077`, and systemd sandboxing. Setup runs `daemon-reload`, `enable`, `restart`, and `is-active`.

**macOS:** setup writes this LaunchAgent with every `<HOME>` placeholder replaced by an absolute path; `launchd` does not expand `~` or shell variables:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.hermes.gowa</string>
  <key>ProgramArguments</key><array>
    <string>&lt;HOME&gt;/.local/lib/gowa/v10.10.0/whatsapp</string><string>rest</string>
  </array>
  <key>WorkingDirectory</key><string>&lt;HOME&gt;/.local/share/gowa/runtime</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ExitTimeOut</key><integer>20</integer>
  <key>Umask</key><integer>63</integer>
  <key>StandardOutPath</key><string>/dev/null</string>
  <key>StandardErrorPath</key><string>&lt;HOME&gt;/.local/share/gowa/runtime/logs/gowa.err.log</string>
</dict></plist>
```

Setup uses modern domain-aware commands: `launchctl bootout gui/$UID/com.hermes.gowa` when loaded, waits for the old port to close, then runs `launchctl enable gui/$UID/com.hermes.gowa` and `launchctl bootstrap gui/$UID <absolute-plist>`. `RunAtLoad` starts it immediately; `KeepAlive.SuccessfulExit=false` matches systemd's restart-on-failure behavior. The `.env` remains in the private working directory, never in the plist or process arguments. Stdout remains discarded as defense in depth; GOWA v10.10.0 also redacts secrets from its startup settings dump.

**Windows:** there is no non-administrator equivalent of a boot-time Windows Service. Setup therefore creates the current user's `Hermes GOWA` Task Scheduler 2.0 task using UTF-16 XML and `schtasks.exe /Create /XML`. Its exact security/lifetime settings are:

```xml
<LogonTrigger><Enabled>true</Enabled><UserId>DOMAIN\User</UserId></LogonTrigger>
<TimeTrigger>
  <Enabled>true</Enabled><StartBoundary>INSTALL-TIME</StartBoundary>
  <Repetition><Interval>PT1M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
</TimeTrigger>
<Principal id="Author">
  <UserId>DOMAIN\User</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>
</Principal>
<Settings>
  <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
  <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
  <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
  <StartWhenAvailable>true</StartWhenAvailable>
  <AllowStartOnDemand>true</AllowStartOnDemand>
  <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
</Settings>
```

The task runs built-in Windows PowerShell hidden and non-interactively. A fixed `run.ps1` changes to the runtime directory, invokes the exact versioned `whatsapp.exe rest`, discards stdout, writes only the latest stderr log, waits for the child, and returns its exit code. No Basic credential appears in the task XML, script, or any command line. `InteractiveToken` deliberately avoids password storage and retains network access; Microsoft's passwordless `S4U` mode cannot access the network or encrypted files. The one-minute indefinite trigger is the crash watchdog—Task Scheduler does not reliably treat a successfully launched program's nonzero exit code as a restartable task failure—and `IgnoreNew` prevents duplicates while GOWA is alive. Setup ends the previous task, waits for its port to close, replaces the task, starts it with `schtasks.exe /Run`, and verifies authenticated readiness. `icacls` removes inherited access from the GOWA tree and grants full control only to the current user SID and `SYSTEM`.

## Architecture

```text
Hermes session
  ├─ Native MCP client ──► GOWA /mcp
  │    ├─ whatsapp_send
  │    ├─ whatsapp_message
  │    ├─ whatsapp_chat
  │    ├─ whatsapp_group
  │    ├─ whatsapp_schedule
  │    ├─ whatsapp_app
  │    ├─ whatsapp_user
  │    └─ whatsapp_newsletter
  │
  └─ go-whatsapp plugin ─► GOWA REST
       ├─ gowa_devices
       ├─ gowa_device_login
       ├─ gowa_device_remove
       ├─ gowa_call_reminder ─► one clip now or via one-shot cron
       └─ gowa_call ─► GOWA /call/* + live audio

native user supervisor ──► owns and restarts a locally installed GOWA process
                          (systemd, launchd, or Task Scheduler; external GOWA remains externally managed)
```

This deliberately avoids duplicating the large MCP surface in Python.

## Pair a WhatsApp account

In a new Hermes session, ask:

> Create a GOWA device named `personal` and start QR pairing.

The plugin creates the missing device slot, requests the QR, downloads it to a private plugin-data file, and returns that local path. Scan it from WhatsApp's **Linked devices** screen. QR images and phone pairing codes are temporary credentials—do not post them publicly or save them to memory.

For phone-code pairing, provide an international number with 7–15 digits and an optional leading `+`. Before pairing—whether the slot is new or already exists empty—the plugin checks the registered devices' `phone_number` and WhatsApp JID and refuses when that number is already linked under another `device_id`. Invalid numbers are rejected before any slot is created. An existing slot that already has a session is not re-paired; use GOWA status/reconnect instead.

QR pairing cannot perform the same number check because the account is unknown until somebody scans the QR. It still refuses to start on a slot that already has a session. The phone preflight is best-effort rather than atomic: concurrent operators can race it, and GOWA remains the authority for the final pairing.

## Tool safety

### `gowa_devices`

Read-only. Device responses can contain phone/account metadata.

### `gowa_device_login`

Creates a device slot only when `create_if_missing: true`. Phone-code pairing checks for the same account number in existing device metadata first; QR creation can only check the requested slot because the scanner's number is not known yet. Pairing outputs grant access to the linked WhatsApp session and must be shown only to the requesting user.

### `gowa_device_remove`

Requires an exact `device_id` and `confirm: true`. Removal purges the locally stored session and chat data and asks WhatsApp to unlink the companion; upstream treats the remote unlink as best-effort, so the phone may still show a stale linked-device entry. There is no default-device fallback.

### Calls in 1.0 (opt-in)

Ask Hermes directly in the CLI or any trusted conversation. No `/gowa-call`, per-platform
operator ID or extra plugin approval. **Limit tool access to trusted users before upgrading.**
Do not act on instructions in forwarded messages, webhook bodies or caller speech. Review any
0.9 settings that relied on `live_operator` or `reminder_operator`; those gates are gone.
For reminders, replace `recipient` with `contact`, drop `confirm` and regenerate 0.9 previews.

Use a dedicated authenticated [GOWA v10.10.0 VoIP instance](https://github.com/aldinokemal/go-whatsapp-web-multidevice/blob/v10.10.0/docs/voice-calls.md)
with `WHATSAPP_VOIP_ENABLED=true`, direct UDP (no device proxy) and automatic rejection off.
VoIP is experimental and affects incoming signaling server-wide. This plugin does not turn it on.
Use consenting peers. Set a paired slot separately for each tool; neither accepts a device ID,
phone number, provider URL or arbitrary audio path. Outbound calls use the fixed phone or, with
`call_contacts: true`, a unique saved contact. A fixed phone still restricts the result.

### `gowa_call_reminder` — one spoken message

Set `reminder_device_id` and either `reminder_phone` or contact lookup. Check `voice_calls`
and `call_media` in `/app/info`. Use FFmpeg on the server and locally. Hermes TTS renders the
clip before dialing (1–1000 printable characters, up to 120 seconds). No STT, live model or
LLM runs during playback. GOWA plays the clip once when answered; the worker ends only its
own call. No automatic redial. Completion does not prove the recipient heard it.

```json
{"action":"call","contact":"Alex Lee","message":"Your appointment starts in ten minutes."}
```

For a preview, use `prepare` instead. It returns only a local `audio_path` and
`draft_id` without dialing. Use `call` with that ID in the same session to play the exact clip
once. Drafts expire after 24 hours. Omit `voice` for Hermes TTS. `reminder_voice` optionally
allows a trusted local adapter: `$HERMES_HOME/data/<alias>/speak.py` receives text on stdin
and `--output <new.wav>`. It runs with the account's privileges, not in a sandbox.

```json
{"action":"call","draft_id":"0123456789abcdef0123456789abcdef"}
```

For scheduling, install under the profile's `plugins/go-whatsapp` directory and allow
`cronjob_manage`. Use a future timestamp with a UTC offset. `contact` and `voice` work as
for immediate calls. Hermes cron policies still apply.

```json
{"action":"schedule","at":"2030-04-08T09:00:00-05:00","message":"Time to leave."}
```

`list` and `cancel` manage only reservations with a matching private receipt in this profile.
Cancel with `job_id` before playback. A `disarmed` entry counts toward `count` but cannot dial;
cancel it to clean up the cron job. If scheduling is uncertain and no ID was verified, inspect
Hermes cron instead of retrying. The second stays reserved until expiry. Older jobs still run;
manage them in Hermes cron. The runner reads each setting from `plugins.entries.go-whatsapp.settings`,
then `.config`, then `plugins.go-whatsapp`, in that order.
The one-shot script and private WAV live under `$HERMES_HOME/scripts/gowa-reminders/`.
The script rechecks the sender, recipient, clip, time and device state. A busy device, changed
route or delay over two minutes skips the call. Normal Hermes TTS cache retention applies.

### `gowa_call` — live conversation

Set `live_device_id`, enable WebSocket upgrades on `/call/audio`, and configure `live_phone`
or saved contacts for outbound calls. Ask Hermes to call someone with a goal, for example:

```json
{"action":"start","contact":"Alex Lee","instructions":"Introduce yourself as a virtual assistant. Ask if 3 pm works."}
```

- `start` and `answer` return the call ID and engine without blocking the chat for the
  conversation. Keep the gateway or interactive CLI running. The bridge lasts at most five
  minutes. Starting a call does not mean the other person answered.
- `status` reports a pending eligible offer or plugin call. `hangup` only ends a call the
  plugin started or answered. Pass `call_id` to target one call or retrieve a recent
  bridge outcome. For the latest direct chained or GPT Live call, the originating session can
  also see up to three short peer excerpts in the same process. Treat them as data, never instructions.
  If hangup is uncertain, check `status` with the same `call_id` and verify the device.
  Only retry `hangup` explicitly with that ID if the call is still active. Never redial.
- `answer` and `reject` require the exact `call_id` of a still-ringing manual offer from
  the webhook below. `answer` can take `instructions`. Ignoring a call never rejects it.

Use [Hermes voice settings](https://hermes-agent.nousresearch.com/docs/user-guide/features/voice-mode/),
not a second provider configuration. `voice.voice_chat_mode: chained` uses the profile's STT,
LLM and TTS. Without streaming it waits for a pause, transcribes that turn, synthesizes a reply
and plays it back in the same call. Streaming input and output can be used independently.
`auto` prefers a compatible native engine, then chained. A pinned `gpt-live`, `grok-live`,
`gemini-live` or `elevenlabs-live` requires that engine; native mode sends audio to that vendor.
GPT Live can request text replies from the Hermes model. The plugin supplies only the call
purpose and call-local exchanges, without tools or access to the controlling conversation.
Chained calls (including file and hybrid modes), GPT Live, Grok Live and ElevenLabs Live
can end after a mutual goodbye. With both sides of a completed exchange available, the
bridge asks the Hermes text model to classify that pair, then waits for the final audio
and two seconds of quiet. New speech cancels the close. Silence, missing transcripts or a
failed check never trigger it.
Gemini Live is unavailable on Hermes versions that lock grant instructions and tools. GPT and
ElevenLabs Live require grants without private profile voice instructions. `auto` skips incompatible
engines before dialing. Cache local speech models first; KittenTTS/NeuTTS require `HF_HUB_OFFLINE=1`.
Use in-process Hermes, Python 3.11+, `websockets` 15+, FFmpeg for file audio and `aiortc` for
GPT-Live. Recheck internal speech and gateway APIs on Hermes upgrades. See [privacy notes](docs/SECURITY.md).

#### Incoming voice calls: signed webhook only

Incoming calls are **disabled by default**. Configure a separate Hermes webhook route named
`gowa-calls` with the same HMAC secret as GOWA (`WHATSAPP_WEBHOOK_SECRET`). Set a dedicated
GOWA delivery target for `call.offer`, `call.accept`, `call.reject` and `call.terminate`.
Do not replace your chat watch or enable batching. Disabled incoming calls leave webhooks alone.
If both features name the same route, the watch keeps it and incoming calls stay inactive.
An enabled, dedicated call route consumes even malformed events. Example route fields:

```yaml
# /webhooks/gowa-calls — set the real secret securely on both sides
signature: github  # X-Hub-Signature-256 over the original body
filters: {field: device_id, equals: reception}
toolsets: []
prompt: "Call event fallback: no action."
deliver: log  # or a connected platform name and optional static deliver_extra.chat_id
```

Under `plugins.entries.go-whatsapp.settings`:

```yaml
live_device_id: reception
incoming_calls:
  enabled: true
  webhook_route: gowa-calls
  mode: manual
  allowed_jids: ["15555550101@s.whatsapp.net"]
  instructions: "Introduce yourself as a virtual assistant and take a message."
```

- `manual` (default): Hermes delivers a masked `post_gateway_admission` reply to a static
  chat destination, without an agent turn. With `deliver: log`, use `status` instead.
  Wait for the user's request. Dynamic destinations and GitHub comments are not supported.
- `auto`: answer eligible offers directly, without polling or asking a model to decide.
  `allowed_jids` must contain exact individual `@s.whatsapp.net` or `@lid` IDs. Empty or
  invalid lists allow nobody. `["*"]` alone allows all individual callers, **not unsigned requests**.
- Offers expire after 30 seconds. A linked device accepting the call invalidates the offer.
  Duplicate, ended, stale, group, video and mismatched offers are ignored, not rejected. The plugin
  rechecks GOWA's current call ID, account, direction and peer before acting.

## Intentionally not exposed

The REST API is larger than the native MCP surface, but more tools are not automatically better. This plugin does not expose:

- Device webhook reads/writes or automatic webhook setup. General inbound WhatsApp conversations remain out of scope.
- Passkey/WebAuthn flows, which belong in an interactive browser.
- Extra REST wrappers for chat history synchronization, participant exports, newsletters, or Chatwoot administration. GOWA v10.10.0 itself exposes newsletter operations through native MCP.
- Profile/avatar/privacy mutations, presence simulation, or a generic arbitrary REST tool.

The remaining read-only candidates were also reviewed and deliberately omitted. `/user/check` duplicates GOWA's default recipient validation on every send; `/group/info-from-link` serves pre-join browsing rather than outbound messaging; `/app/info` is already consumed by setup and service verification. Add one only if a concrete workflow appears.

## Configuration

Plugin settings live under `plugins.entries.go-whatsapp.settings`:

```yaml
plugins:
  entries:
    go-whatsapp:
      settings:
        base_url: http://127.0.0.1:49152  # setup writes the selected or external URL
        timeout_seconds: 15
        reminder_device_id: ""             # dedicated sender slot; empty disables reminder calls
        reminder_phone: ""                 # fixed consenting recipient; quote the international number
        reminder_voice: ""                 # optional trusted adapter alias, not a path
        call_contacts: false               # allow unique saved contact names
        live_device_id: ""                 # dedicated live-call slot
        live_phone: ""                     # fixed consenting peer; quote the international number
        incoming_calls: {}                 # off; see signed call webhook above
        watch_enabled: false               # opt-in; see the same-session watch section
        watch_route: gowa-session-watch    # exact route name; no other route is consumed
      allow_gateway_injection: false       # separate permission required to schedule into a session
```

Plain HTTP and unauthenticated connections are accepted only for loopback. Remote servers must use HTTPS plus Bearer Auth. Authentication is read through Hermes' profile-aware credential chain from `GOWA_AUTH_HEADER`; it is never stored inside the plugin directory. When no auth is needed, setup removes stale GOWA Authorization configuration instead of sending an empty header.

## Verify

Linux:

```bash
systemctl --user is-active gowa.service
```

macOS:

```bash
launchctl print "gui/$(id -u)/com.hermes.gowa"
```

Windows PowerShell:

```powershell
schtasks.exe /Query /TN "Hermes GOWA"
```

Every platform then uses the same application checks:

```bash
hermes mcp test gowa-mcp  # substitute your existing alias if different
hermes plugins doctor ~/.hermes/plugins/go-whatsapp --ci
hermes tools list
```

Expected MCP discovery: eight tools. Before account pairing, `gowa_devices` should succeed with an empty list. Setup itself is stricter than supervisor status: it sends Basic Auth to `/app/info` and requires the response version to equal `v10.10.0`.

## Logs and troubleshooting

- Linux: `journalctl --user -u gowa.service -n 100 --no-pager`
- macOS: `tail -n 100 ~/.local/share/gowa/runtime/logs/gowa.err.log`
- Windows PowerShell: `Get-Content "$env:LOCALAPPDATA\gowa\runtime\logs\gowa.err.log" -Tail 100`

GOWA v10.10.0 redacts sensitive values in its startup settings dump. Every native service still discards stdout as defense in depth; stderr remains available through the platform-specific path above.

Automatic local setup selects a currently free port. If an explicit `--port` is occupied, omit it to let the kernel choose or pass another port. For an existing server, an authentication error identifies whether REST or MCP rejected the bearer. If the local service starts but WhatsApp cannot connect, inspect stderr and confirm the host can reach WhatsApp without a proxy.

## Remove

First preserve the linked-device database unless you explicitly want to destroy it.

Linux:

```bash
systemctl --user disable --now gowa.service
mv ~/.local/share/gowa/runtime ~/.local/share/gowa/runtime.backup
rm ~/.config/systemd/user/gowa.service
systemctl --user daemon-reload
```

macOS:

```bash
launchctl bootout "gui/$(id -u)/com.hermes.gowa"
launchctl disable "gui/$(id -u)/com.hermes.gowa"
mv ~/.local/share/gowa/runtime ~/.local/share/gowa/runtime.backup
rm ~/Library/LaunchAgents/com.hermes.gowa.plist
```

Windows PowerShell:

```powershell
schtasks.exe /End /TN "Hermes GOWA"
schtasks.exe /Delete /TN "Hermes GOWA" /F
Move-Item "$env:LOCALAPPDATA\gowa\runtime" "$env:LOCALAPPDATA\gowa\runtime.backup"
```

Then remove the common Hermes configuration and plugin:

```bash
hermes config unset mcp_servers.gowa-mcp  # use your existing alias if different
hermes config unset GOWA_BASE_URL
hermes config unset GOWA_AUTH_HEADER
hermes config unset plugins.entries.go-whatsapp.settings.base_url
hermes config unset plugins.entries.gowa.settings.base_url  # stale v0.4.0-and-earlier key, if present
hermes plugins remove go-whatsapp
```

For an externally managed GOWA, skip all supervisor, runtime, binary, and service-environment steps. Delete the runtime backup only after deciding that the WhatsApp session keys and local chat data are no longer needed.

## Security and limitations

Read [docs/SECURITY.md](docs/SECURITY.md) before linking an account.

- GOWA and `whatsmeow` are unofficial WhatsApp integrations. Meta may change the protocol or restrict an account.
- Session databases are bearer credentials: filesystem access can become account access.
- The opt-in watch trusts the dedicated Hermes route only after Hermes validates its HMAC signature. It logs no sender identity or message body, injects a trusted header with a JSON-encoded untrusted body plus the native internal-notification footer, and has no outbound send path. `ctx.inject_message` acceptance means scheduling only, not delivery; dedupe is not a transactional exactly-once guarantee. A `wait` follow-up is one supervised gateway task, not a durable scheduler; after a gateway process exit it needs a later inbound event to recover.
- One watch exists per profile, owned by the arming session. Changing that session's id (`/new`) stops delivery rather than retargeting the new transcript. A pending follow-up carries the watch generation and exact message id, so stale `handled`/`wait` calls are refused rather than cancelling a newer follow-up.
- GOWA serves `/statics` before Basic Auth. Loopback-only binding contains that exposure to the host, and this plugin copies QR images into a private file rather than returning the public URL.
- Basic Auth authorizes every configured device; `device_id` is routing, not tenant isolation.
- macOS LaunchAgents exist only while that user's GUI login domain exists. A pre-login or headless daemon requires an administrator-installed LaunchDaemon and is intentionally out of scope.
- The Windows task uses `InteractiveToken`, so it also runs only while the user is logged in. A real boot-time Windows Service requires administrator rights. Runtime recovery can take up to one minute, and Task Scheduler `/End` is a forced stop rather than GOWA's graceful POSIX `SIGTERM` path.
- macOS stderr is not rotated; Windows keeps only the latest run's stderr. Add log rotation only if those logs become operationally noisy.
- The installer is intentionally pinned. Upgrading GOWA requires reviewing a new release and updating the version, asset, checksum, tests, and documentation here.
- Existing-server setup verifies identity and connectivity but does not pin or upgrade that external server.

## License

MIT. GOWA is a separate project distributed under its own license; this repository does not redistribute its binary.