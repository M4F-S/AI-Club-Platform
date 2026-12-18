# Sovereign Agent Hub — Multi-Agent Web & Cross-Platform Command Center Design Spec

**Date:** 2026-12-18  
**Target Host:** Production VPS (`<production-vps-ip>`, Ubuntu 24.04, behind `sophia-caddy` at `https://ops.42berlinaiclub.de`)  
**Status:** Approved Architecture — Verified via Independent Builder Check  

---

## 1. Intent and the Why

Today, interacting with the 8 autonomous agents running on the production VPS requires switching across multiple Telegram bots (`Toy`, `Old`, `Coin/Moh`, `Candy`, `Pencil`, `Belya`, `Almaz`, and `Nexus`), while an aging, untracked ops dashboard (`hermes-ops-srv` / `Nexus`) covers only container restarts and partial metrics with stubbed navigation tabs.

The goal is to replace Telegram and retire `Nexus` with **one fast, slim, zero-trust, production-grade Web Application**—architected from Day 1 so the **exact same frontend build (`>96%` shared code)** wraps cleanly into **macOS (`Tauri v2`, ~5 MB)** and **iOS + Android (`Capacitor`, ~12 MB)** native apps later without rewriting UI or backend protocols.

---

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
1. **Telegram-Free Multi-Agent Chat (8 Agents):** Chat seamlessly in real time with all 5 Hermes v0.21.6 agents (`Toy`, `Old`, `Coin/Moh`, `Candy`, `Pencil`), both Pure C99 Sovereign daemons (`Belya`, `Almaz`), and the built-in `Ops Copilot`.
2. **Full Multimodal Composer:** Accept **text, voice (live mic + audio files), photos, videos, and arbitrary files** across all 8 agents—even C99 agents that previously parsed text-only Telegram updates.
3. **Live Session Token Counter:** Display accurate per-session token usage (`context_tokens / max_context_tokens`, `%` gauge, `input`, `output`, `cached`, `reasoning`, and estimated USD cost) updated after every turn.
4. **Two Deterministic Handoff Workflows:**
   - **Button 1 — `Create Handoff`:** Synthesize and persist a structured 5-part `HANDOFF_<ts>.md` artifact for the active session, preview/edit/copy/download it, and offer a manual clean-session button.
   - **Button 2 — `Handoff & Auto-Resume`:** Atomically generate + persist + verify the handoff, non-destructively archive/close the bloated session, create a fresh linked session, inject the handoff into Turn 1, and display the agent's 3-bullet readiness confirmation—even when the prior session was at 95–100% context capacity.
5. **Live VPS Telemetry HUD & Tab:** Real-time and 24-hour historical readings for CPU %, load averages (`1m/5m/15m`), RAM, Swap, Root SSD usage (`used / free / %`), and per-container/daemon status.
6. **Unified 4-Layer Cron Center (~104 Scheduled Tasks):** Single searchable/filterable view aggregating (a) 52 Hermes internal crons (`jobs.json` + `executions.db`, with *Pause / Resume / Run Now* controls), (b) Belya/Almaz SQLite `cron_jobs`, (c) 24 host `systemd` timers, and (d) 26 root `crontab` + `/etc/cron.d/*` jobs.
7. **Proactive Briefing Inbox + Web Push:** Capture cron outputs and watchdog alerts that previously went only to Telegram, surfacing unread briefings in-app and via encrypted VAPID Web Push notifications.
8. **Cross-Platform Slim Build Architecture:** Compile frontend to a `<100 KB` gzipped Svelte 5 static bundle (`0 MB` Node runtime on VPS) behind a `PlatformAdapter` interface ready for `Tauri v2` (macOS) and `Capacitor` (iOS/Android).

### Non-Goals (Phase 1)
- Shipping compiled `.ipa` / `.apk` / `.dmg` binaries to Apple/Google public stores in Phase 1 (Phase 1 delivers the live Web App + installable iOS/Android/macOS PWA + monorepo `PlatformAdapter` boundary and native shell configs so Phase 2 packaging requires zero UI or API rewrites).
- Modifying or replacing app-specific external bots (`apobase-ai` pharmacy terminal, `dubai-ai-cockpit` benchmark harness, or `gomaa-embed-srv`).
- Live bidirectional WebRTC voice-call mode (Phase 1 uses push-to-record / voice-note transcription + optional TTS playback, matching and upgrading Telegram voice notes).

### Anti-Goals (Failure Conditions Even If It "Works")
- **Bloating the VPS:** Pulling multi-GB Docker images (PyTorch, local Whisper weights, MongoDB, Meilisearch) onto an SSD that is already **80% full (`41 GB` free)**, or running a background Node SSR server in production.
- **Data Loss on Handoff:** Resetting or deleting a session *before* a valid, non-empty handoff markdown file is `fsync`ed to disk, or permanently deleting parent session transcripts from SQLite.
- **Disrupting Existing Production Services:** Restarting or modifying the 30+ non-target Docker containers (ERPNext, Pharmacy B2B, AI Club, Apobase, Hermes containers) or exposing Hermes `:8642` ports on Docker bridge/public interfaces.
- **C99 Concurrency Corruption:** Introducing multi-threaded access to single-threaded `BelyaAgent` / stdio MCP pipes in `Belya` or `Almaz`.
- **XSS / Weak Auth on Root-Equivalent Agents:** Using `unsafe-inline` scripts, unsanitized HTML rendering, or single-factor password-only auth in front of `Toy` (mounts `docker.sock`), `Pencil` (drives `Strix`), or `Almaz` (`User=root`).
- **PII / Secret Leaks:** Hardcoding personal email addresses, VPS public IPs, or raw tokens in tracked source files.

