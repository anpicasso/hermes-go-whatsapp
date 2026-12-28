# Security model

This plugin connects to a GOWA process that holds WhatsApp linked-device keys. It can install that process locally or use an existing server. Treat its runtime directory, access token, and pairing material as credentials.

## Trust boundaries

- **Hermes → local GOWA:** authenticated HTTP on loopback. The generated Authorization value lives in the active Hermes profile `.env` and is referenced from MCP configuration through `${GOWA_AUTH_HEADER}`.
- **Hermes → existing GOWA:** HTTPS plus Bearer Auth when remote; unauthenticated HTTP is allowed only on loopback. Setup verifies both REST and MCP before saving the connection.
- **GOWA → WhatsApp:** an unofficial `whatsmeow` session. It is not operated, supported, or guaranteed by Meta.
- **GOWA → Hermes watch route:** GOWA signs the raw webhook body with `X-Hub-Signature-256`; Hermes validates the HMAC before `pre_gateway_dispatch` sees the event. The plugin consumes only the exact configured `webhook/<route>` and treats every body as untrusted data. The route is not a general inbound gateway; the watch has no outbound send path.
- **Live calls:** Only grant `gowa_call` to trusted users. 1.0 removes the plugin's user-ID gate and extra approval. Hermes controls tool access. Use consenting peers and disclose automation. The bridge uses only the one-use `audio_token` from its own start/answer. When a result is uncertain check the device; never automatically retry.
- **Incoming calls:** Off by default. Use a dedicated, HMAC-authenticated `github` route on the in-process Hermes gateway. The plugin relies on the gateway to verify raw bytes before dispatch. Never share the secret with other producers. An offer is scoped to the device, caller, route and exact ringing call ID; a manual decision consumes it once. Only explicit `auto` answers without a user request. `["*"]` opens the caller list, not the endpoint. Anyone eligible can incur voice-provider costs. Keep notice destinations private and static. Hermes delivers a masked reply through `post_gateway_admission`, not a direct adapter send. An enabled watch owns its route even if calls are misconfigured to share it. The plugin stores short-lived call IDs, state and routing metadata (including JIDs) in the profile's private watch database. Expired rows are pruned on subsequent call activity. No audio tokens or peer excerpts are stored there. The latest direct chained or GPT Live call can return short, untrusted peer excerpts from memory to the originating session via `status(call_id)`; Hermes may retain tool results.
- **Voice data:** The caller gets no tools or controlling chat history. Use only public facts in call and profile voice instructions. Chained calls submit speech to the configured STT, text to the LLM and replies to TTS. File-based speech can use temporary audio and Hermes caches. Native engines receive audio directly. GPT Live can also use the configured Hermes text model for the opening and delegated questions. Across voice modes, each completed peer/reply pair with available transcripts may be sent to that model for a separate mutual-goodbye check. The check receives only the pair, not call instructions or history; no agent tools are run. Provider billing, logging and retention may apply.
- **Voice reminders:** VoIP is server-wide. Isolate the sender from personal accounts. Hermes TTS or the explicitly configured local adapter receives the requested text; the private one-use WAV is not encrypted. Protect the Hermes profile and its backups. The private receipt includes the saved contact name when used. Cancellation consumes the WAV before removing the cron job; if removal is uncertain, check Hermes cron. The runner stores a digest, not speech text, phone numbers or credentials. The media token goes only to `/call/media` in a header.
- **Interactive drafts:** Protect private preview WAVs, metadata and backups. A draft binds the clip to its session and route. Only enable a local `speak.py` adapter you trust; it runs with the account's privileges. Names are resolved against the paired slot's saved contacts, not chat text.
- **Filesystem:** `whatsapp.db` contains device/session cryptographic material; `chatstorage.db` can contain message metadata and content. The watch stores only its slot/chat binding, owner session key/id, watch reference/generation, the latest delivered message id/time, one follow-up deadline/token, and `(slot, message id)` dedupe rows in a private plugin-data SQLite file. It does not store message bodies.
- **Pairing:** a QR image or phone code authorizes a new linked device. Anyone who obtains it before expiry may link the account.

## Installer controls

Local `hermes gowa setup`:

