"""Abstract AgentAdapter contract, shared data models, and adapter exceptions."""

from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

APPROVAL_CHOICES: frozenset[str] = frozenset({"once", "session", "always", "deny"})

RUN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "run.started",
        "text.delta",
        "thinking.delta",
        "tool.started",
        "tool.completed",
        "approval.requested",
        "usage.updated",
        "run.completed",
        "run.failed",
    }
)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_ONE_MILLION_MODEL_MARKERS: tuple[str, ...] = (
    "deepseek-v4",
    "deepseek-chat",
    "deepseek-reasoner",
    "deepseek-flash",
    "gemini-3",
    "gemini-4",
    "gemini-2.5",
    "gemini-helium",
    "gemini-carbon",
    "gemini-neon",
    "qwen3.7-flash",
    "qwen3.8",
    "mimo-v2.6",
)


def resolve_model_context_limit(model_name: str | None, *, default: int = 128_000) -> int:
    """Resolve the true context window for a configured LLM model name."""
    if not model_name:
        return default
    lower = model_name.strip().lower()
    if not lower:
        return default
    for marker in _ONE_MILLION_MODEL_MARKERS:
        if marker in lower:
            return 1_000_000
    if any(tok in lower for tok in ("claude-", "gpt-5", "gpt-6", "kimi-k2")):
        return 200_000
    return default


class AgentOfflineError(RuntimeError):
    """Raised when an agent runtime or container cannot be reached (maps to HTTP 503)."""


class AgentUpstreamError(RuntimeError):
    """Raised when a reachable upstream agent API returns an unexpected error."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_approval_choice(choice: str) -> str:
    """Validate and return an approval decision string."""
    normalized = choice.strip().lower()
    if normalized not in APPROVAL_CHOICES:
        raise ValueError(
            f"Invalid approval choice {choice!r}; expected one of {sorted(APPROVAL_CHOICES)}"
        )
    return normalized


def sanitize_upload_filename(filename: str) -> str:
    """Strip path traversal components and unsafe characters from an uploaded filename."""
    if not isinstance(filename, str):
        raise ValueError("Invalid upload filename")

    cleaned = filename.replace("\x00", "").replace("\\", "/").strip()
    basename = PurePosixPath(cleaned).name.strip()
    # Strip leading dots so dotfiles (e.g., .ssh, .env) or traversal markers cannot survive.
    basename = basename.lstrip(".")
    safe = _SAFE_FILENAME_RE.sub("_", basename).strip("._")
    if not safe or safe in {".", ".."}:
        raise ValueError(f"Invalid upload filename: {filename!r}")

    if len(safe) > 180:
        stem, dot, ext = safe.rpartition(".")
        if dot and stem and len(ext) <= 24:
            safe = f"{stem[:150]}.{ext}"
        else:
            safe = safe[:180]
    return safe


def coerce_timestamp(value: Any) -> float:
    """Convert numeric epoch or ISO-8601 timestamps into UTC epoch seconds."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        iso = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def format_attachments_text(prompt: str, attachments: Sequence["AttachmentRef"]) -> str:
    """Render prompt + structured `<attachment>` blocks for text-oriented adapters."""
    if not attachments:
        return prompt

    sections: list[str] = [prompt] if prompt else []
    for att in attachments:
        safe_name = html.escape(att.filename, quote=True)
        safe_type = html.escape(att.mime_type, quote=True)
        safe_path = html.escape(att.agent_visible_path, quote=True)
        lines = [f'<attachment name="{safe_name}" type="{safe_type}" path="{safe_path}">']
        if att.transcript:
            lines.append(f"<transcript>\n{att.transcript}\n</transcript>")
        if att.extracted_text:
            lines.append(f"<extracted_text>\n{att.extracted_text}\n</extracted_text>")
        lines.append("</attachment>")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