---

## 3. Hard System Constraints

1. **Host Hardware & Storage:** 4 vCPUs (AMD EPYC 9354P), 15 GiB RAM (`~6.1 GiB` in use), 193 GB SSD at **80% capacity (`153 GB` used)**. Target steady-state backend RSS: **`<80 MiB`**; upload cache hard quota: **`2.0 GiB`** with automatic `72h` TTL eviction of raw video/audio blobs.
2. **Hermes Network Namespace Isolation:** All 5 Hermes containers run `APIServerAdapter` bound to `127.0.0.1:8642` *inside* their isolated container network namespaces (`bridge`, `old-isolated`, `trader-isolated`, `marketing-isolated`, `docker_sophia-net`). The hub must reach `127.0.0.1:8642` via Linux network-namespace loopback entry (`/proc/<container_pid>/ns/net`) without restarting containers or altering `.env` files.
3. **Belya & Almaz Binary Tamper Locks:** `/opt/belya/belya` and `/opt/almaz/almaz` carry `chattr +i` immutable flags and systemd `CapabilityBoundingSet=~CAP_LINUX_IMMUTABLE` + `RuntimeDirectory=agent-mesh` (`/run/agent-mesh`, preserved via `/etc/tmpfiles.d/agent-mesh.conf`). Any C99 bridge patch must pass `make test` and `make test_asan` with zero warnings under `-Wall -Wextra -Werror -Wpedantic` and deploy via operator `chattr -i` → install → `chattr +i`.
4. **No Local Whisper Installed:** Neither host nor Hermes containers have `faster-whisper` or `OPENAI_API_KEY`. `/usr/bin/ffmpeg` and `OPENROUTER_API_KEY` are present and verified; audio transcription must use `ffmpeg` normalization (`16 kHz` mono `mp3`, `32 kbps`) + OpenRouter multimodal `input_audio` (`google/gemini-2.5-flash` primary, configurable model slug).
5. **Reverse Proxy & Upload Limits:** `sophia-caddy` (container on `docker_sophia-net`, host gateway `172.16.2.1`) terminates TLS 1.3 for `ops.42berlinaiclub.de`. Large mobile video uploads must use **`5 MiB` chunked resumable HTTP uploads** so requests never exceed 100 MB proxy limits or iOS `WKWebView` Jetsam memory budgets.
6. **Repository & Deployment Separation:** New application code lives in a dedicated clean subdirectory `agent-hub/` in this repository (deployed on the VPS to `/opt/agent-hub` under `agent-hub.service`), keeping existing 42 Berlin AI Club website files untouched.

---

## 4. Approaches Considered

| Approach | Summary | Trade-Offs | Decision |
| :--- | :--- | :--- | :--- |
| **1. Clean-Slate `Svelte 5` Static SPA + Host `FastAPI` `systemd` Service + `Tauri v2`/`Capacitor` Adapter Layer** | Compile Svelte 5 Runes UI to static assets (`<100 KB` gzipped); run an async Python 3.12 FastAPI hub on the host (`172.16.2.1:8645`) bridging Hermes `:8642` namespaces, C99 `/run/agent-mesh/*-chat.sock`, `/proc`, `systemd`, and `ffmpeg`/OpenRouter multimodal preprocessing; retire `Nexus` after cutover. | Requires writing a focused ~2,500 LOC codebase instead of dropping in a prebuilt chat container, **but** uses `<80 MB` RAM, `0 MB` Docker image overhead, zero Hermes restarts, native 2-button atomic handoffs, C99 parity, and `>96%` code reuse for macOS (`Tauri v2`) and iOS/Android (`Capacitor`). | **Picked (Recommended & Approved)** |
| **2. Patch Existing `Nexus` (`hermes-ops-srv` Container) In Place** | Extend `/root/hermes-ops-src` vanilla JS + Docker container. | Cookie-only auth breaks native `tauri://`/`capacitor://` origins; container cannot reach `127.0.0.1:8642` inside isolated Hermes network namespaces or run host `systemctl list-timers` cleanly without privileged host namespace mounts. | Rejected |
| **3. Deploy Open WebUI / LibreChat + Custom Proxy** | Run `ghcr.io/open-webui/open-webui` or LibreChat stack in Docker. | Consumes `3.5–5 GB` disk on an 80%-full SSD and `1.5–4 GB` RAM; splits Chat from VPS/4-Layer Crons; cannot natively drive atomic 2-button session handoffs or C99 single-threaded turn queues. | Rejected |
| **4. Expo (React Native) or Flutter Universal App** | Build UI in React Native Web or Flutter Web. | Flutter ships a `3–8 MB` Wasm canvas engine with poor web code-copy UX and `40–70 MB` binaries; Expo treats macOS desktop and dense operator tables as second-class citizens. | Rejected |

