"""Environment-driven configuration for Sovereign Agent Hub."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


DEFAULT_BIND_HOSTS: tuple[str, ...] = ("127.0.0.1", "172.16.2.1")
DEFAULT_BIND_PORT: int = 8645
DEFAULT_STATIC_DIR: Path = Path(__file__).resolve().parents[2] / "frontend" / "dist"


@dataclass
class Settings:
    """Runtime configuration for Sovereign Agent Hub."""

    db_path: Path = Path("/var/lib/agent-hub/hub.db")
    upload_dir: Path = Path("/var/lib/agent-hub/uploads")
    max_upload_cache_bytes: int = 2_147_483_648
    opencode_base_url: str = "https://opencode.ai/zen/go/v1"
    opencode_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    openrouter_api_key: str = ""
    whisper_cpp_bin: Path = Path("/opt/whisper-cpp/whisper-cli")
    whisper_cpp_model: Path = Path("/opt/whisper-cpp/models/ggml-base.en.bin")
    internal_alert_token: str = ""
    vapid_private_key: str = ""
    vapid_public_key: str = ""
    vapid_subject: str = "mailto:admin@localhost"
    secure_cookies: bool = True
    require_totp: bool = True
    rp_id: str = "ops.42berlinaiclub.de"
    rp_name: str = "Sovereign Agent Hub"
    allowed_origins: tuple[str, ...] = ()
    session_ttl_seconds: int = 14 * 86400
    native_session_ttl_seconds: int = 30 * 86400
    step_up_ttl_seconds: int = 900
    lockout_max_attempts: int = 5
    lockout_window_seconds: int = 900
    trusted_proxy_ips: tuple[str, ...] = ("127.0.0.1", "::1", "172.16.2.0/24")
    bind_hosts: tuple[str, ...] = DEFAULT_BIND_HOSTS
    bind_port: int = DEFAULT_BIND_PORT
    static_dir: Path | None = DEFAULT_STATIC_DIR
    extra_secrets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.db_path = Path(self.db_path)
        self.upload_dir = Path(self.upload_dir)
        self.whisper_cpp_bin = Path(self.whisper_cpp_bin)
        self.whisper_cpp_model = Path(self.whisper_cpp_model)
        self.allowed_origins = tuple(self.allowed_origins)
        self.trusted_proxy_ips = tuple(self.trusted_proxy_ips)
        self.bind_hosts = tuple(self.bind_hosts)
        self.bind_port = int(self.bind_port)
        self.static_dir = Path(self.static_dir) if self.static_dir is not None else None
        self.extra_secrets = tuple(self.extra_secrets)

    @classmethod
    def from_env(cls) -> Settings:
        """Load Settings from environment variables without hardcoding secrets."""
        raw_bind_hosts = os.environ.get("AGENT_HUB_BIND_HOSTS")
        bind_hosts = (
            _parse_csv(raw_bind_hosts)
            if raw_bind_hosts is not None
            else DEFAULT_BIND_HOSTS
        )
        raw_port = os.environ.get("AGENT_HUB_PORT")
        bind_port = int(raw_port) if raw_port is not None and raw_port.strip() else DEFAULT_BIND_PORT
        raw_static = os.environ.get("AGENT_HUB_STATIC_DIR")
        if raw_static is None:
            static_dir: Path | None = DEFAULT_STATIC_DIR
        elif raw_static.strip() == "":
            static_dir = None
        else:
            static_dir = Path(raw_static.strip())
        return cls(
            db_path=Path(os.environ.get("AGENT_HUB_DB_PATH", "/var/lib/agent-hub/hub.db")),
            upload_dir=Path(
                os.environ.get("AGENT_HUB_UPLOAD_DIR", "/var/lib/agent-hub/uploads")
            ),
            max_upload_cache_bytes=int(
                os.environ.get("AGENT_HUB_MAX_UPLOAD_CACHE_BYTES", "2147483648")
            ),
            opencode_base_url=os.environ.get(
                "OPENCODE_GO_BASE_URL",
                os.environ.get("OPENCODE_BASE_URL", "https://opencode.ai/zen/go/v1"),
            ),
            opencode_api_key=os.environ.get(
                "OPENCODE_GO_API_KEY", os.environ.get("OPENCODE_API_KEY", "")
            ),
            openrouter_base_url=os.environ.get(
                "OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"
            ),
            openrouter_api_key=os.environ.get("OPENROUTER_API_KEY", ""),
            whisper_cpp_bin=Path(
                os.environ.get("AGENT_HUB_WHISPER_BIN", "/opt/whisper-cpp/whisper-cli")
            ),
            whisper_cpp_model=Path(
                os.environ.get(
                    "AGENT_HUB_WHISPER_MODEL",
                    "/opt/whisper-cpp/models/ggml-base.en.bin",
                )
            ),
            internal_alert_token=os.environ.get("AGENT_HUB_INTERNAL_TOKEN", ""),
            vapid_private_key=os.environ.get("AGENT_HUB_VAPID_PRIVATE_KEY", ""),
            vapid_public_key=os.environ.get("AGENT_HUB_VAPID_PUBLIC_KEY", ""),
            vapid_subject=os.environ.get("AGENT_HUB_VAPID_SUBJECT", "mailto:admin@localhost"),
            secure_cookies=_parse_bool(os.environ.get("AGENT_HUB_SECURE_COOKIES"), True),
            require_totp=_parse_bool(os.environ.get("AGENT_HUB_REQUIRE_TOTP"), True),
            rp_id=os.environ.get("AGENT_HUB_RP_ID", "ops.42berlinaiclub.de"),
            rp_name=os.environ.get("AGENT_HUB_RP_NAME", "Sovereign Agent Hub"),
            allowed_origins=_parse_csv(os.environ.get("AGENT_HUB_ALLOWED_ORIGINS")),
            trusted_proxy_ips=_parse_csv(
                os.environ.get("AGENT_HUB_TRUSTED_PROXIES", "127.0.0.1,::1,172.16.2.0/24")
            ),
            bind_hosts=bind_hosts,
            bind_port=bind_port,
            static_dir=static_dir,
        )

    def configured_secrets(self) -> tuple[str, ...]:
        """Return non-empty configured secret values for egress scrubbing."""
        candidates = (
            self.opencode_api_key,
            self.openrouter_api_key,
            self.internal_alert_token,
            self.vapid_private_key,
            *self.extra_secrets,
        )
        return tuple(secret for secret in candidates if secret and secret.strip())

    def expected_webauthn_origins(self) -> list[str]:
        """Return allowed WebAuthn origins for RP verification."""
        if self.allowed_origins:
            return list(self.allowed_origins)
        origins = [f"https://{self.rp_id}"]
        if not self.secure_cookies and self.rp_id in {"localhost", "127.0.0.1"}:
            origins.extend(
                [
                    f"http://{self.rp_id}",
                    f"http://{self.rp_id}:5173",
                    f"http://{self.rp_id}:8645",
                ]
            )
        return origins
