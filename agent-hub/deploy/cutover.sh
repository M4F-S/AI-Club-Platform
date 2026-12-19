#!/usr/bin/env bash
# Watchdog-safe zero-downtime cutover from Nexus (hermes-ops-srv + nexus-bot.service)
# to Sovereign Agent Hub (agent-hub.service on 172.16.2.1:8645) for ops.42berlinaiclub.de.
#
# Strict ordering guarantees:
#   1. Verifies local http://127.0.0.1:8645/api/health BEFORE touching anything.
#   2. Backs up Caddyfile, hermes-ops-src, hermes-watchdog.sh, and sentinel/config.json
#      into /root/backups/nexus-retired-<ts>/.
#   3. Updates ops.42berlinaiclub.de in Caddyfile with `flush_interval -1`,
#      `header_up X-Real-IP {remote_host}`, and hardened security headers; validates via
#      `caddy validate`; reloads `sophia-caddy`; verifies https://ops.42berlinaiclub.de/api/health
#      (auto-reverts Caddyfile on validation or health failure).
#   4. Updates hermes-watchdog.sh and /opt/sentinel/config.json BEFORE stopping Nexus.
#   5. Stops/disables nexus-bot.service and stops/removes ONLY hermes-ops-srv.
#
# Usage:
#   cutover.sh [--dry-run]
#   cutover.sh --rollback <backup_dir> [--dry-run]

set -euo pipefail

DRY_RUN=0
ROLLBACK_DIR=""

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --rollback)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "ERROR: --rollback requires a <backup_dir> argument." >&2
                exit 2
            fi
            ROLLBACK_DIR="$2"
            shift 2
            ;;
        -h|--help)
            cat <<'EOF'
Usage:
  cutover.sh [--dry-run]
  cutover.sh --rollback <backup_dir> [--dry-run]

Options:
  --dry-run                Show all planned operations without modifying files, Caddy, watchdogs, or services.
  --rollback <backup_dir>  Restore Caddyfile, hermes-watchdog.sh, and sentinel/config.json from <backup_dir> and reload Caddy.
EOF
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

CADDYFILE="${CADDYFILE:-/opt/caddy/Caddyfile}"
CADDY_CONTAINER="${CADDY_CONTAINER:-sophia-caddy}"
CADDY_CONTAINER_CONFIG="${CADDY_CONTAINER_CONFIG:-/etc/caddy/Caddyfile}"
HERMES_OPS_SRC="${HERMES_OPS_SRC:-/root/hermes-ops-src}"
WATCHDOG_SCRIPT="${WATCHDOG_SCRIPT:-/root/scripts/hermes-watchdog.sh}"
SENTINEL_CONFIG="${SENTINEL_CONFIG:-/opt/sentinel/config.json}"
BACKUP_ROOT="${BACKUP_ROOT:-/root/backups}"

TARGET_DOMAIN="${TARGET_DOMAIN:-ops.42berlinaiclub.de}"
UPSTREAM_ADDR="${UPSTREAM_ADDR:-172.16.2.1:8645}"
LOCAL_HEALTH_URL="${LOCAL_HEALTH_URL:-http://127.0.0.1:8645/api/health}"
PUBLIC_HEALTH_URL="${PUBLIC_HEALTH_URL:-https://ops.42berlinaiclub.de/api/health}"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="${BACKUP_ROOT}/nexus-retired-${TS}"

log() {
    printf '[cutover] %s\n' "$*"
}

die() {
    printf '[cutover] ERROR: %s\n' "$*" >&2
    exit 1
}

run_cmd() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

validate_and_reload_caddy() {
    log "Validating Caddyfile inside ${CADDY_CONTAINER}..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] docker exec %q caddy validate --config %q --adapter caddyfile\n' "$CADDY_CONTAINER" "$CADDY_CONTAINER_CONFIG"
        printf '[dry-run] docker exec %q caddy reload --config %q --adapter caddyfile\n' "$CADDY_CONTAINER" "$CADDY_CONTAINER_CONFIG"
        return 0
    fi
    docker exec "$CADDY_CONTAINER" caddy validate --config "$CADDY_CONTAINER_CONFIG" --adapter caddyfile || return 1
    log "Reloading ${CADDY_CONTAINER}..."
    docker exec "$CADDY_CONTAINER" caddy reload --config "$CADDY_CONTAINER_CONFIG" --adapter caddyfile || return 2
}

