"""Pre-egress and pre-disk secret scrubber."""

from __future__ import annotations

import re
from collections.abc import Sequence

REDACTED = "[REDACTED]"

# Order specific provider prefixes before generic patterns so full keys are matched cleanly.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![A-Za-z0-9_-])sk-or-v1-[A-Fa-f0-9]{48,}"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-)?[A-Za-z0-9_-]{32,}"),
    re.compile(r"(?<![A-Za-z0-9_-])oc_sk_[A-Za-z0-9_]{24,}"),
    re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_-])"),
    re.compile(r"(?<![A-Za-z0-9])\d{8,11}:[A-Za-z0-9_-]{35,}(?![A-Za-z0-9_-])"),
)


def scrub_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact known API keys, bot tokens, and configured extra secrets."""
    if not text:
        return ""

    cleaned = text
    # Scrub exact configured literals longest-first so prefixes/wrappers cannot linger.
    non_empty_extras = sorted(
        {secret for secret in extra_secrets if isinstance(secret, str) and secret.strip()},
        key=len,
        reverse=True,
    )
    if non_empty_extras:
        literal_re = re.compile("|".join(re.escape(secret) for secret in non_empty_extras))
        cleaned = literal_re.sub(REDACTED, cleaned)

    for pattern in _SECRET_PATTERNS:
        cleaned = pattern.sub(REDACTED, cleaned)

    return cleaned
