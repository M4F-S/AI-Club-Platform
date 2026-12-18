# Sovereign Agent Hub Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build and deploy a slim, zero-trust, mobile-ready multi-agent Web & PWA Command Center (`https://ops.42berlinaiclub.de`) that replaces Telegram and `Nexus` across all 8 VPS agents with multimodal chat (text, voice, photos, videos, files), live session token counters, two atomic handoff workflows, live VPS readings, a 4-layer Cron Center (~104 jobs), and proactive Web Push briefings—ready to wrap directly into `Tauri v2` (macOS) and `Capacitor` (iOS/Android).

**Architecture:** Pre-compiled Svelte 5 (Runes) static SPA (`<100 KB` gzipped, `0 MB` Node runtime on VPS) behind a `PlatformAdapter` interface, served by an async Python 3.12 FastAPI host `systemd` service (`agent-hub.service`, `<80 MiB` RSS) with SQLite WAL storage. Reaches the 5 isolated Hermes v0.21.6 `:8642` API servers via Linux network-namespace loopback sockets (zero container restarts), talks to C99 `Belya` and `Almaz` via a single-threaded Unix domain turn socket (`/run/agent-mesh/*-chat.sock`), preprocesses voice/video/images via `/usr/bin/ffmpeg` + OpenRouter Gemini Flash, and streams runs through a disconnect-resilient `Last-Event-ID` SSE event buffer.

**Tech Stack:** Python 3.12 (`FastAPI`, `uvicorn`, `aiosqlite`, `httpx`, `argon2-cffi`, `pyotp`, `webauthn`, `pywebpush`, `croniter`, `pypdf`, `docker`), Pure C99 (`-Wall -Wextra -Werror -Wpedantic`, ASan/UBSan), Svelte 5 (Runes) + TypeScript + Vite + Vitest + `marked` + `dompurify` + `lucide-svelte`, `Tauri v2` & `Capacitor 7` shell configs, `sophia-caddy` TLS 1.3 reverse proxy.

**Spec:** `docs/superpowers/specs/2026-12-18-agent-command-center-design.md`

## Global Constraints

- Steady-state backend RSS MUST remain `< 80 MiB`; no PyTorch, local Whisper model weights, MongoDB, Meilisearch, or production Node.js SSR processes may be installed on the 80%-full (`41 GB` free) VPS SSD.
- Staging media upload cache hard cap is `2.0 GiB` (`2_147_483_648` bytes) with automatic `72h` TTL eviction of raw audio/video blobs.
- Never restart, reconfigure, or touch non-target production Docker containers (ERPNext, Pharmacy B2B, Apobase, Dubai Cockpit, 42 Berlin AI Club, Gomaa, or the 5 Hermes containers); Hermes `:8642` MUST remain bound to `127.0.0.1` inside each container namespace.
- Hermes host-staged files under `<host_home>/cache/web_uploads/<safe_name>` MUST be `chown 10000:10000`, `chmod 0640`, and referenced inside prompts using container mount path `/opt/data/cache/web_uploads/<safe_name>`.
- C99 patches for `Belya` (`/opt/charness`) and `Almaz` (`/opt/almaz`) MUST run strictly on the existing single-threaded event loop with bounded `60s` HITL approval timeouts, compile with `0` warnings under `-Wall -Wextra -Werror -Wpedantic`, pass `make test` and `make test_asan`, and preserve `chattr +i` binary locks.
- Zero hardcoded personal email addresses, VPS public IPs, or raw API keys in any tracked source, test, or config file; `scrub_secrets()` MUST scrub transcripts before external LLM synthesis and before disk handoff persistence.
- Strict CSP (`default-src 'self'; script-src 'self'; object-src 'none'; frame-ancestors 'none'`) with zero `unsafe-inline` scripts and strict `DOMPurify` HTML sanitization on all rendered markdown.
- Every JS/TS build MUST pass `vite build` + `vitest run`; every Python module MUST pass `pytest -q`; mobile layouts MUST be verified at `375px` and `768px` viewports.

## Review Focus

1. **Stale Hermes container PID after container restart (`FileNotFoundError` / `ECONNREFUSED` on `/proc/<pid>/ns/net`):** `HermesNetnsTransport` must invalidate its cached PID, re-query Docker Engine once, reconnect transparently if running, or return clean `AgentOfflineError` (`HTTP 503`) if stopped — tested in **Task 3**.
2. **Client disconnect & mid-stream `Last-Event-ID` resume (iPhone Wi-Fi → 5G switch):** Server run task must keep executing when SSE client disconnects, persist sequential events (`seq = 1..N`), and replay `seq > Last-Event-ID` without gaps or duplicates on reconnect — tested in **Task 5**.
3. **Chunked upload offset mismatch, path traversal filename (`../../.ssh/authorized_keys`), or `>2.0 GiB` quota overflow:** `MediaService` must return `409` on wrong `Upload-Offset`, sanitize filenames to `<uuid8>_<safe_name>`, return `413` over per-type caps (`250 MiB` video / `50 MiB` doc-audio / `25 MiB` image), and evict expired/oldest raw blobs before exceeding `2.0 GiB` — tested in **Task 6**.
4. **Context-overflow (`>96,000` tokens) or upstream LLM failure during `Handoff & Auto-Resume`:** `HandoffService` must middle-out compact transcripts exceeding `75%` of `128,000` tokens, scrub secrets prior to LLM egress, and abort *before* archiving/resetting the session if synthesis or 5-heading validation fails — tested in **Task 7**.
5. **Stored XSS payload in agent markdown or tool output (`<img onerror=...>`, `<svg onload=...>`, `[click](javascript:...)`):** `renderSafeMarkdown()` must strip all executable HTML/SVG/attributes and dangerous URI schemes while keeping code blocks intact — tested in **Task 9**.

---

## File Structure

- **Backend (`agent-hub/backend/`):**
  - `pyproject.toml` — Python 3.12 package & dependencies (`fastapi`, `uvicorn`, `aiosqlite`, `httpx`, `argon2-cffi`, `pyotp`, `webauthn`, `pywebpush`, `croniter`, `pypdf`, `docker`, `pytest`, `pytest-asyncio`).
  - `app/config.py` — `Settings` dataclass loaded from environment variables (paths, bind hosts, quotas, provider URLs/keys).
  - `app/scrubber.py` — `scrub_secrets(text: str) -> str` regex + env-value token sanitizer.
  - `app/db.py` — Async SQLite WAL connection helper + idempotent schema migrations (`users`, `auth_sessions`, `passkey_credentials`, `login_attempts`, `audit_log`, `runs`, `run_events`, `uploads`, `handoffs`, `metrics_history`, `inbox_items`, `push_subscriptions`, `copilot_approvals`).
  - `app/auth.py` — Argon2id hashing, RFC 6238 TOTP, WebAuthn Passkey ceremony helpers, dual Cookie (`__Host-ah_session` + `X-CSRF-Token`) & `Bearer` device-token auth dependencies, 15-min step-up guard, rate-limit lockout.
  - `app/seed_admin.py` — CLI bootstrap tool creating initial admin account + provisioning TOTP URI.
  - `app/adapters/base.py` — `AgentInfo`, `SessionSummary`, `TokenUsage`, `RunEvent`, `TranscriptTurn`, and abstract `AgentAdapter`.
  - `app/adapters/hermes.py` — Netns loopback socket dialer + Hermes `:8642` HTTP/SSE & read-only `state.db` adapter for `toy`, `old`, `coin`, `candy`, `pencil`.
  - `app/adapters/c99_socket.py` — Async Unix-socket NDJSON adapter for `belya` and `almaz`.
  - `app/adapters/ops_copilot.py` — Hardened v4 `Ops Copilot` tool loop (`ALLOW` read tools + SQLite single-claim `ApprovalCard` action tools).
  - `app/services/run_manager.py` — Background `asyncio.Task` run coordinator, `seq` ring buffer + `run_events` persistence, `after_seq` SSE generator, HITL approval & stop forwarders.
  - `app/services/media.py` — `5 MiB` chunked upload state machine, `/usr/bin/ffmpeg` audio/video processor, OpenRouter `google/gemini-2.5-flash` STT & Vision caller, container path translator, `2.0 GiB` / `72h` reaper.
  - `app/services/handoff.py` — Out-of-band transcript reader, middle-out overflow compactor, secret-scrubbed 5-section synthesizer, atomic `fsync` writer, and 4-phase `auto_resume` orchestrator.
  - `app/services/vps_metrics.py` — `/proc`, `statvfs`, Docker Engine, and `systemd` sampler + 48h history writer.
  - `app/services/cron_collector.py` — 4-layer normalizer (Hermes `jobs.json`/`executions.db`, C99 `cron_jobs`, `systemctl list-timers`, host `crontab`/`/etc/cron.d`) + Hermes job pause/resume/run proxy.
  - `app/services/inbox_push.py` — Noise-filtered briefing poller, `/api/internal/alerts` handler, and RFC 8291 VAPID Web Push sender.
  - `app/routers/{auth,agents,runs,uploads,handoffs,ops}.py` & `app/main.py` — FastAPI routes, CSP middleware, and static SPA mount.
