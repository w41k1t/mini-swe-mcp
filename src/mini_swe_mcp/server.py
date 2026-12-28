from __future__ import annotations

import json
import logging
import os
import posixpath
from contextlib import asynccontextmanager
from typing import Annotated, Any, AsyncIterator, Literal

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ._version import __version__
from .auth import (
    HostCheckMiddleware,
    LocalOAuthProvider,
    build_auth_settings,
    build_transport_security,
    make_consent_handler,
)
from .config import Settings
from .docker_runner import DockerRunner
from .jobs import (
    ConcurrencyLimitError,
    JobCancellationTimeoutError,
    JobManager,
    JobNotFoundError,
    RunnerProtocol,
    format_error,
    format_job,
    format_job_list,
    format_job_running,
    format_job_terminal,
    sanitize_job_id,
)
from .prompts import (
    BASH_TOOL_DESCRIPTION,
    CODE_REVIEW_PROMPT_TEMPLATE,
    DEBUG_FAILURE_PROMPT_TEMPLATE,
    JOB_MANAGE_TOOL_DESCRIPTION,
    SERVER_INSTRUCTIONS,
    SWE_SOLVE_PROMPT_TEMPLATE,
)
from .sandbox import ensure_sandbox, inspect_container
from .trajectories import TrajectoryRecorder

logger = logging.getLogger(__name__)

DEFAULT_CWD = "/workspace"
PROJECT_URL = "https://github.com/w41k1t/mini-swe-mcp"


def validate_cwd(cwd: str | None) -> str:
    if cwd is None or not cwd.strip():
        return DEFAULT_CWD
    candidate = cwd.strip()
    if "\x00" in candidate:
        raise ValueError("cwd must not contain NUL bytes")
    if not candidate.startswith("/"):
        raise ValueError("cwd must be an absolute path under /workspace")
    normalized = posixpath.normpath(candidate)
    if normalized == DEFAULT_CWD or normalized.startswith(DEFAULT_CWD + "/"):
        return normalized
    raise ValueError("cwd must resolve inside /workspace")


def _lifespan(manager: JobManager):
    @asynccontextmanager
    async def lifespan(_server: MCPServer) -> AsyncIterator[None]:
        await manager.start()
        try:
            yield
        finally:
            await manager.shutdown()

    return lifespan


