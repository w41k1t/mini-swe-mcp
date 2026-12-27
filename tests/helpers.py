from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from mini_swe_mcp.config import Settings
from mini_swe_mcp.jobs import Job, JobResult

STATIC_TOKEN = "test-static-token-" + "x" * 40
CLIENT_ID = "test-client"
CLIENT_SECRET = "c" * 48
APPROVAL_PASSWORD = "approval-password-123"
REDIRECT_URI = "http://127.0.0.1:9999/callback"


def make_env(tmp_path: Path, **overrides: Any) -> dict[str, str]:
    env: dict[str, Any] = {
        "MINI_SWE_LOG_DIR": str(tmp_path / "logs"),
        "OAUTH_ISSUER_URL": "http://127.0.0.1:8765",
        "OAUTH_RESOURCE_URL": "http://127.0.0.1:8765/mcp",
        "OAUTH_STATIC_CLIENT_ID": CLIENT_ID,
        "OAUTH_STATIC_CLIENT_SECRET": CLIENT_SECRET,
        "OAUTH_STATIC_REDIRECT_URIS": REDIRECT_URI,
        "OAUTH_APPROVAL_PASSWORD": APPROVAL_PASSWORD,
        "OAUTH_STATE_PATH": str(tmp_path / "oauth-store.json"),
        "MCP_AUTH_TOKEN": STATIC_TOKEN,
        "MAX_CONCURRENT_JOBS": "4",
        "JOB_TTL_SECONDS": "3600",
        "JOB_CLEANUP_INTERVAL_SECONDS": "60",
        "OUTPUT_MAX_CHARS": "12000",
        "OUTPUT_HEAD_CHARS": "5000",
        "OUTPUT_TAIL_CHARS": "5000",
        "RUNNING_TAIL_CHARS": "2500",
        "LOG_CAP_BYTES": str(10 * 1024 * 1024),
    }
    env.update(overrides)
    return {key: str(value) for key, value in env.items() if value is not None}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings.from_env(make_env(tmp_path, **overrides))


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    return verifier, challenge


def parse_mcp_response(response: Any) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    if content_type.startswith("text/event-stream"):
        for line in response.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No SSE data found in response: {response.text!r}")
    return response.json()


def mcp_headers(token: str = STATIC_TOKEN) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def mcp_call(client: Any, request_id: int, method: str, params: dict[str, Any] | None = None, token: str = STATIC_TOKEN) -> Any:
    response = client.post(
        "/mcp",
        headers=mcp_headers(token),
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
    )
    return response, parse_mcp_response(response)


def tool_text(result: dict[str, Any]) -> str:
    return result["result"]["content"][0]["text"]


def header_value(text: str, key: str) -> str:
    header = text.split("\n---\n", 1)[0]
    for line in header.splitlines():
        if line.startswith(f"{key}: "):
            return line[len(key) + 2 :]
    raise AssertionError(f"Header {key!r} not found in {text!r}")


def body_text(text: str) -> str:
    return text.split("\n---\n", 1)[1]


def response_location_query(response: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(response.headers["location"]).query)


def oauth_authorize(
    client: Any,
    *,
    client_id: str = CLIENT_ID,
    redirect_uri: str = REDIRECT_URI,
    challenge: str,
    scope: str = "mcp",
    state: str = "state-123",
    resource: str = "http://127.0.0.1:8765/mcp",
    password: str = APPROVAL_PASSWORD,
    approve: bool = True,
) -> Any:
    response = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "scope": scope,
            "resource": resource,
        },
    )
    assert response.status_code == 302, response.text
    consent_url = response.headers["location"]
    request_id = parse_qs(urlsplit(consent_url).query)["request_id"][0]
    page = client.get("/oauth/consent", params={"request_id": request_id})
    assert page.status_code == 200
    return client.post(
        "/oauth/consent",
        data={
            "request_id": request_id,
            "password": password,
            "decision": "approve" if approve else "deny",
        },
    )


class FakeRunner:
    """In-memory runner used by unit tests; mirrors the DockerRunner job contract."""

    def __init__(self) -> None:
        self.ready = True
        self.ready_error: Exception | None = None
        self.started = 0
        self.cleaned_container: list[str] = []
        self.orphan_cleanup_calls: list[int] = []

    async def check_ready(self) -> None:
        if self.ready_error is not None:
            raise self.ready_error
        if not self.ready:
            raise RuntimeError("sandbox not ready")

    def _write_log(self, job: Job, text: str) -> None:
        path = Path(job.log_path_host)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)

    def _emit(self, job: Job, text: str) -> None:
        job.capture.feed(text)
        self._write_log(job, job.capture.render().text if not job.capture.truncated else text)

    async def _wait(self, job: Job, delay: float, cancel_event: Any) -> JobResult:
        import asyncio

        loop = asyncio.get_running_loop()
        start = loop.time()
        while True:
            if cancel_event.is_set():
                return JobResult(status="cancelled", exit_code=130)
            now = loop.time()
            if now - start >= job.timeout_seconds:
                return JobResult(status="timeout", exit_code=124)
            if now - start >= delay:
                return JobResult(status="completed", exit_code=0)
            deadline = min(start + delay, start + job.timeout_seconds)
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=max(0.001, deadline - now))
            except TimeoutError:
                pass

    async def run(self, job: Job, cancel_event: Any) -> JobResult:
        self.started += 1
        self._write_log(job, "")
        command = job.command
        if command.startswith("print:"):
            text = command[len("print:") :]
            self._emit(job, text)
            self._write_log(job, text)
            return JobResult(status="completed", exit_code=0)
        if command.startswith("fail:"):
            text = command[len("fail:") :]
            self._emit(job, text)
            self._write_log(job, text)
            return JobResult(status="failed", exit_code=7, error="simulated failure")
        if command.startswith("stream:"):
            _, count_raw, delay_raw = command.split(":", 2)
            count = int(count_raw)
            delay = float(delay_raw)
            text = "".join(chr(48 + (i % 10)) for i in range(count))
            self._emit(job, text)
            self._write_log(job, text)
            result = await self._wait(job, delay, cancel_event)
            if result.status == "completed":
                return JobResult(status="completed", exit_code=0)
            return result
        if command.startswith("sleep:"):
            delay = float(command[len("sleep:") :])
            return await self._wait(job, delay, cancel_event)
        if command.startswith("exit:"):
            code = int(command[len("exit:") :])
            return JobResult(status="completed", exit_code=code)
        text = f"ran: {command}\n"
        self._emit(job, text)
        self._write_log(job, text)
        return JobResult(status="completed", exit_code=0)

    async def cleanup_container_files(self, job_id: str) -> None:
        self.cleaned_container.append(job_id)

    async def cleanup_container_orphans(self, ttl_seconds: int) -> None:
        self.orphan_cleanup_calls.append(ttl_seconds)


def old_mtime(path: Path, age_seconds: float) -> None:
    timestamp = time.time() - age_seconds
    path.touch()
    os.utime(path, (timestamp, timestamp))
