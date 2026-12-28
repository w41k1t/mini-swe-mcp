from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from ._version import __version__
from .config import Settings
from .docker_runner import DockerRunner
from .sandbox import (
    DEFAULT_GHCR_IMAGE,
    DEFAULT_LOCAL_IMAGE,
    SandboxError,
    WorkspaceSafetyError,
    current_uid_gid,
    ensure_sandbox,
    image_exists,
    inspect_container,
    stop_sandbox,
    validate_workspace_path,
)
from .server import _format_settings_error, run_http_server, run_stdio_server
from .trajectories import export_mini_swe_trajectory

logger = logging.getLogger(__name__)

_SUBCOMMANDS = {"serve", "stdio", "init", "doctor", "sandbox", "traj"}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _configure_logging(*, to_stderr: bool = False) -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    kwargs: dict[str, Any] = {
        "level": level,
        "format": "%(asctime)s %(levelname)s %(name)s: %(message)s",
    }
    if to_stderr:
        kwargs["stream"] = sys.stderr
    logging.basicConfig(**kwargs)


def _cmd_serve(args: argparse.Namespace) -> int:
    _configure_logging()
    try:
        settings = Settings.from_env(transport="http")
        overrides: dict[str, Any] = {}
        if args.host is not None:
            overrides["host"] = args.host
        if args.port is not None:
            overrides["port"] = args.port
        if args.auto_start:
            overrides["sandbox_auto_start"] = True
        if args.traj_dir is not None:
            overrides["trajectory_dir"] = Path(args.traj_dir)
        if overrides:
            merged = settings.model_dump()
            merged.update(overrides)
            settings = Settings.model_validate(merged)
    except Exception as exc:  # noqa: BLE001 - fail closed before binding the port
        details = _format_settings_error(exc)
        logger.error("Refusing to start mini-swe-mcp HTTP server: invalid configuration: %s", details)
        print(
            "\nHints:\n"
            "  • For local MCP clients (Claude Desktop, Claude Code, Cursor, VS Code), run:\n"
            "      mini-swe-mcp stdio --workspace /path/to/your/repo\n"
            "  • For remote HTTPS + OAuth 2.1 (Gemini App, ChatGPT), generate a .env first:\n"
            "      mini-swe-mcp init\n",
            file=sys.stderr,
        )
        return 2

    try:
        run_http_server(settings)
    except (SandboxError, WorkspaceSafetyError) as exc:
        logger.error("Sandbox startup failed: %s", exc)
        return 2
    return 0


def _cmd_stdio(args: argparse.Namespace) -> int:
    # In stdio transport, stdout is exclusively reserved for JSON-RPC frames.
    _configure_logging(to_stderr=True)
    try:
        workspace_raw = args.workspace or os.environ.get("WORKSPACE_HOST_PATH")
        log_dir_raw = args.log_dir or os.environ.get("MINI_SWE_LOG_DIR")
        traj_dir_raw = args.traj_dir or os.environ.get("MINI_SWE_TRAJECTORY_DIR")
        read_only = args.read_only or _env_bool("MINI_SWE_READ_ONLY", False)
        network = args.net or _env_bool("MINI_SWE_NETWORK", False)

        workspace = Path(workspace_raw).expanduser().resolve() if workspace_raw else None
        log_dir = Path(log_dir_raw).expanduser().resolve() if log_dir_raw else None
        traj_dir = Path(traj_dir_raw).expanduser().resolve() if traj_dir_raw else None
        settings = Settings.for_stdio(
            workspace=workspace,
            log_dir=log_dir,
            container_name=args.container or os.environ.get("CONTAINER_NAME") or "mini-swe-mcp-sandbox",
            docker_bin=args.docker_bin or os.environ.get("DOCKER_BIN") or "docker",
            sandbox_image=args.image or os.environ.get("MINI_SWE_IMAGE") or DEFAULT_LOCAL_IMAGE,
            sandbox_read_only=read_only,
            sandbox_network=network,
            sandbox_auto_start=not args.no_auto_start,
            trajectory_dir=traj_dir,
        )
        run_stdio_server(settings)
    except (SandboxError, WorkspaceSafetyError, ValueError) as exc:
        logger.error("Failed to start mini-swe-mcp stdio server: %s", exc)
        return 2
    return 0


def _prompt_with_default(label: str, default: str) -> str:
    raw = input(f"{label} [{default}]: ").strip()
    return raw or default