- **C99 Daemon Bridge (`agent-hub/c99-bridge/`):**
  - `chat_socket.h`, `chat_socket.c`, `test_chat_socket.c` — Drop-in C99 single-threaded Unix socket chat/session/60s-approval module + standalone C99/ASan unit test suite for `/opt/charness` (`Belya`) and `/opt/almaz` (`Almaz`).
- **Frontend (`agent-hub/frontend/`):**
  - `package.json`, `vite.config.ts`, `tsconfig.json`, `index.html`, `public/manifest.webmanifest`, `public/sw.js`.
  - `src/lib/platform/{types.ts,web.ts,tauri.ts,capacitor.ts,index.ts}` — `PlatformAdapter` DI layer.
  - `src/lib/api/{types.ts,client.ts,sse.ts,uploader.ts,demoTransport.ts}` — REST client, `Last-Event-ID` SSE stream reader, `5 MiB` `File.slice()` chunk uploader, and App Store Guideline 2.1 offline Demo Mode transport.
  - `src/lib/markdown.ts` — `marked` + strict `DOMPurify` sanitizer.
  - `src/lib/stores/{auth.svelte.ts,chat.svelte.ts,ops.svelte.ts}` — Svelte 5 Runes state with `50ms` `requestAnimationFrame` token batching.
  - `src/components/{AppShell.svelte,LoginView.svelte,AgentSidebar.svelte,ChatPane.svelte,VirtualMessageList.svelte,Composer.svelte,TokenGauge.svelte,HandoffToolbar.svelte,HandoffDrawer.svelte,ApprovalCard.svelte,VpsView.svelte,CronView.svelte,InboxView.svelte,SettingsView.svelte}`.
- **Native Shell Configs & Deploy (`agent-hub/shells/`, `agent-hub/deploy/`):**
  - `shells/macos-tauri/tauri.conf.json`, `shells/mobile-capacitor/capacitor.config.ts`.
  - `deploy/agent-hub.service`, `deploy/install_c99_bridge.sh`, `deploy/smoke_verify.py`, `deploy/cutover.sh`.

---

### Task 1: Backend Core, SQLite WAL Store, Secret Scrubber & Zero-Trust Auth

**Files:**
- Create: `agent-hub/backend/pyproject.toml`
- Create: `agent-hub/backend/app/__init__.py`
- Create: `agent-hub/backend/app/config.py`
- Create: `agent-hub/backend/app/scrubber.py`
- Create: `agent-hub/backend/app/db.py`
- Create: `agent-hub/backend/app/auth.py`
- Create: `agent-hub/backend/app/seed_admin.py`
- Create: `agent-hub/backend/app/routers/auth.py`
- Create: `agent-hub/backend/app/main.py`
- Test: `agent-hub/backend/tests/test_auth_and_scrubber.py`

**Interfaces:**
- Produces:
  - `Settings` in `app.config` (`db_path`, `upload_dir`, `max_upload_cache_bytes=2_147_483_648`, `opencode_base_url`, `opencode_api_key`, `openrouter_base_url`, `openrouter_api_key`, `internal_alert_token`, `vapid_private_key`, `vapid_public_key`, `secure_cookies: bool`).
  - `scrub_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str` in `app.scrubber`.
  - `Database` (`async init()`, `connect()`) in `app.db`.
  - `require_principal(request: Request) -> Principal` and `require_step_up(principal: Principal) -> Principal` (`Principal(user_id, username, auth_mode, csrf_token, last_mfa_at)`) in `app.auth`.
  - Auth routes: `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/auth/me`, `POST /api/auth/step-up`, `GET /api/auth/devices`, `DELETE /api/auth/devices/{session_id}`, `POST /api/auth/passkeys/register/{options,verify}`, `POST /api/auth/passkeys/login/{options,verify}`.

- [ ] **Step 1: Scaffold `pyproject.toml` and write failing auth & secret-scrubber tests**

Create `agent-hub/backend/pyproject.toml` with the declared dependencies and create `agent-hub/backend/tests/test_auth_and_scrubber.py` asserting:
```python
def test_scrub_secrets_redacts_provider_and_env_tokens():
    raw = "keys: sk-ant-api03-ABCDEF1234567890abcdef1234567890 sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwx 123456789:AAHabcdefghijklmnopqrstuvwx12345678 custom_secret_val"
    cleaned = scrub_secrets(raw, extra_secrets=["custom_secret_val"])
    assert "sk-ant-" not in cleaned
    assert "sk-proj-" not in cleaned
    assert "AAHabcdef" not in cleaned
    assert "custom_secret_val" not in cleaned
    assert "[REDACTED]" in cleaned

@pytest.mark.asyncio
async def test_login_requires_totp_enforces_csrf_on_cookie_and_allows_bearer_for_native(tmp_path):
    # 1. Seed admin with password + TOTP secret
    # 2. Password with wrong TOTP -> 401; 5 failures -> 429 lockout
    # 3. Valid password + pyotp.TOTP(secret).now() with client_type="web" -> sets cookie + returns csrf_token
    # 4. Mutating POST with cookie but missing X-CSRF-Token -> 403; with X-CSRF-Token -> 200
    # 5. client_type="native" -> returns opaque bearer token; Authorization: Bearer <tok> passes without cookie/CSRF
    # 6. CSP header on responses forbids unsafe-inline in script-src
```

- [ ] **Step 2: Set up local test venv and run pytest to verify failure**

Run: `cd agent-hub/backend && python3 -m venv .venv && .venv/bin/pip install -e ".[dev]" && .venv/bin/pytest tests/test_auth_and_scrubber.py -v`
Expected: FAIL (`ModuleNotFoundError` / missing `app.scrubber`, `app.auth`).

- [ ] **Step 3: Implement `config.py`, `scrubber.py`, `db.py`, `auth.py`, `seed_admin.py`, `routers/auth.py`, and `main.py`**

