from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from mini_swe_mcp.auth import LocalOAuthProvider, _hash_token
from mini_swe_mcp.docker_runner import DockerRunner
from mini_swe_mcp.jobs import Job, JobManager
from mini_swe_mcp.server import create_server_app
from mini_swe_mcp.truncation import StreamingOutputCapture
from tests.helpers import (
    APPROVAL_PASSWORD,
    CLIENT_ID,
    REDIRECT_URI,
    FakeRunner,
    make_settings,
    oauth_authorize,
    old_mtime,
    pkce_pair,
    response_location_query,
)

# ---------------------------------------------------------------------------
# OAuth security regressions: auth-code hashing, brute-force, Origin, DCR cap
# ---------------------------------------------------------------------------


def test_authorization_code_is_never_stored_in_plaintext(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = create_server_app(settings, runner=FakeRunner())
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)

    _, challenge = pkce_pair()
    response = oauth_authorize(client, challenge=challenge)
    assert response.status_code == 302
    code = response_location_query(response)["code"][0]

    # Inspect oauth-store.json BEFORE /token exchange
    raw_store = settings.oauth_state_path.read_text(encoding="utf-8")
    assert code not in raw_store
    stored = json.loads(raw_store)
    assert _hash_token(code) in stored["auth_codes"]
    assert "code" not in stored["auth_codes"][_hash_token(code)]


def test_consent_rejects_cross_origin_and_locks_out_brute_force(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider = LocalOAuthProvider(settings)
    provider.max_consent_failures_per_request = 3
    provider.global_consent_failure_limit = 5
    app = create_server_app(settings, runner=FakeRunner(), provider=provider)
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)

    _, challenge = pkce_pair()

    def start_auth() -> str:
        resp = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "scope": "mcp",
                "state": "s1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": "http://127.0.0.1:8765/mcp",
            },
        )
        assert resp.status_code == 302
        return parse_qs(urlsplit(resp.headers["location"]).query)["request_id"][0]

    req_id = start_auth()

    # Cross-origin POST is rejected with 403
    evil = client.post(
        "/oauth/consent",
        headers={"Origin": "https://evil.example"},
        data={"request_id": req_id, "decision": "approve", "password": APPROVAL_PASSWORD},
    )
    assert evil.status_code == 403

    # Per-request lockout after 3 wrong passwords
    for expected in (401, 401, 400):
        resp = client.post(
            "/oauth/consent",
            headers={"Origin": "http://127.0.0.1:8765"},
            data={"request_id": req_id, "decision": "approve", "password": "wrong-password"},
        )
        assert resp.status_code == expected

    # Global lockout across fresh request_ids
    req_id2 = start_auth()
    assert (
        client.post(
            "/oauth/consent",
            data={"request_id": req_id2, "decision": "approve", "password": "wrong-password"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/oauth/consent",
            data={"request_id": req_id2, "decision": "approve", "password": "wrong-password"},
        ).status_code
        == 429
    )


def test_dcr_enforces_max_client_cap(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        OAUTH_DCR_ENABLED="true",
        OAUTH_DCR_ALLOWED_REDIRECT_HOSTS="oauth-redirect.googleusercontent.com",
    )
    provider = LocalOAuthProvider(settings)
    provider.max_dcr_clients = 2
    app = create_server_app(settings, runner=FakeRunner(), provider=provider)
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)

    body = {
        "client_name": "test-dcr",
        "redirect_uris": ["https://oauth-redirect.googleusercontent.com/r/abc"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "mcp",
    }
    assert client.post("/register", json=body).status_code == 201
    assert client.post("/register", json=body).status_code == 201
    third = client.post("/register", json=body)
    assert third.status_code == 400


def test_portless_loopback_host_is_allowed_with_public_issuer(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        OAUTH_ISSUER_URL="https://mcp.example.com",
        OAUTH_RESOURCE_URL="https://mcp.example.com/mcp",
    )
    app = create_server_app(settings, runner=FakeRunner())
    client = TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)
    resp = client.get("/healthz", headers={"Host": "localhost"})
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# Orphan cleanup never deletes active running job logs
# ---------------------------------------------------------------------------


async def test_orphan_cleanup_preserves_live_running_job_log(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, JOB_TTL_SECONDS="10")
    runner = FakeRunner()
    manager = JobManager(runner, settings)
    await manager.start()
    try:
        job = await manager.start_job("sleep:30", "/workspace", 60)
        await manager.wait_for_job(job.job_id, 0.05)
        assert job.status == "running"
        assert job.log_path_host.exists()

        # Age the running job's log past TTL and run orphan cleanup
        old_mtime(job.log_path_host, 120)
        await manager._cleanup_orphan_files()
        assert job.log_path_host.exists()
    finally:
        await manager.shutdown()


# ---------------------------------------------------------------------------
# DockerRunner mocked subprocess tests: pump failure, UTF-8, concurrent kills
# ---------------------------------------------------------------------------


class _FakeStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)

    async def read(self, _n: int = 65536) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _FakeProc:
    def __init__(self, chunks: list[bytes], *, hang: bool = False, rc: int = 0) -> None:
        self.stdout = _FakeStream(chunks)
        self._hang = hang
        self._done = asyncio.Event()
        self.returncode: int | None = None
        self._rc = rc
        self.killed = False

    async def wait(self) -> int:
        if self._hang:
            await self._done.wait()
        self.returncode = self._rc
        return self._rc

    def kill(self) -> None:
        self.killed = True
        self._rc = -9
        self._done.set()


