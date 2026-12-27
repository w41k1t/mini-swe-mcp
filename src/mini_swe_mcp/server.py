from __future__ import annotations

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

from . import __version__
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
from .prompts import BASH_TOOL_DESCRIPTION, JOB_MANAGE_TOOL_DESCRIPTION, SERVER_INSTRUCTIONS

logger = logging.getLogger(__name__)

DEFAULT_CWD = "/workspace"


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


def create_server_app(
    settings: Settings | None = None,
    *,
    runner: RunnerProtocol | None = None,
    job_manager: JobManager | None = None,
    provider: LocalOAuthProvider | None = None,
) -> Any:
    settings = settings or Settings.from_env()
    provider = provider or LocalOAuthProvider(settings)
    if job_manager is None:
        if runner is None:
            runner = DockerRunner(settings)
        job_manager = JobManager(runner, settings)
    manager = job_manager

    mcp = MCPServer(
        name="mini-swe-mcp",
        instructions=SERVER_INSTRUCTIONS,
        version=__version__,
        auth_server_provider=provider,
        auth=build_auth_settings(settings),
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

    mcp.add_tool(
        bash_tool,
        name="bash",
        description=BASH_TOOL_DESCRIPTION,
        annotations=ToolAnnotations(
            title="Run sandboxed shell command",
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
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

    consent_handler = make_consent_handler(provider)

    @mcp.custom_route("/oauth/consent", methods=["GET", "POST"])
    async def oauth_consent(request: Request) -> Response:
        return await consent_handler(request)

    @mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(_request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    transport_security = build_transport_security(settings)
    starlette_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        transport_security=transport_security,
        host=settings.host,
    )
    return HostCheckMiddleware(starlette_app, transport_security.allowed_hosts)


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


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        settings = Settings.from_env()
    except Exception as exc:  # noqa: BLE001 - fail closed before binding the port
        details = _format_settings_error(exc)
        logger.error("Refusing to start mini-swe-mcp: invalid configuration: %s", details)
        raise SystemExit(2) from exc

    app = create_server_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=os.environ.get("UVICORN_LOG_LEVEL", "info").lower(),
    )


if __name__ == "__main__":
    main()
