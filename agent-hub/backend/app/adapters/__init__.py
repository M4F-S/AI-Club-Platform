"""Unified agent adapter contracts and concrete runtime implementations."""

from app.adapters.base import (
    APPROVAL_CHOICES,
    RUN_EVENT_TYPES,
    AgentAdapter,
    AgentOfflineError,
    AgentSpec,
    AgentStatus,
    AgentUpstreamError,
    AttachmentRef,
    RunStreamEvent,
    SessionSummary,
    TokenUsage,
    TranscriptTurn,
    sanitize_upload_filename,
    validate_approval_choice,
)
from app.adapters.hermes import (
    HERMES_CONTAINER_NAMES,
    HermesAdapter,
    HermesNetnsTransport,
    NetnsLoopbackDialer,
    docker_pid_resolver,
    load_hermes_api_key,
)

__all__ = [
    "APPROVAL_CHOICES",
    "HERMES_CONTAINER_NAMES",
    "RUN_EVENT_TYPES",
    "AgentAdapter",
    "AgentOfflineError",
    "AgentSpec",
    "AgentStatus",
    "AgentUpstreamError",
    "AttachmentRef",
    "HermesAdapter",
    "HermesNetnsTransport",
    "NetnsLoopbackDialer",
    "RunStreamEvent",
    "SessionSummary",
    "TokenUsage",
    "TranscriptTurn",
    "docker_pid_resolver",
    "load_hermes_api_key",
    "sanitize_upload_filename",
    "validate_approval_choice",
]