---

## 5. Detailed Architecture & Component Design

### 5.1 Repository & Deployment Layout

```text
agent-hub/
├── backend/                        # Python 3.12 Async FastAPI Service (/opt/agent-hub/backend)
│   ├── pyproject.toml
│   ├── app/
│   │   ├── main.py                 # FastAPI app, lifespan workers, static & CSP middleware
│   │   ├── config.py               # Env-driven settings (zero hardcoded IPs/emails/keys)
│   │   ├── db.py                   # SQLite WAL store (/var/lib/agent-hub/hub.db)
│   │   ├── auth.py                 # Argon2id, TOTP (RFC 6238), WebAuthn Passkeys, Bearer + Cookie sessions
│   │   ├── adapters/
│   │   │   ├── base.py             # Abstract AgentAdapter contract
│   │   │   ├── hermes.py           # Netns loopback client -> 5 Hermes :8642 servers + state.db reader
│   │   │   ├── c99_socket.py       # NDJSON client -> /run/agent-mesh/{belya,almaz}-chat.sock
│   │   │   └── ops_copilot.py      # Built-in infrastructure & fleet copilot
│   │   ├── services/
│   │   │   ├── run_manager.py      # Decoupled background run executor + seq event ring/SQLite replay
│   │   │   ├── handoff.py          # Atomic 4-phase handoff generator, middle-out compactor & seeding
│   │   │   ├── media.py            # 5 MiB chunked upload assembler, ffmpeg normalizer, OpenRouter STT/Vision, 2GB TTL reaper
│   │   │   ├── vps_metrics.py      # /proc, statvfs, Docker Engine API, systemd unit sampler + 24h rollup
│   │   │   ├── cron_collector.py   # 4-layer normalizer (Hermes, C99 SQLite, systemd timers, crontabs)
│   │   │   └── inbox_push.py       # Cron output watcher + RFC 8291 VAPID Web Push dispatcher
│   │   └── routers/                # Modular FastAPI routers (auth, agents, sessions, runs, handoffs, uploads, ops, crons, inbox)
│   └── tests/                      # Pytest async unit + integration suite
├── frontend/                       # Svelte 5 (Runes) + TypeScript + Vite Static SPA
│   ├── package.json
│   ├── vite.config.ts
│   ├── public/manifest.webmanifest # Standalone PWA + iOS/Android icons & service worker
│   └── src/
│       ├── lib/
│       │   ├── platform/           # PlatformAdapter DI (web.ts today; tauri.ts & capacitor.ts hooks)
│       │   ├── api/                # Typed REST + Last-Event-ID SSE client + chunked uploader + Demo Mode mock transport
│       │   ├── stores/             # Svelte 5 .svelte.ts Runes state (auth, activeAgent, sessions, streamBuffer, vps, crons, inbox)
│       │   └── markdown.ts         # Marked + Shiki/highlight + strict DOMPurify allowlist sanitizer
│       └── components/             # AppShell (100dvh visualViewport-safe), ChatPane, VirtualMessageList, Composer,
│                                   # TokenGauge, HandoffToolbar, HandoffModal, ApprovalCard, VpsView, CronView, InboxView, SettingsView
├── shells/                         # Ready-to-build native wrapper configs pointing at ../frontend/dist
│   ├── macos-tauri/tauri.conf.json
│   └── mobile-capacitor/capacitor.config.ts
├── c99-bridge/                     # Clean C99 chat_socket.{h,c} module + unit test for Belya & Almaz
└── deploy/
    ├── agent-hub.service           # Hardened systemd unit
    └── cutover.sh                  # Pre-flight verification + Caddy reload + Nexus retirement script
```

### 5.2 Zero-Trust Authentication & Security Model

1. **Dual Credential + Mandatory Second Factor:**
   - Primary password hashed with **Argon2id** (`argon2-cffi`).
   - **Mandatory 2FA:** Every password login requires a **6-digit RFC 6238 TOTP code** (configured on first bootstrap via CLI seeder `python -m app.seed_admin`, never exposed over unauthenticated HTTP) **OR** a registered **WebAuthn Passkey** (`py_webauthn`, supporting FaceID/TouchID on Safari, iOS PWA, macOS, and Android).
   - **Brute-Force Lockout:** Max 5 failed attempts per IP or username within 15 minutes (`429 Too Many Requests` + audit entry).
2. **Dual Session Transport (Web + Native App Ready):**
   - **Web Browser:** `HttpOnly; Secure; SameSite=Strict; Path=/` session cookie (`__Host-ah_session`) + `X-CSRF-Token` header verification on all state-mutating requests.
   - **Native macOS / iOS / Android (`Tauri` / `Capacitor`):** `POST /api/auth/login` with `"client_type": "native"` issues an opaque 256-bit device token (only SHA-256 hash stored in `device_sessions` table, labelled with device name & last-seen IP, revocable individually or globally from Settings) sent via `Authorization: Bearer <token>`. Bearer-authenticated requests are inherently CSRF-immune.
