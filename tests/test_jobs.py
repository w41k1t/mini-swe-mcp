from __future__ import annotations

import time
from pathlib import Path

import pytest

from mini_swe_mcp.jobs import (
    ConcurrencyLimitError,
    JobManager,
    JobNotFoundError,
    format_job,
    format_job_list,
    sanitize_job_id,
)
from mini_swe_mcp.server import validate_cwd
from tests.helpers import FakeRunner, body_text, header_value, make_settings, old_mtime


async def make_manager(tmp_path: Path, **overrides: object) -> tuple[JobManager, FakeRunner]:
    settings = make_settings(tmp_path, **overrides)
    runner = FakeRunner()
    manager = JobManager(runner, settings)
    await manager.start()
    return manager, runner


async def test_sync_completion_formats_structured_text(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("print:hello world\n", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 1)
        text = format_job(job)
        assert job.status == "completed"
        assert header_value(text, "status") == "completed"
        assert header_value(text, "exit_code") == "0"
        assert header_value(text, "truncated") == "false"
        assert header_value(text, "log_path") == f"/tmp/mini-swe-logs/{job.job_id}.log"
        assert body_text(text) == "hello world\n"
        assert job.log_path_host.exists()
        assert job.log_path_host.stat().st_mode & 0o777 == 0o600
    finally:
        await manager.shutdown()


async def test_nonzero_exit_code_is_preserved(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("exit:42", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 1)
        assert job.status == "completed"
        assert job.exit_code == 42
    finally:
        await manager.shutdown()


async def test_wait_timeout_returns_running_then_completes(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("sleep:0.25", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 0.02)
        assert job.status == "running"
        running_text = format_job(job, running_tail_chars=2500)
        assert header_value(running_text, "status") == "running"
        assert header_value(running_text, "job_id") == job.job_id

        job = await manager.wait_for_job(job.job_id, 2)
        assert job.status == "completed"
        done_text = format_job(job)
        assert header_value(done_text, "status") == "completed"
        assert header_value(done_text, "exit_code") == "0"
    finally:
        await manager.shutdown()


async def test_running_status_returns_last_2500_chars_then_completed_returns_truncated_full(
    tmp_path: Path,
) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("stream:50000:0.3", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 0.05)
        assert job.status == "running"
        running_text = format_job(job, running_tail_chars=2500)
        running_body = body_text(running_text)
        assert len(running_body) == 2500
        assert running_body == job.capture.tail_view(2500)
        assert header_value(running_text, "partial_output_chars") == "2500"
        assert "omitted" not in running_text

        job = await manager.wait_for_job(job.job_id, 2)
        assert job.status == "completed"
        done_text = format_job(job)
        assert header_value(done_text, "truncated") == "true"
        assert header_value(done_text, "omitted_chars") == "40000"
        body = body_text(done_text)
        assert "omitted 40000 of 50000 characters" in body
        assert body.startswith(job.capture.head_text)
        assert body.endswith(job.capture.tail_text)
        assert len(job.log_path_host.read_bytes()) == 50000
    finally:
        await manager.shutdown()


async def test_cancel_running_job_returns_cancelled_and_signals_runner(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("sleep:30", "/workspace", 60)
        job = await manager.wait_for_job(job.job_id, 0.02)
        assert job.status == "running"
        cancelled = await manager.cancel(job.job_id)
        assert cancelled.status == "cancelled"
        assert cancelled.exit_code == 130
        assert cancelled.cancel_event.is_set()
        text = format_job(cancelled)
        assert header_value(text, "status") == "cancelled"
        assert cancelled.elapsed_seconds() < 2
        # cancel is idempotent on terminal jobs
        again = await manager.cancel(job.job_id)
        assert again.status == "cancelled"
    finally:
        await manager.shutdown()


async def test_cancel_completed_job_keeps_completed_status(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("print:done", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 1)
        again = await manager.cancel(job.job_id)
        assert again.status == "completed"
        assert again.exit_code == 0
    finally:
        await manager.shutdown()


async def test_timeout_sets_timeout_status_and_exit_code_124(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("sleep:30", "/workspace", 0.15)
        job = await manager.wait_for_job(job.job_id, 2)
        assert job.status == "timeout"
        assert job.exit_code == 124
        text = format_job(job)
        assert header_value(text, "status") == "timeout"
        assert header_value(text, "exit_code") == "124"
    finally:
        await manager.shutdown()


async def test_concurrency_limit_and_release(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path, MAX_CONCURRENT_JOBS="2")
    try:
        first = await manager.start_job("sleep:30", "/workspace", 60)
        second = await manager.start_job("sleep:30", "/workspace", 60)
        await manager.wait_for_job(first.job_id, 0.02)
        with pytest.raises(ConcurrencyLimitError):
            await manager.start_job("print:third", "/workspace", 10)
        await manager.cancel(first.job_id)
        third = await manager.start_job("print:third", "/workspace", 10)
        third = await manager.wait_for_job(third.job_id, 1)
        assert third.status == "completed"
        await manager.cancel(second.job_id)
    finally:
        await manager.shutdown()


async def test_failed_runner_exception_is_reported_without_crashing_manager(tmp_path: Path) -> None:
    manager, runner = await make_manager(tmp_path)

    async def broken_run(job: object, cancel_event: object) -> None:
        raise RuntimeError("boom")

    runner.run = broken_run  # type: ignore[method-assign]
    try:
        job = await manager.start_job("print:ignored", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 1)
        assert job.status == "failed"
        assert job.exit_code == 1
        text = format_job(job)
        assert header_value(text, "status") == "failed"
        assert "RuntimeError: boom" in text
    finally:
        await manager.shutdown()


async def test_list_includes_running_and_recent_only(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        running = await manager.start_job("sleep:30", "/workspace", 60)
        recent = await manager.start_job("print:recent", "/workspace", 10)
        recent = await manager.wait_for_job(recent.job_id, 1)
        expired = await manager.start_job("print:expired", "/workspace", 10)
        expired = await manager.wait_for_job(expired.job_id, 1)
        expired.finished_at = time.time() - 4000

        listed = manager.list_jobs()
        ids = [job.job_id for job in listed]
        assert running.job_id in ids
        assert recent.job_id in ids
        assert expired.job_id not in ids

        text = format_job_list(listed)
        assert header_value(text, "count") == "2"
        assert f"job_id={running.job_id}" in body_text(text)
        await manager.cancel(running.job_id)
    finally:
        await manager.shutdown()


async def test_ttl_cleanup_deletes_host_log_and_container_files(tmp_path: Path) -> None:
    manager, runner = await make_manager(tmp_path, JOB_TTL_SECONDS="10")
    try:
        job = await manager.start_job("print:old", "/workspace", 10)
        job = await manager.wait_for_job(job.job_id, 1)
        assert job.log_path_host.exists()
        job.finished_at = time.time() - 11
        removed = await manager.cleanup_expired()
        assert removed == 1
        assert not job.log_path_host.exists()
        assert runner.cleaned_container == [job.job_id]
        with pytest.raises(JobNotFoundError):
            manager.get_job(job.job_id)
    finally:
        await manager.shutdown()


async def test_start_job_deletes_previously_expired_job_files(tmp_path: Path) -> None:
    manager, runner = await make_manager(tmp_path, JOB_TTL_SECONDS="10")
    try:
        old = await manager.start_job("print:old", "/workspace", 10)
        old = await manager.wait_for_job(old.job_id, 1)
        old.finished_at = time.time() - 11
        log_path = old.log_path_host
        assert log_path.exists()
        fresh = await manager.start_job("print:fresh", "/workspace", 10)
        await manager.wait_for_job(fresh.job_id, 1)
        assert not log_path.exists()
        assert old.job_id in runner.cleaned_container
    finally:
        await manager.shutdown()


async def test_startup_and_loop_cleanup_orphan_logs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, JOB_TTL_SECONDS="60")
    logs = tmp_path / "logs"
    logs.mkdir()
    old_log = logs / "job-old.log"
    old_log.write_text("old")
    old_mtime(old_log, 120)
    fresh_log = logs / "job-fresh.log"
    fresh_log.write_text("fresh")

    runner = FakeRunner()
    manager = JobManager(runner, settings)
    await manager.start()
    try:
        assert not old_log.exists()
        assert fresh_log.exists()
        assert runner.orphan_cleanup_calls == [60]
    finally:
        await manager.shutdown()


async def test_check_ready_failure_prevents_start(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    runner = FakeRunner()
    runner.ready_error = RuntimeError("container missing")
    manager = JobManager(runner, settings)
    with pytest.raises(RuntimeError, match="container missing"):
        await manager.start()


async def test_shutdown_cancels_running_jobs(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    job = await manager.start_job("sleep:30", "/workspace", 60)
    await manager.wait_for_job(job.job_id, 0.02)
    await manager.shutdown()
    assert job.status == "cancelled"


def test_sanitize_job_id_rejects_unsafe_values() -> None:
    assert sanitize_job_id("job-abc_123") == "job-abc_123"
    for bad in ["", "a/b", "..", "job id", "job\nid", "工作", "a" * 65]:
        with pytest.raises(ValueError):
            sanitize_job_id(bad)


def test_validate_cwd_normalizes_and_confines_to_workspace() -> None:
    assert validate_cwd(None) == "/workspace"
    assert validate_cwd("") == "/workspace"
    assert validate_cwd("/workspace/repo") == "/workspace/repo"
    assert validate_cwd("/workspace//repo/../other") == "/workspace/other"
    for bad in ["/etc", "/workspace2", "/workspace/../etc", "relative/path", "/workspace/a\x00b", "//workspace"]:
        with pytest.raises(ValueError):
            validate_cwd(bad)


async def test_cancelled_job_log_path_is_still_exposed(tmp_path: Path) -> None:
    manager, _ = await make_manager(tmp_path)
    try:
        job = await manager.start_job("sleep:30", "/workspace", 60)
        await manager.wait_for_job(job.job_id, 0.02)
        job = await manager.cancel(job.job_id)
        text = format_job(job)
        assert header_value(text, "log_path") == f"/tmp/mini-swe-logs/{job.job_id}.log"
        assert job.log_path_host.exists()
    finally:
        await manager.shutdown()