def _cmd_init(args: argparse.Namespace) -> int:
    output_path = Path(args.output).expanduser().resolve()
    if output_path.exists() and not args.force:
        print(f"Refusing to overwrite existing {output_path}. Pass --force to replace it.", file=sys.stderr)
        return 1

    uid, gid = current_uid_gid()
    default_workspace = str((Path.home() / "mcp-workspace").resolve())
    default_log_dir = str((output_path.parent / "data" / "logs").resolve())
    default_state_path = str((output_path.parent / "data" / "oauth-store.json").resolve())
    default_issuer = "https://mcp.example.com"

    if args.non_interactive:
        issuer = args.issuer or default_issuer
        workspace = args.workspace or default_workspace
        dcr_enabled = not args.static_client
    else:
        print("mini-swe-mcp setup wizard\n")
        workspace = _prompt_with_default(
            "Workspace host directory (only repos to expose)", args.workspace or default_workspace
        )
        issuer = _prompt_with_default(
            "Public HTTPS OAuth issuer URL (for remote HTTP/Gemini/ChatGPT)", args.issuer or default_issuer
        )
        dcr_answer = _prompt_with_default(
            "Enable Dynamic Client Registration (recommended for Gemini App)? (yes/no)", "yes"
        )
        dcr_enabled = dcr_answer.lower() in {"y", "yes", "true", "1"}

    try:
        warnings = validate_workspace_path(workspace, must_exist=False)
    except WorkspaceSafetyError as exc:
        print(f"Invalid workspace path: {exc}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)

    issuer = issuer.rstrip("/")
    resource = f"{issuer}/mcp"
    approval_password = secrets.token_urlsafe(24)
    static_secret = secrets.token_urlsafe(48)
    resolved_workspace = Path(workspace).expanduser().resolve()

    lines = [
        "# Generated by `mini-swe-mcp init`",
        "MCP_HOST=127.0.0.1",
        "PORT=8765",
        "CONTAINER_NAME=mini-swe-mcp-sandbox",
        "DOCKER_BIN=docker",
        "LOG_LEVEL=INFO",
        "",
        "# Sandbox workspace & logs",
        f"WORKSPACE_HOST_PATH={resolved_workspace}",
        f"MINI_SWE_LOG_DIR={default_log_dir}",
        f"MINI_SWE_UID={uid}",
        f"MINI_SWE_GID={gid}",
        "",
        "# OAuth 2.1 (fail-closed for Streamable HTTP mode)",
        f"OAUTH_ISSUER_URL={issuer}",
        f"OAUTH_RESOURCE_URL={resource}",
        f"OAUTH_APPROVAL_PASSWORD={approval_password}",
        f"OAUTH_STATE_PATH={default_state_path}",
        "OAUTH_ACCESS_TOKEN_TTL_SECONDS=3600",
        "OAUTH_REFRESH_TOKEN_TTL_SECONDS=2592000",
        "",
    ]
    if dcr_enabled:
        lines.extend(
            [
                "OAUTH_DCR_ENABLED=true",
                "OAUTH_DCR_ALLOWED_REDIRECT_HOSTS=oauth-redirect.googleusercontent.com,oauth-redirect-sandbox.googleusercontent.com,oauth-redirect-test.googleusercontent.com,vertexaisearch.cloud.google.com",
            ]
        )
    else:
        lines.extend(
            [
                "OAUTH_DCR_ENABLED=false",
                "OAUTH_STATIC_CLIENT_ID=mini-swe-mcp",
                f"OAUTH_STATIC_CLIENT_SECRET={static_secret}",
                "OAUTH_STATIC_REDIRECT_URIS=https://oauth-redirect.googleusercontent.com/r/REPLACE_WITH_CALLBACK",
                "OAUTH_STATIC_TOKEN_AUTH_METHOD=client_secret_post",
            ]
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    handle = None
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except Exception:
        if handle is None:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    with handle:
        handle.write("\n".join(lines) + "\n")
        handle.flush()

    resolved_workspace.mkdir(parents=True, exist_ok=True)
    Path(default_log_dir).mkdir(parents=True, exist_ok=True, mode=0o700)

    print(f"Wrote {output_path} (mode 0600)")
    print(f"Detected UID:GID = {uid}:{gid}")
    print("\nNext steps:")
    print("  1. Local clients (Claude Desktop / Claude Code / Cursor / VS Code):")
    print(f"       mini-swe-mcp stdio --workspace {resolved_workspace}")
    print("  2. Remote HTTP + OAuth 2.1 (Gemini App / ChatGPT):")
    print("       docker compose up -d --build")
    print("       mini-swe-mcp doctor")
    print("       mini-swe-mcp serve")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    load_dotenv(Path.cwd() / ".env", override=False)
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    docker_bin = args.docker_bin or os.environ.get("DOCKER_BIN") or "docker"
    container_name = args.container or os.environ.get("CONTAINER_NAME") or "mini-swe-mcp-sandbox"
    image_name = args.image or os.environ.get("MINI_SWE_IMAGE") or DEFAULT_LOCAL_IMAGE

    # 1. Container runtime check
    resolved_bin = shutil.which(docker_bin)
    if resolved_bin:
        ver = subprocess.run([docker_bin, "--version"], capture_output=True, text=True, check=False)
        add("container_runtime", "pass" if ver.returncode == 0 else "fail", (ver.stdout or ver.stderr).strip())
    else:
        add("container_runtime", "fail", f"{docker_bin!r} not found in PATH")

    # 2. Image check
    if resolved_bin:
        if image_exists(docker_bin, image_name):
            add("sandbox_image", "pass", f"found local image {image_name}")
        elif image_exists(docker_bin, DEFAULT_GHCR_IMAGE):
            add("sandbox_image", "pass", f"found prebuilt image {DEFAULT_GHCR_IMAGE}")
        else:
            add(
                "sandbox_image",
                "warn",
                f"{image_name!r} not built yet (run `docker compose build` or `{docker_bin} pull {DEFAULT_GHCR_IMAGE}`)",
            )

    # 3. Container status & hardening
    status = inspect_container(docker_bin, container_name) if resolved_bin else None
    if status and status.exists and status.running:
        add("sandbox_container", "pass", f"{container_name} is running ({status.image})")
        hardening_issues = status.hardening_issues()
        if hardening_issues:
            add("sandbox_hardening", "warn", "; ".join(hardening_issues))
        else:
            add(
                "sandbox_hardening",
                "pass",
                f"non-root ({status.user}), read-only rootfs, cap-drop=ALL, no-new-privileges, network={status.network_mode}",
            )
    elif status and status.exists:
        add("sandbox_container", "warn", f"{container_name} exists but is stopped")
    else:
        add("sandbox_container", "warn", f"{container_name} not created yet (starts automatically in `stdio` mode)")

    # 4. Workspace safety check
    ws_raw = args.workspace or os.environ.get("WORKSPACE_HOST_PATH")
    if ws_raw:
        try:
            warnings = validate_workspace_path(ws_raw, must_exist=False)
            if warnings:
                add("workspace_safety", "warn", "; ".join(warnings))
            else:
                add("workspace_safety", "pass", f"{Path(ws_raw).expanduser().resolve()} looks safe")
        except WorkspaceSafetyError as exc:
            add("workspace_safety", "fail", str(exc))

    # 5. Config & log mount probe
    probe_settings: Settings | None = None
    if args.mode in {"auto", "http"}:
        try:
            http_settings = Settings.from_env(transport="http")
            add("oauth_http_config", "pass", f"issuer={http_settings.oauth_issuer_url}")
            probe_settings = http_settings
        except Exception as exc:  # noqa: BLE001
            level = "fail" if args.mode == "http" else "warn"
            add(
                "oauth_http_config",
                level,
                f"not configured for remote HTTP ({_format_settings_error(exc)}); local `stdio` mode still works",
            )
    if args.mode == "stdio":
        add("stdio_config", "pass", "stdio mode requires no OAuth configuration")

    if probe_settings is None and status and status.running:
        log_dir_env = os.environ.get("MINI_SWE_LOG_DIR")
        log_dir = Path(log_dir_env) if log_dir_env else (status.log_dir_source or None)
        probe_settings = Settings.for_stdio(
            workspace=Path(ws_raw) if ws_raw else (status.workspace_source or None),
            log_dir=log_dir,
            container_name=container_name,
            docker_bin=docker_bin,
            sandbox_image=image_name,
            sandbox_auto_start=False,
        )

    if probe_settings is not None and status and status.running:
        try:
            asyncio.run(DockerRunner(probe_settings).check_ready())
            add("log_mount_probe", "pass", f"container can read 0600 logs from {probe_settings.log_dir_host}")
        except Exception as exc:  # noqa: BLE001
            add("log_mount_probe", "fail", str(exc))

    has_fail = any(item["status"] == "fail" for item in checks)
    if args.json:
        print(json.dumps({"version": __version__, "ok": not has_fail, "checks": checks}, indent=2))
    else:
        icons = {"pass": "[PASS]", "warn": "[WARN]", "fail": "[FAIL]"}
        print(f"mini-swe-mcp doctor (v{__version__})\n")
        for item in checks:
            print(f"  {icons[item['status']]} {item['check']}: {item['detail']}")
    return 1 if has_fail else 0


def _cmd_sandbox(args: argparse.Namespace) -> int:
    _configure_logging()
    load_dotenv(Path.cwd() / ".env", override=False)
    docker_bin = args.docker_bin or os.environ.get("DOCKER_BIN") or "docker"
    container = args.container or os.environ.get("CONTAINER_NAME") or "mini-swe-mcp-sandbox"
    image = args.image or os.environ.get("MINI_SWE_IMAGE") or DEFAULT_LOCAL_IMAGE

    try:
        if args.sandbox_action == "status":
            status = inspect_container(docker_bin, container)
            if not status.exists:
                print(f"Container {container!r} does not exist.")
                return 1
            print(
                json.dumps(
                    {
                        "name": status.name,
                        "running": status.running,
                        "image": status.image,
                        "user": status.user,
                        "read_only_rootfs": status.read_only_rootfs,
                        "workspace_read_only": status.workspace_read_only,
                        "network_mode": status.network_mode,
                        "cap_drop": status.cap_drop,
                        "no_new_privileges": status.has_no_new_privileges,
                        "pids_limit": status.pids_limit,
                        "managed": status.is_managed,
                    },
                    indent=2,
                )
            )
            return 0 if status.running else 1

        if args.sandbox_action == "down":
            removed = stop_sandbox(docker_bin, container, remove=args.remove)
            print(f"{'Removed' if args.remove else 'Stopped'} {container}." if removed else f"{container} does not exist.")
            return 0

        if args.sandbox_action in {"up", "reset"}:
            ws_raw = args.workspace or os.environ.get("WORKSPACE_HOST_PATH")
            log_raw = args.log_dir or os.environ.get("MINI_SWE_LOG_DIR")
            settings = Settings.for_stdio(
                workspace=Path(ws_raw).expanduser().resolve() if ws_raw else None,
                log_dir=Path(log_raw).expanduser().resolve() if log_raw else None,
                container_name=container,
                docker_bin=docker_bin,
                sandbox_image=image,
                sandbox_read_only=args.read_only or _env_bool("MINI_SWE_READ_ONLY", False),
                sandbox_network=args.net or _env_bool("MINI_SWE_NETWORK", False),
                sandbox_auto_start=True,
            )
            status = ensure_sandbox(settings, recreate=(args.sandbox_action == "reset"))
            print(
                f"Sandbox {status.name!r} is running "
                f"(image={status.image}, network={status.network_mode}, "
                f"workspace={'ro' if status.workspace_read_only else 'rw'})."
            )
            return 0

        if args.sandbox_action == "shell":
            return subprocess.call([docker_bin, "exec", "-it", container, "/bin/bash"])
    except (SandboxError, WorkspaceSafetyError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_traj(args: argparse.Namespace) -> int:
    if args.traj_action == "export":
        try:
            data = export_mini_swe_trajectory(args.input, args.output)
        except Exception as exc:  # noqa: BLE001
            print(f"Failed to export trajectory: {exc}", file=sys.stderr)
            return 1
        if args.output:
            print(f"Exported {data['info']['total_steps']} steps to {Path(args.output).expanduser().resolve()}")
        else:
            print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mini-swe-mcp",
        description="Hardened 2-tool Docker MCP coding harness inspired by mini-swe-agent.",
    )
    parser.add_argument("--version", action="version", version=f"mini-swe-mcp {__version__}")

    sub = parser.add_subparsers(dest="command")

    # serve (also default when invoked with no subcommand)
    serve = sub.add_parser("serve", help="Run Streamable HTTP + fail-closed OAuth 2.1 server (default).")
    serve.add_argument("--host", help="Loopback bind host override (default from MCP_HOST / 127.0.0.1).")
    serve.add_argument("--port", type=int, help="Port override (default from PORT / 8765).")
    serve.add_argument("--auto-start", action="store_true", help="Auto-start the hardened sandbox container.")
    serve.add_argument("--traj-dir", help="Optional directory to record JSONL command trajectories.")
    serve.set_defaults(func=_cmd_serve)

    # stdio
    stdio = sub.add_parser("stdio", help="Run local stdio MCP server (Claude Desktop, Claude Code, Cursor, VS Code).")
    stdio.add_argument("--workspace", help="Host directory to mount at /workspace (default WORKSPACE_HOST_PATH or ~/mcp-workspace).")
    stdio.add_argument("--log-dir", help="Host directory for full job logs mounted read-only in container.")
    stdio.add_argument("--container", help="Sandbox container name (default CONTAINER_NAME or mini-swe-mcp-sandbox).")
    stdio.add_argument("--image", help="Sandbox image (default MINI_SWE_IMAGE or mini-swe-sandbox:local).")
    stdio.add_argument("--docker-bin", help="Container runtime binary: docker or podman (default DOCKER_BIN or docker).")
    stdio.add_argument("--read-only", action="store_true", help="Mount /workspace read-only (safe review mode).")
    stdio.add_argument("--net", action="store_true", help="Enable container networking (default: none).")
    stdio.add_argument("--no-auto-start", action="store_true", help="Require sandbox container to already be running.")
    stdio.add_argument("--traj-dir", help="Optional directory to record JSONL command trajectories.")
    stdio.set_defaults(func=_cmd_stdio)

    # init
    init_p = sub.add_parser("init", help="Generate a hardened .env file with random secrets and print client configs.")
    init_p.add_argument("-o", "--output", default=".env", help="Target env file path (default .env).")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing output file.")
    init_p.add_argument("--non-interactive", action="store_true", help="Skip interactive prompts.")
    init_p.add_argument("--workspace", help="Workspace host directory.")
    init_p.add_argument("--issuer", help="Public HTTPS OAuth issuer URL.")
    init_p.add_argument("--static-client", action="store_true", help="Generate static client config instead of DCR.")
    init_p.set_defaults(func=_cmd_init)

    # doctor
    doctor = sub.add_parser("doctor", help="Audit Docker/Podman, sandbox hardening, mounts, and OAuth configuration.")
    doctor.add_argument("--mode", choices=("auto", "stdio", "http"), default="auto")
    doctor.add_argument("--workspace", help="Workspace path to check for safety.")
    doctor.add_argument("--container", help="Sandbox container name.")
    doctor.add_argument("--image", help="Expected sandbox image.")
    doctor.add_argument("--docker-bin", help="Container runtime binary (docker or podman).")
    doctor.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    doctor.set_defaults(func=_cmd_doctor)

    # sandbox
    sb = sub.add_parser("sandbox", help="Manage the hardened sandbox container.")
    sb.add_argument("sandbox_action", choices=("up", "down", "reset", "status", "shell"))
    sb.add_argument("--workspace", help="Host workspace directory (for up/reset).")
    sb.add_argument("--log-dir", help="Host log directory (for up/reset).")
    sb.add_argument("--container", help="Sandbox container name.")
    sb.add_argument("--image", help="Sandbox image.")
    sb.add_argument("--docker-bin", help="Container runtime binary (docker or podman).")
    sb.add_argument("--read-only", action="store_true", help="Mount /workspace read-only.")
    sb.add_argument("--net", action="store_true", help="Enable container networking.")
    sb.add_argument("--remove", action="store_true", help="Remove container on `down`.")
    sb.set_defaults(func=_cmd_sandbox)

    # traj
    traj = sub.add_parser("traj", help="Inspect or export recorded command trajectories.")
    traj.add_argument("traj_action", choices=("export",))
    traj.add_argument("input", help="Path to a recorded .jsonl session file.")
    traj.add_argument("-o", "--output", help="Optional output path for .traj.json (prints to stdout if omitted).")
    traj.set_defaults(func=_cmd_traj)

    return parser


def main(argv: list[str] | None = None) -> None:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # Option A backward compatibility: bare `mini-swe-mcp` defaults to `serve`.
    if not raw_argv:
        raw_argv = ["serve"]
    elif raw_argv[0] not in _SUBCOMMANDS and raw_argv[0] not in {"-h", "--help", "--version"}:
        # Preserve `serve` flags if passed without subcommand; otherwise let argparse report cleanly.
        if raw_argv[0].startswith("-"):
            raw_argv = ["serve", *raw_argv]

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    if not hasattr(args, "func"):
        parser.print_help()
        raise SystemExit(0)
    code = args.func(args)
    if code != 0:
        raise SystemExit(code)
