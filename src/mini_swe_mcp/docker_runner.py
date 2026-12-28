from __future__ import annotations

import asyncio
import codecs
import logging
import uuid
from pathlib import Path

from .config import Settings
from .jobs import CONTAINER_LOG_DIR, CONTAINER_PID_DIR, Job, JobResult
from .truncation import CappedLogWriter, StreamingOutputCapture

logger = logging.getLogger(__name__)

FIXED_EXEC_ENV = {
    "TERM": "dumb",
    "NO_COLOR": "1",
    "CI": "1",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
}

# $1 = pgid file, $2 = command. setsid makes the inner bash a session/process-group
# leader; it writes $$ (== PGID) synchronously before exec'ing the command.
LAUNCH_SCRIPT = r"""set -u
pgid_file=$1
command=$2
mkdir -p /tmp/mini-swe-pids || exit 125
exec setsid --wait /bin/bash -c '
pgid_file=$1
command=$2
echo "$$" > "$pgid_file" || exit 125
exec /bin/bash -c "$command"
' mini-swe-session "$pgid_file" "$command"
"""

# Scans /proc for processes carrying the exact MINI_SWE_JOB_ID env tag.
# Captures /proc/<pid>/stat starttime and re-checks tag + starttime before signaling
# to narrow the PID-reuse window. Usage: script <job_id> <count|term|kill>
ENV_SCAN_SCRIPT = r"""
import os
import signal
import sys

job_id = sys.argv[1]
action = sys.argv[2].lower()
tag = ("MINI_SWE_JOB_ID=" + job_id).encode()
me = os.getpid()

def starttime(pid):
    with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read()
    return data.rsplit(b")", 1)[1].split()[19]

def has_tag(pid):
    with open(f"/proc/{pid}/environ", "rb") as f:
        env = f.read()
    return tag in env.split(b"\0")

def scan():
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in (1, me):
            continue
        try:
            st = starttime(pid)
            if not has_tag(pid):
                continue
            if starttime(pid) != st or not has_tag(pid):
                continue
            found.append((pid, st))
        except (OSError, ValueError, IndexError):
            continue
    return found

found = scan()
if action == "count":
    print(len(found))
    sys.exit(0)

sig = getattr(signal, "SIG" + action.upper())
killed = 0
for pid, st in found:
    try:
        if starttime(pid) != st or not has_tag(pid):
            continue
        os.kill(pid, sig)
        killed += 1
    except (OSError, ValueError, IndexError):
        continue
print(killed)
"""