3. **Step-Up Human-in-the-Loop (HITL) Gate:**
   - Whenever a Hermes agent emits an `approval` event on `/v1/runs/{run_id}/events` or a C99 agent requests `PERM_ASK_USER`, the chat stream renders an interactive **`ApprovalCard` (`[Approve]` / `[Deny]`)** and pauses until the operator responds.
   - High-risk hub actions (triggering container restarts, modifying cron states, or approving `Pencil` offensive scans when TOTP is requested) require an active session verified with TOTP/Passkey within the last 15 minutes (or inline 6-digit TOTP re-entry).
4. **XSS Elimination:**
   - Strict CSP header: `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'`.
   - Every agent message passes through `DOMPurify` (`FORBID_TAGS: ['script','iframe','object','embed','form','style','svg','math']`, `FORBID_ATTR: ['onerror','onload','onclick','style']`) before rendering.
5. **App Store Guideline 2.1 / 4.2 Compliance Hook:**
   - Login screen includes a collapsible **Server URL** selector (defaulting to current origin on Web, configurable in native shells) and a **"Try Offline Demo Mode"** button backed by deterministic local mock data (`demoTransport.ts`) so future iOS App Review evaluations function completely offline without exposing private VPS credentials.

### 5.3 Unified 8-Agent Roster & Adapter Contracts

All 8 agents implement `AgentAdapter`:

| ID | Display Name | Runtime Type | Host Home → In-Container Path (`UID:GID`) | Upstream Transport | Context Limit Default |
| :--- | :--- | :--- | :--- | :--- | :---: |
| `toy` | **Toy** (Main VPS Ops) | Hermes v0.21.6 | `/root/.hermes` → `/opt/data` (`10000:10000`) | Netns loopback → `hermes-agent` `127.0.0.1:8642` | `128,000` |
| `old` | **Old** (Personal Assistant) | Hermes v0.21.6 | `/opt/hermes-assistant` → `/opt/data` (`10000:10000`) | Netns loopback → `hermes-assistant` `127.0.0.1:8642` | `128,000` |
| `coin` | **Coin / Moh** (Dev & Trading) | Hermes v0.21.6 | `/opt/hermes-trader` → `/opt/data` (`10000:10000`) | Netns loopback → `hermes-trader` `127.0.0.1:8642` | `128,000` |
| `candy` | **Candy** (Marketing) | Hermes v0.21.6 | `/opt/hermes-marketing` → `/opt/data` (`10000:10000`) | Netns loopback → `hermes-marketing` `127.0.0.1:8642` | `128,000` |
| `pencil` | **Pencil** (Pentest) | Hermes v0.21.6 | `/opt/hermes-pentest` → `/opt/data` (`10000:10000`) | Netns loopback → `hermes-pentest` `127.0.0.1:8642` | `128,000` |
| `belya` | **Belya** (Sovereign C99) | Pure C99 Daemon | `/opt/charness` (`/opt/belya` symlink, `belya:belya`) | Unix socket → `/run/agent-mesh/belya-chat.sock` | `128,000` |
| `almaz` | **Almaz** (Sovereign C99) | Pure C99 Daemon | `/opt/almaz` (`root:root`, `almaz-watchdog`) | Unix socket → `/run/agent-mesh/almaz-chat.sock` | `128,000` |
| `ops` | **Ops Copilot** | Built-in Python | `/var/lib/agent-hub` (`root:root`) | In-process hardened tool loop (v4 parity) | `128,000` |

#### A. Hermes Netns Loopback Adapter (`adapters/hermes.py`) — Verified Wire Contracts
- **Zero-Subprocess Netns Socket Dialer:** Resolves container PID via Docker Engine (`attrs["State"]["Pid"]`, cached + refreshed on `ECONNREFUSED`), enters `/proc/<pid>/ns/net` in a dedicated OS dialer thread (`os.setns(fd, os.CLONE_NEWNET)`), connects a `socket.socket` to `127.0.0.1:8642`, restores host netns, and hands the connected socket to `httpx.AsyncClient` (`<0.3 ms` overhead, zero container restarts).
- **Exact `:8642` Endpoints (`Authorization: Bearer <API_SERVER_KEY>`):**
  - Sessions: `GET /api/sessions`, `POST /api/sessions`, `GET /api/sessions/{session_id}`, `PATCH /api/sessions/{session_id}` (`{"archived": true}` for non-destructive handoff archive).
  - Run Start: `POST /v1/runs` with `Idempotency-Key`, header `X-Hermes-Session-Id: <session_id>`, and body `{"session_id": "<session_id>", "input": [{"role": "user", "content": <str | OpenAI multimodal content list>}]}`.
  - Run Stream: `GET /v1/runs/{run_id}/events` (SSE).
  - HITL Approval Callback: `POST /v1/runs/{run_id}/approval` with `{"choice": "once" | "session" | "always" | "deny", "request_id": "<request_id>"}`.
  - Run Cancel: `POST /v1/runs/{run_id}/stop`.
  - Cron Controls: `GET /api/jobs`, `POST /api/jobs/{job_id}/pause`, `POST /api/jobs/{job_id}/resume`, `POST /api/jobs/{job_id}/run`.
