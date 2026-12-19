#!/usr/bin/env bash
# Deploy the Sovereign Agent Hub C99 Unix-socket bridge (chat_socket.{h,c})
# to Belya (/opt/charness -> /opt/belya/belya) and Almaz (/opt/almaz -> /opt/almaz/almaz).
#
# Guarantees:
#   - Timestamped backups in /root/backups/c99-bridge-<ts>/ before modifying anything.
#   - Runs standalone + per-daemon `make test && make test_asan` followed by a clean
#     production build (`make clean && make`) and ASan-free binary check BEFORE `chattr -i`.
#   - Atomic same-filesystem install + immediate `chattr +i` re-lock (also enforced via EXIT trap).
#   - Restarts belya.service & almaz.service and verifies 0660 socket permissions.
#
# Usage:
#   install_c99_bridge.sh [--dry-run]

set -euo pipefail

DRY_RUN=0
for arg in "$@"; do
    case "$arg" in
        --dry-run)
            DRY_RUN=1
            ;;
        -h|--help)
            cat <<'EOF'
Usage: install_c99_bridge.sh [--dry-run]

Options:
  --dry-run   Print planned backup, build, chattr, install, and verification steps without mutating host state.
EOF
            exit 0
            ;;
        *)
            echo "ERROR: Unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_SRC_DIR="${BRIDGE_SRC_DIR:-$(cd "${SCRIPT_DIR}/../c99-bridge" && pwd)}"

BELYA_SRC_DIR="${BELYA_SRC_DIR:-/opt/charness}"
BELYA_BIN_PATH="${BELYA_BIN_PATH:-/opt/belya/belya}"
BELYA_SERVICE="${BELYA_SERVICE:-belya.service}"
BELYA_SOCK="${BELYA_SOCK:-/run/agent-mesh/belya-chat.sock}"

ALMAZ_SRC_DIR="${ALMAZ_SRC_DIR:-/opt/almaz}"
ALMAZ_BIN_PATH="${ALMAZ_BIN_PATH:-/opt/almaz/almaz}"
ALMAZ_SERVICE="${ALMAZ_SERVICE:-almaz.service}"
ALMAZ_SOCK="${ALMAZ_SOCK:-/run/agent-mesh/almaz-chat.sock}"

BACKUP_ROOT="${BACKUP_ROOT:-/root/backups}"
TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="${BACKUP_ROOT}/c99-bridge-${TS}"

UNLOCKED_BINS=()
TMP_FILES=()

log() {
    printf '[c99-bridge] %s\n' "$*"
}

die() {
    printf '[c99-bridge] ERROR: %s\n' "$*" >&2
    exit 1
}

