"""Overflow-safe 5-section handoff synthesizer and atomic 4-phase auto-resume engine."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from app.adapters.base import AgentAdapter, TokenUsage, TranscriptTurn
from app.auth import record_audit
from app.config import Settings
from app.db import Database
from app.scrubber import scrub_secrets
from app.services.run_manager import RunManager, UnknownAgentError, validate_session_id

DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"
DEFAULT_OPENROUTER_MODEL = "google/gemini-3.8-flash"
DEFAULT_CONTEXT_LIMIT = 128_000
COMPACTION_THRESHOLD_RATIO = 0.75
_SAFETY_TOKEN_MARGIN = 2048

REQUIRED_HEADINGS: tuple[str, ...] = (
    "# 1. Active Objective",
    "# 2. Verified Completed Work & Current State",
    "# 3. Key Decisions & Rejected Approaches",
    "# 4. Known Pitfalls, Credentials/Paths & Open Blockers",
    "# 5. Immediate Next Actions",
)

_HANDOFF_SYSTEM_PROMPT = (
    "You are an expert engineering session handoff synthesizer for Sovereign Agent Hub. "
    "Produce a crisp, high-signal, factual Markdown handoff document from the provided agent "
    "session transcript so a fresh session can resume immediately without losing context.\n\n"
    "You MUST include ALL FIVE of the following exact top-level Markdown headings in exact order, "
    "each followed by concrete, non-empty bullet points or prose:\n"
    "# 1. Active Objective\n"
    "# 2. Verified Completed Work & Current State\n"
    "# 3. Key Decisions & Rejected Approaches\n"
    "# 4. Known Pitfalls, Credentials/Paths & Open Blockers\n"
    "# 5. Immediate Next Actions\n\n"
    "Rules:\n"
    "- Never output raw API keys, passwords, or tokens (keep [REDACTED] placeholders intact).\n"
    "- Include exact file paths, commands, ports, and verified status facts.\n"
    "- Distinguish verified completed work from planned or unverified work.\n"
    "- Output ONLY the Markdown document starting with '# 1. Active Objective'."
)

_SAFE_SESSION_TAG_RE = re.compile(r"[^A-Za-z0-9_-]+")
_FENCE_OPEN_RE = re.compile(r"^```(?:markdown|md)?[ \t]*\n", re.IGNORECASE)
_FENCE_CLOSE_RE = re.compile(r"\n```[ \t]*$")
_DIVIDER_ONLY_RE = re.compile(r"^[\s\-_*=]+$")

SynthesizerFn = Callable[[list[dict[str, str]]], Awaitable[str] | str]


class HandoffError(RuntimeError):
    """Base error raised by HandoffService operations."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class HandoffSynthesisError(HandoffError):
    """Raised when the external LLM synthesizer ladder fails."""


class HandoffValidationError(HandoffError, ValueError):
    """Raised when handoff Markdown fails 5-section structural validation."""


class HandoffNotFoundError(LookupError):
    """Raised when a requested handoff ID does not exist."""


@dataclass
class HandoffRecord:
    """Durable 5-section handoff brief persisted on disk and in SQLite."""

    id: str
    agent_id: str
    source_session_id: str
    target_session_id: str
    file_path: str
    sha256: str
    markdown: str
    created_at: float
    mode: str = "manual"