rewrite_caddyfile() {
    local caddyfile_path="$1"
    local domain="$2"
    local upstream="$3"
    local dry_run="$4"

    python3 - "$caddyfile_path" "$domain" "$upstream" "$dry_run" <<'PY'
import os
import re
import sys
import tempfile

caddyfile_path, domain, upstream, dry_run_flag = sys.argv[1:5]
dry_run = dry_run_flag == "1"

new_block = (
    f"{domain} {{\n"
    f"    header {{\n"
    f'        Strict-Transport-Security "max-age=31536000; includeSubDomains"\n'
    f'        X-Frame-Options "DENY"\n'
    f'        X-Content-Type-Options "nosniff"\n'
    f'        Referrer-Policy "strict-origin-when-cross-origin"\n'
    f"        -Server\n"
    f"    }}\n"
    f"    reverse_proxy {upstream} {{\n"
    f"        flush_interval -1\n"
    f"        header_up X-Real-IP {{remote_host}}\n"
    f"    }}\n"
    f"}}\n"
)

if dry_run and not os.path.exists(caddyfile_path):
    print(f"[dry-run] Would write {domain} block into {caddyfile_path}:\n{new_block}")
    sys.exit(0)

with open(caddyfile_path, "r", encoding="utf-8") as fh:
    lines = fh.readlines()

header_re = re.compile(
    r"^\s*(?:https?://)?" + re.escape(domain) + r"(?:\s*,\s*[^\{]+)?\s*\{\s*$"
)

out_lines: list[str] = []
replaced = False
idx = 0
while idx < len(lines):
    line = lines[idx]
    if not replaced and header_re.match(line):
        depth = line.count("{") - line.count("}")
        idx += 1
        while idx < len(lines) and depth > 0:
            depth += lines[idx].count("{") - lines[idx].count("}")
            idx += 1
        out_lines.append(new_block)
        replaced = True
        continue
    out_lines.append(line)
    idx += 1

if not replaced:
    if out_lines and not out_lines[-1].endswith("\n"):
        out_lines.append("\n")
    if out_lines and out_lines[-1].strip() != "":
        out_lines.append("\n")
    out_lines.append(new_block)

updated_text = "".join(out_lines)
if dry_run:
    action = "replace existing" if replaced else "append new"
    print(f"[dry-run] Would {action} {domain} block in {caddyfile_path}:\n{new_block}")
    sys.exit(0)

target_dir = os.path.dirname(os.path.abspath(caddyfile_path))
fd, tmp_path = tempfile.mkstemp(prefix=".Caddyfile.tmp.", dir=target_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(updated_text)
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, caddyfile_path)
finally:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
PY
}