cleanup_and_relock() {
    local f
    for f in "${TMP_FILES[@]:-}"; do
        if [[ -n "$f" && -e "$f" ]]; then
            rm -f "$f" || true
        fi
    done

    local bin
    for bin in "${UNLOCKED_BINS[@]:-}"; do
        if [[ -n "$bin" && -e "$bin" ]]; then
            if command -v chattr >/dev/null 2>&1; then
                if ! chattr +i "$bin"; then
                    printf '[c99-bridge] CRITICAL: Failed to re-lock immutable flag on %s\n' "$bin" >&2
                else
                    log "Re-locked immutable flag: chattr +i ${bin}"
                fi
            fi
        fi
    done
}
trap cleanup_and_relock EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_cmd() {
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

find_target_subdir() {
    local tree="$1"
    if [[ -d "${tree}/src" && -f "${tree}/src/telegram_adapter.c" ]]; then
        printf '%s' "${tree}/src"
    else
        printf '%s' "${tree}"
    fi
}

find_built_binary() {
    local tree="$1"
    local name="$2"
    local candidate
    for candidate in "${tree}/${name}" "${tree}/build/${name}" "${tree}/bin/${name}"; do
        if [[ -x "$candidate" ]]; then
            printf '%s' "$candidate"
            return 0
        fi
    done
    return 1
}

check_bridge_wiring() {
    local tree="$1"
    local target_dir="$2"
    local daemon_name="$3"

    if [[ -f "${target_dir}/telegram_adapter.c" ]]; then
        if ! grep -q "chat_socket_poll_once" "${target_dir}/telegram_adapter.c"; then
            die "${daemon_name}: ${target_dir}/telegram_adapter.c does not call chat_socket_poll_once() yet; wire the single-line poll hook before rollout."
        fi
    else
        log "WARN: ${target_dir}/telegram_adapter.c not found in ${tree}; verify chat_socket_poll_once() hook manually."
    fi

    if [[ -f "${tree}/Makefile" ]]; then
        if ! grep -q "chat_socket" "${tree}/Makefile"; then
            die "${daemon_name}: ${tree}/Makefile does not reference chat_socket.c yet; add chat_socket.c to sources before rollout."
        fi
    else
        die "${daemon_name}: Makefile not found in ${tree}."
    fi
}

verify_production_binary() {
    local built_bin="$1"
    local daemon_name="$2"
    local build_marker="$3"

    [[ -x "$built_bin" ]] || die "${daemon_name}: production binary missing or not executable: ${built_bin}"
    if [[ -n "$build_marker" && -e "$build_marker" && "$built_bin" -ot "$build_marker" ]]; then
        die "${daemon_name}: production binary ${built_bin} appears stale (older than clean build)"
    fi

    local check_out=""
    if command -v ldd >/dev/null 2>&1; then
        check_out="$(ldd "$built_bin" 2>/dev/null || true)"
        if grep -qiE 'libasan|libubsan|AddressSanitizer' <<<"$check_out"; then
            die "${daemon_name}: refusing to install ASan/UBSan-linked binary (${built_bin}, detected via ldd)"
        fi
    elif command -v otool >/dev/null 2>&1; then
        check_out="$(otool -L "$built_bin" 2>/dev/null || true)"
        if grep -qiE 'libasan|libubsan|libclang_rt\.asan|AddressSanitizer' <<<"$check_out"; then
            die "${daemon_name}: refusing to install ASan/UBSan-linked binary (${built_bin}, detected via otool)"
        fi
    fi

    if command -v nm >/dev/null 2>&1; then
        check_out="$(nm -u "$built_bin" 2>/dev/null || nm -D "$built_bin" 2>/dev/null || nm "$built_bin" 2>/dev/null || true)"
        if grep -qE '__asan_init|__asan_report|__ubsan_handle' <<<"$check_out"; then
            die "${daemon_name}: refusing to install ASan/UBSan-instrumented binary (${built_bin}, detected via nm)"
        fi
    fi

    if command -v strings >/dev/null 2>&1; then
        if strings "$built_bin" 2>/dev/null | grep -E 'libasan|__asan_init|AddressSanitizer' >/dev/null; then
            die "${daemon_name}: refusing to install ASan-instrumented binary (${built_bin}, detected via strings)"
        fi
    fi

    log "Verified clean production binary for ${daemon_name}: ${built_bin} (newly built, no ASan/UBSan linkage)"
}

build_and_test_tree() {
    local tree="$1"
    local daemon_name="$2"
    log "Building and running full C99 test + ASan/UBSan suite + clean production build for ${daemon_name} in ${tree}..."
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] (cd %q && make test && make test_asan && make clean && make)\n' "$tree"
        printf '[dry-run] Verify newly built %s production binary is NOT linked against libasan/AddressSanitizer\n' "$daemon_name"
        return 0
    fi
    (
        cd "$tree"
        make test
        make test_asan
        make clean
    )

    local old_bin=""
    if old_bin="$(find_built_binary "$tree" "$daemon_name")"; then
        log "WARN: make clean did not remove pre-existing binary ${old_bin}; removing before production build..."
        rm -f "$old_bin"
    fi

    local build_marker
    build_marker="$(mktemp)"
    TMP_FILES+=("$build_marker")

    (
        cd "$tree"
        make
    )

    local built_bin=""
    built_bin="$(find_built_binary "$tree" "$daemon_name")" \
        || die "Could not locate newly built ${daemon_name} production binary in ${tree}"
    verify_production_binary "$built_bin" "$daemon_name" "$build_marker"
}