Implement:
- `scrub_secrets()` matching Anthropic (`sk-ant-[A-Za-z0-9_-]{20,}`), OpenAI (`sk-(?:proj-)?[A-Za-z0-9_-]{32,}`), OpenRouter (`sk-or-v1-[a-f0-9]{48,}`), OpenCode (`oc_sk_[A-Za-z0-9_]{24,}`), GitHub (`gh[pousr]_[A-Za-z0-9]{30,}`), AWS (`(?:AKIA|ASIA)[0-9A-Z]{16}`), Telegram bot tokens (`\b\d{8,11}:[A-Za-z0-9_-]{35}\b`), and non-empty `extra_secrets`.
- `Database.init()` enabling `PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;` and creating all hub SQLite tables.
- Argon2id + `pyotp` (`valid_window=1`) + `webauthn` challenge verification, 5-attempt / 15-minute lockout, SHA-256 hashed session tokens in `auth_sessions`, CSRF double-check for cookie auth, 15-minute `last_mfa_at` check in `require_step_up`, and strict CSP middleware in `main.py`.

- [ ] **Step 4: Run pytest to verify all auth, lockout, CSRF, Bearer, and CSP tests pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_auth_and_scrubber.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend
git commit -m "feat(hub-auth): add FastAPI core, SQLite WAL schema, secret scrubber, and 2FA dual auth"
```

---

### Task 2: Sovereign C99 Single-Threaded Chat Socket Bridge (`Belya` & `Almaz`)

**Files:**
- Create: `agent-hub/c99-bridge/chat_socket.h`
- Create: `agent-hub/c99-bridge/chat_socket.c`
- Create: `agent-hub/c99-bridge/test_chat_socket.c`
- Create: `agent-hub/c99-bridge/Makefile`

**Interfaces:**
- Consumes (from existing Belya/Almaz C99 headers `belya_agent.h` / `belya_harness.h`, stubbed cleanly in standalone unit tests via header interface):
  - `belya_agent_total_tokens`, `belya_agent_save_session`, `belya_agent_load_session`, `belya_agent_clear_history`, `belya_agent_add_message`, `belya_agent_step`, `belya_harness_permission_gate`.
- Produces:
  - `ChatSocketServer *chat_socket_init(const char *sock_path, int mode)` (binds `AF_UNIX` `SOCK_STREAM` non-blocking, `chmod(sock_path, 0660)`, `listen(fd, 8)`).
  - `bool chat_socket_poll_once(ChatSocketServer *srv, BelyaHarness *harness, int accept_timeout_ms)` — handles one NDJSON command (`status`, `sessions`, `load_session`, `new_session`, `turn`) on the main thread, streaming NDJSON events (`tool.started`, `tool.completed`, `approval.requested`, `assistant.completed`, `done`) and enforcing a `60,000 ms` `poll()` timeout on `approval.requested` (auto-denying on timeout, EOF, or `{"op":"cancel"}`).
  - `void chat_socket_free(ChatSocketServer *srv)`.

- [ ] **Step 1: Write failing C99 unit & ASan tests in `test_chat_socket.c` and strict `Makefile`**

Create `Makefile` (`CFLAGS = -std=c99 -Wall -Wextra -Werror -Wpedantic -O2` and `test_asan` target with `-fsanitize=address,undefined`) and `test_chat_socket.c` testing:
1. `test_status_and_session_lifecycle`: `status`, `new_session`, `sessions`, and `load_session` over a real temp Unix domain socket (`0660` permissions verified via `stat()`).
2. `test_turn_streaming_and_tool_events`: client sends `{"op":"turn","session_id":"web_01","prompt":"hello"}`, receives `tool.started` → `tool.completed` → `assistant.completed` → `done` with token counts.
3. `test_approval_timeout_and_cancel_never_hang`: `PERM_TIER_ASK` tool emits `approval.requested`; tested with (a) `{"op":"approval","choice":"once"}` -> approved, (b) `{"op":"cancel"}` -> denied & turn aborted cleanly, and (c) short `150 ms` configurable test timeout -> auto-denied without hanging or leaking memory.

- [ ] **Step 2: Run `make test` to verify compilation/test failure**

Run: `cd agent-hub/c99-bridge && make test`
Expected: FAIL (`chat_socket.c` missing / undefined symbols).

- [ ] **Step 3: Implement `chat_socket.h` and `chat_socket.c` in strict POSIX C99**

Implement non-blocking `accept()`, bounded NDJSON line reader (`max 256 KiB` line cap), JSON string escaping without buffer overflow, sequential single-turn execution, `poll()`-bounded approval wait (`default 60000 ms`, configurable on struct for tests), and clean socket unlink on `chat_socket_free()`.

- [ ] **Step 4: Run `make test` and `make test_asan` to verify 0 warnings, 0 leaks, 100% pass**

Run: `cd agent-hub/c99-bridge && make test && make test_asan`
Expected: PASS (`0` compiler warnings, `0` ASan/UBSan errors).

- [ ] **Step 5: Commit**

```bash
git add agent-hub/c99-bridge
git commit -m "feat(c99-bridge): add single-threaded Unix socket chat and bounded 60s HITL module"
```

---

### Task 3: Unified `AgentAdapter` Base & Hermes Netns Loopback Adapter (`Toy`, `Old`, `Coin`, `Candy`, `Pencil`)

**Files:**
- Create: `agent-hub/backend/app/adapters/__init__.py`
- Create: `agent-hub/backend/app/adapters/base.py`
- Create: `agent-hub/backend/app/adapters/hermes.py`
- Test: `agent-hub/backend/tests/test_hermes_adapter.py`

**Interfaces:**
- Produces in `app.adapters.base`:
  - `AgentSpec(id, name, role, runtime_type, host_home, container_mount, uid, gid, context_limit)`
  - `TokenUsage(context_tokens, context_limit, input_tokens, output_tokens, cached_tokens, reasoning_tokens, estimated_cost_usd)`
  - `SessionSummary(id, agent_id, title, parent_session_id, updated_at, message_count, usage: TokenUsage, archived: bool)`
  - `TranscriptTurn(role, content, tool_name, token_count, timestamp)`
  - `AttachmentRef(upload_id, kind, filename, mime_type, agent_visible_path, transcript, extracted_text, image_data_urls: list[str], thumbnail_url)`
  - `RunStreamEvent(event_type, data: dict)` (`text.delta`, `thinking.delta`, `tool.started`, `tool.completed`, `approval.requested`, `usage.updated`, `run.completed`, `run.failed`)
  - `AgentAdapter` ABC (`get_status`, `list_sessions`, `create_session`, `archive_session`, `get_session_usage`, `get_transcript`, `stream_turn`, `submit_approval`, `stop_run`, `stage_upload_path`).
- Produces in `app.adapters.hermes`:
  - `HermesAdapter(spec: AgentSpec, pid_resolver: Callable[[str], int], dialer: Callable[[int, int], socket.socket] | None = None)`

- [ ] **Step 1: Write failing unit tests for `HermesAdapter` including Review Focus #1 (stale PID refresh)**

In `agent-hub/backend/tests/test_hermes_adapter.py`:
- Create a temporary SQLite `state.db` matching Hermes v0.21.6 (`sessions` and `messages` schemas) + a mock aiohttp/httpx `:8642` handler serving `/api/sessions`, `/v1/runs`, `/v1/runs/{id}/events` (SSE), `/v1/runs/{id}/approval`, `/v1/runs/{id}/stop`.
- Assert `get_session_usage()` and `get_transcript()` return exact `input_tokens`, `cache_read_tokens`, `estimated_cost_usd`, and ordered `active=1` messages.
- Assert `stage_upload_path("report.pdf")` maps `<host_home>/cache/web_uploads/<file>` → `/opt/data/cache/web_uploads/<file>`.
- **Review Focus #1 test (`test_hermes_adapter_refreshes_stale_pid_on_restart`):** First dial raises `ConnectionRefusedError` for stale PID `1111`; adapter invalidates cache, queries `pid_resolver` getting new PID `2222`, succeeds transparently; when `pid_resolver` returns `0` (container stopped), raises `AgentOfflineError`.

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_hermes_adapter.py -v`
Expected: FAIL (`ModuleNotFoundError: app.adapters.base`).