def estimate_tokens(text: str) -> int:
    """Conservatively estimate LLM token count without external tokenizer downloads."""
    if not text or not text.strip():
        return 0
    return max((len(text) + 3) // 4, len(text.split()))


def _normalize_newlines(text: str) -> str:
    """Normalize CRLF and CR line endings to LF before fence stripping, validation, and hashing."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _strip_outer_markdown_fence(text: str) -> str:
    cleaned = _normalize_newlines(text).strip()
    if _FENCE_OPEN_RE.match(cleaned) and _FENCE_CLOSE_RE.search(cleaned):
        unwrapped = _FENCE_OPEN_RE.sub("", cleaned, count=1)
        unwrapped = _FENCE_CLOSE_RE.sub("", unwrapped, count=1).strip()
        if unwrapped.startswith(REQUIRED_HEADINGS[0]):
            return unwrapped
    return cleaned


def validate_handoff_markdown(markdown: str) -> None:
    """Verify all 5 mandatory handoff headings exist in order with non-empty bodies."""
    if not isinstance(markdown, str) or not markdown.strip():
        raise HandoffValidationError("Handoff markdown is empty")

    normalized = _normalize_newlines(markdown)
    matches: list[tuple[str, int, int]] = []
    search_start = 0
    for heading in REQUIRED_HEADINGS:
        pattern = re.compile(rf"^{re.escape(heading)}[ \t]*$", re.MULTILINE)
        match = pattern.search(normalized, pos=search_start)
        if match is None:
            # Check if present out of order for a clearer error message.
            if pattern.search(normalized) is not None:
                raise HandoffValidationError(
                    f"Mandatory heading {heading!r} appears out of required order"
                )
            raise HandoffValidationError(f"Missing mandatory handoff heading: {heading!r}")
        matches.append((heading, match.start(), match.end()))
        search_start = match.end()

    for idx, (heading, _, end_pos) in enumerate(matches):
        next_start = matches[idx + 1][1] if idx + 1 < len(matches) else len(normalized)
        body = normalized[end_pos:next_start].strip()
        if not body or _DIVIDER_ONLY_RE.fullmatch(body):
            raise HandoffValidationError(
                f"Mandatory handoff section {heading!r} must contain non-empty content"
            )


def _format_turn(turn: TranscriptTurn, content_override: str | None = None) -> str:
    role = (turn.role or "unknown").strip().upper()
    header = f"[{role}: {turn.tool_name}]" if turn.tool_name else f"[{role}]"
    body = turn.content if content_override is None else content_override
    return f"{header}\n{body}"


def _condense_middle_turn(turn: TranscriptTurn) -> str:
    content = (turn.content or "").strip()
    is_tool = (turn.role or "").strip().lower() == "tool" or bool(turn.tool_name)
    max_chars = 220 if is_tool else 360
    if len(content) <= max_chars:
        return _format_turn(turn, content)
    head_len = 120 if is_tool else 220
    tail_len = 60 if is_tool else 90
    omitted_chars = max(0, len(content) - head_len - tail_len)
    orig_tokens = max(turn.token_count, estimate_tokens(content))
    compact_body = (
        f"{content[:head_len].rstrip()} "
        f"... [condensed ~{orig_tokens} tokens / {omitted_chars} chars omitted] ... "
        f"{content[-tail_len:].lstrip()}"
    )
    return _format_turn(turn, compact_body)


def _trim_to_token_budget(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    if estimate_tokens(text) <= max_tokens:
        return text
    max_chars = max(64, max_tokens * 3)
    if len(text) <= max_chars:
        words = text.split()
        if len(words) > max_tokens:
            return " ".join(words[: max(1, max_tokens - 6)]) + " ... [trimmed]"
        return text
    head_chars = int(max_chars * 0.65)
    tail_chars = max(16, max_chars - head_chars - 32)
    trimmed = f"{text[:head_chars].rstrip()} ... [trimmed] ... {text[-tail_chars:].lstrip()}"
    if estimate_tokens(trimmed) > max_tokens:
        words = trimmed.split()
        trimmed = " ".join(words[: max(1, max_tokens - 2)])
    return trimmed


def compact_transcript_for_handoff(
    turns: Sequence[TranscriptTurn],
    *,
    context_limit: int = DEFAULT_CONTEXT_LIMIT,
    usage: TokenUsage | None = None,
    threshold_ratio: float = COMPACTION_THRESHOLD_RATIO,
) -> tuple[str, bool]:
    """Compact overflowing transcripts middle-out while preserving first 2 + verbatim last 6 turns.

    Returns `(rendered_transcript, was_compacted)`.
    """
    effective_limit = max(4096, int(context_limit or DEFAULT_CONTEXT_LIMIT))
    threshold = int(threshold_ratio * effective_limit)
    target_budget = max(1024, threshold - _SAFETY_TOKEN_MARGIN)

    if not turns:
        return "(No prior transcript messages recorded.)", False

    raw_blocks = [_format_turn(turn) for turn in turns]
    raw_rendered = "\n\n".join(raw_blocks)
    raw_token_sum = sum(max(t.token_count, estimate_tokens(t.content)) for t in turns)
    rendered_tokens = estimate_tokens(raw_rendered)
    usage_tokens = usage.context_tokens if usage is not None else 0

    if max(rendered_tokens, raw_token_sum, usage_tokens) < threshold:
        return raw_rendered, False

    # 1. Preserve leading system / goal turns verbatim.
    first_non_system = 0
    while first_non_system < len(turns) and (turns[first_non_system].role or "").lower() == "system":
        first_non_system += 1
    system_turns = list(turns[:first_non_system])
    conv_turns = list(turns[first_non_system:])

    # 2. Identify first 2 user/assistant turns (head) and verbatim last 6 turns (tail).
    head_indices: set[int] = set()
    for idx, turn in enumerate(conv_turns):
        if (turn.role or "").strip().lower() in {"user", "assistant"}:
            head_indices.add(idx)
            if len(head_indices) >= 2:
                break
    if len(head_indices) < 2:
        for idx in range(min(2, len(conv_turns))):
            head_indices.add(idx)

    tail_start = max(0, len(conv_turns) - 6)
    tail_indices: set[int] = set(range(tail_start, len(conv_turns)))
    preserved_indices = head_indices | tail_indices
    middle_indices = [idx for idx in range(len(conv_turns)) if idx not in preserved_indices]

    # Pass 1: condense each middle turn (especially bulky tool outputs), keeping head + tail verbatim.
    system_blocks = [_format_turn(t) for t in system_turns]
    pass1_blocks: list[str] = list(system_blocks)
    for idx, turn in enumerate(conv_turns):
        if idx in preserved_indices:
            pass1_blocks.append(_format_turn(turn))
        else:
            pass1_blocks.append(_condense_middle_turn(turn))
    pass1_text = "\n\n".join(pass1_blocks)
    if estimate_tokens(pass1_text) <= target_budget:
        return pass1_text, True

    # Pass 2: collapse middle turns into a single bounded digest while keeping head + tail verbatim.
    head_blocks = [_format_turn(conv_turns[idx]) for idx in sorted(head_indices)]
    tail_only_indices = sorted(idx for idx in tail_indices if idx not in head_indices)
    tail_blocks = [_format_turn(conv_turns[idx]) for idx in tail_only_indices]

    preserved_tokens = sum(
        estimate_tokens(blk) for blk in (*system_blocks, *head_blocks, *tail_blocks)
    )
    remaining_for_middle = max(0, target_budget - preserved_tokens - 128)

    middle_digest = ""
    if middle_indices:
        tool_names = sorted(
            {
                conv_turns[idx].tool_name
                for idx in middle_indices
                if conv_turns[idx].tool_name
            }
        )
        tool_summary = ", ".join(tool_names[:12]) if tool_names else "none"
        header_line = (
            f"[COMPACTED MIDDLE SECTION: {len(middle_indices)} turns condensed; "
            f"tools invoked: {tool_summary}]"
        )
        if remaining_for_middle > 80:
            sample_lines: list[str] = [header_line]
            used = estimate_tokens(header_line)
            step = max(1, len(middle_indices) // 20)
            for idx in middle_indices[::step]:
                t = conv_turns[idx]
                role = (t.role or "turn").lower()
                label = f"{role}:{t.tool_name}" if t.tool_name else role
                snippet = " ".join((t.content or "").split())[:140]
                line = f"- ({label}) {snippet}"
                line_tokens = estimate_tokens(line)
                if used + line_tokens > remaining_for_middle:
                    break
                sample_lines.append(line)
                used += line_tokens
            middle_digest = "\n".join(sample_lines)
        else:
            middle_digest = header_line

    pass2_parts = [
        *system_blocks,
        *head_blocks,
        *([middle_digest] if middle_digest else []),
        *tail_blocks,
    ]
    pass2_text = "\n\n".join(part for part in pass2_parts if part)
    if estimate_tokens(pass2_text) <= target_budget:
        return pass2_text, True

    # Pass 3 (last resort): only if head + tail alone exceed target_budget, trim oversized blocks.
    non_empty_parts = [part for part in pass2_parts if part]
    per_part_budget = max(256, target_budget // max(1, len(non_empty_parts)))
    trimmed_parts = [_trim_to_token_budget(part, per_part_budget) for part in non_empty_parts]
    return "\n\n".join(trimmed_parts), True


def _sanitize_session_tag(session_id: str) -> str:
    cleaned = _SAFE_SESSION_TAG_RE.sub("", session_id)
    return (cleaned[:8] or "session").lower()


def _strip_inline_markdown(text: str) -> str:
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_objective_title(markdown: str, source_session_id: str) -> str:
    pattern = re.compile(rf"^{re.escape(REQUIRED_HEADINGS[0])}[ \t]*$", re.MULTILINE)
    match = pattern.search(markdown)
    if match is not None:
        rest = markdown[match.end() :]
        for raw_line in rest.splitlines():
            line = _strip_inline_markdown(raw_line.strip().lstrip("-*0123456789. ").strip())
            if line and not line.startswith("#"):
                if len(line) > 72:
                    line = line[:72].rsplit(" ", 1)[0].rstrip(" ,;:-") or line[:72]
                return f"Resumed: {line}"
    return f"Resumed from {source_session_id[:12]}"


def _ensure_handoff_dir(target_dir: Path, uid: int, gid: int) -> None:
    """Create handoff directory tree with 0750 mode and agent uid:gid ownership when running as root."""
    created_dirs: list[Path] = []
    cur = target_dir
    while not cur.exists():
        created_dirs.append(cur)
        if cur.parent == cur:
            break
        cur = cur.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    is_root = os.geteuid() == 0
    for d in reversed(created_dirs):
        try:
            os.chmod(d, 0o750)
        except OSError:
            pass
        if is_root and uid >= 0 and gid >= 0:
            try:
                os.chown(d, uid, gid)
            except OSError:
                pass


def _atomic_write_verified(
    target_path: Path,
    markdown_text: str,
    expected_sha256: str,
    *,
    uid: int = -1,
    gid: int = -1,
) -> None:
    """Write UTF-8 handoff atomically (NamedTemporaryFile + fsync + os.replace) and verify."""
    target_dir = target_path.parent
    _ensure_handoff_dir(target_dir, uid, gid)
    payload_bytes = markdown_text.encode("utf-8")

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_dir,
            prefix=".handoff_",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
            tmp_fh.write(payload_bytes)
            tmp_fh.flush()
            os.fsync(tmp_fh.fileno())

        try:
            os.chmod(tmp_path, 0o640)
        except OSError:
            pass
        if os.geteuid() == 0 and uid >= 0 and gid >= 0:
            try:
                os.chown(tmp_path, uid, gid)
            except OSError:
                pass

        # Verify temp file contents before atomic rename so target_path is never corrupted.
        staged_bytes = tmp_path.read_bytes()
        if not staged_bytes:
            raise HandoffError("Handoff temp file verification failed: file is empty")
        staged_sha = hashlib.sha256(staged_bytes).hexdigest()
        if staged_sha != expected_sha256:
            raise HandoffError(
                f"Handoff staged SHA-256 mismatch (expected {expected_sha256}, got {staged_sha})"
            )
        validate_handoff_markdown(staged_bytes.decode("utf-8"))

        os.replace(tmp_path, target_path)
        tmp_path = None

        # Best-effort directory fsync so the directory entry rename is durable.
        try:
            dir_fd = os.open(target_dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # Verification gate: read back written bytes and confirm SHA-256 + 5 mandatory headings.
    verified_bytes = target_path.read_bytes()
    if not verified_bytes:
        raise HandoffError("Handoff file verification failed: file on disk is empty")
    actual_sha = hashlib.sha256(verified_bytes).hexdigest()
    if actual_sha != expected_sha256:
        raise HandoffError(
            f"Handoff file SHA-256 mismatch after write (expected {expected_sha256}, got {actual_sha})"
        )
    validate_handoff_markdown(verified_bytes.decode("utf-8"))


def _extract_completion_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            str(part.get("text", "")).strip()
            for part in content
            if isinstance(part, dict) and part.get("text")
        ]
        return "\n".join(p for p in parts if p).strip()
    return ""


def serialize_handoff_record(record: HandoffRecord) -> dict[str, Any]:
    """Serialize a `HandoffRecord` for JSON API responses."""
    return {
        "id": record.id,
        "handoff_id": record.id,
        "agent_id": record.agent_id,
        "source_session_id": record.source_session_id,
        "target_session_id": record.target_session_id,
        "mode": record.mode,
        "file_path": record.file_path,
        "sha256": record.sha256,
        "markdown": record.markdown,
        "created_at": record.created_at,
    }


class HandoffService:
    """Synthesizes validated 5-section handoffs and orchestrates atomic auto-resume."""

    def __init__(
        self,
        db: Database,
        registry: Mapping[str, AgentAdapter],
        run_manager: RunManager,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        synthesizer: SynthesizerFn | None = None,
        opencode_model: str = DEFAULT_OPENCODE_MODEL,
        openrouter_model: str = DEFAULT_OPENROUTER_MODEL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.registry = registry
        self.run_manager = run_manager
        self.settings = settings
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=90.0)
        self._synthesizer = synthesizer
        self._opencode_model = opencode_model
        self._openrouter_model = openrouter_model
        self._clock = clock

    async def aclose(self) -> None:
        """Close owned HTTP transport resources."""
        if self._owns_http_client:
            await self._http_client.aclose()

    def _scrub(self, text: str) -> str:
        return scrub_secrets(text, extra_secrets=self.settings.configured_secrets())

    def _get_adapter(self, agent_id: str) -> AgentAdapter:
        adapter = self.registry.get(agent_id)
        if adapter is None:
            raise UnknownAgentError(f"Unknown agent: {agent_id!r}")
        return adapter

    def _provider_ladder(self) -> list[tuple[str, str, str, str]]:
        ladder: list[tuple[str, str, str, str]] = []
        if self.settings.opencode_api_key:
            ladder.append(
                (
                    "opencode",
                    self.settings.opencode_base_url.rstrip("/"),
                    self.settings.opencode_api_key,
                    self._opencode_model,
                )
            )
        if self.settings.openrouter_api_key:
            ladder.append(
                (
                    "openrouter",
                    self.settings.openrouter_base_url.rstrip("/"),
                    self.settings.openrouter_api_key,
                    self._openrouter_model,
                )
            )
        return ladder

    async def _call_synthesizer(self, messages: list[dict[str, str]]) -> str:
        # Enforce pre-egress scrubbing on every message sent to any synthesizer.
        safe_messages = [
            {"role": str(msg["role"]), "content": self._scrub(str(msg["content"]))}
            for msg in messages
        ]

        if self._synthesizer is not None:
            try:
                raw_result = self._synthesizer(safe_messages)
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result
            except HandoffError:
                raise
            except Exception as exc:
                raise HandoffSynthesisError(
                    f"Handoff synthesizer failed: {self._scrub(str(exc))}",
                    status_code=502,
                ) from exc
            if not isinstance(raw_result, str) or not raw_result.strip():
                raise HandoffSynthesisError(
                    "Handoff synthesizer returned empty content", status_code=502
                )
            return raw_result

        ladder = self._provider_ladder()
        if not ladder:
            raise HandoffSynthesisError(
                "Handoff synthesizer API keys not configured (OPENCODE_GO_API_KEY / OPENROUTER_API_KEY)",
                status_code=503,
            )

        last_error: Exception | None = None
        for provider_name, base_url, api_key, model in ladder:
            try:
                req_headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "SovereignAgentHub/1.0",
                }
                if provider_name == "opencode" or "opencode.ai" in base_url:
                    req_headers["x-opencode-session"] = "agent-hub-handoff"
                resp = await self._http_client.post(
                    f"{base_url}/chat/completions",
                    headers=req_headers,
                    json={
                        "model": model,
                        "messages": safe_messages,
                        "temperature": 0.2,
                        "stream": False,
                    },
                )
                if resp.status_code >= 400:
                    detail = self._scrub(resp.text.strip()[:400]) or f"HTTP {resp.status_code}"
                    raise HandoffSynthesisError(
                        f"Handoff provider '{provider_name}' failed ({resp.status_code}): {detail}",
                        status_code=502,
                    )
                payload = resp.json()
                if not isinstance(payload, dict):
                    raise HandoffSynthesisError(
                        f"Handoff provider '{provider_name}' returned non-object JSON",
                        status_code=502,
                    )
                text = _extract_completion_text(payload)
                if not text:
                    raise HandoffSynthesisError(
                        f"Handoff provider '{provider_name}' returned empty completion",
                        status_code=502,
                    )
                return text
            except (httpx.HTTPError, HandoffSynthesisError, ValueError) as exc:
                last_error = exc
                continue

        raise HandoffSynthesisError(
            f"All handoff synthesizer providers failed: {self._scrub(str(last_error))}",
            status_code=502,
        ) from last_error

    async def _synthesize_validated_markdown(
        self,
        adapter: AgentAdapter,
        session_id: str,
    ) -> tuple[str, str, bool]:
        """Read out-of-band transcript, compact if overflowing, scrub, synthesize, and validate."""
        transcript, usage = await asyncio.gather(
            adapter.get_transcript(session_id),
            adapter.get_session_usage(session_id),
        )
        context_limit = (
            usage.context_limit
            if usage.context_limit and usage.context_limit > 0
            else (adapter.spec.context_limit or DEFAULT_CONTEXT_LIMIT)
        )
        compacted_transcript, was_compacted = compact_transcript_for_handoff(
            transcript,
            context_limit=context_limit,
            usage=usage,
        )

        # Scrub transcript BEFORE composing the outbound prompt so no secret ever crosses egress.
        scrubbed_transcript = self._scrub(compacted_transcript)
        user_prompt = (
            f"Agent: {adapter.spec.name} ({adapter.spec.id}, role: {adapter.spec.role})\n"
            f"Source Session: {session_id}\n"
            f"Context Usage: {usage.context_tokens}/{context_limit} tokens "
            f"(compacted={was_compacted})\n\n"
            f"--- SESSION TRANSCRIPT ---\n{scrubbed_transcript}\n--- END TRANSCRIPT ---\n\n"
            "Synthesize the structured 5-section handoff Markdown document now."
        )
        messages = [
            {"role": "system", "content": _HANDOFF_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        raw_markdown = await self._call_synthesizer(messages)
        # Scrub and normalize line endings before fence stripping, validation, hashing, and disk write.
        cleaned_markdown = _strip_outer_markdown_fence(
            _normalize_newlines(self._scrub(raw_markdown))
        )
        validate_handoff_markdown(cleaned_markdown)
        sha256_hex = hashlib.sha256(cleaned_markdown.encode("utf-8")).hexdigest()
        return cleaned_markdown, sha256_hex, was_compacted

    def _build_handoff_filename(self, session_id: str, now: float) -> str:
        stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
        tag = _sanitize_session_tag(session_id)
        return f"HANDOFF_{stamp}_{tag}.md"

    def _candidate_handoff_dirs(self, adapter: AgentAdapter) -> list[Path]:
        primary = adapter.spec.host_home / "handoffs"
        fallback = Path(self.settings.upload_dir) / "handoffs" / adapter.spec.id
        if primary == fallback:
            return [primary]
        return [primary, fallback]

    def _is_allowed_handoff_path(self, path: Path, agent_id: str) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        allowed_dirs: list[Path] = [
            (Path(self.settings.upload_dir) / "handoffs" / agent_id).resolve()
        ]
        adapter = self.registry.get(agent_id)
        if adapter is not None:
            try:
                allowed_dirs.append((adapter.spec.host_home / "handoffs").resolve())
            except OSError:
                pass
        return any(
            resolved != directory and resolved.is_relative_to(directory)
            for directory in allowed_dirs
        )

    async def _write_handoff_file_durable(
        self,
        adapter: AgentAdapter,
        handoff_id: str,
        session_id: str,
        markdown: str,
        sha256_hex: str,
        now: float,
    ) -> Path:
        base_name = self._build_handoff_filename(session_id, now)
        candidates = self._candidate_handoff_dirs(adapter)
        last_exc: OSError | None = None

        for directory in candidates:
            target_path = directory / base_name
            if target_path.exists():
                stem = target_path.stem
                target_path = directory / f"{stem}_{handoff_id[:6]}.md"
            try:
                await asyncio.to_thread(
                    _atomic_write_verified,
                    target_path,
                    markdown,
                    sha256_hex,
                    uid=adapter.spec.uid,
                    gid=adapter.spec.gid,
                )
                return target_path
            except OSError as exc:
                last_exc = exc
                continue

        raise HandoffError(
            f"Unable to write handoff file for agent {adapter.spec.id!r}: {last_exc}",
            status_code=500,
        ) from last_exc

    def _agent_visible_handoff_path(self, adapter: AgentAdapter, host_path: Path) -> str:
        try:
            resolved_file = host_path.resolve()
            resolved_home = adapter.spec.host_home.resolve()
            if resolved_file.is_relative_to(resolved_home):
                rel = resolved_file.relative_to(resolved_home).as_posix()
                return f"{adapter.spec.container_mount.rstrip('/')}/{rel}"
        except OSError:
            pass
        return str(host_path)

    def _build_seed_prompt(
        self,
        adapter: AgentAdapter,
        record: HandoffRecord,
    ) -> str:
        visible_path = self._agent_visible_handoff_path(adapter, Path(record.file_path))
        return (
            f"Session resumed automatically from handoff `{record.id}` "
            f"(source session: `{record.source_session_id}`, saved at `{visible_path}`).\n\n"
            "Read the structured 5-section handoff brief below carefully:\n\n"
            f"{record.markdown}\n\n"
            "Reply with a concise 3-bullet readiness confirmation covering:\n"
            "1. The active objective.\n"
            "2. The current verified state and key constraints/pitfalls.\n"
            "3. The exact immediate next action you are ready to execute.\n"
            "Do not execute mutating commands until the operator confirms."
        )

    def _row_to_record(self, row: Any) -> HandoffRecord:
        return HandoffRecord(
            id=str(row["id"]),
            agent_id=str(row["agent_id"]),
            source_session_id=str(row["source_session_id"]),
            target_session_id=str(row["target_session_id"] or ""),
            file_path=str(row["file_path"]),
            sha256=str(row["sha256"]),
            markdown=str(row["markdown"]),
            created_at=float(row["created_at"]),
            mode=str(row["mode"] or "manual"),
        )

    async def create_handoff(
        self,
        agent_id: str,
        session_id: str,
        *,
        user_id: int | None = None,
        username: str = "",
        client_ip: str = "",
    ) -> HandoffRecord:
        """Button 1 (Create Handoff): synthesize, verify, write, and index without archiving."""
        adapter = self._get_adapter(agent_id)
        clean_sid = validate_session_id(session_id)

        markdown, sha256_hex, was_compacted = await self._synthesize_validated_markdown(
            adapter, clean_sid
        )

        handoff_id = uuid.uuid4().hex
        now = self._clock()
        written_path = await self._write_handoff_file_durable(
            adapter,
            handoff_id,
            clean_sid,
            markdown,
            sha256_hex,
            now,
        )

        record = HandoffRecord(
            id=handoff_id,
            agent_id=agent_id,
            source_session_id=clean_sid,
            target_session_id="",
            file_path=str(written_path),
            sha256=sha256_hex,
            markdown=markdown,
            created_at=now,
            mode="manual",
        )

        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO handoffs (
                    id, agent_id, source_session_id, target_session_id,
                    mode, file_path, sha256, markdown, created_at
                ) VALUES (?, ?, ?, '', 'manual', ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.agent_id,
                    record.source_session_id,
                    record.file_path,
                    record.sha256,
                    record.markdown,
                    record.created_at,
                ),
            )
            await record_audit(
                conn,
                "handoff.create",
                user_id=user_id,
                username=username,
                target=record.id,
                ip_address=client_ip,
                detail={
                    "agent_id": agent_id,
                    "source_session_id": clean_sid,
                    "mode": "manual",
                    "compacted": was_compacted,
                    "sha256": sha256_hex,
                },
                now=now,
            )
            await conn.commit()

        return record

    async def auto_resume_with_handoff(
        self,
        agent_id: str,
        session_id: str,
        *,
        user_id: int | None = None,
        username: str = "",
        client_ip: str = "",
    ) -> AsyncIterator[dict[str, Any]]:
        """Button 2 (Handoff & Auto-Resume): 4-phase atomic SSE pipeline with hard-abort gate."""
        adapter = self._get_adapter(agent_id)
        clean_sid = validate_session_id(session_id)

        # Phase 1/4: Synthesize & validate 5-section handoff brief.
        # Hard-aborts BEFORE any disk write, archive, or reset if synthesis or validation fails.
        yield {
            "event": "handoff.phase",
            "phase": 1,
            "total_phases": 4,
            "label": "Synthesizing 5-section handoff brief",
            "status": "running",
            "agent_id": agent_id,
            "source_session_id": clean_sid,
        }
        markdown, sha256_hex, was_compacted = await self._synthesize_validated_markdown(
            adapter, clean_sid
        )

        # Phase 2/4: Atomic fsync write + SHA-256 & 5-heading verification gate.
        # Still hard-aborts BEFORE archiving the source session if disk write/verify fails.
        yield {
            "event": "handoff.phase",
            "phase": 2,
            "total_phases": 4,
            "label": "Writing and verifying handoff file (fsync + SHA-256)",
            "status": "running",
            "agent_id": agent_id,
            "source_session_id": clean_sid,
            "compacted": was_compacted,
        }
        handoff_id = uuid.uuid4().hex
        now = self._clock()
        written_path = await self._write_handoff_file_durable(
            adapter,
            handoff_id,
            clean_sid,
            markdown,
            sha256_hex,
            now,
        )

        async with self.db.connect() as conn:
            await conn.execute(
                """
                INSERT INTO handoffs (
                    id, agent_id, source_session_id, target_session_id,
                    mode, file_path, sha256, markdown, created_at
                ) VALUES (?, ?, ?, '', 'auto_resume', ?, ?, ?, ?)
                """,
                (
                    handoff_id,
                    agent_id,
                    clean_sid,
                    str(written_path),
                    sha256_hex,
                    markdown,
                    now,
                ),
            )
            await conn.commit()

        # Phase 3/4: Create fresh linked child session BEFORE archiving source session
        # so a failed create_session never leaves the operator with an archived source and no child.
        yield {
            "event": "handoff.phase",
            "phase": 3,
            "total_phases": 4,
            "label": "Archiving previous session and creating fresh linked session",
            "status": "running",
            "handoff_id": handoff_id,
            "file_path": str(written_path),
            "sha256": sha256_hex,
        }
        child_title = _extract_objective_title(markdown, clean_sid)
        new_session = await adapter.create_session(
            title=child_title,
            parent_session_id=clean_sid,
        )
        await adapter.archive_session(clean_sid, archived=True)

        async with self.db.connect() as conn:
            await conn.execute(
                "UPDATE handoffs SET target_session_id = ? WHERE id = ?",
                (new_session.id, handoff_id),
            )
            await conn.commit()

        record = HandoffRecord(
            id=handoff_id,
            agent_id=agent_id,
            source_session_id=clean_sid,
            target_session_id=new_session.id,
            file_path=str(written_path),
            sha256=sha256_hex,
            markdown=markdown,
            created_at=now,
            mode="auto_resume",
        )

        # Phase 4/4: Seed Turn 1 in the fresh session via RunManager asking for 3-bullet readiness.
        yield {
            "event": "handoff.phase",
            "phase": 4,
            "total_phases": 4,
            "label": "Seeding fresh session with handoff brief",
            "status": "running",
            "handoff_id": handoff_id,
            "new_session_id": new_session.id,
            "parent_session_id": clean_sid,
        }
        seed_prompt = self._build_seed_prompt(adapter, record)
        seed_run_id = await self.run_manager.start_run(
            agent_id,
            new_session.id,
            seed_prompt,
        )

        async with self.db.connect() as conn:
            await record_audit(
                conn,
                "handoff.auto_resume",
                user_id=user_id,
                username=username,
                target=handoff_id,
                ip_address=client_ip,
                detail={
                    "agent_id": agent_id,
                    "source_session_id": clean_sid,
                    "target_session_id": new_session.id,
                    "seed_run_id": seed_run_id,
                    "compacted": was_compacted,
                    "sha256": sha256_hex,
                },
                now=self._clock(),
            )
            await conn.commit()

        yield {
            "event": "handoff.completed",
            "phase": 4,
            "total_phases": 4,
            "status": "completed",
            "handoff_id": handoff_id,
            "agent_id": agent_id,
            "source_session_id": clean_sid,
            "new_session_id": new_session.id,
            "seed_run_id": seed_run_id,
            "file_path": str(written_path),
            "sha256": sha256_hex,
        }

    async def list_handoffs(self, agent_id: str, *, limit: int = 50) -> list[HandoffRecord]:
        """List handoffs for a registered agent ordered newest first."""
        self._get_adapter(agent_id)
        bounded_limit = max(1, min(int(limit), 200))
        async with self.db.connect() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT * FROM handoffs
                    WHERE agent_id = ?
                    ORDER BY created_at DESC
                    LIMIT ?
                    """,
                    (agent_id, bounded_limit),
                )
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    async def get_handoff(self, handoff_id: str) -> HandoffRecord:
        """Fetch a single handoff record by ID."""
        clean_id = (handoff_id or "").strip()
        if not clean_id:
            raise HandoffNotFoundError("Unknown handoff ID")
        async with self.db.connect() as conn:
            row = await (
                await conn.execute("SELECT * FROM handoffs WHERE id = ?", (clean_id,))
            ).fetchone()
        if row is None:
            raise HandoffNotFoundError(f"Unknown handoff: {clean_id!r}")
        return self._row_to_record(row)

    async def update_handoff(
        self,
        handoff_id: str,
        markdown: str,
        *,
        user_id: int | None = None,
        username: str = "",
        client_ip: str = "",
    ) -> HandoffRecord:
        """Scrub, validate 5 headings, atomically rewrite disk file, and update SQLite."""
        existing = await self.get_handoff(handoff_id)
        cleaned_markdown = _normalize_newlines(self._scrub(markdown)).strip()
        validate_handoff_markdown(cleaned_markdown)
        new_sha256 = hashlib.sha256(cleaned_markdown.encode("utf-8")).hexdigest()

        target_path = Path(existing.file_path)
        if not self._is_allowed_handoff_path(target_path, existing.agent_id):
            raise HandoffError(
                f"Refusing to write handoff outside allowed directory: {existing.id}",
                status_code=400,
            )

        adapter = self.registry.get(existing.agent_id)
        uid = adapter.spec.uid if adapter is not None else -1
        gid = adapter.spec.gid if adapter is not None else -1

        await asyncio.to_thread(
            _atomic_write_verified,
            target_path,
            cleaned_markdown,
            new_sha256,
            uid=uid,
            gid=gid,
        )

        async with self.db.connect() as conn:
            await conn.execute(
                "UPDATE handoffs SET markdown = ?, sha256 = ? WHERE id = ?",
                (cleaned_markdown, new_sha256, existing.id),
            )
            await record_audit(
                conn,
                "handoff.update",
                user_id=user_id,
                username=username,
                target=existing.id,
                ip_address=client_ip,
                detail={"agent_id": existing.agent_id, "sha256": new_sha256},
                now=self._clock(),
            )
            await conn.commit()

        return HandoffRecord(
            id=existing.id,
            agent_id=existing.agent_id,
            source_session_id=existing.source_session_id,
            target_session_id=existing.target_session_id,
            file_path=existing.file_path,
            sha256=new_sha256,
            markdown=cleaned_markdown,
            created_at=existing.created_at,
            mode=existing.mode,
        )
