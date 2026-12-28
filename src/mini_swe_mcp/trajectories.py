from __future__ import annotations

import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._version import __version__
from .prompts import SERVER_INSTRUCTIONS

if TYPE_CHECKING:
    from .jobs import Job

logger = logging.getLogger(__name__)


class TrajectoryRecorder:
    """Append-only JSONL recorder for sandbox command executions (mode 0600).

    Records bounded job metadata and rendered outputs for auditing, debugging,
    and exporting mini-swe-agent-compatible `.traj.json` trajectories.
    """

    def __init__(self, directory: Path, session_id: str | None = None) -> None:
        self.directory = Path(directory).expanduser().resolve()
        self.session_id = session_id or f"session-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
        self.path = self.directory / f"{self.session_id}.jsonl"

    def record_job(self, job: Job) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            rendered = job.capture.render(job.log_path_container)
            event = {
                "schema_version": 1,
                "timestamp": time.time(),
                "iso_time": datetime.now(timezone.utc).isoformat(),
                "session_id": self.session_id,
                "job_id": job.job_id,
                "tool": "bash",
                "cwd": job.cwd,
                "command": job.command,
                "status": job.status,
                "exit_code": job.exit_code,
                "elapsed_seconds": round(job.elapsed_seconds(), 3),
                "truncated": rendered.truncated,
                "omitted_chars": rendered.omitted_chars,
                "log_capped": job.log_capped,
                "log_path": job.log_path_container,
                "error": job.error,
                "output": rendered.text,
            }
            line = json.dumps(event, ensure_ascii=False) + "\n"
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            handle = None
            try:
                os.fchmod(fd, 0o600)
                handle = os.fdopen(fd, "a", encoding="utf-8")
            except Exception:
                if handle is None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
            with handle:
                handle.write(line)
                handle.flush()
        except Exception:  # noqa: BLE001 - trajectory recording must never break job execution
            logger.exception("Failed to record trajectory event for job %s", job.job_id)


def export_mini_swe_trajectory(jsonl_path: Path | str, output_path: Path | str | None = None) -> dict[str, Any]:
    """Convert a JSONL session audit log into a mini-swe-agent-style linear trajectory."""
    source = Path(jsonl_path).expanduser().resolve()
    events: list[dict[str, Any]] = []
    with source.open("r", encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON on line {line_no} of {source}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"Expected JSON object on line {line_no} of {source}")
            events.append(parsed)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SERVER_INSTRUCTIONS.strip()},
    ]
    for event in events:
        cwd = event.get("cwd") or "/workspace"
        command = event.get("command") or ""
        assistant_block = f"```bash\n# cwd: {cwd}\n{command}\n```"
        messages.append(
            {
                "role": "assistant",
                "content": assistant_block,
                "extra": {
                    "job_id": event.get("job_id"),
                    "cwd": cwd,
                    "timestamp": event.get("timestamp"),
                },
            }
        )
        exit_code = event.get("exit_code")
        status = event.get("status", "completed")
        output = event.get("output", "")
        observation = f"<returncode>{exit_code}</returncode>\n<status>{status}</status>\n<output>\n{output}\n</output>"
        messages.append(
            {
                "role": "user",
                "content": observation,
                "extra": {
                    "job_id": event.get("job_id"),
                    "elapsed_seconds": event.get("elapsed_seconds"),
                    "truncated": event.get("truncated", False),
                    "log_capped": event.get("log_capped", False),
                },
            }
        )

    trajectory: dict[str, Any] = {
        "trajectory_format": "mini-swe-mcp-v1",
        "info": {
            "mini_swe_mcp_version": __version__,
            "source_jsonl": str(source),
            "session_id": events[0].get("session_id") if events else source.stem,
            "total_steps": len(events),
            "exported_at": datetime.now(timezone.utc).isoformat(),
        },
        "messages": messages,
    }

    if output_path is not None:
        dest = Path(output_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(trajectory, indent=2, ensure_ascii=False) + "\n"
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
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
            handle.write(payload)
            handle.flush()

    return trajectory