1. Selects one hard-coded GOWA v10.10.0 release asset for Linux x86_64, macOS x86_64/arm64, or Windows x86_64 and downloads it over HTTPS.
2. Rejects archives larger than 64 MiB.
3. Verifies the platform-specific pinned SHA-256 before reading it.
4. Reads only the exact platform binary member; it never extracts paths from the archive.
5. Installs the binary atomically into a versioned directory; Linux/macOS switch an atomic `current` symlink, while Windows points its wrapper at the exact versioned executable.
6. Generates random Basic Auth and webhook secrets on first setup and preserves them on rerun.
7. Uses a kernel-selected free port on `127.0.0.1` and disables the downloaded web UI, media auto-download, and presence pulses.
8. Stores secrets outside process arguments: Linux uses a mode-`0600` environment file; macOS uses a private working-directory `.env`; Windows uses a `.env` under an `icacls` tree limited to the current user SID and `SYSTEM`. Hermes keeps the derived Authorization header in the active profile credential environment.
9. Uses a `0077` supervisor umask on Linux/macOS and private runtime directories. SQLite remains unencrypted at rest.
10. Suppresses startup stdout on every platform as defense in depth; GOWA v10.10.0 also redacts sensitive settings.
11. Restarts with the native user supervisor: systemd on failure, launchd on unsuccessful exit, and a one-minute Task Scheduler repetition watchdog with `IgnoreNew` on Windows.

Existing-server `hermes gowa setup --base-url ...` downloads nothing and creates no service. It rejects redirects, validates URL/auth inputs, caps probe responses at 1 MiB, and checks the GOWA v10 version on `/app/info`, the `results.data` list on `/devices`, and MCP `initialize` before changing Hermes configuration. A remote URL must use HTTPS and `--auth-bearer`.

The macOS LaunchAgent and Windows `InteractiveToken` task deliberately run only while the user is logged in; boot-time/headless service requires an administrator-managed LaunchDaemon or Windows Service. Windows crash recovery can take up to one minute, and `schtasks /End` is forceful rather than a graceful POSIX signal. macOS stderr is not rotated; Windows overwrites its stderr log on each run.

## Known upstream hazards

- GOWA v10.10.0 restricts stored-file paths and delivery types; the static routes are still mounted before global Basic Auth. Keep the service on loopback, or protect static paths at an authenticated reverse proxy.
- GOWA has no per-device authorization scopes. Any valid server credential can operate on every device in that instance.
- Device webhook configuration can forward message events to arbitrary URLs and its read endpoint returns the webhook secret. This plugin exposes neither operation.
- The REST/MCP API includes destructive actions such as logout, message deletion, group changes, and device purge. Hermes tool descriptions and confirmation gates reduce accidental use but are not a sandbox.
- SQLite data is not encrypted by this project. Host access controls and backups determine confidentiality.

## Tool policy

- `gowa_devices` is read-only but may return personal metadata.
- `gowa_device_login` is permitted only for an explicit user pairing request. It validates phone-code input before creating or pairing a slot, rejects numbers already present in another device's metadata, and refuses to re-pair a slot that already has a session. QR pairing cannot deduplicate by number before the scan because the account is not known yet. The preflight is not an atomic server-side uniqueness constraint, so concurrent operators can still race it. The tool replaces the unauthenticated static QR URL with a private local file path.
- `gowa_device_remove` requires an exact identifier and `confirm: true` after explicit approval. Local purge errors fail closed; GOWA's remote WhatsApp unlink is best-effort.
- `gowa_call_reminder` requires a configured sender. A direct request can dial immediately or schedule a script-only call. Grant the tool and cron access only to trusted sessions. The worker never controls incoming calls or retries an uncertain dial. Losing a start response may leave a call in progress without an ID to hang up safely.
- `gowa_watch` is an agent-callable tool; `/gowa-watch` is an optional slash interface to the same watch. The tool derives its destination from Hermes runtime session context and rejects destination arguments and unbound callers. It binds one watch to the calling conversation, refuses another session's watch, accepts direct chats only, and schedules external text or attachment type and caption only (no file access or media locators) with a trusted static header, JSON-encoded body, and native internal-notification footer. `wait` arms one five-minute follow-up for the exact delivered message; `handled` cancels the pending token. The watch cannot send messages, authorize calls or configure webhooks. Replies, if any, are the agent's separate existing WhatsApp tools acting under the user's current authorization; the prompt tells the agent not to send without that authorization.
- There is no generic REST passthrough, webhook configuration tool, passkey tool, profile mutation tool, or Chatwoot administration tool.

## Remote deployments

The plugin refuses plain HTTP for non-loopback hosts. If you point `base_url` at another machine:

- terminate TLS with a valid certificate;
- require Bearer Auth and make the same token authorize REST and MCP; GOWA's native OAuth bearer alone covers MCP, not its Basic-protected REST routes;
- protect `/statics` as well as REST and MCP;
- use a dedicated GOWA instance for each authorization boundary;
- keep credentials out of repository files and shell history; note that a literal `--auth-bearer TOKEN` may be briefly visible in process arguments, so expand it from a short-lived environment variable and clear that variable afterward;
- set resource limits and rate limiting at the reverse proxy.

## Reporting

Open a GitHub security advisory for vulnerabilities in this plugin. Report vulnerabilities in GOWA or `whatsmeow` to their respective maintainers. Do not include live credentials, QR images, phone numbers, or session databases in an issue.