- **Exact `state.db` Read-Only Queries (`file:<host_home>/state.db?mode=ro`):**
  - Token & cost counters from `sessions`: `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens`, `message_count`, `tool_call_count`, `estimated_cost_usd`, `actual_cost_usd`, `parent_session_id`.
  - Out-of-band transcript rows from `messages`: `SELECT id, role, content, tool_name, tool_calls, token_count, timestamp FROM messages WHERE session_id = ? AND active = 1 ORDER BY timestamp ASC, id ASC`.
- **Path Translation Rule:** Files staged on the host at `<host_home>/cache/web_uploads/<safe_name>` MUST be `chown 10000:10000` (`chmod 0640`) and referenced in prompts as **`/opt/data/cache/web_uploads/<safe_name>`** (the container-internal mount path).

#### B. Belya & Almaz C99 Single-Threaded Turn Socket (`c99-bridge/chat_socket.{h,c}`)
- **Two Sibling C99 Repositories:** Applied to both `/opt/charness` (`M4F-S/Belya.git`, DB `/opt/charness/belya_memory.sqlite`, uploads `/opt/charness/uploads/`) and `/opt/almaz` (`M4F-S/Almaz.git`, DB `/opt/almaz/almaz_memory.sqlite`, uploads `/opt/almaz/uploads/`, supervised by `almaz-watchdog` process wrapper with no systemd `WatchdogSec` timeout).
- **Single-Threaded Event-Loop Integration:** Both daemons hold 64–83 stdio/HTTP MCP child processes and a non-thread-safe `BelyaAgent` struct. `chat_socket_poll_once(cs, harness)` runs inside `telegram_bot_run()`'s existing poll loop:
  - Binds `/run/agent-mesh/<agent>-chat.sock` (`chmod 0660`, backlog `8`).
  - **NDJSON Operations:**
    - `{"op":"status"}` → `{"ok":true,"session_id":"...","model":"...","msg_count":N,"context_tokens":N,"prompt_tokens":N,"cached_tokens":N,"rss_mb":F}`
    - `{"op":"sessions"}` / `{"op":"load_session","session_id":"..."}` / `{"op":"new_session","session_id":"...","title":"..."}` → wraps SQLite `sessions` & `session_messages` (`belya_agent_save_session`, `belya_agent_clear_history`, `belya_agent_load_session`).
    - `{"op":"turn","session_id":"...","prompt":"..."}` → switches/loads `session_id`, appends user message, runs `belya_agent_step()` loop, streams NDJSON events (`tool.started`, `tool.completed`, `approval.requested`, `assistant.completed`, `done`), and saves session to SQLite.
  - **Bounded 60s HITL Approval & Step-Boundary Cancellation *(Builder Call)*:** When `PERM_TIER_ASK` fires, `chat_socket` emits `{"event":"approval.requested","request_id":"...","tool":"...","args":"...","timeout_s":60}` on the active turn socket and `poll()`s that socket up to `60,000 ms` for `{"op":"approval","choice":"once"|"deny"}` or `{"op":"cancel"}`. On timeout, disconnect, or `cancel`, it auto-denies (`false`) and exits the turn loop cleanly at the current step boundary—guaranteeing the C99 daemon can never hang indefinitely.

#### C. Hardened `Ops Copilot` (`adapters/ops_copilot.py`) & LLM Provider Ladder *(Builder Call — Preserving Nexus Copilot v4 Security Audit)*
- **Strict Tool Authority Boundary (Zero `host_shell`, Zero `vps_reboot`, Zero `volume_prune`):**
  - **Read-Only Tools (`ALLOW`):** `get_vps_metrics`, `get_fleet_status`, `get_agent_logs`, `list_all_crons`, `get_inbox_alerts`, `get_caddy_tls_status`, `get_audit_log`.
  - **Operator-Approved Tools (`ApprovalCard` + SQLite atomic single-claim `10m` TTL):** `restart_agent(agent_id)` (enum-locked to the 7 agents) and `control_hermes_cron(agent_id, job_id, action)`.
  - **Step-Up Re-Auth Tools (`ApprovalCard` + 15-minute TOTP/Passkey freshness check):** `reload_caddy()` and `prune_dangling_images()`.
- **Fleet-Aligned LLM Provider Ladder (`Ops Copilot` & `handoff.py`):**
  - **Text Synthesis Primary:** `OPENCODE_GO_API_KEY` (`https://opencode.ai/zen/go/v1`, default model `deepseek-v4-flash`, `128,000` context window) → **Fallback:** `OPENROUTER_API_KEY` (`https://openrouter.ai/api/v1`, default model `google/gemini-2.5-flash`).
  - **Multimodal Audio STT & Vision Helper (`media.py`):** `OPENROUTER_API_KEY` → `google/gemini-2.5-flash`.
  - **Pre-Egress & Pre-Disk Secret Scrubbing:** `handoff.py` runs `scrub_secrets()` (stripping Anthropic, OpenAI `sk-proj-`, OpenRouter, OpenCode, GitHub, AWS, Telegram bot tokens, and configured `.env` secret values) on raw session transcripts **before** sending text to any external LLM endpoint and again before persisting `HANDOFF_<ts>.md`.

### 5.4 Multimodal Pipeline (Text, Voice, Photos, Videos, Files)