- [ ] **Step 3: Implement `adapters/base.py` and `adapters/hermes.py`**

Implement:
- `NetnsLoopbackDialer`: dedicated single-thread executor opening `/proc/{pid}/ns/net` and `/proc/self/ns/net`, calling `libc.setns(target_fd, CLONE_NEWNET)` → `sock.connect(("127.0.0.1", 8642))` → `libc.setns(host_fd, CLONE_NEWNET)` in a `try/finally` block, wired into a custom `httpx.AsyncBaseTransport` / `asyncio.open_connection(sock=connected_sock)`.
- PID cache invalidation + single retry on `OSError` / `FileNotFoundError` / `ConnectError`.
- Read-only SQLite queries (`file:{host_home}/state.db?mode=ro`) for `sessions` token counters and `messages` transcripts, plus `:8642` SSE parser mapping Hermes `/v1/runs/{id}/events` into `RunStreamEvent`.

- [ ] **Step 4: Run pytest to verify pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_hermes_adapter.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/adapters agent-hub/backend/tests/test_hermes_adapter.py
git commit -m "feat(adapters): add AgentAdapter contract and Hermes netns loopback adapter"
```

---

### Task 4: C99 Unix-Socket Python Adapter (`Belya` & `Almaz`) & Hardened `Ops Copilot` v4 Adapter

**Files:**
- Create: `agent-hub/backend/app/adapters/c99_socket.py`
- Create: `agent-hub/backend/app/adapters/ops_copilot.py`
- Create: `agent-hub/backend/app/adapters/registry.py`
- Test: `agent-hub/backend/tests/test_c99_and_ops_adapters.py`

**Interfaces:**
- Consumes: `AgentAdapter`, `RunStreamEvent`, `TokenUsage` from `app.adapters.base`; `Database` from `app.db`.
- Produces:
  - `C99SocketAdapter(spec: AgentSpec, sock_path: Path, sqlite_path: Path)` implementing `AgentAdapter`.
  - `OpsCopilotAdapter(db: Database, settings: Settings, metrics_provider, cron_provider)` implementing `AgentAdapter` with enum-validated tools and atomic single-claim SQLite `copilot_approvals` (`10m` TTL).
  - `build_agent_registry(db: Database, settings: Settings) -> dict[str, AgentAdapter]` registering all 8 agents (`toy`, `old`, `coin`, `candy`, `pencil`, `belya`, `almaz`, `ops`).

- [ ] **Step 1: Write failing tests for `C99SocketAdapter` and `OpsCopilotAdapter`**

In `tests/test_c99_and_ops_adapters.py`:
- Spin up an `asyncio.start_unix_server` fake C99 socket speaking Task 2's NDJSON protocol + temp `belya_memory.sqlite` (`sessions`, `session_messages`), verifying `stream_turn()`, `submit_approval()`, `stop_run()`, and `get_transcript()`.
- Test `OpsCopilotAdapter` with mocked LLM tool calls:
  - Read tool (`get_vps_metrics`) executes without approval prompt.
  - Action tool (`restart_agent("toy")`) emits `approval.requested` and stores row in `copilot_approvals`; concurrent double `submit_approval("once")` executes the restart callback **at most once**; unknown agent `"slc-erp-db-1"` is rejected by enum validation (`ValueError`).

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_c99_and_ops_adapters.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `c99_socket.py`, `ops_copilot.py`, and `registry.py`**

Implement async Unix socket framing in `C99SocketAdapter` (keeping a map of `run_id -> StreamWriter` while a turn is active so `submit_approval` and `stop_run` write straight back on the active turn socket), SQLite read-only `sessions`/`session_messages` queries, and `OpsCopilotAdapter` with primary OpenCode Go (`deepseek-v4-flash`) → OpenRouter (`google/gemini-2.5-flash`) fallback.

- [ ] **Step 4: Run pytest to verify pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_c99_and_ops_adapters.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/adapters agent-hub/backend/tests/test_c99_and_ops_adapters.py
git commit -m "feat(adapters): add C99 Unix-socket adapter, hardened Ops Copilot v4, and 8-agent registry"
```

---

### Task 5: Disconnect-Resilient Run Engine & `Last-Event-ID` SSE Replay Router

**Files:**
- Create: `agent-hub/backend/app/services/__init__.py`
- Create: `agent-hub/backend/app/services/run_manager.py`
- Create: `agent-hub/backend/app/routers/agents.py`
- Create: `agent-hub/backend/app/routers/runs.py`
- Modify: `agent-hub/backend/app/main.py`
- Test: `agent-hub/backend/tests/test_run_manager_sse.py`

**Interfaces:**
- Consumes: `AgentAdapter` registry, `Database`, `require_principal`, `require_step_up`.
- Produces:
  - `RunManager.start_run(agent_id: str, session_id: str, prompt: str, attachments: list[AttachmentRef]) -> str` (`run_id`).
  - `RunManager.subscribe(run_id: str, after_seq: int = 0) -> AsyncIterator[tuple[int, str, dict]]`.
  - Routes:
    - `GET /api/agents` & `GET /api/agents/{agent_id}/sessions` & `POST /api/agents/{agent_id}/sessions` & `GET /api/agents/{agent_id}/sessions/{session_id}`
    - `POST /api/agents/{agent_id}/sessions/{session_id}/runs`
    - `GET /api/runs/{run_id}/events` (reads `after_seq` query param or `Last-Event-ID` HTTP header; emits `id: <seq>\nevent: <type>\ndata: <json>\n\n` + `: keepalive\n\n` every `15s`)
    - `POST /api/runs/{run_id}/approval` & `POST /api/runs/{run_id}/stop`