update_watchdog_script() {
    local script_path="$1"
    local dry_run="$2"

    if [[ "$dry_run" -eq 1 ]]; then
        log "[dry-run] Would update ${script_path}: remove hermes-ops-srv from HERMES_CONTAINERS and add systemctl is-active --quiet agent-hub.service check."
        return 0
    fi

    if [[ ! -f "$script_path" ]]; then
        log "Watchdog script not found at ${script_path}; skipping update."
        return 0
    fi

    python3 - "$script_path" <<'PY'
import os
import re
import stat
import sys
import tempfile

script_path = sys.argv[1]
with open(script_path, "r", encoding="utf-8") as fh:
    original = fh.read()

out_lines = []
for line in original.splitlines(keepends=True):
    if not line.lstrip().startswith("#") and "hermes-ops-srv" in line:
        indent_len = len(line) - len(line.lstrip(" \t"))
        indent = line[:indent_len]
        body = line[indent_len:]
        body = re.sub(
            r'(?:(?<=[\s(])(["\'])hermes-ops-srv\1|(?<![A-Za-z0-9_.-])hermes-ops-srv(?![A-Za-z0-9_.-]))',
            "",
            body,
        )
        body = re.sub(r"[ \t]{2,}", " ", body)
        body = re.sub(r"\([ \t]+", "(", body)
        body = re.sub(r"[ \t]+\)", ")", body)
        body = re.sub(
            r'^((?:export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*=)(["\'])[ \t]*(.*?)[ \t]*\2([ \t]*(?:#.*)?\r?\n?)$',
            r"\1\2\3\2\4",
            body,
        )
        line = indent + body
    out_lines.append(line)
updated = "".join(out_lines)

marker_begin = "# BEGIN AGENT-HUB WATCHDOG CHECK"
marker_end = "# END AGENT-HUB WATCHDOG CHECK"
agent_hub_block = f"""
{marker_begin}
if ! systemctl is-active --quiet agent-hub.service; then
    echo "$(date -u +%FT%TZ) WARN: agent-hub.service inactive; restarting..." >&2
    systemctl restart agent-hub.service || true
fi
{marker_end}
"""

if marker_begin not in updated:
    if not updated.endswith("\n"):
        updated += "\n"
    updated += agent_hub_block

orig_mode = stat.S_IMODE(os.stat(script_path).st_mode)
target_dir = os.path.dirname(os.path.abspath(script_path))
fd, tmp_path = tempfile.mkstemp(prefix=".watchdog.tmp.", dir=target_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(updated)
    os.chmod(tmp_path, orig_mode)
    os.replace(tmp_path, script_path)
finally:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
PY

    bash -n "$script_path" || die "Updated watchdog script failed bash -n syntax check: ${script_path}"
    log "Updated and syntax-verified ${script_path}"
}

update_sentinel_config() {
    local config_path="$1"
    local dry_run="$2"

    if [[ "$dry_run" -eq 1 ]]; then
        log "[dry-run] Would update ${config_path}: replace hermes-ops-srv / nexus-bot references with agent-hub.service."
        return 0
    fi

    if [[ ! -f "$config_path" ]]; then
        log "Sentinel config not found at ${config_path}; skipping update."
        return 0
    fi

    python3 - "$config_path" <<'PY'
import json
import os
import stat
import sys
import tempfile

config_path = sys.argv[1]
with open(config_path, "r", encoding="utf-8") as fh:
    data = json.load(fh)

CONTAINER_LIST_KEYS = {"containers", "docker_containers", "docker"}
SYSTEMD_LIST_KEYS = ("systemd_units", "services", "systemd_services", "units")
NEXUS_TOKENS = {"hermes-ops-srv", "nexus", "nexus-bot", "nexus-bot.service"}
SYSTEMD_REPLACE_TOKENS = {"hermes-ops-srv", "nexus-bot", "nexus-bot.service"}


def is_nexus_monitor_dict(obj: dict) -> bool:
    for key in ("name", "id", "container", "target", "unit", "service"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() in NEXUS_TOKENS:
            return True
    return False


def transform_nexus_monitor_dict(obj: dict) -> dict:
    out = {}
    had_container = False
    for k, v in obj.items():
        kl = k.lower()
        if kl == "container" and isinstance(v, str) and v.strip().lower() in NEXUS_TOKENS:
            had_container = True
            continue
        if kl in ("name", "id") and isinstance(v, str) and v.strip().lower() in NEXUS_TOKENS:
            out[k] = "agent-hub"
        elif kl in ("type", "kind") and isinstance(v, str) and v.strip().lower() in {"docker", "container"}:
            out[k] = "systemd"
        elif kl in ("unit", "service", "target") and isinstance(v, str) and v.strip().lower() in NEXUS_TOKENS:
            out[k] = "agent-hub.service"
        else:
            out[k] = transform(v, parent_key=k)
    if had_container:
        if not any(existing.lower() in ("unit", "service") for existing in out):
            out["unit"] = "agent-hub.service"
        if not any(existing.lower() in ("type", "kind") for existing in out):
            out["type"] = "systemd"
    return out


def dedup_monitor_list(items: list) -> list:
    out = []
    seen_agent_hub_str = False
    seen_agent_hub_monitor = False
    for item in items:
        if item == "agent-hub.service":
            if seen_agent_hub_str:
                continue
            seen_agent_hub_str = True
        elif isinstance(item, dict):
            unit_val = item.get("unit") or item.get("service") or item.get("target")
            name_val = item.get("name") or item.get("id")
            if unit_val == "agent-hub.service" or name_val == "agent-hub":
                if seen_agent_hub_monitor:
                    continue
                seen_agent_hub_monitor = True
        out.append(item)
    return out


def transform(obj, parent_key: str = ""):
    if isinstance(obj, str):
        if obj in SYSTEMD_REPLACE_TOKENS:
            return "agent-hub.service"
        return obj.replace("hermes-ops-srv", "agent-hub").replace("nexus-bot.service", "agent-hub.service")

    if isinstance(obj, list):
        key_l = parent_key.lower()
        if key_l in CONTAINER_LIST_KEYS:
            out = []
            for item in obj:
                if isinstance(item, str) and item == "hermes-ops-srv":
                    continue
                if isinstance(item, dict) and is_nexus_monitor_dict(item):
                    continue
                out.append(transform(item))
            return out

        out = []
        for item in obj:
            if isinstance(item, dict) and is_nexus_monitor_dict(item):
                out.append(transform_nexus_monitor_dict(item))
            else:
                out.append(transform(item))
        return dedup_monitor_list(out)

    if isinstance(obj, dict):
        if is_nexus_monitor_dict(obj):
            return transform_nexus_monitor_dict(obj)

        out = {}
        removed_from_containers = False
        for k, v in obj.items():
            kl = k.lower()
            if kl in CONTAINER_LIST_KEYS and isinstance(v, list):
                new_list = []
                for item in v:
                    if isinstance(item, str) and item == "hermes-ops-srv":
                        removed_from_containers = True
                        continue
                    if isinstance(item, dict) and is_nexus_monitor_dict(item):
                        removed_from_containers = True
                        continue
                    new_list.append(transform(item))
                out[k] = new_list
            elif kl in NEXUS_TOKENS and isinstance(v, dict):
                target_key = "agent-hub"
                if target_key not in out and target_key not in obj:
                    out[target_key] = transform_nexus_monitor_dict(v)
            else:
                out[k] = transform(v, parent_key=k)

        if removed_from_containers:
            systemd_key = None
            for candidate in SYSTEMD_LIST_KEYS:
                for existing_k in out:
                    if existing_k.lower() == candidate and isinstance(out[existing_k], list):
                        if all(isinstance(el, str) for el in out[existing_k]):
                            systemd_key = existing_k
                            break
                if systemd_key is not None:
                    break
            if systemd_key is not None:
                if "agent-hub.service" not in out[systemd_key]:
                    out[systemd_key].append("agent-hub.service")
            else:
                out["systemd_units"] = ["agent-hub.service"]
        return out

    return obj

updated = transform(data)
serialized = json.dumps(updated, indent=2, ensure_ascii=False) + "\n"

orig_mode = stat.S_IMODE(os.stat(config_path).st_mode)
target_dir = os.path.dirname(os.path.abspath(config_path))
fd, tmp_path = tempfile.mkstemp(prefix=".sentinel.tmp.", dir=target_dir)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(serialized)
    os.chmod(tmp_path, orig_mode)
    os.replace(tmp_path, config_path)
finally:
    if os.path.exists(tmp_path):
        os.unlink(tmp_path)
PY
    log "Updated and JSON-verified ${config_path}"
}

do_rollback() {
    local bdir="$1"
    log "Rolling back from backup directory: ${bdir}"
    if [[ "$DRY_RUN" -eq 0 ]]; then
        [[ -d "$bdir" ]] || die "Rollback directory does not exist: ${bdir}"
        [[ -f "${bdir}/Caddyfile" ]] || die "Missing backed-up Caddyfile in ${bdir}"
    fi

    if [[ "$DRY_RUN" -eq 1 || -f "${bdir}/Caddyfile" ]]; then
        run_cmd cp -a "${bdir}/Caddyfile" "$CADDYFILE"
    fi
    if [[ "$DRY_RUN" -eq 1 || -f "${bdir}/hermes-watchdog.sh" ]]; then
        run_cmd cp -a "${bdir}/hermes-watchdog.sh" "$WATCHDOG_SCRIPT"
    fi
    if [[ "$DRY_RUN" -eq 1 || -f "${bdir}/sentinel-config.json" ]]; then
        run_cmd cp -a "${bdir}/sentinel-config.json" "$SENTINEL_CONFIG"
    fi

    validate_and_reload_caddy

    if [[ "$DRY_RUN" -eq 1 ]]; then
        log "[dry-run] Would re-enable nexus-bot.service if present."
    elif systemctl list-unit-files nexus-bot.service >/dev/null 2>&1; then
        systemctl enable --now nexus-bot.service || log "WARN: could not start nexus-bot.service"
    fi

    log "Rollback of Caddyfile, watchdogs, and nexus-bot.service completed."
    if [[ -f "${bdir}/hermes-ops-src.tar.gz" ]]; then
        log "Note: hermes-ops-src archive is preserved at ${bdir}/hermes-ops-src.tar.gz if container recreation is needed."
    fi
}

do_cutover() {
    # 1. Pre-flight check: verify local Agent Hub is healthy BEFORE touching anything.
    log "Pre-flight: checking ${LOCAL_HEALTH_URL}..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] curl -fsS --max-time 5 %q\n' "$LOCAL_HEALTH_URL"
        printf '[dry-run] systemctl is-active --quiet agent-hub.service\n'
    else
        command -v curl >/dev/null 2>&1 || die "curl command not found"
        command -v docker >/dev/null 2>&1 || die "docker command not found"
        command -v python3 >/dev/null 2>&1 || die "python3 command not found"
        [[ -f "$CADDYFILE" ]] || die "Caddyfile not found at ${CADDYFILE}"

        local health_body
        health_body="$(curl -fsS --max-time 5 "$LOCAL_HEALTH_URL")" \
            || die "Local Agent Hub health check failed at ${LOCAL_HEALTH_URL}; aborting before making changes."
        if [[ "$health_body" != *'"ok"'* ]]; then
            die "Unexpected local health response: ${health_body}"
        fi
        if command -v systemctl >/dev/null 2>&1; then
            systemctl is-active --quiet agent-hub.service \
                || die "agent-hub.service is not active; start and verify staging first."
        fi
        log "Local Agent Hub health OK: ${health_body}"
    fi

    # 2. Backup Caddyfile, hermes-ops-src, hermes-watchdog.sh, and sentinel/config.json.
    log "Backing up existing configuration into ${BACKUP_DIR}..."
    run_cmd mkdir -p "$BACKUP_DIR"
    if [[ "$DRY_RUN" -eq 1 || -f "$CADDYFILE" ]]; then
        run_cmd cp -a "$CADDYFILE" "${BACKUP_DIR}/Caddyfile"
    fi
    if [[ "$DRY_RUN" -eq 1 || -f "$WATCHDOG_SCRIPT" ]]; then
        run_cmd cp -a "$WATCHDOG_SCRIPT" "${BACKUP_DIR}/hermes-watchdog.sh"
    fi
    if [[ "$DRY_RUN" -eq 1 || -f "$SENTINEL_CONFIG" ]]; then
        run_cmd cp -a "$SENTINEL_CONFIG" "${BACKUP_DIR}/sentinel-config.json"
    fi
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] tar -czf %q -C %q %q (if %q exists)\n' \
            "${BACKUP_DIR}/hermes-ops-src.tar.gz" "$(dirname "$HERMES_OPS_SRC")" "$(basename "$HERMES_OPS_SRC")" "$HERMES_OPS_SRC"
    elif [[ -d "$HERMES_OPS_SRC" ]]; then
        tar -czf "${BACKUP_DIR}/hermes-ops-src.tar.gz" \
            -C "$(dirname "$HERMES_OPS_SRC")" "$(basename "$HERMES_OPS_SRC")"
    fi

    # 3. Update Caddyfile, validate, reload sophia-caddy, and verify public HTTPS health.
    log "Updating ${TARGET_DOMAIN} block in ${CADDYFILE} -> ${UPSTREAM_ADDR}..."
    rewrite_caddyfile "$CADDYFILE" "$TARGET_DOMAIN" "$UPSTREAM_ADDR" "$DRY_RUN"

    if [[ "$DRY_RUN" -eq 0 ]]; then
        local caddy_rc=0
        validate_and_reload_caddy || caddy_rc=$?
        if [[ "$caddy_rc" -ne 0 ]]; then
            log "ERROR: Caddy validation/reload failed (rc=${caddy_rc}); restoring ${BACKUP_DIR}/Caddyfile..."
            cp -a "${BACKUP_DIR}/Caddyfile" "$CADDYFILE"
            if [[ "$caddy_rc" -eq 2 ]]; then
                docker exec "$CADDY_CONTAINER" caddy reload --config "$CADDY_CONTAINER_CONFIG" --adapter caddyfile || true
            fi
            die "Aborted cutover due to Caddy failure."
        fi

        log "Verifying live HTTPS health at ${PUBLIC_HEALTH_URL}..."
        local pub_ok=0
        local attempt=0
        while (( attempt < 10 )); do
            if curl -fsS --max-time 5 "$PUBLIC_HEALTH_URL" | grep -q '"ok"'; then
                pub_ok=1
                break
            fi
            sleep 1
            attempt=$((attempt + 1))
        done
        if [[ "$pub_ok" -ne 1 ]]; then
            log "ERROR: Public health check failed at ${PUBLIC_HEALTH_URL}; reverting Caddyfile..."
            cp -a "${BACKUP_DIR}/Caddyfile" "$CADDYFILE"
            docker exec "$CADDY_CONTAINER" caddy reload --config "$CADDY_CONTAINER_CONFIG" --adapter caddyfile || true
            die "Aborted cutover; Nexus and watchdogs left untouched."
        fi
        log "Verified public HTTPS health at ${PUBLIC_HEALTH_URL}"
    else
        validate_and_reload_caddy
        printf '[dry-run] curl -fsS --max-time 5 %q\n' "$PUBLIC_HEALTH_URL"
    fi

    # 4. Update watchdogs BEFORE stopping Nexus so zero false-positive alerts fire.
    log "Updating watchdogs before retiring Nexus..."
    update_watchdog_script "$WATCHDOG_SCRIPT" "$DRY_RUN"
    update_sentinel_config "$SENTINEL_CONFIG" "$DRY_RUN"

    # 5. Retire nexus-bot.service and hermes-ops-srv ONLY (never touch other containers).
    log "Retiring nexus-bot.service and hermes-ops-srv..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] systemctl disable --now nexus-bot.service (if unit exists)\n'
        printf '[dry-run] docker stop hermes-ops-srv && docker rm hermes-ops-srv (if container exists)\n'
    else
        if command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files nexus-bot.service 2>/dev/null | grep -q nexus-bot.service; then
            systemctl disable --now nexus-bot.service || true
            log "Stopped and disabled nexus-bot.service"
        else
            log "nexus-bot.service not installed; skipping."
        fi

        if docker ps -a --format '{{.Names}}' | grep -qx 'hermes-ops-srv'; then
            docker stop hermes-ops-srv
            docker rm hermes-ops-srv
            log "Stopped and removed hermes-ops-srv container"
        else
            log "hermes-ops-srv container not present; skipping."
        fi
    fi

    log "Cutover complete! Rollback command: $0 --rollback ${BACKUP_DIR}"
}

if [[ -n "$ROLLBACK_DIR" ]]; then
    do_rollback "$ROLLBACK_DIR"
else
    do_cutover
fi