1. **Chunked Resumable Upload API (`5 MiB` chunks):**
   - `POST /api/uploads/init` (`{filename, mime_type, size_bytes, sha256?}`) → enforces max file size (`250 MiB` video, `50 MiB` document/audio, `25 MiB` image) and checks the `2.0 GiB` disk quota (evicting oldest expired blobs first) → returns `{upload_id, chunk_size: 5242880}`.
   - `PATCH /api/uploads/{upload_id}` (`Upload-Offset` header + raw binary chunk) → appends at verified offset.
   - `POST /api/uploads/{upload_id}/complete` → finalizes file and runs media preprocessing asynchronously with progress status:
2. **Per-Modality Processing:**
   - **Voice / Audio (`audio/*` — live mic `.mp4`/`.webm` or uploaded `.ogg`/`.mp3`/`.wav`/`.m4a`):**
     - `ffmpeg -y -i input -vn -ac 1 -ar 16000 -c:a libmp3lame -b:a 32k norm.mp3`
     - Sends base64 `input_audio` (`format: "mp3"`) to OpenRouter `google/gemini-2.5-flash` with strict verbatim transcription prompt → returns `{transcript, duration_s}`.
     - UI supports two UX modes right in the mic bar (matching Telegram + ChatGPT): **Transcribe to input box** (edit before sending) or **Send voice note directly** (displays playable waveform bubble + collapsible transcript, and passes transcript + staged audio path to the agent).
   - **Photos (`image/*`):**
     - Generates web preview thumbnail (`max 1600px` longest edge, EXIF GPS stripped by default unless toggled) + copies original into the target agent's readable staging directory (`<hermes_home>/cache/web_uploads/` or `/opt/{belya,almaz}/uploads/`).
     - For Hermes: attaches native multimodal `image_url` (`data:image/jpeg;base64,...`) content part + workspace path note.
     - For Belya/Almaz: runs a fast 1-call Vision extraction (`google/gemini-2.5-flash` OCR + visual description) if the active C99 model preset is text-only (e.g. DeepSeek), AND passes the local `/opt/{belya,almaz}/uploads/<file>` path so C99 tools can inspect it directly.
   - **Videos (`video/*` — `.mp4`, `.mov`, `.webm`, `.mkv`):**
     - `ffprobe` extracts duration, resolution, and codec metadata.
     - `ffmpeg` extracts (a) `16 kHz` mono audio track → transcribed via the same OpenRouter Gemini Flash audio pipeline, and (b) **6 evenly spaced keyframe JPEGs** (`max 1024px`) stitched/attached as visual frames + visual summary.
     - Stages original video file in agent's `uploads/` path (subject to `72h` raw-blob TTL reaper) while keeping the contact-sheet thumbnail + audio transcript permanently in the hub DB.
   - **Files (PDF, code, CSV, Markdown, JSON, ZIP, DOCX):**
     - Staged into the target agent's workspace `uploads/` folder with safe sanitized filenames (`0644`).
     - Extracts lightweight text/structure preview (`pdftotext` / Python `pypdf` for PDFs, UTF-8 text preview up to `32 KB` for code/CSV/logs, ZIP file tree listing) and injects a structured `<attachment path="..." name="..." type="...">` block into the turn so every agent can immediately read or run tools on the file.

### 5.5 Disconnect-Resilient Run Engine (`after_seq` Replay)

1. `POST /api/sessions/{session_id}/runs` starts an asynchronous server-side `asyncio.Task` immediately returning `{run_id, session_id, status: "running"}`.
2. Every emitted event (`run.started`, `thinking.delta`, `text.delta`, `tool.started`, `tool.completed`, `approval.requested`, `usage.updated`, `run.completed`, `run.failed`) is assigned a monotonic per-run integer `seq` (`1, 2, 3...`), appended to an in-memory ring buffer **and** flushed in batches to SQLite `run_events(run_id, seq, event_type, data_json, created_at)`.
3. `GET /api/runs/{run_id}/events?after_seq=0` (also honoring standard SSE `Last-Event-ID` header) streams `id: <seq>\nevent: <type>\ndata: <json>\n\n` with `: keepalive\n\n` every `15s`.
4. If an iPhone locks or switches Wi-Fi → 5G mid-turn, `EventSource` / `fetch` reconnects automatically with `Last-Event-ID: <last_seq>`, replays all missed chunks in order, and continues live streaming with zero lost tokens.

### 5.6 Session Token Counter & Atomic 2-Button Handoff Engine

#### A. Live Session Token Counter
- Displayed persistently in the top chat header:
  - **Compact Pill:** `42.1k / 128k (33%)` with smooth color progression (`<60%` emerald, `60–80%` amber, `>80%` rose pulsing badge `"Handoff advised"`).
  - **Popover Breakdown:** `Input tokens`, `Output tokens`, `Cache hit %`, `Reasoning tokens`, `Turn count`, `Estimated session cost ($)`.
  - Sources: Hermes `state.db` `sessions` row + run `usage` payload; Belya/Almaz `belya_agent_total_tokens()` + `total_prompt_tokens` / `total_cached_tokens`; Ops Copilot API `usage` response.

