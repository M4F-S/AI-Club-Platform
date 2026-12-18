#!/usr/bin/env python3
"""End-to-end smoke verifier for Sovereign Agent Hub staging and production checks.

Reads credentials strictly from environment variables (zero hardcoded secrets):
  - AGENT_HUB_BASE_URL    (default: http://127.0.0.1:8645)
  - AGENT_HUB_USERNAME    (default: admin)
  - AGENT_HUB_PASSWORD    (required)
  - AGENT_HUB_TOTP_SECRET (Base32 TOTP secret to generate live 6-digit code)
    OR
  - AGENT_HUB_TOTP_CODE   (explicit 6-digit TOTP code)

Verifies:
  1. /api/health + strict CSP/framing headers (+ SPA root when mounted)
  2. 2FA login (password + TOTP) & /api/auth/me
  3. GET /api/agents lists all 8 fleet agents + session listing
  4. GET /api/ops/metrics (agent-hub RSS < 80 MiB)
  5. GET /api/crons across all 4 layers (hermes, c99, systemd, host_cron)
  6. Chunked upload + safe preview headers (nosniff & forced attachment on HTML)
  7. Button 1 Create Handoff & optional --full-turn live turn + Button 2 Handoff & Auto-Resume
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from typing import Any

import httpx

EXPECTED_AGENTS: tuple[str, ...] = (
    "toy",
    "old",
    "coin",
    "candy",
    "pencil",
    "belya",
    "almaz",
    "ops",
)
EXPECTED_CRON_LAYERS: tuple[str, ...] = ("hermes", "c99", "systemd", "host_cron")
REQUIRED_HANDOFF_HEADINGS: tuple[str, ...] = (
    "## 1. Objective & Current Status",
    "## 2. Key Decisions & Constraints",
    "## 3. Completed Work & Artifacts",
    "## 4. Open Issues & Risks",
    "## 5. Exact Next Steps",
)


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str


def _resolve_totp_code() -> str:
    explicit = os.environ.get("AGENT_HUB_TOTP_CODE", "").strip()
    if explicit:
        return explicit
    secret = os.environ.get("AGENT_HUB_TOTP_SECRET", "").strip()
    if not secret:
        raise ValueError(
            "Set AGENT_HUB_TOTP_SECRET or AGENT_HUB_TOTP_CODE in the environment."
        )
    try:
        import pyotp
    except ImportError as exc:
        raise RuntimeError(
            "pyotp is required when using AGENT_HUB_TOTP_SECRET; run with the backend venv Python."
        ) from exc
    return str(pyotp.TOTP(secret).now())


def _parse_sse_stream(response: httpx.Response) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    current_event = "message"
    data_lines: list[str] = []

    def _flush() -> None:
        nonlocal current_event, data_lines
        if not data_lines:
            current_event = "message"
            return
        raw = "\n".join(data_lines)
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {"raw": raw}
        events.append((current_event, parsed))
        current_event = "message"
        data_lines = []

    for line in response.iter_lines():
        if line == "":
            _flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            current_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    _flush()
    return events


def _verify_security_headers(headers: httpx.Headers, label: str) -> None:
    csp = headers.get("content-security-policy", "")
    if "default-src 'self'" not in csp or "frame-ancestors 'none'" not in csp:
        raise AssertionError(f"{label}: missing strict Content-Security-Policy (got {csp!r})")
    if headers.get("x-content-type-options", "").lower() != "nosniff":
        raise AssertionError(f"{label}: missing X-Content-Type-Options: nosniff")
    if headers.get("x-frame-options", "").upper() != "DENY":
        raise AssertionError(f"{label}: missing X-Frame-Options: DENY")


def _chunked_upload(
    client: httpx.Client,
    csrf_headers: dict[str, str],
    *,
    agent_id: str,
    filename: str,
    mime_type: str,
    payload: bytes,
) -> dict[str, Any]:
    digest = hashlib.sha256(payload).hexdigest()
    init_resp = client.post(
        "/api/uploads/init",
        json={
            "agent_id": agent_id,
            "filename": filename,
            "mime_type": mime_type,
            "size_bytes": len(payload),
            "sha256": digest,
        },
        headers=csrf_headers,
    )
    init_resp.raise_for_status()
    upload_id = str(init_resp.json()["upload_id"])

    patch_headers = {
        **csrf_headers,
        "Upload-Offset": "0",
        "Content-Type": "application/octet-stream",
    }
    patch_resp = client.patch(
        f"/api/uploads/{upload_id}",
        content=payload,
        headers=patch_headers,
    )
    patch_resp.raise_for_status()
    if int(patch_resp.json().get("offset", -1)) != len(payload):
        raise AssertionError(f"Upload offset mismatch after PATCH: {patch_resp.text}")

    done_resp = client.post(
        f"/api/uploads/{upload_id}/complete",
        headers=csrf_headers,
    )
    done_resp.raise_for_status()
    result: dict[str, Any] = done_resp.json()
    if not result.get("agent_visible_path"):
        raise AssertionError(f"Completed upload missing agent_visible_path: {result}")
    return result


def run_smoke_checks(args: argparse.Namespace) -> list[CheckResult]:
    results: list[CheckResult] = []
    username = os.environ.get("AGENT_HUB_USERNAME", "admin").strip() or "admin"
    password = os.environ.get("AGENT_HUB_PASSWORD", "")
    if not password:
        raise ValueError("AGENT_HUB_PASSWORD environment variable is required.")

    base_url = args.base_url.rstrip("/")
    csrf_headers: dict[str, str] = {}

    with httpx.Client(base_url=base_url, timeout=args.timeout, follow_redirects=False) as client:
        # 1. Health & CSP headers
        health = client.get("/api/health")
        health.raise_for_status()
        if health.json() != {"status": "ok"}:
            raise AssertionError(f"Unexpected /api/health body: {health.text}")
        _verify_security_headers(health.headers, "/api/health")

        spa_note = ""
        root_resp = client.get("/")
        if root_resp.status_code == 200:
            _verify_security_headers(root_resp.headers, "/")
            spa_note = " + SPA root 200"
        results.append(
            CheckResult("health_and_csp", "PASS", f"/api/health ok + strict CSP{spa_note}")
        )

        # 2. 2FA Login (password + TOTP)
        totp_code = _resolve_totp_code()
        login_resp = client.post(
            "/api/auth/login",
            json={
                "username": username,
                "password": password,
                "totp_code": totp_code,
                "client_type": "web",
                "device_name": "smoke-verify",
            },
        )
        if login_resp.status_code != 200:
            raise AssertionError(
                f"2FA login failed with HTTP {login_resp.status_code}: {login_resp.text}"
            )
        login_data = login_resp.json()
        if not login_data.get("authenticated"):
            raise AssertionError(f"Login did not authenticate: {login_data}")
        csrf_token = str(login_data.get("csrf_token") or "")
        if not csrf_token:
            raise AssertionError("Cookie login did not return csrf_token")
        csrf_headers = {"X-CSRF-Token": csrf_token}

        me_resp = client.get("/api/auth/me")
        me_resp.raise_for_status()
        if me_resp.json().get("username") != username:
            raise AssertionError(f"/api/auth/me username mismatch: {me_resp.json()}")
        results.append(
            CheckResult("auth_2fa_login", "PASS", f"Authenticated as {username} (web cookie + CSRF)")
        )

        # 3. GET /api/agents listing all 8 agents
        agents_resp = client.get("/api/agents")
        agents_resp.raise_for_status()
        agents_list = agents_resp.json().get("agents", [])
        by_id = {str(item.get("id")): item for item in agents_list}
        missing = [aid for aid in EXPECTED_AGENTS if aid not in by_id]
        if missing:
            raise AssertionError(f"Missing expected agents in /api/agents: {missing}")

        online_ids = [aid for aid in EXPECTED_AGENTS if by_id[aid].get("online")]
        offline_ids = [aid for aid in EXPECTED_AGENTS if not by_id[aid].get("online")]
        if args.require_all_online and offline_ids:
            raise AssertionError(f"Agents offline under --require-all-online: {offline_ids}")

        session_counts: dict[str, int] = {}
        for aid in online_ids:
            sess_resp = client.get(f"/api/agents/{aid}/sessions")
            sess_resp.raise_for_status()
            session_counts[aid] = len(sess_resp.json().get("sessions", []))
        results.append(
            CheckResult(
                "agents_roster",
                "PASS",
                f"8/8 registered ({len(online_ids)} online: {', '.join(online_ids)}; sessions={session_counts})",
            )
        )

        # 4. GET /api/ops/metrics & agent-hub RSS < 80 MiB
        metrics_resp = client.get("/api/ops/metrics")
        metrics_resp.raise_for_status()
        metrics = metrics_resp.json()
        for key in ("cpu_pct", "mem_used_bytes", "mem_total_bytes", "disk_pct", "units"):
            if key not in metrics:
                raise AssertionError(f"/api/ops/metrics missing key {key!r}")

        hub_unit = next(
            (u for u in metrics.get("units", []) if u.get("name") == "agent-hub.service"),
            None,
        )
        rss_detail = "agent-hub.service memory_bytes unavailable (non-systemd host)"
        if hub_unit is not None and int(hub_unit.get("memory_bytes") or 0) > 0:
            rss_mib = int(hub_unit["memory_bytes"]) / (1024.0 * 1024.0)
            if rss_mib >= args.max_rss_mib:
                raise AssertionError(
                    f"agent-hub.service RSS {rss_mib:.1f} MiB exceeds budget {args.max_rss_mib:.1f} MiB"
                )
            rss_detail = f"agent-hub.service RSS={rss_mib:.1f} MiB (< {args.max_rss_mib:.0f} MiB)"
        results.append(
            CheckResult(
                "ops_metrics",
                "PASS",
                f"cpu={metrics['cpu_pct']:.1f}% disk={metrics['disk_pct']:.1f}% ({rss_detail})",
            )
        )

        # 5. GET /api/crons across all 4 layers
        crons_resp = client.get("/api/crons")
        crons_resp.raise_for_status()
        crons_data = crons_resp.json()
        counts = crons_data.get("counts", {})
        missing_layers = [layer for layer in EXPECTED_CRON_LAYERS if layer not in counts]
        if missing_layers:
            raise AssertionError(f"/api/crons missing layer counts: {missing_layers}")
        total_crons = int(counts.get("total", 0))
        if total_crons < args.min_crons:
            raise AssertionError(
                f"Total cron jobs {total_crons} below --min-crons={args.min_crons} (counts={counts})"
            )
        results.append(
            CheckResult(
                "crons_4_layers",
                "PASS",
                f"total={total_crons} (hermes={counts['hermes']}, c99={counts['c99']}, "
                f"systemd={counts['systemd']}, host_cron={counts['host_cron']})",
            )
        )

        # 6. Chunked upload + safe preview headers
        target_agent = args.agent
        txt_att = _chunked_upload(
            client,
            csrf_headers,
            agent_id=target_agent,
            filename="smoke-note.txt",
            mime_type="text/plain",
            payload=b"Sovereign Agent Hub smoke verification payload.\n",
        )
        txt_preview = client.get(f"/api/uploads/{txt_att['upload_id']}/preview")
        txt_preview.raise_for_status()
        if txt_preview.headers.get("x-content-type-options", "").lower() != "nosniff":
            raise AssertionError("Text upload preview missing X-Content-Type-Options: nosniff")

        html_att = _chunked_upload(
            client,
            csrf_headers,
            agent_id=target_agent,
            filename="untrusted.html",
            mime_type="text/html",
            payload=b"<html><body><script>alert(1)</script></body></html>",
        )
        html_preview = client.get(f"/api/uploads/{html_att['upload_id']}/preview")
        html_preview.raise_for_status()
        if html_preview.headers.get("x-content-type-options", "").lower() != "nosniff":
            raise AssertionError("HTML upload preview missing X-Content-Type-Options: nosniff")
        disp = html_preview.headers.get("content-disposition", "").lower()
        if "attachment" not in disp:
            raise AssertionError(
                f"Active HTML preview was not forced to Content-Disposition: attachment (got {disp!r})"
            )
        results.append(
            CheckResult(
                "chunked_upload_preview",
                "PASS",
                f"Uploaded & verified safe previews for agent={target_agent} (nosniff + HTML attachment)",
            )
        )

        # 7. Button 1 Create Handoff & optional --full-turn live turn + Button 2 Handoff & Auto-Resume
        if args.skip_handoff:
            results.append(CheckResult("handoff_checks", "SKIP", "Skipped via --skip-handoff"))
        else:
            sess_create = client.post(
                f"/api/agents/{target_agent}/sessions",
                json={"title": "Smoke Verify Session"},
                headers=csrf_headers,
            )
            sess_create.raise_for_status()
            session_id = str(sess_create.json()["id"])

            if args.full_turn:
                run_resp = client.post(
                    f"/api/agents/{target_agent}/sessions/{session_id}/runs",
                    json={"prompt": "Reply with exactly: SMOKE_OK"},
                    headers=csrf_headers,
                )
                if run_resp.status_code != 202:
                    raise AssertionError(
                        f"Expected 202 from start run, got {run_resp.status_code}: {run_resp.text}"
                    )
                run_id = str(run_resp.json()["run_id"])

                with client.stream(
                    "GET", f"/api/runs/{run_id}/events", timeout=args.turn_timeout
                ) as sse_resp:
                    sse_resp.raise_for_status()
                    turn_events = _parse_sse_stream(sse_resp)

                event_names = [name for name, _ in turn_events]
                if "turn.completed" not in event_names:
                    raise AssertionError(
                        f"Live turn did not reach turn.completed (events={event_names})"
                    )
                detail_resp = client.get(f"/api/agents/{target_agent}/sessions/{session_id}")
                detail_resp.raise_for_status()
                usage = detail_resp.json().get("usage", {})
                results.append(
                    CheckResult(
                        "live_turn_and_usage",
                        "PASS",
                        f"agent={target_agent} run={run_id[:8]} completed (context_tokens={usage.get('context_tokens', 0)})",
                    )
                )

            # Button 1: Manual Handoff
            b1_resp = client.post(
                f"/api/agents/{target_agent}/sessions/{session_id}/handoff",
                json={"mode": "manual"},
                headers=csrf_headers,
                timeout=args.turn_timeout,
            )
            b1_resp.raise_for_status()
            b1_data = b1_resp.json()
            markdown = str(b1_data.get("markdown") or "")
            missing_headings = [h for h in REQUIRED_HANDOFF_HEADINGS if h not in markdown]
            if missing_headings:
                raise AssertionError(f"Button 1 handoff missing headings: {missing_headings}")
            results.append(
                CheckResult(
                    "button1_create_handoff",
                    "PASS",
                    f"handoff_id={str(b1_data.get('id', ''))[:8]} verified 5 sections ({b1_data.get('file_path')})",
                )
            )

            # Button 2: Handoff & Auto-Resume (when --full-turn is enabled)
            if args.full_turn:
                with client.stream(
                    "POST",
                    f"/api/agents/{target_agent}/sessions/{session_id}/handoff",
                    json={"mode": "auto_resume"},
                    headers=csrf_headers,
                    timeout=args.turn_timeout,
                ) as b2_stream:
                    b2_stream.raise_for_status()
                    b2_events = _parse_sse_stream(b2_stream)

                completed = [data for name, data in b2_events if name == "handoff.completed"]
                if not completed:
                    raise AssertionError(
                        f"Button 2 auto_resume did not emit handoff.completed (events={[n for n, _ in b2_events]})"
                    )
                new_sid = completed[-1].get("new_session_id") or completed[-1].get("target_session_id")
                if not new_sid:
                    raise AssertionError(
                        f"Button 2 handoff.completed missing new_session_id: {completed[-1]}"
                    )
                results.append(
                    CheckResult(
                        "button2_handoff_auto_resume",
                        "PASS",
                        f"Archived {session_id[:12]} -> resumed child session {str(new_sid)[:12]}",
                    )
                )
            else:
                results.append(
                    CheckResult(
                        "button2_handoff_auto_resume",
                        "SKIP",
                        "Pass --full-turn to run live turn + Button 2 auto-resume",
                    )
                )

        # Clean up smoke session
        client.post("/api/auth/logout", headers=csrf_headers)

    return results


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="End-to-end smoke verification for Sovereign Agent Hub."
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("AGENT_HUB_BASE_URL", "http://127.0.0.1:8645"),
        help="Target Agent Hub base URL (default: http://127.0.0.1:8645)",
    )
    parser.add_argument(
        "--agent",
        default="ops",
        help="Agent ID used for upload, live turn, and handoff checks (default: ops)",
    )
    parser.add_argument(
        "--max-rss-mib",
        type=float,
        default=80.0,
        help="Maximum allowed agent-hub.service RSS in MiB (default: 80.0)",
    )
    parser.add_argument(
        "--min-crons",
        type=int,
        default=0,
        help="Minimum expected total cron jobs across all 4 layers (e.g. 90 on VPS)",
    )
    parser.add_argument(
        "--require-all-online",
        action="store_true",
        help="Fail if any of the 8 fleet agents is offline",
    )
    parser.add_argument(
        "--full-turn",
        action="store_true",
        help="Execute live agent turn, token usage check, and Button 2 Handoff & Auto-Resume",
    )
    parser.add_argument(
        "--skip-handoff",
        action="store_true",
        help="Skip LLM-backed handoff checks (useful when LLM keys are not configured)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="Default HTTP timeout in seconds (default: 20.0)",
    )
    parser.add_argument(
        "--turn-timeout",
        type=float,
        default=120.0,
        help="Timeout in seconds for live turns and handoff synthesis (default: 120.0)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        results = run_smoke_checks(args)
    except Exception as exc:
        print(f"[FAIL] smoke_verify: {exc}", file=sys.stderr)
        return 1

    for res in results:
        print(f"[{res.status}] {res.name}: {res.detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
