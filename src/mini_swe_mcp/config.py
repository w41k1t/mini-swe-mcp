from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
PROJECT_ROOT = Path(__file__).resolve().parents[2]
TransportMode = Literal["http", "stdio"]


def _unset(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def _read_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = _unset(env.get(name))
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = _unset(env.get(name))
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _read_csv(env: Mapping[str, str], name: str) -> list[str]:
    raw = _unset(env.get(name))
    if raw is None:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _is_loopback_hostname(hostname: str | None) -> bool:
    if not hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def _reject_placeholder(value: str, name: str) -> None:
    lowered = value.lower()
    if any(marker in lowered for marker in ("replace_with", "replace-with", "change-me", "changeme")):
        raise ValueError(f"{name} still contains a placeholder; generate a real random secret")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    transport: TransportMode = "http"
    host: str = "127.0.0.1"
    port: int = Field(default=8765, ge=1, le=65535)
    container_name: str = "mini-swe-mcp-sandbox"
    docker_bin: str = "docker"
    sandbox_image: str = "mini-swe-sandbox:local"
    sandbox_read_only: bool = False
    sandbox_network: bool = False
    sandbox_auto_start: bool = False
    workspace_host_path: Path = Field(default_factory=lambda: Path.home() / "mcp-workspace")
    log_dir_host: Path = Field(default_factory=lambda: Path("./data/logs"))
    trajectory_dir: Path | None = None

    max_concurrent_jobs: int = Field(default=4, ge=1, le=64)
    job_ttl_seconds: int = Field(default=3600, ge=1)
    job_cleanup_interval_seconds: int = Field(default=60, ge=1)
    log_cap_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    max_output_chars: int = Field(default=12000, ge=100)
    head_chars: int = Field(default=5000, ge=1)
    tail_chars: int = Field(default=5000, ge=1)
    running_tail_chars: int = Field(default=2500, ge=1)

    mcp_auth_token: str | None = None
    oauth_issuer_url: str | None = None
    oauth_resource_url: str | None = None
    oauth_static_client_id: str | None = None
    oauth_static_client_secret: str | None = None
    oauth_static_redirect_uris: list[str] = Field(default_factory=list)
    oauth_static_token_auth_method: str = "client_secret_post"
    oauth_dcr_enabled: bool = False
    oauth_dcr_allowed_redirect_hosts: list[str] = Field(default_factory=list)
    oauth_approval_password: str | None = None
    oauth_state_path: Path = Field(default_factory=lambda: Path("./data/oauth-store.json"))
    oauth_access_token_ttl_seconds: int = Field(default=3600, ge=60)
    oauth_refresh_token_ttl_seconds: int = Field(default=30 * 24 * 3600, ge=60)

    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("host")
    @classmethod
    def _validate_host(cls, value: str) -> str:
        normalized = value.strip()
        if normalized == "localhost" or _is_loopback_hostname(normalized):
            return normalized
        raise ValueError("MCP_HOST must be a loopback address (for example 127.0.0.1)")

    @field_validator("container_name", "docker_bin", "sandbox_image")
    @classmethod
    def _validate_non_empty(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("value must not be empty")
        return value

    @field_validator("mcp_auth_token")
    @classmethod
    def _validate_static_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        token = value.strip()
        if len(token) < 32:
            raise ValueError("MCP_AUTH_TOKEN must contain at least 32 characters")
        if any(ch.isspace() for ch in token):
            raise ValueError("MCP_AUTH_TOKEN must not contain whitespace")
        _reject_placeholder(token, "MCP_AUTH_TOKEN")
        return token

    @field_validator("oauth_static_token_auth_method")
    @classmethod
    def _validate_client_auth_method(cls, value: str) -> str:
        aliases = {
            "post": "client_secret_post",
            "basic": "client_secret_basic",
        }
        normalized = aliases.get(value.strip().lower(), value.strip().lower())
        if normalized not in {"client_secret_post", "client_secret_basic"}:
            raise ValueError("OAUTH_STATIC_TOKEN_AUTH_METHOD must be client_secret_post or client_secret_basic")
        return normalized

    @model_validator(mode="after")
    def _validate_settings(self) -> Settings:
        if self.head_chars + self.tail_chars > self.max_output_chars:
            raise ValueError("OUTPUT_HEAD_CHARS + OUTPUT_TAIL_CHARS must not exceed OUTPUT_MAX_CHARS")
        if self.running_tail_chars > self.tail_chars:
            raise ValueError("RUNNING_TAIL_CHARS must not exceed OUTPUT_TAIL_CHARS")

        self.log_dir_host = self.log_dir_host.expanduser().resolve()
        self.oauth_state_path = self.oauth_state_path.expanduser().resolve()
        self.workspace_host_path = self.workspace_host_path.expanduser().resolve()
        if self.trajectory_dir is not None:
            self.trajectory_dir = self.trajectory_dir.expanduser().resolve()

        if self.transport == "http":
            self._validate_oauth()
        return self

    def _validate_oauth(self) -> None:
        issuer = _unset(self.oauth_issuer_url)
        resource = _unset(self.oauth_resource_url)
        if not issuer or not resource:
            raise ValueError(
                "OAuth is required (fail-closed): set OAUTH_ISSUER_URL and OAUTH_RESOURCE_URL "
                "(or provide them in .env)"
            )

        issuer_parts = urlsplit(issuer)
        resource_parts = urlsplit(resource)
        for label, parts in (("OAUTH_ISSUER_URL", issuer_parts), ("OAUTH_RESOURCE_URL", resource_parts)):
            if parts.scheme not in {"http", "https"} or not parts.hostname:
                raise ValueError(f"{label} must be an http(s) URL")
            if parts.username or parts.password or parts.query or parts.fragment:
                raise ValueError(f"{label} must not contain credentials, a query, or a fragment")
            if parts.scheme != "https" and not _is_loopback_hostname(parts.hostname):
                raise ValueError(f"{label} must use https unless it points to loopback")
        if issuer_parts.path not in {"", "/"}:
            raise ValueError("OAUTH_ISSUER_URL must not contain a path")
        if resource_parts.path.rstrip("/") != "/mcp":
            raise ValueError("OAUTH_RESOURCE_URL must end with /mcp")
        if issuer_parts.netloc.lower() != resource_parts.netloc.lower():
            raise ValueError("OAUTH_ISSUER_URL and OAUTH_RESOURCE_URL must use the same host")

        self.oauth_issuer_url = issuer.rstrip("/")
        self.oauth_resource_url = resource.rstrip("/")

        static_values = (
            self.oauth_static_client_id,
            self.oauth_static_client_secret,
            self.oauth_static_redirect_uris,
        )
        static_used = any(bool(value) for value in static_values)
        if static_used:
            if not _unset(self.oauth_static_client_id):
                raise ValueError("OAUTH_STATIC_CLIENT_ID is required when static OAuth client settings are used")
            if not _unset(self.oauth_static_client_secret) or len(self.oauth_static_client_secret.strip()) < 32:
                raise ValueError("OAUTH_STATIC_CLIENT_SECRET must contain at least 32 characters")
            _reject_placeholder(self.oauth_static_client_secret, "OAUTH_STATIC_CLIENT_SECRET")
            if not self.oauth_static_redirect_uris:
                raise ValueError("OAUTH_STATIC_REDIRECT_URIS is required when static OAuth client settings are used")
            self.oauth_static_client_id = self.oauth_static_client_id.strip()
            self.oauth_static_client_secret = self.oauth_static_client_secret.strip()
            for raw in self.oauth_static_redirect_uris:
                self._validate_redirect_uri(raw)

        if not static_used and not self.oauth_dcr_enabled:
            raise ValueError(
                "OAuth must have either a static client (OAUTH_STATIC_CLIENT_ID/SECRET/REDIRECT_URIS) "
                "or OAUTH_DCR_ENABLED=true"
            )
        if self.oauth_dcr_enabled and not self.oauth_dcr_allowed_redirect_hosts:
            raise ValueError(
                "OAUTH_DCR_ENABLED=true requires OAUTH_DCR_ALLOWED_REDIRECT_HOSTS (fail-closed allowlist)"
            )
        if not _unset(self.oauth_approval_password) or len(self.oauth_approval_password or "") < 12:
            raise ValueError("OAUTH_APPROVAL_PASSWORD must contain at least 12 characters")
        _reject_placeholder(self.oauth_approval_password or "", "OAUTH_APPROVAL_PASSWORD")

    @staticmethod
    def _validate_redirect_uri(raw: str) -> None:
        parts = urlsplit(raw)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError(f"Invalid redirect URI: {raw!r}")
        if parts.fragment:
            raise ValueError(f"Redirect URI must not contain a fragment: {raw!r}")
        if parts.scheme != "https" and not _is_loopback_hostname(parts.hostname):
            raise ValueError(f"Redirect URI must use https unless it points to loopback: {raw!r}")

    @property
    def has_static_oauth_client(self) -> bool:
        return bool(self.oauth_static_client_id and self.oauth_static_client_secret and self.oauth_static_redirect_uris)

    @classmethod
    def for_stdio(
        cls,
        *,
        workspace: Path | str | None = None,
        log_dir: Path | str | None = None,
        container_name: str = "mini-swe-mcp-sandbox",
        docker_bin: str = "docker",
        sandbox_image: str = "mini-swe-sandbox:local",
        sandbox_read_only: bool = False,
        sandbox_network: bool = False,
        sandbox_auto_start: bool = True,
        trajectory_dir: Path | str | None = None,
        **extra: Any,
    ) -> Settings:
        default_log = Path.home() / ".cache" / "mini-swe-mcp" / "logs"
        return cls(
            transport="stdio",
            workspace_host_path=Path(workspace) if workspace is not None else (Path.home() / "mcp-workspace"),
            log_dir_host=Path(log_dir) if log_dir is not None else default_log,
            container_name=container_name,
            docker_bin=docker_bin,
            sandbox_image=sandbox_image,
            sandbox_read_only=sandbox_read_only,
            sandbox_network=sandbox_network,
            sandbox_auto_start=sandbox_auto_start,
            trajectory_dir=Path(trajectory_dir) if trajectory_dir is not None else None,
            **extra,
        )

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        dotenv_path: Path | str | None = None,
        load_dotenv_file: bool = True,
        transport: TransportMode | None = None,
    ) -> Settings:
        if env is None:
            if load_dotenv_file:
                dotenv = Path(dotenv_path) if dotenv_path is not None else Path.cwd() / ".env"
                load_dotenv(dotenv_path=dotenv, override=False)
            source: Mapping[str, str] = os.environ
        else:
            source = env

        resolved_transport = transport or (_unset(source.get("MCP_TRANSPORT")) or "http")
        if resolved_transport not in {"http", "stdio"}:
            raise ValueError("MCP_TRANSPORT must be 'http' or 'stdio'")

        traj_raw = _unset(source.get("MINI_SWE_TRAJECTORY_DIR"))

        raw: dict[str, Any] = {
            "transport": resolved_transport,
            "host": _unset(source.get("MCP_HOST")) or "127.0.0.1",
            "port": _read_int(source, "PORT", 8765),
            "container_name": _unset(source.get("CONTAINER_NAME")) or "mini-swe-mcp-sandbox",
            "docker_bin": _unset(source.get("DOCKER_BIN")) or "docker",
            "sandbox_image": _unset(source.get("MINI_SWE_IMAGE")) or "mini-swe-sandbox:local",
            "sandbox_read_only": _read_bool(source, "MINI_SWE_READ_ONLY", False),
            "sandbox_network": _read_bool(source, "MINI_SWE_NETWORK", False),
            "sandbox_auto_start": _read_bool(source, "MINI_SWE_AUTO_START", False),
            "workspace_host_path": Path(
                _unset(source.get("WORKSPACE_HOST_PATH")) or (Path.home() / "mcp-workspace")
            ),
            "log_dir_host": Path(_unset(source.get("MINI_SWE_LOG_DIR")) or "./data/logs"),
            "trajectory_dir": Path(traj_raw) if traj_raw else None,
            "max_concurrent_jobs": _read_int(source, "MAX_CONCURRENT_JOBS", 4),
            "job_ttl_seconds": _read_int(source, "JOB_TTL_SECONDS", 3600),
            "job_cleanup_interval_seconds": _read_int(source, "JOB_CLEANUP_INTERVAL_SECONDS", 60),
            "log_cap_bytes": _read_int(source, "LOG_CAP_BYTES", 10 * 1024 * 1024),
            "max_output_chars": _read_int(source, "OUTPUT_MAX_CHARS", 12000),
            "head_chars": _read_int(source, "OUTPUT_HEAD_CHARS", 5000),
            "tail_chars": _read_int(source, "OUTPUT_TAIL_CHARS", 5000),
            "running_tail_chars": _read_int(source, "RUNNING_TAIL_CHARS", 2500),
            "mcp_auth_token": _unset(source.get("MCP_AUTH_TOKEN")),
            "oauth_issuer_url": _unset(source.get("OAUTH_ISSUER_URL")),
            "oauth_resource_url": _unset(source.get("OAUTH_RESOURCE_URL")),
            "oauth_static_client_id": _unset(source.get("OAUTH_STATIC_CLIENT_ID")),
            "oauth_static_client_secret": _unset(source.get("OAUTH_STATIC_CLIENT_SECRET")),
            "oauth_static_redirect_uris": _read_csv(source, "OAUTH_STATIC_REDIRECT_URIS"),
            "oauth_static_token_auth_method": _unset(source.get("OAUTH_STATIC_TOKEN_AUTH_METHOD"))
            or "client_secret_post",
            "oauth_dcr_enabled": _read_bool(source, "OAUTH_DCR_ENABLED", False),
            "oauth_dcr_allowed_redirect_hosts": _read_csv(source, "OAUTH_DCR_ALLOWED_REDIRECT_HOSTS"),
            "oauth_approval_password": _unset(source.get("OAUTH_APPROVAL_PASSWORD")),
            "oauth_state_path": Path(_unset(source.get("OAUTH_STATE_PATH")) or "./data/oauth-store.json"),
            "oauth_access_token_ttl_seconds": _read_int(source, "OAUTH_ACCESS_TOKEN_TTL_SECONDS", 3600),
            "oauth_refresh_token_ttl_seconds": _read_int(
                source, "OAUTH_REFRESH_TOKEN_TTL_SECONDS", 30 * 24 * 3600
            ),
            "allowed_hosts": _read_csv(source, "MCP_ALLOWED_HOSTS"),
            "allowed_origins": _read_csv(source, "MCP_ALLOWED_ORIGINS"),
        }
        return cls(**raw)