#### B. Structured 5-Section Handoff Artifact Schema
Every generated handoff markdown file (`HANDOFF_<YYYYMMDD-HHMMSS>_<session8>.md`, stored in `<agent_home>/handoffs/` and indexed in hub SQLite `handoffs` table) enforces 5 sections:
1. `# 1. Active Objective` (single crisp paragraph defining the exact goal and scope boundaries)
2. `# 2. Verified Completed Work & Current State` (exact file paths, git branch/commits, running services, test status)
3. `# 3. Key Decisions & Rejected Approaches` (explicitly records what was tried and *why* alternatives were rejected to prevent fresh-session regression loops)
4. `# 4. Known Pitfalls, Credentials/Paths & Open Blockers` (scrubbed of raw secrets via token regex scrubber)
5. `# 5. Immediate Next Actions` (ordered checklist starting with the exact first step for the next session)

#### C. The Two Handoff Buttons
1. **Button 1 — `Create Handoff` (`POST /api/sessions/{id}/handoff` with `mode="manual"`):**
   - Reads the full session transcript out-of-band from the adapter's message store (never mutating the live session).
   - **Overflow-Safe Compaction Guard:** If transcript tokens exceed `75%` of the model window, preserves System/Goal + first 2 user/assistant turns + **verbatim last 6 turns** while middle-out summarizing older tool outputs first—guaranteeing synthesis succeeds even if the session is at **100%+ context overflow**.
   - Atomically writes `<agent>/handoffs/HANDOFF_<ts>.md` (`tmp` → `fsync` → `os.replace`) and validates all 5 required headings are non-empty.
   - Opens the **Handoff Drawer** showing the rendered/editable Markdown with **`Copy`**, **`Download .md`**, and **`Start Blank Session`** actions.
2. **Button 2 — `Handoff & Auto-Resume` (`POST /api/sessions/{id}/handoff` with `mode="auto_resume"`, streamed via SSE progress steps):**
   - **Phase 1 (`1/4 Synthesizing Handoff…`):** Runs the exact overflow-safe out-of-band extractor above.
   - **Phase 2 (`2/4 Verifying Durable Handoff…`):** Atomically `fsync`s `HANDOFF_<ts>.md` and verifies non-empty content + SHA-256 checksum. **Hard Abort Gate:** If Phase 1 or 2 fails for any reason, returns error immediately—the current session remains 100% untouched.
   - **Phase 3 (`3/4 Archiving Old Session & Opening Fresh Session…`):** Marks old session `archived=1` (never deleted!) and creates a brand-new session with `parent_session_id = old_session_id` and `handoff_id` linked, resetting active context tokens to baseline.
   - **Phase 4 (`4/4 Reading Handoff in New Session…`):** Automatically submits Turn 1 to the new session:
     > *"New session initialized from handoff `<filename>` (parent session `<old_id>`). Read the full handoff below, confirm in 3 concise bullets: (1) current objective, (2) key constraints/rejected paths you will respect, and (3) the exact next step you are ready to execute—then wait for my go-ahead unless instructed otherwise.\n\n---\n<handoff_markdown>"*
   - Switches the UI smoothly to the new session, displaying a *"Continued from Handoff · View Parent Session"* banner at the top and streaming the agent's readiness confirmation!

### 5.7 Live VPS Telemetry, 4-Layer Cron Center & Briefing Inbox

1. **VPS Telemetry (`GET /api/ops/metrics` & `GET /api/ops/metrics/history?hours=24`):**
   - Samples every `30s` directly from `/proc/stat`, `/proc/meminfo`, `/proc/loadavg`, `os.statvfs("/")`, Docker Engine container stats, and `systemctl show belya.service almaz.service agent-hub.service` (`MemoryCurrent`, `ActiveState`, `SubState`, `MainPID`).
   - Retains 48 hours of 30-second points in SQLite `metrics_history`.
   - Top bar shows compact live pills (`CPU 18% · RAM 6.1/15.6 GB · Disk 80%`); dedicated **VPS** tab shows gauges, 24h SVG sparklines, and a read-only container/daemon health table (with operator-gated restart button restricted to allowlisted agent units only—never ERPNext/Pharmacy/DB containers!).
2. **4-Layer Cron Center (`GET /api/crons` + Hermes action endpoints):**
   - Normalizes all ~104 jobs into `{id, layer, owner, name, schedule_expr, human_schedule, command_or_prompt, enabled, last_run_at, next_run_at, last_status, last_output_preview, controllable}`:
     - `layer="hermes"` (52 jobs): reads `<home>/cron/jobs.json` + `<home>/cron/executions.db`; supports *Pause*, *Resume*, *Run Now* via `:8642/api/jobs/{id}/*` (with step-up auth) and full output modal from `<home>/cron/output/`.
     - `layer="c99"` (Belya & Almaz): reads `cron_jobs` table (`mode=ro`) from `belya_memory.sqlite` and `almaz_memory.sqlite`.
     - `layer="systemd"` (24 timers): parses `systemctl list-timers --all --output=json` + unit `Result` status.
     - `layer="host_cron"` (26 entries): parses root `crontab -l` and `/etc/cron.d/*` with next-run calculation via `croniter`.