atomic_install_locked_binary() {
    local built_bin="$1"
    local target_bin="$2"
    local daemon_name="$3"

    log "Installing ${daemon_name} binary atomically: ${built_bin} -> ${target_bin}"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] chattr -i %q\n' "$target_bin"
        printf '[dry-run] install -m 0755 %q %q.new.$$\n' "$built_bin" "$target_bin"
        printf '[dry-run] mv -f %q.new.$$ %q\n' "$target_bin" "$target_bin"
        printf '[dry-run] chattr +i %q\n' "$target_bin"
        return 0
    fi

    [[ -x "$built_bin" ]] || die "Built binary not found or not executable: ${built_bin}"
    [[ -d "$(dirname "$target_bin")" ]] || die "Target binary directory does not exist: $(dirname "$target_bin")"

    local owner="root"
    local group="root"
    if [[ -e "$target_bin" ]]; then
        owner="$(stat -c '%U' "$target_bin")"
        group="$(stat -c '%G' "$target_bin")"
    fi

    # Record before unlocking so EXIT trap always re-locks even on mid-flight error.
    UNLOCKED_BINS+=("$target_bin")
    if [[ -e "$target_bin" ]]; then
        chattr -i "$target_bin"
    fi

    local tmp_bin="${target_bin}.new.$$"
    TMP_FILES+=("$tmp_bin")
    install -m 0755 -o "$owner" -g "$group" "$built_bin" "$tmp_bin"
    mv -f "$tmp_bin" "$target_bin"

    chattr +i "$target_bin"
    if command -v lsattr >/dev/null 2>&1; then
        local attrs
        attrs="$(lsattr "$target_bin" | awk '{print $1}')"
        if [[ "$attrs" != *i* ]]; then
            die "Immutable flag verification failed for ${target_bin} (attrs=${attrs})"
        fi
        log "Verified immutable flag on ${target_bin}: ${attrs}"
    fi
}

verify_socket() {
    local sock_path="$1"
    local service_name="$2"

    if [[ "$DRY_RUN" -eq 1 ]]; then
        printf '[dry-run] Verify %s active and %s exists with mode 0660\n' "$service_name" "$sock_path"
        return 0
    fi

    local attempt=0
    while (( attempt < 30 )); do
        if systemctl is-active --quiet "$service_name" && [[ -S "$sock_path" ]]; then
            break
        fi
        sleep 0.5
        attempt=$((attempt + 1))
    done

    systemctl is-active --quiet "$service_name" || die "${service_name} is not active after restart"
    [[ -S "$sock_path" ]] || die "Expected Unix socket missing after restart: ${sock_path}"

    local mode
    mode="$(stat -c '%a' "$sock_path")"
    if [[ "$mode" != "660" ]]; then
        die "Socket ${sock_path} has mode ${mode}, expected 660"
    fi
    log "Verified ${service_name} active and ${sock_path} mode=${mode}"

    if command -v python3 >/dev/null 2>&1; then
        python3 - "$sock_path" <<'PY'
import json
import socket
import sys

sock_path = sys.argv[1]
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
    s.settimeout(5.0)
    s.connect(sock_path)
    s.sendall(b'{"op":"status"}\n')
    data = b""
    while b"\n" not in data:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
resp = json.loads(data.decode("utf-8").strip())
if not resp.get("ok"):
    raise SystemExit(f"Socket status probe failed on {sock_path}: {resp}")
PY
        log "Verified NDJSON status probe on ${sock_path}"
    fi
}