@dataclass
class AgentSpec:
    """Static definition and runtime mapping for one of the 8 fleet agents."""

    id: str
    name: str
    role: str
    runtime_type: str
    host_home: Path
    container_mount: str = "/opt/data"
    uid: int = 10000
    gid: int = 10000
    context_limit: int = 128_000
    container_name: str = ""

    def __post_init__(self) -> None:
        self.host_home = Path(self.host_home)
        if not self.container_name:
            self.container_name = self.id


@dataclass
class AgentStatus:
    """Live connectivity and runtime summary for an agent."""

    agent_id: str
    online: bool
    runtime_type: str = ""
    pid: int | None = None
    model: str = ""
    version: str = ""
    active_session_id: str = ""
    detail: str = ""


@dataclass
class TokenUsage:
    """Normalized per-session token consumption and cost counters."""

    context_tokens: int = 0
    context_limit: int = 128_000
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0
    estimated_cost_usd: float = 0.0

    @property
    def cache_read_tokens(self) -> int:
        """Alias matching Hermes state.db `cache_read_tokens` column naming."""
        return self.cached_tokens


@dataclass
class SessionSummary:
    """Normalized session metadata across Hermes, C99, and Ops Copilot."""

    id: str
    agent_id: str
    title: str = ""
    parent_session_id: str | None = None
    updated_at: float = 0.0
    message_count: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    archived: bool = False
    source: str = ""
    is_telegram_active: bool = False


@dataclass
class TranscriptTurn:
    """Single active message turn read out-of-band for rendering or handoffs."""

    role: str
    content: str
    tool_name: str | None = None
    token_count: int = 0
    timestamp: float = 0.0


@dataclass
class AttachmentRef:
    """Preprocessed multimodal attachment staged for an agent turn."""

    upload_id: str
    kind: str
    filename: str
    mime_type: str
    agent_visible_path: str
    transcript: str = ""
    extracted_text: str = ""
    image_data_urls: list[str] = field(default_factory=list)
    thumbnail_url: str = ""


@dataclass
class RunStreamEvent:
    """Normalized streaming event yielded by `AgentAdapter.stream_turn`."""

    event_type: str
    data: dict[str, Any] = field(default_factory=dict)


class AgentAdapter(ABC):
    """Unified async contract implemented by all 8 agent runtime adapters."""

    spec: AgentSpec

    @abstractmethod
    async def get_status(self) -> AgentStatus:
        """Return live availability, PID, and runtime details without throwing on offline."""

    @abstractmethod
    async def list_sessions(self, include_archived: bool = False) -> list[SessionSummary]:
        """List sessions for this agent, optionally including archived sessions."""

    @abstractmethod
    async def create_session(
        self, title: str = "", parent_session_id: str | None = None
    ) -> SessionSummary:
        """Create a new session (optionally linked to a parent session from a handoff)."""

    @abstractmethod
    async def archive_session(self, session_id: str, archived: bool = True) -> None:
        """Mark an existing session archived (non-destructive)."""

    @abstractmethod
    async def get_session_usage(self, session_id: str) -> TokenUsage:
        """Fetch accurate token usage and cost breakdown for a session."""

    @abstractmethod
    async def get_transcript(self, session_id: str) -> list[TranscriptTurn]:
        """Return ordered active transcript turns for a session out-of-band."""

    @abstractmethod
    def stream_turn(
        self,
        session_id: str,
        prompt: str,
        attachments: Sequence[AttachmentRef] = (),
        *,
        run_id: str | None = None,
    ) -> AsyncIterator[RunStreamEvent]:
        """Execute a user turn and stream normalized `RunStreamEvent` events."""

    @abstractmethod
    async def submit_approval(self, run_id: str, request_id: str, choice: str) -> None:
        """Deliver an operator HITL decision (`once` | `session` | `always` | `deny`)."""

    @abstractmethod
    async def stop_run(self, run_id: str) -> None:
        """Request cooperative cancellation of an active run."""

    @abstractmethod
    def stage_upload_path(self, filename: str) -> tuple[Path, str]:
        """Map a filename to `(host_staging_path, agent_visible_path)` safely."""

    async def aclose(self) -> None:
        """Release any underlying transport clients or thread pools."""
        return None