3. **Proactive Briefing Inbox & VAPID Web Push (`/api/inbox`, `/api/push/subscribe`, `POST /api/internal/alerts`):**
   - **Polled Sources (`30s` interval):**
     1. Hermes `<host_home>/cron/executions.db` (`executions` and `cron_incidents` tables) + `<host_home>/cron/output/<job_id>/` markdown artifacts.
     2. Belya & Almaz `agent_timeline` tables (`belya_memory.sqlite`, `almaz_memory.sqlite`) + systemd journal completion summaries for `almaz-daily.service`, `almaz-digest.service`, and `almaz-guardian.service`.
     3. Failed host systemd units (`systemctl --failed --output=json`).
     4. Localhost-only ingest webhook (`POST http://127.0.0.1:8645/api/internal/alerts` authenticated with local `AGENT_HUB_INTERNAL_TOKEN`) for host watchdog scripts.
   - **Noise-Free Inbox & Push Filter Rule *(Builder Call)*:** All cron runs appear in the **Crons** tab execution log, **but** an unread **Inbox** item + encrypted RFC 8291 **VAPID Web Push** notification is emitted **only** when: (a) any job, incident, or systemd unit **fails** (`severity="critical"`), (b) a job writes a non-empty user-facing report to `<home>/cron/output/` or Almaz daily/digest/guardian report (`severity="info"` / `"warning"`), or (c) an explicit alert arrives on `/api/internal/alerts`. Empty routine maintenance ticks (WAL checkpoints, `debian-sa1`) are never pushed.

### 5.8 Frontend UI/UX & Mobile `WKWebView` Hardening

- **Layout Responsiveness:**
  - **Mobile (`375px–767px`):** Locked `position: fixed; inset: 0; height: 100dvh` app shell with `visualViewport` keyboard-height CSS variable (`--kb-offset`), `env(safe-area-inset-*)` padding, slide-over agent/session drawer, and native-style 4-item bottom tab bar (**Chats**, **Inbox**, **VPS**, **Crons**).
  - **Tablet/Desktop/macOS (`≥768px` / `≥1200px`):** 3-pane workspace (**Left:** 8-Agent rail + Session list & search; **Center:** Token counter + 2 Handoff buttons + Virtualized message stream + Multimodal composer; **Right [collapsible]:** Active session Handoff history, uploaded artifacts, & live VPS mini-gauges).
- **Performance Guards:**
  - **Token Stream Batching:** SSE deltas accumulate into a buffer flushed at most once per `50ms` (`requestAnimationFrame`) so 100+ tok/s streams never thrash DOM layout.
  - **Windowed Message Rendering:** Sessions exceeding `40` messages render older turns in a lightweight virtualized window (`content-visibility: auto` + collapsible tool-call groups) preventing iOS `WKWebView` Jetsam OOM.
- **`PlatformAdapter` Boundary (`src/lib/platform/types.ts`):**
  - Abstracts `secureStore` (Web cookie/memory vs Tauri Keychain vs Capacitor SecureStorage), `audioRecorder` (dynamic MIME `MediaRecorder` vs native `AVAudioRecorder`), `notifications` (VAPID Web Push vs native APNs/FCM), `haptics`, and `shareReceiver`.

### 5.9 Zero-Downtime Deployment, Cutover & `Nexus` Retirement

1. Install `/opt/agent-hub` virtualenv, build static frontend (`frontend/dist`), seed admin + TOTP secret via CLI, and start `agent-hub.service` listening on `127.0.0.1:8645` and `172.16.2.1:8645`.
2. Deploy C99 `chat_socket` patch to `/opt/charness` (`Belya`) and `/opt/almaz` (`Almaz`) after `make test && make test_asan` pass 100%, restoring `chattr +i`.
3. Run end-to-end automated smoke verification against `http://127.0.0.1:8645` across all 8 agents, multimodal uploads, both handoff buttons, VPS metrics, and 4-layer crons.
4. Back up `/opt/caddy/Caddyfile` and `/root/hermes-ops-src`, update `ops.42berlinaiclub.de` in `Caddyfile` to `reverse_proxy 172.16.2.1:8645 { flush_interval -1 }` with hardened CSP/HSTS headers, and run `docker exec sophia-caddy caddy reload --config /etc/caddy/Caddyfile`.
5. **Watchdog-Safe `Nexus` Retirement:**
   - Update `/root/scripts/hermes-watchdog.sh` (replacing `hermes-ops-srv` in `HERMES_CONTAINERS` with a `systemctl is-active --quiet agent-hub.service` check) and `/opt/sentinel/config.json` (replacing `hermes-ops-srv` / `nexus` check with `agent-hub`) **before** stopping `hermes-ops-srv`, preventing false-positive watchdog alerts.
   - Verify HTTPS live at `https://ops.42berlinaiclub.de`, then cleanly stop/disable `nexus-bot.service` and stop/remove `hermes-ops-srv` container (keeping `/root/backups/nexus-retired-<ts>.tar.gz` archive for 30 days).

---

## 6. What Is Left to the Builder

- Visual dark/light theme palette details (follow clean high-contrast dark-first operator aesthetic with emerald/amber/rose semantic status tokens and `lucide-svelte` icons).
- Internal SQLite index naming and helper module decomposition inside `app/services/` and `src/components/`.
- Exact copy of UI tooltips, empty states, and `demoTransport.ts` sample conversations.