def create_mcp_server(
    settings: Settings,
    *,
    runner: RunnerProtocol | None = None,
    job_manager: JobManager | None = None,
    provider: LocalOAuthProvider | None = None,
    include_auth: bool = True,
) -> tuple[MCPServer, JobManager, LocalOAuthProvider | None]:
    active_provider: LocalOAuthProvider | None = None
    auth_settings = None
    if include_auth:
        active_provider = provider or LocalOAuthProvider(settings)
        auth_settings = build_auth_settings(settings)

    if job_manager is None:
        if runner is None:
            runner = DockerRunner(settings)
        recorder = TrajectoryRecorder(settings.trajectory_dir) if settings.trajectory_dir is not None else None
        job_manager = JobManager(runner, settings, recorder=recorder)
    manager = job_manager

    mcp = MCPServer(
        name="mini-swe-mcp",
        title="mini-swe-mcp",
        description="Hardened 2-tool Docker MCP coding harness inspired by mini-swe-agent.",
        instructions=SERVER_INSTRUCTIONS,
        website_url=PROJECT_URL,
        version=__version__,
        auth_server_provider=active_provider,
        auth=auth_settings,
        lifespan=_lifespan(manager),
    )

    async def bash_tool(
        command: Annotated[
            str,
            Field(
                min_length=1,
                description="Single shell command to run in the sandbox; supports pipes, &&, heredocs, inline Python.",
            ),
        ],
        cwd: Annotated[
            str | None,
            Field(description="Optional absolute working directory inside /workspace (default /workspace)."),
        ] = None,
        wait_seconds: Annotated[
            int,
            Field(ge=1, le=45, description="Synchronous wait in seconds (1..45); then the job moves to background."),
        ] = 20,
        timeout_seconds: Annotated[
            int,
            Field(ge=5, le=900, description="Hard wall-clock limit in seconds (5..900); kills the process group."),
        ] = 300,
    ) -> str:
        if not command.strip():
            return format_error("command must not be empty", reason="invalid_command")
        try:
            cwd_normalized = validate_cwd(cwd)
        except ValueError as exc:
            return format_error(str(exc), reason="invalid_cwd")
        try:
            job = await manager.start_job(command, cwd_normalized, timeout_seconds)
        except ConcurrencyLimitError as exc:
            return format_error(
                str(exc),
                reason="concurrency_limit",
                hint="Wait for a running job to finish or cancel one with job_manage before submitting more work.",
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Failed to submit bash job")
            return format_error(f"Failed to start job: {type(exc).__name__}: {exc}", reason="internal_error")

        job = await manager.wait_for_job(job.job_id, wait_seconds)
        if job.status == "running":
            return format_job_running(
                job,
                running_tail_chars=settings.running_tail_chars,
                include_hint=True,
            )
        return format_job_terminal(job)

    async def job_manage_tool(
        action: Annotated[
            Literal["status", "cancel", "list"],
            Field(description="Job operation: status, cancel, or list."),
        ],
        job_id: Annotated[
            str | None,
            Field(description="Job ID returned by bash; required for status and cancel."),
        ] = None,
        wait_seconds: Annotated[
            int,
            Field(ge=0, le=30, description="Long-poll wait for status in seconds (0..30); ignored otherwise."),
        ] = 10,
    ) -> str:
        if action == "list":
            return format_job_list(manager.list_jobs())
        if job_id is None or not job_id.strip():
            return format_error(f"job_id is required for action={action!r}", reason="missing_job_id")
        try:
            clean_job_id = sanitize_job_id(job_id.strip())
        except ValueError as exc:
            return format_error(str(exc), reason="invalid_job_id")
        try:
            if action == "cancel":
                job = await manager.cancel(clean_job_id)
                return format_job(job, running_tail_chars=settings.running_tail_chars)
            job = await manager.wait_for_job(clean_job_id, wait_seconds)
            return format_job(job, running_tail_chars=settings.running_tail_chars)
        except JobNotFoundError as exc:
            return format_error(str(exc), reason="job_not_found")
        except JobCancellationTimeoutError as exc:
            return format_error(str(exc), reason="cancel_timeout")
        except Exception as exc:  # noqa: BLE001
            logger.exception("job_manage failed for action=%s job_id=%s", action, clean_job_id)
            return format_error(f"{type(exc).__name__}: {exc}", reason="internal_error")

    # Strictly 2 tools in tools/list: bash and job_manage.
    mcp.add_tool(
        bash_tool,
        name="bash",
        description=BASH_TOOL_DESCRIPTION,
        annotations=ToolAnnotations(
            title="Run sandboxed shell command",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=bool(settings.sandbox_network),
        ),
        structured_output=False,
    )
    mcp.add_tool(
        job_manage_tool,
        name="job_manage",
        description=JOB_MANAGE_TOOL_DESCRIPTION,
        annotations=ToolAnnotations(
            title="Manage background jobs",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        ),
        structured_output=False,
    )

    # Opt-in MCP Prompts (zero extra tool schema tokens; invoked explicitly by the user).
    @mcp.prompt(
        name="swe_solve",
        title="mini-swe-agent solve workflow",
        description="Disciplined explore -> reproduce -> minimal patch -> verify -> git diff workflow.",
    )
    def swe_solve_prompt(task: str, repo: str = "") -> str:
        repo_section = f"\nTarget repository/path: {repo}\n" if repo.strip() else ""
        return SWE_SOLVE_PROMPT_TEMPLATE.format(task=task.strip(), repo_section=repo_section)

    @mcp.prompt(
        name="code_review",
        title="Read-only code review",
        description="Security and correctness review with exact file:line citations (no file edits).",
    )
    def code_review_prompt(target: str = "git diff HEAD~1") -> str:
        return CODE_REVIEW_PROMPT_TEMPLATE.format(target=target.strip() or "git diff HEAD~1")

    @mcp.prompt(
        name="debug_failure",
        title="Debug failing tests or builds",
        description="Reproduce and triage failures using bounded log slicing without flooding context.",
    )
    def debug_failure_prompt(symptom: str) -> str:
        return DEBUG_FAILURE_PROMPT_TEMPLATE.format(symptom=symptom.strip())

    # Read-only MCP Resource exposing sandbox posture without spending a bash call.
    @mcp.resource(
        "sandbox://info",
        name="sandbox_info",
        title="Sandbox posture and limits",
        description="Current mini-swe-mcp sandbox configuration, limits, and active job counts.",
        mime_type="application/json",
    )
    def sandbox_info_resource() -> str:
        jobs = manager.list_jobs()
        active_jobs = sum(1 for item in jobs if item.status == "running")
        workspace_ro: bool | None = settings.sandbox_read_only
        network_enabled: bool | None = settings.sandbox_network
        container_image: str | None = settings.sandbox_image
        container_running: bool | None = None
        if isinstance(manager.runner, DockerRunner):
            try:
                live = inspect_container(settings.docker_bin, settings.container_name)
                if live.exists:
                    container_running = live.running
                    container_image = live.image or container_image
                    if live.workspace_read_only is not None:
                        workspace_ro = live.workspace_read_only
                    if live.network_mode is not None:
                        network_enabled = live.network_enabled
            except Exception:  # noqa: BLE001 - never fail resource read if inspect errors
                logger.debug("Failed to inspect container for sandbox://info", exc_info=True)
        payload = {
            "name": "mini-swe-mcp",
            "version": __version__,
            "transport": settings.transport,
            "container_name": settings.container_name,
            "container_image": container_image,
            "container_running": container_running,
            "workspace_read_only": workspace_ro,
            "network_enabled": network_enabled,
            "tools": ["bash", "job_manage"],
            "limits": {
                "max_concurrent_jobs": settings.max_concurrent_jobs,
                "output_max_chars": settings.max_output_chars,
                "head_chars": settings.head_chars,
                "tail_chars": settings.tail_chars,
                "log_cap_bytes": settings.log_cap_bytes,
                "job_ttl_seconds": settings.job_ttl_seconds,
            },
            "jobs": {
                "active": active_jobs,
                "visible": len(jobs),
            },
            "trajectory_recording": settings.trajectory_dir is not None,
        }
        return json.dumps(payload, indent=2)

    return mcp, manager, active_provider


def create_server_app(
    settings: Settings | None = None,
    *,
    runner: RunnerProtocol | None = None,
    job_manager: JobManager | None = None,
    provider: LocalOAuthProvider | None = None,
) -> Any:
    settings = settings or Settings.from_env(transport="http")
    mcp, _manager, active_provider = create_mcp_server(
        settings,
        runner=runner,
        job_manager=job_manager,
        provider=provider,
        include_auth=True,
    )
    assert active_provider is not None

    consent_handler = make_consent_handler(active_provider)

    @mcp.custom_route("/oauth/consent", methods=["GET", "POST"])
    async def oauth_consent(request: Request) -> Response:
        return await consent_handler(request)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok", "version": __version__})

    transport_security = build_transport_security(settings)
    starlette_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=transport_security,
        host=settings.host,
    )
    return HostCheckMiddleware(starlette_app, transport_security.allowed_hosts)


def run_http_server(settings: Settings) -> None:
    if settings.sandbox_auto_start:
        ensure_sandbox(settings)
    app = create_server_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=os.environ.get("UVICORN_LOG_LEVEL", "info").lower(),
    )


def run_stdio_server(
    settings: Settings,
    *,
    runner: RunnerProtocol | None = None,
    job_manager: JobManager | None = None,
) -> None:
    if settings.sandbox_auto_start:
        ensure_sandbox(settings)
    mcp, _manager, _provider = create_mcp_server(
        settings,
        runner=runner,
        job_manager=job_manager,
        include_auth=False,
    )
    mcp.run(transport="stdio")


def _format_settings_error(exc: Exception) -> str:
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            parts: list[str] = []
            for item in errors():
                location = ".".join(str(part) for part in item.get("loc", ()))
                message = str(item.get("msg", "invalid value"))
                parts.append(f"{location}: {message}" if location else message)
            if parts:
                return "; ".join(parts)
        except Exception:  # noqa: BLE001
            pass
    # Never include arbitrary exception repr here: validation errors can embed secret inputs.
    return type(exc).__name__


def main(argv: list[str] | None = None) -> None:
    from .cli import main as cli_main

    cli_main(argv)


if __name__ == "__main__":
    main()
