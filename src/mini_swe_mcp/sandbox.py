from __future__ import annotations

import json
import logging
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Settings
from .jobs import CONTAINER_LOG_DIR

logger = logging.getLogger(__name__)

DEFAULT_LOCAL_IMAGE = "mini-swe-sandbox:local"
DEFAULT_GHCR_IMAGE = "ghcr.io/w41k1t/mini-swe-sandbox:latest"

# Paths that must never be mounted directly as /workspace.
_FORBIDDEN_SYSTEM_PATHS = {
    Path("/"),
    Path("/etc"),
    Path("/root"),
    Path("/var"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
    Path("/boot"),
}

_FORBIDDEN_HOME_SUBDIRS = {
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".config",
    ".docker",
}

_SENSITIVE_FILE_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials.json",
}


class WorkspaceSafetyError(ValueError):
    """Raised when a workspace mount path violates isolation safety rules."""


class SandboxError(RuntimeError):
    """Raised when container runtime operations fail."""


@dataclass
class ContainerStatus:
    name: str
    exists: bool = False
    running: bool = False
    image: str | None = None
    user: str | None = None
    read_only_rootfs: bool = False
    network_mode: str | None = None
    cap_drop: list[str] = field(default_factory=list)
    security_opt: list[str] = field(default_factory=list)
    pids_limit: int | None = None
    memory_bytes: int | None = None
    mounts: list[dict[str, Any]] = field(default_factory=list)
    labels: dict[str, str] = field(default_factory=dict)

    @property
    def is_managed(self) -> bool:
        return self.labels.get("mini-swe-mcp.managed") == "true"

    @property
    def workspace_read_only(self) -> bool | None:
        for mount in self.mounts:
            if mount.get("Destination") == "/workspace":
                return not bool(mount.get("RW", True))
        return None

    @property
    def has_no_new_privileges(self) -> bool:
        return any("no-new-privileges" in opt for opt in self.security_opt)

    @property
    def has_all_caps_dropped(self) -> bool:
        return any(cap.upper() == "ALL" for cap in self.cap_drop)


def validate_workspace_path(workspace: Path | str, *, must_exist: bool = True) -> list[str]:
    """Validate that a host workspace path is safe to expose to the sandbox.

    Raises WorkspaceSafetyError for dangerous host directories (such as /, $HOME,
    /etc, or ~/.ssh). Returns a list of non-fatal warnings (e.g., detected .env files).
    """
    resolved = Path(workspace).expanduser().resolve()
    home = Path.home().resolve()

    if resolved in _FORBIDDEN_SYSTEM_PATHS:
        raise WorkspaceSafetyError(f"Refusing to mount sensitive system directory as /workspace: {resolved}")
    if resolved == home:
        raise WorkspaceSafetyError(
            f"Refusing to mount your entire home directory ({home}) as /workspace; "
            "create a dedicated workspace folder (for example ~/mcp-workspace) instead"
        )
    for subdir in _FORBIDDEN_HOME_SUBDIRS:
        forbidden = (home / subdir).resolve()
        if resolved == forbidden or forbidden in resolved.parents:
            raise WorkspaceSafetyError(f"Refusing to mount credential directory {forbidden} as /workspace")

    if must_exist:
        if not resolved.exists():
            raise WorkspaceSafetyError(f"Workspace path does not exist: {resolved}")
        if not resolved.is_dir():
            raise WorkspaceSafetyError(f"Workspace path is not a directory: {resolved}")

    warnings: list[str] = []
    if resolved.exists() and resolved.is_dir():
        try:
            for entry in resolved.iterdir():
                if entry.name in _SENSITIVE_FILE_NAMES:
                    warnings.append(
                        f"Sensitive file detected in workspace root: {entry.name} "
                        "(the model can read everything under /workspace)"
                    )
        except OSError:
            pass
    return warnings