- [ ] **Step 1: Write failing SSE & mobile disconnect-replay tests (Review Focus #2)**

In `tests/test_run_manager_sse.py`, write `test_sse_reconnect_replays_from_last_event_id_without_gaps_or_duplicates`:
- Start a fake 8-event slow streaming run (`seq 1..8`).
- Client 1 reads events `1, 2, 3`, then closes connection while run is still at event 4.
- Verify background run finishes all 8 events in SQLite `run_events`.
- Client 2 connects with header `Last-Event-ID: 3` (and test mid-flight reconnect at event 5): assert received sequence IDs are strictly `[4, 5, 6, 7, 8]` with zero duplicates and zero missing deltas.

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_run_manager_sse.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `RunManager` and `routers/{agents,runs}.py`**

Use per-run `asyncio.Condition` + monotonic `seq` persisted to `run_events(run_id, seq, event_type, data_json, created_at)` so subscribers read historical rows `seq > after_seq` from SQLite/memory and seamlessly transition to live condition notifications until terminal state (`run.completed` / `run.failed`).

- [ ] **Step 4: Run pytest to verify pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_run_manager_sse.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/services/run_manager.py agent-hub/backend/app/routers/agents.py agent-hub/backend/app/routers/runs.py agent-hub/backend/app/main.py agent-hub/backend/tests/test_run_manager_sse.py
git commit -m "feat(runs): add disconnect-resilient background run manager with Last-Event-ID SSE replay"
```

---

### Task 6: Chunked `5 MiB` Media Uploader, `ffmpeg` + OpenRouter STT/Vision Preprocessor & `2.0 GiB` Quota Reaper

**Files:**
- Create: `agent-hub/backend/app/services/media.py`
- Create: `agent-hub/backend/app/routers/uploads.py`
- Modify: `agent-hub/backend/app/main.py`
- Test: `agent-hub/backend/tests/test_media_uploads.py`

**Interfaces:**
- Consumes: `AttachmentRef` from `app.adapters.base`, `Database`, `Settings`.
- Produces:
  - `MediaService`:
    - `init_upload(agent_id: str, filename: str, mime_type: str, size_bytes: int) -> UploadSession`
    - `append_chunk(upload_id: str, offset: int, data: bytes) -> int`
    - `complete_upload(upload_id: str) -> AttachmentRef`
    - `enforce_quota_and_ttl(now_ts: float) -> int` (bytes freed)
  - Routes: `POST /api/uploads/init`, `PATCH /api/uploads/{upload_id}`, `POST /api/uploads/{upload_id}/complete`, `POST /api/voice/transcribe`, `GET /api/uploads/{upload_id}/preview`.

- [ ] **Step 1: Write failing tests covering voice, video, photo, PDF/file staging, and Review Focus #3**

In `tests/test_media_uploads.py`:
- `test_chunked_upload_offset_mismatch_traversal_and_quota_eviction` (**Review Focus #3**):
  - Filename `../../.ssh/authorized_keys` sanitizes to `<uuid8>_authorized_keys` strictly inside staging dir.
  - `PATCH` with `Upload-Offset: 100` when current offset is `0` returns `HTTP 409`.
  - Video `> 250 MiB` returns `HTTP 413`.
  - Pre-seed `1.99 GiB` of `73h`-old raw media blobs, initiate `50 MiB` upload -> `enforce_quota_and_ttl` evicts expired/oldest raw blobs first so total bytes stay `<= 2.0 GiB` while keeping DB transcripts intact.
- `test_audio_and_video_preprocessing_with_ffmpeg_and_openrouter_mock`:
  - Generate a tiny synthetic 1-second `.mp4` (video + audio tone) using `/usr/bin/ffmpeg` (or fixture), mock OpenRouter `chat/completions` verifying `input_audio` payload, and assert `complete_upload` produces normalized `.mp3`, transcript text, keyframe JPEGs, and `/opt/data/cache/web_uploads/...` path for Hermes vs `/opt/charness/uploads/...` for Belya.

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_media_uploads.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `services/media.py` and `routers/uploads.py`**

Implement `5 MiB` (`5_242_880` byte) offset-verified chunk appends, async `asyncio.create_subprocess_exec("ffmpeg", ...)` audio normalization (`16kHz` mono `32k` mp3) & 6-frame video keyframe extraction (`-vf fps=...`), OpenRouter `google/gemini-2.5-flash` multimodal audio transcription & text-only C99 image captioning, `pypdf` / UTF-8 / ZIP tree document text preview (`<= 32 KiB`), UID `10000:10000` staging ownership when running as root, and `2.0 GiB` / `72h` TTL eviction.

- [ ] **Step 4: Run pytest to verify pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_media_uploads.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/services/media.py agent-hub/backend/app/routers/uploads.py agent-hub/backend/app/main.py agent-hub/backend/tests/test_media_uploads.py
git commit -m "feat(media): add 5MiB chunked uploads, ffmpeg+OpenRouter voice/video pipeline, and 2GiB quota reaper"
```

---

### Task 7: Live Session Token Counter & Atomic 4-Phase 2-Button Handoff Engine

**Files:**
- Create: `agent-hub/backend/app/services/handoff.py`
- Create: `agent-hub/backend/app/routers/handoffs.py`
- Modify: `agent-hub/backend/app/main.py`
- Test: `agent-hub/backend/tests/test_handoff_service.py`

**Interfaces:**
- Consumes: `AgentAdapter` (`get_transcript`, `get_session_usage`, `archive_session`, `create_session`), `RunManager.start_run`, `scrub_secrets`, `Database`.
- Produces:
  - `HandoffRecord(id, agent_id, source_session_id, target_session_id, file_path, sha256, markdown, created_at)`
  - `HandoffService.create_handoff(agent_id: str, session_id: str) -> HandoffRecord` (Button 1)
  - `HandoffService.auto_resume_with_handoff(agent_id: str, session_id: str) -> AsyncIterator[dict]` (Button 2 SSE 4-phase progress stream yielding `phase=1..4` and final `{handoff_id, new_session_id, seed_run_id}`)
  - Routes:
    - `POST /api/agents/{agent_id}/sessions/{session_id}/handoff` (`{"mode": "manual" | "auto_resume"}`)
    - `GET /api/agents/{agent_id}/handoffs` & `GET /api/handoffs/{handoff_id}` & `PUT /api/handoffs/{handoff_id}`

- [ ] **Step 1: Write failing tests for Button 1, Button 2, and Review Focus #4 (context overflow & abort-before-reset)**

In `tests/test_handoff_service.py`:
- `test_manual_handoff_writes_5_section_file_without_archiving_session`: verifies all 5 mandatory headings (`# 1. Active Objective` .. `# 5. Immediate Next Actions`), atomic file write in `<agent_home>/handoffs/HANDOFF_*.md`, and source session `archived == False`.
- `test_overflow_transcript_compacts_and_scrubs_secrets_before_egress` (**Review Focus #4a**): feed a `115,000`-token transcript containing an `sk-ant-...` secret; assert payload sent to synthesizer LLM is `< 96,000` tokens, keeps first 2 turns + verbatim last 6 turns, and contains `[REDACTED]` instead of raw secret.
- `test_auto_resume_handoff_aborts_without_archiving_on_synthesis_failure` (**Review Focus #4b**): force synthesizer LLM to return `502` or missing required headings; assert source session is **NOT archived** and no empty handoff file remains.
- `test_auto_resume_handoff_archives_creates_linked_session_and_starts_seed_run`: assert 4 phase events stream in order, old session is marked `archived=True` (never deleted), new session links `parent_session_id`, and Turn 1 seed run starts with the 3-bullet readiness prompt.

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_handoff_service.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `services/handoff.py` and `routers/handoffs.py`**

Implement middle-out transcript compactor (`threshold = int(0.75 * context_limit)`), pre-egress and pre-disk `scrub_secrets()`, OpenCode Go → OpenRouter synthesizer fallback, 5-heading validator, `tempfile.NamedTemporaryFile` + `os.fsync` + `os.replace` atomic write, non-destructive session archive, and Turn-1 readiness seeding.

- [ ] **Step 4: Run pytest to verify pass**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_handoff_service.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/services/handoff.py agent-hub/backend/app/routers/handoffs.py agent-hub/backend/app/main.py agent-hub/backend/tests/test_handoff_service.py
git commit -m "feat(handoff): add overflow-safe 5-section handoff generator and atomic auto-resume pipeline"
```

---

### Task 8: Live VPS Readings, 4-Layer Cron Center (~104 Jobs) & Briefing Inbox + VAPID Web Push

**Files:**
- Create: `agent-hub/backend/app/services/vps_metrics.py`
- Create: `agent-hub/backend/app/services/cron_collector.py`
- Create: `agent-hub/backend/app/services/inbox_push.py`
- Create: `agent-hub/backend/app/routers/ops.py`
- Modify: `agent-hub/backend/app/main.py`
- Test: `agent-hub/backend/tests/test_ops_crons_inbox.py`

**Interfaces:**
- Produces:
  - `VpsMetricsService.sample_current() -> VpsSnapshot` (`cpu_pct`, `load1`, `load5`, `load15`, `mem_used_bytes`, `mem_total_bytes`, `swap_used_bytes`, `swap_total_bytes`, `disk_used_bytes`, `disk_free_bytes`, `disk_pct`, `agents_up`, `containers_up`, `units: list[UnitHealth]`) & `get_history(hours: int = 24)`.
  - `CronCollector.list_all_jobs() -> list[NormalizedCronJob]` across `layer in ("hermes", "c99", "systemd", "host_cron")` + `control_hermes_job(agent_id, job_id, action)` (`pause` | `resume` | `run`).
  - `InboxPushService.poll_once() -> int` + `ingest_internal_alert(...)` + VAPID `subscribe` / `dispatch_push`.
  - Routes: `GET /api/ops/metrics`, `GET /api/ops/metrics/history`, `POST /api/ops/agents/{agent_id}/restart` (step-up gated, enum-restricted), `GET /api/crons`, `GET /api/crons/{job_uid}/output`, `POST /api/crons/hermes/{agent_id}/{job_id}/{action}`, `GET /api/inbox`, `POST /api/inbox/{item_id}/read`, `POST /api/push/subscribe`, `POST /api/internal/alerts` (`127.0.0.1` + `AGENT_HUB_INTERNAL_TOKEN` check).

- [ ] **Step 1: Write failing tests for `/proc` parsing, 4-layer cron normalization, and push noise filtering**

In `tests/test_ops_crons_inbox.py`:
- Fixture-test `VpsMetricsService` against synthetic `/proc/stat`, `/proc/meminfo`, `/proc/loadavg`, and `statvfs`.
- Fixture-test `CronCollector` combining a Hermes `jobs.json` + `executions.db`, a C99 `cron_jobs` SQLite table, `systemctl list-timers --output=json` fixture, and root `crontab` + `/etc/cron.d/gomaa-backup` text -> assert all 4 layers normalize with valid `next_run_at` and `controllable` flags (`True` only for `hermes`).
- Test `InboxPushService` noise filter: silent completed maintenance cron (`0`-byte output) produces **0** Inbox items and **0** VAPID pushes; failed cron (`status="failed"`) and non-empty markdown briefing in `<home>/cron/output/` each create an unread `inbox_items` row and trigger `pywebpush` once (idempotent on re-poll).

- [ ] **Step 2: Run pytest to verify failure**

Run: `cd agent-hub/backend && .venv/bin/pytest tests/test_ops_crons_inbox.py -v`
Expected: FAIL

- [ ] **Step 3: Implement `vps_metrics.py`, `cron_collector.py`, `inbox_push.py`, and `routers/ops.py`**

Use delta-based non-blocking `/proc/stat` CPU calculation (comparing against previous sample without sleeping `2.4s` inside HTTP handlers!), `croniter` for host crontab next-run calculation, idempotent `source_dedup_key` UNIQUE constraint on `inbox_items`, and `require_step_up` on agent restart & cron mutations.

- [ ] **Step 4: Run pytest across the entire backend suite to verify 100% pass**

Run: `cd agent-hub/backend && .venv/bin/pytest -v`
Expected: PASS (all backend tasks 1, 3, 4, 5, 6, 7, 8 green).

- [ ] **Step 5: Commit**

```bash
git add agent-hub/backend/app/services agent-hub/backend/app/routers/ops.py agent-hub/backend/app/main.py agent-hub/backend/tests/test_ops_crons_inbox.py
git commit -m "feat(ops): add non-blocking VPS telemetry, 4-layer cron collector, and VAPID briefing inbox"
```

---

### Task 9: Svelte 5 Frontend Core — `PlatformAdapter`, Typed API/SSE/Chunk Client, Demo Mode & XSS-Safe Markdown

**Files:**
- Create: `agent-hub/frontend/package.json`
- Create: `agent-hub/frontend/tsconfig.json`
- Create: `agent-hub/frontend/vite.config.ts`
- Create: `agent-hub/frontend/index.html`
- Create: `agent-hub/frontend/src/lib/platform/types.ts`
- Create: `agent-hub/frontend/src/lib/platform/web.ts`
- Create: `agent-hub/frontend/src/lib/platform/tauri.ts`
- Create: `agent-hub/frontend/src/lib/platform/capacitor.ts`
- Create: `agent-hub/frontend/src/lib/platform/index.ts`
- Create: `agent-hub/frontend/src/lib/api/types.ts`
- Create: `agent-hub/frontend/src/lib/api/client.ts`
- Create: `agent-hub/frontend/src/lib/api/sse.ts`
- Create: `agent-hub/frontend/src/lib/api/uploader.ts`
- Create: `agent-hub/frontend/src/lib/api/demoTransport.ts`
- Create: `agent-hub/frontend/src/lib/markdown.ts`
- Test: `agent-hub/frontend/src/lib/__tests__/core.test.ts`

**Interfaces:**
- Produces:
  - `getPlatform(): PlatformAdapter` (`kind: "web" | "tauri" | "capacitor"`, `tokenStore`, `getSupportedAudioMime()`, `recordAudio()`, `registerPush()`, `hapticTap()`).
  - `HubClient` (`setBaseUrl`, `enableDemoMode`, `login`, `listAgents`, `listSessions`, `startRun`, `streamRunEvents`, `uploadFileChunked`, `createHandoff`, `autoResumeHandoff`, `getVpsMetrics`, `getCrons`, `getInbox`).
  - `renderSafeMarkdown(md: string): string` (strict `DOMPurify` allowlist sanitizer).

- [ ] **Step 1: Scaffold Vite + Svelte 5 + Vitest project and write failing frontend core tests (including Review Focus #5)**

In `src/lib/__tests__/core.test.ts`:
- **Review Focus #5 (`renders malicious agent markdown and javascript links inert`):** Pass `<img src=x onerror="window.pwn=1"><svg onload="alert(1)"></svg><script>evil()</script>[pwn](javascript:alert(1))` and fenced ```` ```html\n<script>safe_code_block()</script>\n``` ```` into `renderSafeMarkdown()`; assert output contains zero `<script`, zero `<svg`, zero `onerror`, zero `onload`, zero `javascript:`, while preserving escaped `&lt;script&gt;safe_code_block()` inside `<code>`.
- `slices large file into 5MiB chunks and resumes from server offset`: feed a `12 MiB` `Blob` into `uploadFileChunked()`, simulate failure on chunk 2, resume from server offset `5_242_880`, assert 3 chunks (`5M`, `5M`, `2M`) complete without loading full file as base64.
- `detects iOS audio/mp4 fallback when audio/webm is unsupported`: mock `MediaRecorder.isTypeSupported` returning `false` for `webm` and `true` for `audio/mp4`; assert `getSupportedAudioMime()` returns `"audio/mp4"`.
- `offline demo mode serves all 8 agents, token counters, crons, and VPS metrics without network calls`.

- [ ] **Step 2: Install frontend dependencies and run `vitest` to verify failure**

Run: `cd agent-hub/frontend && npm install && npx vitest run`
Expected: FAIL

- [ ] **Step 3: Implement `platform/*`, `api/*`, `demoTransport.ts`, and `markdown.ts`**

Implement `PlatformAdapter` runtime detection (`__TAURI_INTERNALS__` → `tauri`, `Capacitor?.isNativePlatform?.()` → `capacitor`, else `web`), `fetch`-based SSE parser sending `Last-Event-ID` + `Authorization: Bearer` (when native token exists) or credentials cookie + `X-CSRF-Token`, `Blob.prototype.slice` `5 MiB` chunked uploader, deterministic offline `demoTransport.ts`, and `marked` + `DOMPurify` (`ALLOWED_URI_REGEXP` blocking `javascript:` / `vbscript:` / `data:text/html`).

- [ ] **Step 4: Run `vitest` to verify 100% pass**

Run: `cd agent-hub/frontend && npx vitest run`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/frontend
git commit -m "feat(frontend-core): add Svelte 5 scaffold, PlatformAdapter, chunked/SSE clients, Demo Mode, and XSS-safe markdown"
```

---

### Task 10: Svelte 5 Multimodal Chat Workspace, Token Counter, 2 Handoff Buttons & HITL `ApprovalCard`

**Files:**
- Create: `agent-hub/frontend/src/lib/stores/auth.svelte.ts`
- Create: `agent-hub/frontend/src/lib/stores/chat.svelte.ts`
- Create: `agent-hub/frontend/src/app.css`
- Create: `agent-hub/frontend/src/components/LoginView.svelte`
- Create: `agent-hub/frontend/src/components/AgentSidebar.svelte`
- Create: `agent-hub/frontend/src/components/TokenGauge.svelte`
- Create: `agent-hub/frontend/src/components/HandoffToolbar.svelte`
- Create: `agent-hub/frontend/src/components/HandoffDrawer.svelte`
- Create: `agent-hub/frontend/src/components/ApprovalCard.svelte`
- Create: `agent-hub/frontend/src/components/VirtualMessageList.svelte`
- Create: `agent-hub/frontend/src/components/Composer.svelte`
- Create: `agent-hub/frontend/src/components/ChatPane.svelte`
- Test: `agent-hub/frontend/src/lib/__tests__/chat_store.test.ts`

**Interfaces:**
- Consumes: `HubClient`, `getPlatform()`, `renderSafeMarkdown`.
- Produces:
  - `ChatStore` (`.svelte.ts` Runes store): `agents`, `activeAgentId`, `sessions`, `activeSession`, `messages`, `tokenUsage`, `activeRunStatus`, `pendingApproval`, `handoffProgress`, `handoffDrawerRecord`, `sendTurn()`, `triggerManualHandoff()`, `triggerAutoResumeHandoff()`, `respondApproval()`, `stopActiveRun()`.
  - Chat UI components with locked `100dvh` + `visualViewport` `--kb-offset` mobile layout, `50ms` `requestAnimationFrame` token batching, and windowed rendering (`>40` messages).

- [ ] **Step 1: Write failing `ChatStore` tests for `50ms` token batching, live token counter updates, and both Handoff button flows**

In `src/lib/__tests__/chat_store.test.ts`:
- Assert 200 rapid `text.delta` chunks arriving within `10ms` coalesce into batched state flushes without losing a single character, and `usage.updated` updates `tokenUsage.pct` + warning tier (`<60` green, `60..80` amber, `>80` red).
- Assert `triggerManualHandoff()` populates `handoffDrawerRecord` while keeping `activeSession.id` unchanged.
- Assert `triggerAutoResumeHandoff()` transitions through phases `1..4`, switches `activeSession.id` to `new_session_id` (preserving `parent_session_id` link), resets token gauge, and streams the new session's readiness confirmation.
- Assert `approval.requested` surfaces `pendingApproval` and `respondApproval("once")` clears it and resumes streaming.

- [ ] **Step 2: Run `vitest` to verify failure**

Run: `cd agent-hub/frontend && npx vitest run src/lib/__tests__/chat_store.test.ts`
Expected: FAIL

- [ ] **Step 3: Implement `auth.svelte.ts`, `chat.svelte.ts`, and the Chat/Login/Handoff/Composer Svelte 5 components**

Build:
- `LoginView.svelte`: Username + Password + 6-digit TOTP input, Passkey sign-in button, collapsible Server URL input, and *"Try Offline Demo Mode"* button.
- `TokenGauge.svelte` + `HandoffToolbar.svelte`: Live token counter pill + breakdown popover, **Button 1 (`Create Handoff`)**, and **Button 2 (`Handoff & Auto-Resume`)** with 4-step live progress bar & parent-session breadcrumb link.
- `Composer.svelte`: Auto-growing textarea, drag-and-drop / multi-file picker (`image/*,video/*,audio/*,*/*`) with per-file chunk upload progress rings, push-to-record voice mic with live waveform + *"Transcribe to text"* vs *"Send voice note"* toggle.
- `VirtualMessageList.svelte` + `ApprovalCard.svelte`: Collapsible tool-call cards, media/video/audio players, sanitized code blocks with 1-click Copy, and inline HITL `[Approve Once]` / `[Deny]` (+ optional TOTP code input when requested).

- [ ] **Step 4: Run `vitest` to verify pass**

Run: `cd agent-hub/frontend && npx vitest run`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add agent-hub/frontend/src
git commit -m "feat(frontend-chat): build Svelte 5 multimodal chat workspace, token gauge, and 2-button handoff flows"
```

---

### Task 11: Operator Views (VPS Readings, 4-Layer Crons, Inbox, Settings), AppShell, PWA & Tauri/Capacitor Configs

**Files:**
- Create: `agent-hub/frontend/src/lib/stores/ops.svelte.ts`
- Create: `agent-hub/frontend/src/components/AppShell.svelte`
- Create: `agent-hub/frontend/src/components/VpsView.svelte`
- Create: `agent-hub/frontend/src/components/CronView.svelte`
- Create: `agent-hub/frontend/src/components/InboxView.svelte`
- Create: `agent-hub/frontend/src/components/SettingsView.svelte`
- Create: `agent-hub/frontend/src/App.svelte`
- Create: `agent-hub/frontend/src/main.ts`
- Create: `agent-hub/frontend/public/manifest.webmanifest`
- Create: `agent-hub/frontend/public/sw.js`
- Create: `agent-hub/shells/macos-tauri/tauri.conf.json`
- Create: `agent-hub/shells/mobile-capacitor/capacitor.config.ts`
- Test: `agent-hub/frontend/src/lib/__tests__/ops_store.test.ts`

**Interfaces:**
- Consumes: `HubClient`, `AuthStore`, `ChatStore`, `getPlatform()`.
- Produces: Complete compiled static SPA in `agent-hub/frontend/dist` (`< 100 KB` gzipped initial JS), PWA Service Worker handling VAPID `push` events, `tauri.conf.json` (`frontendDist: "../../frontend/dist"`), and `capacitor.config.ts` (`webDir: "../../frontend/dist"`).

- [ ] **Step 1: Write failing tests for `OpsStore` (4-layer cron filtering/search, VPS gauge thresholds, unread Inbox badge)**

In `src/lib/__tests__/ops_store.test.ts`, assert layer filtering (`all` | `hermes` | `c99` | `systemd` | `host_cron`), agent owner filtering, search query matching, Hermes job pause/resume/run state updates, and unread Inbox counter decrement on `markRead()`.

- [ ] **Step 2: Run `vitest` to verify failure**

Run: `cd agent-hub/frontend && npx vitest run src/lib/__tests__/ops_store.test.ts`
Expected: FAIL

- [ ] **Step 3: Implement `ops.svelte.ts`, `VpsView`, `CronView`, `InboxView`, `SettingsView`, `AppShell`, PWA files, and native shell configs**

Build:
- `AppShell.svelte`: Desktop 3-pane cockpit (`≥1024px`) + mobile bottom navigation bar (`<768px`: **Chats**, **Inbox** [with unread badge], **VPS**, **Crons**, **Settings**) respecting `env(safe-area-inset-bottom)` and `visualViewport` resize.
- `VpsView.svelte`: CPU %, Load `1/5/15`, RAM, Swap, and Disk `used/free/%` cards + lightweight inline SVG 24h sparklines + container/systemd unit health table with step-up gated restart for the 7 allowlisted agents.
- `CronView.svelte`: Filter pills across all 4 layers (~104 jobs), human-readable schedule + next/last run timestamps, output log viewer modal, and *Pause / Resume / Run Now* buttons on Hermes crons.
- `InboxView.svelte` & `SettingsView.svelte`: Proactive cron briefing reader, VAPID Web Push toggle, Passkey registration, and active device-token revocation table.
- `public/sw.js` (Web Push notification click → deep-link into Inbox/Session), `shells/macos-tauri/tauri.conf.json`, and `shells/mobile-capacitor/capacitor.config.ts`.

- [ ] **Step 4: Run `vitest`, production `vite build`, and bundle-size verification (`< 100 KB` gzipped JS)**

Run: `cd agent-hub/frontend && npx vitest run && npm run build && gzip -c dist/assets/*.js | wc -c`
Expected: All tests PASS, `vite build` succeeds with 0 TypeScript/Svelte warnings, total gzipped JS `< 102400` bytes.

- [ ] **Step 5: Commit**

```bash
git add agent-hub/frontend agent-hub/shells
git commit -m "feat(frontend-ops): complete VPS telemetry, 4-layer cron center, briefing inbox, PWA push, and Tauri/Capacitor shells"
```

---

### Task 12: VPS Staging Deployment, C99 `chattr` Bridge Rollout, Browser/Mobile Audit & Watchdog-Safe `Nexus` Cutover

**Files:**
- Create: `agent-hub/deploy/agent-hub.service`
- Create: `agent-hub/deploy/install_c99_bridge.sh`
- Create: `agent-hub/deploy/smoke_verify.py`
- Create: `agent-hub/deploy/cutover.sh`
- Modify: `HANDOFF.md`

**Interfaces:**
- Consumes: All backend (`Tasks 1–8`), C99 bridge (`Task 2`), and compiled frontend (`Tasks 9–11`) deliverables.
- Produces: Live production deployment at `https://ops.42berlinaiclub.de` backed by `agent-hub.service` (`127.0.0.1:8645` & `172.16.2.1:8645`), warm Unix sockets `/run/agent-mesh/{belya,almaz}-chat.sock`, updated watchdogs (`hermes-watchdog.sh`, `sentinel/config.json`), retired `hermes-ops-srv` & `nexus-bot.service`, and updated `HANDOFF.md`.

- [ ] **Step 1: Write `agent-hub.service`, `install_c99_bridge.sh`, `smoke_verify.py`, and `cutover.sh` locally and verify shell/Python syntax**

- `agent-hub.service` + `app/serve.py`: Binds explicit `AF_INET` sockets on `[("127.0.0.1", 8645), ("172.16.2.1", 8645)]` and passes `sockets=[...]` into `uvicorn.Server(config).serve(sockets=...)` so ONLY localhost and `sophia-caddy` (`docker_sophia-net`) can connect (zero `0.0.0.0` exposure), with `MemoryMax=256M`, `Restart=always`, `EnvironmentFile=/etc/agent-hub/agent-hub.env`.
- `install_c99_bridge.sh`: Timestamped backup of `/opt/charness` and `/opt/almaz` → copies `chat_socket.{h,c}` + hooks single-line `chat_socket_poll_once()` into `telegram_adapter.c` → runs `make test && make test_asan` in both trees → `chattr -i` binary → atomic install → `chattr +i` → `systemctl restart belya.service almaz.service` → verifies `/run/agent-mesh/{belya,almaz}-chat.sock`.
- `smoke_verify.py`: End-to-end automated check against `http://127.0.0.1:8645` testing: (1) 2FA login + CSP headers, (2) live status & session list across all 8 agents (`toy`, `old`, `coin`, `candy`, `pencil`, `belya`, `almaz`, `ops`), (3) live turn + token counter read, (4) chunked upload + audio STT + image/file staging, (5) Button 1 `Create Handoff` & Button 2 `Handoff & Auto-Resume`, (6) `/api/ops/metrics` (`RSS < 80 MiB` verified) & `/api/crons` returning all 4 layers (`>= 90` jobs).
- `cutover.sh`: Backs up `/opt/caddy/Caddyfile`, `/root/hermes-ops-src`, `/root/scripts/hermes-watchdog.sh`, and `/opt/sentinel/config.json`; updates `ops.42berlinaiclub.de` upstream in `Caddyfile` to `172.16.2.1:8645` (`flush_interval -1`); reloads `sophia-caddy`; verifies `https://ops.42berlinaiclub.de/api/health`; updates `hermes-watchdog.sh` and `sentinel/config.json` to monitor `agent-hub.service` instead of `hermes-ops-srv`; stops/disables `nexus-bot.service` and stops/removes `hermes-ops-srv`.

Run syntax checks:
`bash -n agent-hub/deploy/install_c99_bridge.sh && bash -n agent-hub/deploy/cutover.sh && python3 -m py_compile agent-hub/deploy/smoke_verify.py`
Expected: Exit code `0`.

- [ ] **Step 2: Deploy `c99-bridge` and `agent-hub` to staging port `:8645` on VPS without touching `ops.42berlinaiclub.de` yet**

Sync `agent-hub/` to `/opt/agent-hub` on VPS, generate `/etc/agent-hub/agent-hub.env` (reading existing `OPENROUTER_API_KEY`, `OPENCODE_GO_API_KEY`, VAPID keys, and admin bootstrap TOTP), run `install_c99_bridge.sh`, enable `agent-hub.service`, and execute `smoke_verify.py`.
Expected: `smoke_verify.py` exits `0` with all 8 agents, multimodal media, both handoff modes, VPS metrics (`RSS < 80 MiB`), and all 4 cron layers passing.

- [ ] **Step 3: Execute `cutover.sh` to switch `ops.42berlinaiclub.de` and retire `Nexus` cleanly**

Run `/opt/agent-hub/deploy/cutover.sh` on VPS, then verify `curl -fsSI https://ops.42berlinaiclub.de` returns `HTTP/2 200` with strict `Content-Security-Policy` and `Strict-Transport-Security`, and verify `systemctl status agent-hub belya almaz` are all `active (running)` with zero errors in `journalctl -u agent-hub -n 50`.

- [ ] **Step 4: Verify live browser UX at `375px` (mobile) and `1280px` (desktop) via browser check**

Verify `https://ops.42berlinaiclub.de` at `375px` (bottom tab bar, no horizontal overflow, keyboard/composer alignment, Demo Mode & 2FA login) and `1280px` (3-pane chat, token counter, handoff buttons, VPS readings, 4-layer Cron Center).

- [ ] **Step 5: Update `HANDOFF.md`, commit all deployment artifacts, and push branch**

Document `agent-hub.service`, architecture, TOTP bootstrap/reset command, C99 socket contract, and rollback procedure in `HANDOFF.md` (with zero personal emails, raw keys, or public IPs leaked where prohibited), then commit and push:
```bash
git add agent-hub HANDOFF.md docs/superpowers
git commit -m "docs(handoff): document Sovereign Agent Hub architecture, deployment, and Nexus retirement"
git push -u origin agent_chat_web_interface
```