main() {
    [[ -f "${BRIDGE_SRC_DIR}/chat_socket.h" ]] || die "Missing ${BRIDGE_SRC_DIR}/chat_socket.h"
    [[ -f "${BRIDGE_SRC_DIR}/chat_socket.c" ]] || die "Missing ${BRIDGE_SRC_DIR}/chat_socket.c"

    log "Bridge source: ${BRIDGE_SRC_DIR}"
    log "Backup dir:    ${BACKUP_DIR}"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        log "Running in --dry-run mode (no host modifications will be performed)."
    fi

    # 1. Verify standalone bridge unit tests + ASan pass before touching daemon trees.
    if [[ -f "${BRIDGE_SRC_DIR}/Makefile" ]]; then
        log "Running standalone c99-bridge verification (make test && make test_asan)..."
        if [[ "$DRY_RUN" -eq 1 ]]; then
            printf '[dry-run] (cd %q && make test && make test_asan)\n' "$BRIDGE_SRC_DIR"
        else
            (
                cd "$BRIDGE_SRC_DIR"
                make test
                make test_asan
            )
        fi
    fi

    if [[ "$DRY_RUN" -eq 0 ]]; then
        [[ -d "$BELYA_SRC_DIR" ]] || die "Missing Belya source tree: ${BELYA_SRC_DIR}"
        [[ -d "$ALMAZ_SRC_DIR" ]] || die "Missing Almaz source tree: ${ALMAZ_SRC_DIR}"
        command -v chattr >/dev/null 2>&1 || die "chattr command not found"
        command -v systemctl >/dev/null 2>&1 || die "systemctl command not found"
    fi

    # 2. Create timestamped backups of source trees and current immutable binaries.
    log "Creating timestamped backups in ${BACKUP_DIR}..."
    run_cmd mkdir -p "${BACKUP_DIR}"
    run_cmd tar -czf "${BACKUP_DIR}/charness.tar.gz" -C "$(dirname "$BELYA_SRC_DIR")" "$(basename "$BELYA_SRC_DIR")"
    run_cmd tar -czf "${BACKUP_DIR}/almaz.tar.gz" -C "$(dirname "$ALMAZ_SRC_DIR")" "$(basename "$ALMAZ_SRC_DIR")"
    if [[ "$DRY_RUN" -eq 1 || -f "$BELYA_BIN_PATH" ]]; then
        run_cmd cp -a "$BELYA_BIN_PATH" "${BACKUP_DIR}/belya.bin.bak"
    fi
    if [[ "$DRY_RUN" -eq 1 || -f "$ALMAZ_BIN_PATH" ]]; then
        run_cmd cp -a "$ALMAZ_BIN_PATH" "${BACKUP_DIR}/almaz.bin.bak"
    fi

    # 3. Copy chat_socket.{h,c} into both trees.
    local belya_target_dir almaz_target_dir
    if [[ "$DRY_RUN" -eq 1 ]]; then
        belya_target_dir="${BELYA_SRC_DIR}"
        almaz_target_dir="${ALMAZ_SRC_DIR}"
    else
        belya_target_dir="$(find_target_subdir "$BELYA_SRC_DIR")"
        almaz_target_dir="$(find_target_subdir "$ALMAZ_SRC_DIR")"
    fi

    log "Copying chat_socket.{h,c} into ${belya_target_dir} and ${almaz_target_dir}..."
    run_cmd cp -p "${BRIDGE_SRC_DIR}/chat_socket.h" "${belya_target_dir}/chat_socket.h"
    run_cmd cp -p "${BRIDGE_SRC_DIR}/chat_socket.c" "${belya_target_dir}/chat_socket.c"
    run_cmd cp -p "${BRIDGE_SRC_DIR}/chat_socket.h" "${almaz_target_dir}/chat_socket.h"
    run_cmd cp -p "${BRIDGE_SRC_DIR}/chat_socket.c" "${almaz_target_dir}/chat_socket.c"

    # 4. Verify wiring, run make test && make test_asan, clean production build, and ASan-free check BEFORE chattr -i.
    if [[ "$DRY_RUN" -eq 0 ]]; then
        check_bridge_wiring "$BELYA_SRC_DIR" "$belya_target_dir" "belya"
        check_bridge_wiring "$ALMAZ_SRC_DIR" "$almaz_target_dir" "almaz"
    else
        log "[dry-run] Would verify chat_socket_poll_once() wiring in telegram_adapter.c and Makefile for belya & almaz."
    fi

    build_and_test_tree "$BELYA_SRC_DIR" "belya"
    build_and_test_tree "$ALMAZ_SRC_DIR" "almaz"

    # 5. Unlock -> atomic install -> immediate re-lock for both binaries.
    local belya_built almaz_built
    if [[ "$DRY_RUN" -eq 1 ]]; then
        belya_built="${BELYA_SRC_DIR}/belya"
        almaz_built="${ALMAZ_SRC_DIR}/almaz"
    else
        belya_built="$(find_built_binary "$BELYA_SRC_DIR" "belya")" \
            || die "Could not locate built belya binary in ${BELYA_SRC_DIR}"
        almaz_built="$(find_built_binary "$ALMAZ_SRC_DIR" "almaz")" \
            || die "Could not locate built almaz binary in ${ALMAZ_SRC_DIR}"
    fi

    atomic_install_locked_binary "$belya_built" "$BELYA_BIN_PATH" "belya"
    atomic_install_locked_binary "$almaz_built" "$ALMAZ_BIN_PATH" "almaz"

    # 6. Restart daemons and verify sockets exist with 0660 permissions.
    log "Restarting ${BELYA_SERVICE} and ${ALMAZ_SERVICE}..."
    run_cmd systemctl restart "$BELYA_SERVICE" "$ALMAZ_SERVICE"

    verify_socket "$BELYA_SOCK" "$BELYA_SERVICE"
    verify_socket "$ALMAZ_SOCK" "$ALMAZ_SERVICE"

    log "C99 bridge rollout complete. Backups preserved in ${BACKUP_DIR}"
}

main "$@"