class DockerRunner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.container = settings.container_name
        self.docker_bin = settings.docker_bin
        self._kill_locks: dict[str, asyncio.Lock] = {}

    async def _run_control(self, args: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self.docker_bin,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            raise
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    async def check_ready(self) -> None:
        try:
            rc, out, err = await self._run_control(
                ["inspect", "-f", "{{.State.Running}}", self.container], timeout=10.0
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"Docker binary not found: {self.docker_bin}") from exc
        if rc != 0 or out.strip().lower() != "true":
            detail = (err or out).strip()
            raise RuntimeError(
                f"Sandbox container {self.container!r} is not running (start it with docker compose first): {detail}"
            )

        # The server and container must agree on the log directory, and the container
        # must be able to read host-written 0600 logs (UID/GID alignment). A probe file
        # catches mount/permission misconfiguration before any tool call fails.
        self.settings.log_dir_host.mkdir(parents=True, exist_ok=True, mode=0o700)
        probe_name = f".probe-{uuid.uuid4().hex}"
        token = uuid.uuid4().hex
        probe_host = self.settings.log_dir_host / probe_name
        probe_path = Path(probe_host)
        try:
            probe_path.write_text(token, encoding="utf-8")
            probe_path.chmod(0o600)
            rc, out, err = await self._run_control(
                ["exec", self.container, "cat", f"{CONTAINER_LOG_DIR}/{probe_name}"], timeout=10.0
            )
        finally:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError:
                pass
        if rc != 0 or out != token:
            detail = (err or out).strip()
            raise RuntimeError(
                f"Container {self.container!r} cannot read the host log directory "
                f"{self.settings.log_dir_host} at {CONTAINER_LOG_DIR} (check mount and UID/GID): {detail}"
            )

    def _exec_args(self, job: Job) -> list[str]:
        args = ["exec", "--workdir", job.cwd]
        for key, value in FIXED_EXEC_ENV.items():
            args.extend(["--env", f"{key}={value}"])
        args.extend(["--env", f"MINI_SWE_JOB_ID={job.job_id}"])
        args.extend(
            [
                self.container,
                "/bin/bash",
                "-c",
                LAUNCH_SCRIPT,
                "mini-swe-launch",
                job.pgid_path_container,
                job.command,
            ]
        )
        return args

    async def _pump(
        self,
        stream: asyncio.StreamReader,
        capture: StreamingOutputCapture,
        writer: CappedLogWriter,
        job: Job,
    ) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            if writer.capped:
                job.log_capped = True
            capture.feed(decoder.decode(chunk))
        tail = decoder.decode(b"", final=True)
        if tail:
            capture.feed(tail)

    async def run(self, job: Job, cancel_event: asyncio.Event) -> JobResult:
        writer: CappedLogWriter | None = None
        proc: asyncio.subprocess.Process | None = None
        pump_task: asyncio.Task[None] | None = None
        process_wait: asyncio.Task[int] | None = None
        cancel_wait: asyncio.Task[bool] | None = None
        terminated = False
        try:
            writer = CappedLogWriter(job.log_path_host, self.settings.log_cap_bytes)
            if cancel_event.is_set():
                return JobResult(status="cancelled", exit_code=130, log_capped=False)

            argv = [self.docker_bin, *self._exec_args(job)]
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert proc.stdout is not None
            pump_task = asyncio.create_task(self._pump(proc.stdout, job.capture, writer, job))
            process_wait = asyncio.create_task(proc.wait())
            cancel_wait = asyncio.create_task(cancel_event.wait())
            loop = asyncio.get_running_loop()
            deadline = loop.time() + job.timeout_seconds
            reason: str | None = None

            while True:
                if cancel_event.is_set():
                    reason = "cancelled"
                    break
                now = loop.time()
                if now >= deadline:
                    reason = "timeout"
                    break
                if pump_task.done() and pump_task.exception() is not None:
                    raise pump_task.exception()  # type: ignore[misc]
                if process_wait.done() and pump_task.done():
                    reason = "completed"
                    break
                wait_set: set[asyncio.Task[object]] = {cancel_wait}
                if not process_wait.done():
                    wait_set.add(process_wait)
                if not pump_task.done():
                    wait_set.add(pump_task)
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=max(0.0, deadline - now),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if cancel_wait in done:
                    reason = "cancelled"
                    break
                if pump_task in done and pump_task.exception() is not None:
                    raise pump_task.exception()  # type: ignore[misc]
                if not done:
                    reason = "timeout"
                    break

            if reason in {"cancelled", "timeout"}:
                terminated = True
                await self._terminate_job(job.job_id)
                try:
                    await asyncio.wait_for(asyncio.shield(process_wait), timeout=5.0)
                except TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except TimeoutError:
                        pass
                if not pump_task.done():
                    try:
                        await asyncio.wait_for(pump_task, timeout=3.0)
                    except TimeoutError:
                        pump_task.cancel()
                exit_code = 124 if reason == "timeout" else 130
                return JobResult(
                    status=reason,  # type: ignore[arg-type]
                    exit_code=exit_code,
                    log_capped=writer.capped,
                )

            await pump_task
            rc = proc.returncode
            if rc is None:
                rc = await proc.wait()
            return JobResult(status="completed", exit_code=rc, log_capped=writer.capped)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                try:
                    await self._terminate_job(job.job_id)
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to terminate job %s during cancellation", job.job_id)
            raise
        except FileNotFoundError as exc:
            message = f"Failed to start docker: {exc}"
            job.capture.feed(message)
            return JobResult(status="failed", exit_code=127, log_capped=writer.capped if writer else False, error=message)
        except Exception as exc:  # noqa: BLE001 - convert infrastructure failures into a failed job
            if not terminated and proc is not None and proc.returncode is None:
                try:
                    await self._terminate_job(job.job_id)
                except Exception:  # noqa: BLE001
                    logger.exception("Failed to terminate job %s after runner error", job.job_id)
            logger.exception("Docker runner failed for job %s", job.job_id)
            message = f"{type(exc).__name__}: {exc}"
            if not job.capture.total_chars:
                job.capture.feed(message)
            return JobResult(status="failed", exit_code=1, log_capped=writer.capped if writer else False, error=message)
        finally:
            for task in (cancel_wait, process_wait):
                if task is not None and not task.done():
                    task.cancel()
            if cancel_wait is not None:
                await asyncio.gather(cancel_wait, return_exceptions=True)
            if process_wait is not None and not process_wait.cancelled():
                await asyncio.gather(process_wait, return_exceptions=True)
            if pump_task is not None:
                if not pump_task.done():
                    pump_task.cancel()
                await asyncio.gather(pump_task, return_exceptions=True)
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
            if writer is not None:
                writer.close()
                job.log_capped = writer.capped

    async def _read_pgid(self, pgid_path: str) -> int | None:
        try:
            rc, out, _ = await self._run_control(["exec", self.container, "cat", pgid_path], timeout=3.0)
        except Exception:  # noqa: BLE001
            return None
        if rc != 0:
            return None
        raw = out.strip()
        if not raw.isdigit():
            return None
        pgid = int(raw)
        return pgid if pgid > 1 else None

    async def _signal_pgid(self, pgid: int, sig: str) -> None:
        script = 'kill -s "$1" -- "-$2" 2>/dev/null || true'
        try:
            await self._run_control(
                ["exec", self.container, "/bin/bash", "-c", script, "_", sig, str(pgid)], timeout=5.0
            )
        except Exception:  # noqa: BLE001
            logger.warning("Failed to signal pgid %s with %s", pgid, sig, exc_info=True)

    async def _pgid_alive(self, pgid: int) -> bool:
        script = 'kill -0 -- "-$1" 2>/dev/null'
        try:
            rc, _, _ = await self._run_control(
                ["exec", self.container, "/bin/bash", "-c", script, "_", str(pgid)], timeout=5.0
            )
        except Exception:  # noqa: BLE001
            return False
        return rc == 0

    async def _env_scan(self, job_id: str, action: str) -> int:
        try:
            rc, out, _ = await self._run_control(
                ["exec", self.container, "python3", "-c", ENV_SCAN_SCRIPT, job_id, action], timeout=5.0
            )
        except Exception:  # noqa: BLE001
            logger.warning("Failed to scan env-tagged processes for %s (%s)", job_id, action, exc_info=True)
            return 0
        if rc != 0:
            return 0
        try:
            return int(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return 0

    async def _terminate_job(self, job_id: str) -> None:
        pgid_path = f"{CONTAINER_PID_DIR}/{job_id}.pgid"
        lock = self._kill_locks.setdefault(job_id, asyncio.Lock())
        try:
            async with lock:
                pgid = await self._read_pgid(pgid_path)
                if pgid is None:
                    # The wrapper may still be starting; wait briefly for the pgid file.
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + 2.0
                    while pgid is None and loop.time() < deadline:
                        await asyncio.sleep(0.05)
                        pgid = await self._read_pgid(pgid_path)

                if pgid is not None:
                    await self._signal_pgid(pgid, "TERM")
                await self._env_scan(job_id, "term")

                alive = False
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 3.0
                while True:
                    group_alive = pgid is not None and await self._pgid_alive(pgid)
                    env_alive = False if group_alive else (await self._env_scan(job_id, "count")) > 0
                    alive = group_alive or env_alive
                    if not alive or loop.time() >= deadline:
                        break
                    await asyncio.sleep(0.15)

                if alive:
                    if pgid is not None:
                        await self._signal_pgid(pgid, "KILL")
                    await self._env_scan(job_id, "kill")
                    # Give SIGKILL a brief moment to take effect before returning.
                    finish = loop.time() + 1.0
                    while loop.time() < finish:
                        if pgid is not None and await self._pgid_alive(pgid):
                            await asyncio.sleep(0.05)
                            continue
                        if (await self._env_scan(job_id, "count")) > 0:
                            await asyncio.sleep(0.05)
                            continue
                        break
                else:
                    # Always perform a post-group cleanup sweep to catch detached env-tagged
                    # processes that may ignore TERM; this is a no-op if none remain.
                    await self._env_scan(job_id, "kill")

                try:
                    await self._run_control(["exec", self.container, "rm", "-f", pgid_path], timeout=5.0)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if not lock.locked():
                self._kill_locks.pop(job_id, None)

    async def cleanup_container_files(self, job_id: str) -> None:
        script = 'rm -f -- "$1" 2>/dev/null; rm -f -- "$2" 2>/dev/null; true'
        try:
            await self._run_control(
                [
                    "exec",
                    self.container,
                    "/bin/bash",
                    "-c",
                    script,
                    "_",
                    f"{CONTAINER_PID_DIR}/{job_id}.pgid",
                    f"{CONTAINER_LOG_DIR}/{job_id}.log",
                ],
                timeout=5.0,
            )
        except Exception:  # noqa: BLE001
            logger.debug("Container cleanup failed for %s", job_id, exc_info=True)

    async def cleanup_container_orphans(self, ttl_seconds: int) -> None:
        # Never prune .pgid files younger than the max bash timeout (900s) + 60s buffer,
        # so live running jobs are safe even when JOB_TTL_SECONDS is small.
        safe_age_seconds = max(ttl_seconds, 960)
        minutes = max(1, safe_age_seconds // 60)
        script = (
            'find /tmp/mini-swe-pids -maxdepth 1 -type f -name "*.pgid" '
            f'-mmin +{minutes} -delete 2>/dev/null || true'
        )
        try:
            await self._run_control(
                ["exec", self.container, "/bin/bash", "-c", script], timeout=5.0
            )
        except Exception:  # noqa: BLE001
            logger.debug("Container orphan cleanup failed", exc_info=True)
