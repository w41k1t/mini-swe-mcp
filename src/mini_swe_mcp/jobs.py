from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from .config import Settings
from .trajectories import TrajectoryRecorder
from .truncation import StreamingOutputCapture

logger = logging.getLogger(__name__)

CONTAINER_LOG_DIR = "/tmp/mini-swe-logs"
CONTAINER_PID_DIR = "/tmp/mini-swe-pids"

JobStatus = Literal["running", "completed", "cancelled", "timeout", "failed"]


class ConcurrencyLimitError(RuntimeError):
    def __init__(self, limit: int) -> None:
        super().__init__(f"maximum concurrent jobs reached ({limit})")
        self.limit = limit


class JobNotFoundError(LookupError):
    pass


class JobCancellationTimeoutError(TimeoutError):
    pass


@dataclass
class JobResult:
    status: JobStatus
    exit_code: int
    log_capped: bool = False
    error: str | None = None


@dataclass
class Job:
    job_id: str
    command: str
    cwd: str
    timeout_seconds: int
    log_path_host: Path
    log_path_container: str
    pgid_path_container: str
    capture: StreamingOutputCapture
    status: JobStatus = "running"
    exit_code: int | None = None
    log_capped: bool = False
    error: str | None = None
    started_at: float = field(default_factory=time.time)
    started_monotonic: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    finished_monotonic: float | None = None
    finished_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_requested: bool = False
    task: asyncio.Task[None] | None = None

    def elapsed_seconds(self) -> float:
        end = self.finished_monotonic if self.finished_monotonic is not None else time.monotonic()
        return max(0.0, end - self.started_monotonic)

    @property
    def is_terminal(self) -> bool:
        return self.status != "running"


class RunnerProtocol(Protocol):
    async def check_ready(self) -> None: ...

    async def run(self, job: Job, cancel_event: asyncio.Event) -> JobResult: ...

    async def cleanup_container_files(self, job_id: str) -> None: ...

    async def cleanup_container_orphans(self, ttl_seconds: int) -> None: ...


def _single_line(value: object) -> str:
    text = str(value).replace("\r", "\\r").replace("\n", "\\n")
    return text


def _bool(value: bool) -> str:
    return "true" if value else "false"


def format_structured(fields: list[tuple[str, object]], body: str) -> str:
    header = "\n".join(f"{key}: {_single_line(value)}" for key, value in fields)
    return f"{header}\n---\n{body}"


def format_error(message: str, *, reason: str = "error", hint: str | None = None) -> str:
    fields: list[tuple[str, object]] = [
        ("status", "error"),
        ("reason", reason),
    ]
    if hint:
        fields.append(("hint", hint))
    return format_structured(fields, message)


def format_job_running(job: Job, *, running_tail_chars: int, include_hint: bool = False) -> str:
    tail = job.capture.tail_view(running_tail_chars)
    fields: list[tuple[str, object]] = [
        ("status", "running"),
        ("job_id", job.job_id),
        ("elapsed_seconds", f"{job.elapsed_seconds():.2f}"),
        ("log_path", job.log_path_container),
        ("log_capped", _bool(job.log_capped)),
        ("partial_output_chars", len(tail)),
    ]
    if include_hint:
        fields.append(
            (
                "hint",
                f'Background job started. Use job_manage(action="status", job_id="{job.job_id}") '
                f'or job_manage(action="cancel", job_id="{job.job_id}"). Do not resubmit the same command.',
            )
        )
    return format_structured(fields, tail)


def format_job_terminal(job: Job) -> str:
    rendered = job.capture.render(job.log_path_container)
    fields: list[tuple[str, object]] = [
        ("status", job.status),
        ("exit_code", job.exit_code if job.exit_code is not None else "-"),
        ("truncated", _bool(rendered.truncated)),
        ("log_capped", _bool(job.log_capped)),
        ("elapsed_seconds", f"{job.elapsed_seconds():.2f}"),
        ("log_path", job.log_path_container),
    ]
    if rendered.truncated:
        fields.append(("omitted_chars", rendered.omitted_chars))
    if job.error:
        fields.append(("error", job.error))
    return format_structured(fields, rendered.text)