def _make_job(tmp_path: Path, job_id: str = "job-test1", timeout: int = 30) -> Job:
    return Job(
        job_id=job_id,
        command="echo hi",
        cwd="/workspace",
        timeout_seconds=timeout,
        log_path_host=tmp_path / f"{job_id}.log",
        log_path_container=f"/tmp/mini-swe-logs/{job_id}.log",
        pgid_path_container=f"/tmp/mini-swe-pids/{job_id}.pgid",
        capture=StreamingOutputCapture(),
    )


async def test_docker_runner_pump_error_fails_immediately_without_timeout_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path)
    runner = DockerRunner(settings)
    proc = _FakeProc([b"chunk1", b"chunk2"], hang=True)

    async def fake_exec(*_a: object, **_kw: object) -> _FakeProc:
        return proc

    async def fake_term(_job_id: str) -> None:
        proc.kill()

    async def failing_pump(*_a: object, **_kw: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(runner, "_terminate_job", fake_term)
    monkeypatch.setattr(runner, "_pump", failing_pump)

    t0 = time.monotonic()
    result = await runner.run(_make_job(tmp_path, timeout=30), asyncio.Event())
    elapsed = time.monotonic() - t0
    assert result.status == "failed"
    assert "No space left on device" in (result.error or "")
    assert elapsed < 2.0


async def test_docker_runner_decodes_split_multibyte_utf8(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path)
    runner = DockerRunner(settings)
    raw = "你好世界🚀\n".encode("utf-8")
    # Split mid-character
    proc = _FakeProc([raw[:2], raw[2:7], raw[7:]])

    async def fake_exec(*_a: object, **_kw: object) -> _FakeProc:
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    job = _make_job(tmp_path)
    result = await runner.run(job, asyncio.Event())
    assert result.status == "completed"
    assert result.exit_code == 0
    assert job.capture.render().text == "你好世界🚀\n"


async def test_docker_runner_terminates_distinct_jobs_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = make_settings(tmp_path)
    runner = DockerRunner(settings)
    active = 0
    peak_active = 0

    async def fake_read_pgid(_path: str) -> int | None:
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        await asyncio.sleep(0.08)
        active -= 1
        return 42

    async def noop(*_a: object, **_kw: object) -> int:
        return 0

    async def not_alive(*_a: object, **_kw: object) -> bool:
        return False

    async def fake_ctrl(*_a: object, **_kw: object) -> tuple[int, str, str]:
        return 0, "", ""

    monkeypatch.setattr(runner, "_read_pgid", fake_read_pgid)
    monkeypatch.setattr(runner, "_signal_pgid", noop)
    monkeypatch.setattr(runner, "_pgid_alive", not_alive)
    monkeypatch.setattr(runner, "_env_scan", noop)
    monkeypatch.setattr(runner, "_run_control", fake_ctrl)

    await asyncio.gather(runner._terminate_job("job-a"), runner._terminate_job("job-b"))
    assert peak_active == 2


# ---------------------------------------------------------------------------
# Real-pipe stdio JSON-RPC framing test (zero stdout log pollution)
# ---------------------------------------------------------------------------


async def test_real_stdio_pipe_jsonrpc_framing_and_clean_stdout(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    script = f"""
import asyncio, logging, sys
from pathlib import Path
from mini_swe_mcp.config import Settings
from mini_swe_mcp.jobs import Job, JobResult
from mini_swe_mcp.server import run_stdio_server

class DummyRunner:
    async def check_ready(self): pass
    async def run(self, job, cancel_event):
        job.log_path_host.write_text("hi-from-pipe\\n", encoding="utf-8")
        job.capture.feed("hi-from-pipe\\n")
        return JobResult(status="completed", exit_code=0)
    async def cleanup_container_files(self, job_id): pass
    async def cleanup_container_orphans(self, ttl_seconds): pass

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
settings = Settings.for_stdio(workspace=Path({str(ws)!r}), log_dir=Path({str(tmp_path / "logs")!r}), sandbox_auto_start=False)
run_stdio_server(settings, runner=DummyRunner())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    async def send(msg: dict[str, object]) -> None:
        proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        await proc.stdin.drain()

    async def recv() -> dict[str, object]:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
        assert line, "stdio server closed stdout unexpectedly"
        return json.loads(line.decode("utf-8"))

    await send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        }
    )
    init_resp = await recv()
    assert init_resp["id"] == 1
    assert "result" in init_resp

    await send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    await send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    tools_resp = await recv()
    tool_names = [t["name"] for t in tools_resp["result"]["tools"]]  # type: ignore[index]
    assert tool_names == ["bash", "job_manage"]

    await send(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "bash", "arguments": {"command": "echo hi"}},
        }
    )
    call_resp = await recv()
    text = call_resp["result"]["content"][0]["text"]  # type: ignore[index]
    assert "status: completed" in text
    assert "hi-from-pipe" in text

    proc.stdin.close()
    await asyncio.wait_for(proc.wait(), timeout=10.0)
    assert proc.returncode == 0