def _run_docker(docker_bin: str, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [docker_bin, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SandboxError(f"Container runtime not found: {docker_bin!r}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"Container command timed out: {docker_bin} {' '.join(args)}") from exc


def inspect_container(docker_bin: str, container_name: str) -> ContainerStatus:
    result = _run_docker(docker_bin, ["inspect", container_name], timeout=10.0)
    if result.returncode != 0:
        return ContainerStatus(name=container_name, exists=False)
    try:
        payload = json.loads(result.stdout)
        info = payload[0] if isinstance(payload, list) and payload else payload
    except (json.JSONDecodeError, IndexError, TypeError):
        return ContainerStatus(name=container_name, exists=False)

    state = info.get("State") or {}
    config = info.get("Config") or {}
    host_cfg = info.get("HostConfig") or {}
    return ContainerStatus(
        name=container_name,
        exists=True,
        running=bool(state.get("Running", False)),
        image=config.get("Image"),
        user=config.get("User"),
        read_only_rootfs=bool(host_cfg.get("ReadonlyRootfs", False)),
        network_mode=host_cfg.get("NetworkMode"),
        cap_drop=list(host_cfg.get("CapDrop") or []),
        security_opt=list(host_cfg.get("SecurityOpt") or []),
        pids_limit=host_cfg.get("PidsLimit"),
        memory_bytes=host_cfg.get("Memory"),
        mounts=list(info.get("Mounts") or []),
        labels=dict(config.get("Labels") or {}),
    )


def image_exists(docker_bin: str, image: str) -> bool:
    result = _run_docker(docker_bin, ["image", "inspect", image], timeout=10.0)
    return result.returncode == 0


def resolve_sandbox_image(docker_bin: str, preferred: str = DEFAULT_LOCAL_IMAGE) -> str:
    if image_exists(docker_bin, preferred):
        return preferred
    if preferred == DEFAULT_LOCAL_IMAGE and image_exists(docker_bin, DEFAULT_GHCR_IMAGE):
        return DEFAULT_GHCR_IMAGE
    raise SandboxError(
        f"Sandbox image {preferred!r} not found locally. Build it with `docker compose build` "
        f"or pull the prebuilt image with `{docker_bin} pull {DEFAULT_GHCR_IMAGE}` "
        f"and pass `--image {DEFAULT_GHCR_IMAGE}`."
    )


def current_uid_gid() -> tuple[int, int]:
    uid = getattr(os, "getuid", lambda: 1000)()
    gid = getattr(os, "getgid", lambda: 1000)()
    return uid, gid


def build_sandbox_run_args(
    *,
    container_name: str,
    image: str,
    workspace_host_path: Path,
    log_dir_host: Path,
    read_only: bool = False,
    network: bool = False,
    uid: int | None = None,
    gid: int | None = None,
    mem_limit: str = "4g",
    cpus: str = "2.0",
    pids_limit: int = 256,
) -> list[str]:
    """Build hardened `docker run -d` arguments matching docker-compose.yml."""
    if uid is None or gid is None:
        default_uid, default_gid = current_uid_gid()
        uid = default_uid if uid is None else uid
        gid = default_gid if gid is None else gid

    ws_mount = f"{workspace_host_path.resolve()}:/workspace" + (":ro" if read_only else "")
    log_mount = f"{log_dir_host.resolve()}:{CONTAINER_LOG_DIR}:ro"

    return [
        "run",
        "-d",
        "--name",
        container_name,
        "--init",
        "--workdir",
        "/workspace",
        "--user",
        f"{uid}:{gid}",
        "--network",
        "bridge" if network else "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--memory",
        mem_limit,
        "--cpus",
        cpus,
        "--pids-limit",
        str(pids_limit),
        "--tmpfs",
        "/tmp:size=256m,mode=1777",
        "--volume",
        ws_mount,
        "--volume",
        log_mount,
        "--label",
        "mini-swe-mcp.managed=true",
        "--label",
        f"mini-swe-mcp.workspace={workspace_host_path.resolve()}",
        "--label",
        f"mini-swe-mcp.read_only={'true' if read_only else 'false'}",
        "--label",
        f"mini-swe-mcp.network={'true' if network else 'false'}",
        image,
        "sleep",
        "infinity",
    ]


def _managed_config_matches(status: ContainerStatus, settings: Settings, image: str) -> bool:
    if not status.is_managed:
        return True
    expected_ws = str(settings.workspace_host_path.resolve())
    expected_ro = "true" if settings.sandbox_read_only else "false"
    expected_net = "true" if settings.sandbox_network else "false"
    return (
        status.labels.get("mini-swe-mcp.workspace") == expected_ws
        and status.labels.get("mini-swe-mcp.read_only") == expected_ro
        and status.labels.get("mini-swe-mcp.network") == expected_net
        and status.image == image
    )


def ensure_sandbox(settings: Settings, *, recreate: bool = False) -> ContainerStatus:
    """Ensure the hardened sandbox container is running and aligned with settings."""
    warnings = validate_workspace_path(settings.workspace_host_path, must_exist=True)
    for warning in warnings:
        logger.warning("%s", warning)

    settings.log_dir_host.mkdir(parents=True, exist_ok=True, mode=0o700)
    status = inspect_container(settings.docker_bin, settings.container_name)

    if status.exists and not recreate:
        if status.running and (not status.is_managed or _managed_config_matches(status, settings, status.image or "")):
            return status
        if not status.is_managed and not status.running:
            start = _run_docker(settings.docker_bin, ["start", settings.container_name], timeout=15.0)
            if start.returncode != 0:
                raise SandboxError(f"Failed to start existing container {settings.container_name!r}: {start.stderr}")
            return inspect_container(settings.docker_bin, settings.container_name)

    image = resolve_sandbox_image(settings.docker_bin, settings.sandbox_image)

    if status.exists:
        if recreate or status.is_managed:
            rm = _run_docker(settings.docker_bin, ["rm", "-f", settings.container_name], timeout=15.0)
            if rm.returncode != 0:
                raise SandboxError(f"Failed to remove container {settings.container_name!r}: {rm.stderr}")
        else:
            raise SandboxError(
                f"Container {settings.container_name!r} exists but is not managed by mini-swe-mcp; "
                "recreate it with `docker compose up -d --force-recreate` or pass a different --container name."
            )

    run_args = build_sandbox_run_args(
        container_name=settings.container_name,
        image=image,
        workspace_host_path=settings.workspace_host_path,
        log_dir_host=settings.log_dir_host,
        read_only=settings.sandbox_read_only,
        network=settings.sandbox_network,
    )
    created = _run_docker(settings.docker_bin, run_args, timeout=30.0)
    if created.returncode != 0:
        raise SandboxError(f"Failed to start sandbox container {settings.container_name!r}: {created.stderr.strip()}")
    return inspect_container(settings.docker_bin, settings.container_name)


def stop_sandbox(docker_bin: str, container_name: str, *, remove: bool = False) -> bool:
    status = inspect_container(docker_bin, container_name)
    if not status.exists:
        return False
    args = ["rm", "-f", container_name] if remove else ["stop", "-t", "5", container_name]
    res = _run_docker(docker_bin, args, timeout=20.0)
    if res.returncode != 0:
        raise SandboxError(f"Failed to stop sandbox container {container_name!r}: {res.stderr.strip()}")
    return True