def format_job(job: Job, *, running_tail_chars: int = 2500, include_running_hint: bool = False) -> str:
    if job.status == "running":
        return format_job_running(job, running_tail_chars=running_tail_chars, include_hint=include_running_hint)
    return format_job_terminal(job)


def format_job_list(jobs: list[Job]) -> str:
    lines: list[str] = []
    for job in jobs:
        command = _single_line(job.command)
        if len(command) > 160:
            command = command[:157] + "..."
        lines.append(
            " | ".join(
                [
                    f"job_id={job.job_id}",
                    f"status={job.status}",
                    f"exit_code={job.exit_code if job.exit_code is not None else '-'}",
                    f"elapsed_seconds={job.elapsed_seconds():.2f}",
                    f"started_at={int(job.started_at)}",
                    f"log_path={job.log_path_container}",
                    f"command={command}",
                ]
            )
        )
    body = "\n".join(lines) if lines else "(no jobs)"
    return format_structured([("status", "listed"), ("count", len(jobs))], body)


class JobManager:
    def __init__(
        self,
        runner: RunnerProtocol,
        settings: Settings,
        *,
        recorder: TrajectoryRecorder | None = None,
    ) -> None:
        self.runner = runner
        self.settings = settings
        self.recorder = recorder
        self._jobs: dict[str, Job] = {}
        self._lock = asyncio.Lock()
        self._cleanup_task: asyncio.Task[None] | None = None
        self._started = False
        self._stopping = False

    async def start(self) -> None:
        if self._started:
            return
        await self.runner.check_ready()
        self.settings.log_dir_host.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._started = True
        self._stopping = False
        await self._cleanup_orphan_files()
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="mini-swe-cleanup")

    async def shutdown(self) -> None:
        self._stopping = True
        if self._cleanup_task is not None:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
            self._cleanup_task = None
        active_ids = [job_id for job_id, job in self._jobs.items() if job.status == "running"]
        if active_ids:
            await asyncio.gather(*(self.cancel(job_id) for job_id in active_ids), return_exceptions=True)
        # Ensure any task that timed out during graceful cancel is forcibly cancelled and awaited.
        lingering = [
            job.task
            for job in self._jobs.values()
            if job.task is not None and not job.task.done()
        ]
        for task in lingering:
            task.cancel()
        if lingering:
            await asyncio.gather(*lingering, return_exceptions=True)
        self._started = False

    def _new_job(self, command: str, cwd: str, timeout_seconds: int) -> Job:
        job_id = f"job-{uuid.uuid4().hex[:16]}"
        capture = StreamingOutputCapture(
            max_chars=self.settings.max_output_chars,
            head_chars=self.settings.head_chars,
            tail_chars=self.settings.tail_chars,
        )
        return Job(
            job_id=job_id,
            command=command,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            log_path_host=self.settings.log_dir_host / f"{job_id}.log",
            log_path_container=f"{CONTAINER_LOG_DIR}/{job_id}.log",
            pgid_path_container=f"{CONTAINER_PID_DIR}/{job_id}.pgid",
            capture=capture,
        )

    async def start_job(self, command: str, cwd: str, timeout_seconds: int) -> Job:
        async with self._lock:
            if self._stopping:
                raise RuntimeError("job manager is shutting down")
            active = sum(1 for job in self._jobs.values() if job.status == "running")
            if active >= self.settings.max_concurrent_jobs:
                raise ConcurrencyLimitError(self.settings.max_concurrent_jobs)
            expired = self._prune_expired_locked(time.time())
            job = self._new_job(command, cwd, timeout_seconds)
            self._jobs[job.job_id] = job
            job.task = asyncio.create_task(self._run_job(job), name=f"mini-swe-{job.job_id}")
        for old in expired:
            await self._delete_job_files(old)
        return job

    async def _run_job(self, job: Job) -> None:
        try:
            result = await self.runner.run(job, job.cancel_event)
            job.status = result.status
            job.exit_code = result.exit_code
            job.log_capped = result.log_capped
            job.error = result.error
        except asyncio.CancelledError:
            job.status = "cancelled"
            job.exit_code = 130
            raise
        except Exception as exc:  # noqa: BLE001 - surface runner failure as a job result
            logger.exception("Job %s failed", job.job_id)
            job.status = "failed"
            job.exit_code = 1
            job.error = f"{type(exc).__name__}: {exc}"
            message = job.error
            if job.capture.total_chars:
                message = "\n" + message
            job.capture.feed(message)
        finally:
            job.finished_at = time.time()
            job.finished_monotonic = time.monotonic()
            job.finished_event.set()
            if self.recorder is not None:
                self.recorder.record_job(job)

    def get_job(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(f"unknown or expired job_id: {job_id}")
        return job

    async def wait_for_job(self, job_id: str, wait_seconds: float) -> Job:
        job = self.get_job(job_id)
        if job.status == "running" and wait_seconds > 0:
            try:
                await asyncio.wait_for(asyncio.shield(job.finished_event.wait()), timeout=wait_seconds)
            except TimeoutError:
                pass
        return job

    async def cancel(self, job_id: str) -> Job:
        job = self.get_job(job_id)
        if job.status != "running":
            return job
        job.cancel_requested = True
        job.cancel_event.set()
        try:
            await asyncio.wait_for(asyncio.shield(job.finished_event.wait()), timeout=20.0)
        except TimeoutError as exc:
            raise JobCancellationTimeoutError(f"cancellation of {job_id} did not finish within 20 seconds") from exc
        return job

    def list_jobs(self) -> list[Job]:
        now = time.time()
        ttl = self.settings.job_ttl_seconds
        visible = [
            job
            for job in self._jobs.values()
            if job.status == "running" or job.finished_at is None or (now - job.finished_at) <= ttl
        ]
        visible.sort(key=lambda job: job.started_at, reverse=True)
        return visible

    def _prune_expired_locked(self, now: float) -> list[Job]:
        expired: list[Job] = []
        ttl = self.settings.job_ttl_seconds
        for job_id, job in list(self._jobs.items()):
            if job.status == "running":
                continue
            finished_at = job.finished_at if job.finished_at is not None else 0.0
            if now - finished_at > ttl:
                expired.append(self._jobs.pop(job_id))
        return expired

    async def cleanup_expired(self) -> int:
        async with self._lock:
            expired = self._prune_expired_locked(time.time())
        for job in expired:
            await self._delete_job_files(job)
        return len(expired)

    async def _delete_job_files(self, job: Job) -> None:
        try:
            Path(job.log_path_host).unlink(missing_ok=True)
        except OSError:
            logger.exception("Failed to delete host log for %s", job.job_id)
        try:
            await self.runner.cleanup_container_files(job.job_id)
        except Exception:  # noqa: BLE001 - cleanup must not kill the loop
            logger.exception("Failed to clean container files for %s", job.job_id)

    async def _cleanup_orphan_files(self) -> None:
        ttl = self.settings.job_ttl_seconds
        cutoff = time.time() - ttl
        tracked_ids = set(self._jobs.keys())
        log_dir = self.settings.log_dir_host
        if log_dir.exists():
            for path in log_dir.glob("*.log"):
                if path.stem in tracked_ids:
                    continue
                try:
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    logger.exception("Failed to remove orphan log %s", path)
        try:
            await self.runner.cleanup_container_orphans(ttl)
        except Exception:  # noqa: BLE001 - startup cleanup is best effort
            logger.exception("Failed to clean orphan container files")

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.job_cleanup_interval_seconds)
            try:
                await self.cleanup_expired()
                await self._cleanup_orphan_files()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - keep cleanup loop alive
                logger.exception("Job cleanup loop failed")


_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def sanitize_job_id(job_id: str) -> str:
    if not _JOB_ID_RE.fullmatch(job_id or ""):
        raise ValueError("job_id must be 1-64 characters of [A-Za-z0-9_-]")
    return job_id


def job_summary_dict(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "status": job.status,
        "exit_code": job.exit_code,
        "elapsed_seconds": round(job.elapsed_seconds(), 3),
        "log_path": job.log_path_container,
    }
