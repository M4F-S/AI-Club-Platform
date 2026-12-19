# Sovereign Agent Hub — Staging, Rollout, Cutover & Rollback Runbook

Target host layout: `/opt/agent-hub` served by `agent-hub.service` on explicit non-wildcard sockets `127.0.0.1:8645` (loopback) and `172.16.2.1:8645` (`docker_sophia-net` gateway for `sophia-caddy`).

> **Security rule:** Never commit `/etc/agent-hub/agent-hub.env`, API keys, VAPID private keys, passwords, or TOTP secrets into Git.

---

## 1. Staging Deploy (`/opt/agent-hub` on `:8645`)

1. Sync `agent-hub/` to `/opt/agent-hub` on the VPS (keeping `agent-hub/frontend/dist` built via `npm ci && npm run build`).
2. Create the backend virtualenv and install dependencies:
   ```bash
   cd /opt/agent-hub/backend
   python3 -m venv .venv
   .venv/bin/pip install --upgrade pip
   .venv/bin/pip install -e .
   ```
3. Inspect `sophia-caddy`'s container IP on `docker_sophia-net` (when `sophia-caddy` connects to `172.16.2.1:8645`, Uvicorn sees `sophia-caddy`'s container IP as the TCP peer, not the host gateway `172.16.2.1`):
   ```bash
   CADDY_IP="$(docker inspect -f '{{(index .NetworkSettings.Networks "docker_sophia-net").IPAddress}}' sophia-caddy)"
   echo "sophia-caddy IP: ${CADDY_IP}"
   ```
   Create `/etc/agent-hub/agent-hub.env` (`chmod 0600`, owned by `root:root`), substituting `${CADDY_IP}` into `AGENT_HUB_TRUSTED_PROXIES` (CIDR subnets such as `172.16.2.0/24` are also supported if `sophia-caddy`'s IP changes across container recreates):
   ```ini
   AGENT_HUB_BIND_HOSTS=127.0.0.1,172.16.2.1
   AGENT_HUB_PORT=8645
   AGENT_HUB_STATIC_DIR=/opt/agent-hub/frontend/dist
   AGENT_HUB_DB_PATH=/var/lib/agent-hub/hub.db
   AGENT_HUB_UPLOAD_DIR=/var/lib/agent-hub/uploads
   AGENT_HUB_RP_ID=ops.42berlinaiclub.de
   AGENT_HUB_RP_NAME=Sovereign Agent Hub
   AGENT_HUB_SECURE_COOKIES=true
   AGENT_HUB_TRUSTED_PROXIES=127.0.0.1,::1,<CADDY_IP>
   AGENT_HUB_INTERNAL_TOKEN=<generate-32-byte-hex>
   OPENROUTER_API_KEY=<existing-vps-openrouter-key>
   OPENCODE_GO_API_KEY=<existing-vps-opencode-key>
   AGENT_HUB_VAPID_PUBLIC_KEY=<vapid-public-key>
   AGENT_HUB_VAPID_PRIVATE_KEY=<vapid-private-key>
   AGENT_HUB_VAPID_SUBJECT=mailto:ops@42berlinaiclub.de
   ```
4. Seed the admin account and TOTP secret (never pass passwords on a shared shell history without leading space or env var):
   ```bash
   set -a && source /etc/agent-hub/agent-hub.env && set +a
   cd /opt/agent-hub/backend
   .venv/bin/python -m app.seed_admin --username admin
   ```
   Scan or store the printed `Provisioning URI` / `TOTP Secret` in your password manager/authenticator. To rotate TOTP later, re-run with `--reset-totp`.
5. Allow only the private `docker_sophia-net` bridge (`172.16.2.0/24`) to reach `172.16.2.1:8645` through UFW, then install and start the hardened systemd unit:
   ```bash
   ufw allow from 172.16.2.0/24 to 172.16.2.1 port 8645 proto tcp comment "sophia-caddy to agent-hub"
   install -m 0644 /opt/agent-hub/deploy/agent-hub.service /etc/systemd/system/agent-hub.service
   systemctl daemon-reload
   systemctl enable --now agent-hub.service
   systemctl status agent-hub.service --no-pager
   ```
6. Verify dual-socket bind (must show ONLY `127.0.0.1:8645` and `172.16.2.1:8645`, never `0.0.0.0`):
   ```bash
   ss -tlnp | grep 8645
   curl -fsSI http://127.0.0.1:8645/api/health
   ```

---

## 2. C99 Bridge Rollout (`Belya` & `Almaz`)

Always preview with `--dry-run` first:

```bash
bash /opt/agent-hub/deploy/install_c99_bridge.sh --dry-run
bash /opt/agent-hub/deploy/install_c99_bridge.sh
```

What the script enforces:
- Timestamped backup of `/opt/charness`, `/opt/almaz`, `/opt/belya/belya`, and `/opt/almaz/almaz` in `/root/backups/c99-bridge-<ts>/`.
- Copies `chat_socket.{h,c}`, runs `make test && make test_asan`, then runs a clean production build (`make clean && make`) and verifies the resulting binary is newly built and NOT linked against `libasan`/`AddressSanitizer` **before** unlocking `chattr -i`.
- Atomically installs binaries, immediately re-locks `chattr +i` (guaranteed via `EXIT` trap even on error), restarts `belya.service` and `almaz.service`, and verifies `/run/agent-mesh/{belya,almaz}-chat.sock` exist with mode `0660` and answer `{"op":"status"}`.

---

## 3. Staging Smoke Verification

Run against `http://127.0.0.1:8645` before touching Caddy or Nexus:

```bash
export AGENT_HUB_USERNAME=admin
read -rs AGENT_HUB_PASSWORD; export AGENT_HUB_PASSWORD; echo
read -rs AGENT_HUB_TOTP_SECRET; export AGENT_HUB_TOTP_SECRET; echo

/opt/agent-hub/backend/.venv/bin/python /opt/agent-hub/deploy/smoke_verify.py \
  --base-url http://127.0.0.1:8645 \
  --require-all-online \
  --min-crons 90 \
  --full-turn
```

Expected: Exit code `0` with `[PASS]` across `health_and_csp`, `auth_2fa_login`, `agents_roster` (8/8), `ops_metrics` (`RSS < 80 MiB`), `crons_4_layers`, `chunked_upload_preview` (text, PNG inline image, HTML attachment), `voice_stt`, `live_turn_and_usage`, `button1_create_handoff`, and `button2_handoff_auto_resume`.

---

## 4. Watchdog-Safe Cutover (`ops.42berlinaiclub.de`)

Preview first, then execute:

```bash
bash /opt/agent-hub/deploy/cutover.sh --dry-run
bash /opt/agent-hub/deploy/cutover.sh
```

Post-cutover verification:
```bash
curl -fsSI https://ops.42berlinaiclub.de/
curl -fsS https://ops.42berlinaiclub.de/api/health
systemctl status agent-hub.service belya.service almaz.service --no-pager
journalctl -u agent-hub.service -n 50 --no-pager
```

---

## 5. Instant Rollback

Every cutover stores a complete backup in `/root/backups/nexus-retired-<ts>/`. To revert immediately:

```bash
bash /opt/agent-hub/deploy/cutover.sh --rollback /root/backups/nexus-retired-<ts>
```

To restore a C99 daemon binary from backup:
```bash
chattr -i /opt/belya/belya
cp -a /root/backups/c99-bridge-<ts>/belya.bin.bak /opt/belya/belya
chattr +i /opt/belya/belya
systemctl restart belya.service
```
