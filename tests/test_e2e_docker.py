from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator

import httpx
import pytest
from dotenv import load_dotenv
from mcp.client.session import ClientSession
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from starlette.testclient import TestClient

from mini_swe_mcp.config import Settings
from mini_swe_mcp.server import create_server_app
from tests.helpers import (
    APPROVAL_PASSWORD,
    CLIENT_ID,
    CLIENT_SECRET,
    REDIRECT_URI,
    STATIC_TOKEN,
    body_text,
    header_value,
    make_env,
    mcp_call,
    tool_text,
)

pytestmark = pytest.mark.e2e

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_env_defaults() -> None:
    load_dotenv(PROJECT_ROOT / ".env", override=False)


def _container_name() -> str:
    _load_env_defaults()
    return os.environ.get("CONTAINER_NAME") or "mini-swe-mcp-sandbox"


def _log_dir() -> Path:
    _load_env_defaults()
    raw = os.environ.get("MINI_SWE_LOG_DIR") or "./data/logs"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (PROJECT_ROOT / path).resolve()
    return path


def _workspace_host() -> Path:
    _load_env_defaults()
    raw = os.environ.get("WORKSPACE_HOST_PATH")
    return (Path(raw).expanduser() if raw else (Path.home() / "mcp-workspace")).resolve()


def _workspace_container() -> str:
    return "/workspace"


def _docker_running(container: str) -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0 and result.stdout.strip().lower() == "true"


@pytest.fixture(scope="session", autouse=True)
def require_sandbox_container() -> None:
    if not _docker_running(_container_name()):
        pytest.skip(
            f"Docker sandbox container {_container_name()!r} is not running; "
            "start it with docker compose (or docker run) before running e2e tests"
        )


def _e2e_settings(tmp_path: Path, **overrides: object) -> Settings:
    env = make_env(
        tmp_path,
        MINI_SWE_LOG_DIR=str(_log_dir()),
        CONTAINER_NAME=_container_name(),
        **overrides,
    )
    return Settings.from_env(env)


def _test_client(app: object) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)


class _Counter:
    def __init__(self) -> None:
        self.value = 0

    def next(self) -> int:
        self.value += 1
        return self.value


def _tool_call(client: TestClient, name: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    counter = getattr(client, "_e2e_counter", None)
    if counter is None:
        counter = _Counter()
        setattr(client, "_e2e_counter", counter)
    response, payload = mcp_call(client, counter.next(), "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    assert "result" in payload, payload
    assert not payload["result"].get("isError"), payload
    return tool_text(payload), payload


def _bash(client: TestClient, command: str, **arguments: Any) -> str:
    return _tool_call(client, "bash", {"command": command, **arguments})[0]


def _job(client: TestClient, **arguments: Any) -> str:
    return _tool_call(client, "job_manage", arguments)[0]


def _workspace_repo(prefix: str = "e2e") -> tuple[Path, str]:
    workspace = _workspace_host()
    workspace.mkdir(parents=True, exist_ok=True)
    name = f"{prefix}-{uuid.uuid4().hex[:10]}"
    host_path = workspace / name
    host_path.mkdir(mode=0o755)
    return host_path, f"{_workspace_container()}/{name}"


@contextmanager
def _git_repo() -> Iterator[tuple[Path, str]]:
    host_path, container_path = _workspace_repo("workflow")
    try:
        subprocess.run(["git", "init", "-q"], cwd=host_path, check=True)
        subprocess.run(["git", "config", "user.email", "e2e@example.invalid"], cwd=host_path, check=True)
        subprocess.run(["git", "config", "user.name", "E2E Test"], cwd=host_path, check=True)
        (host_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (host_path / "check.py").write_text(
            'from calc import add\n\nassert add(2, 3) == 5, f"got {add(2, 3)}"\nprint("ok")\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "calc.py", "check.py"], cwd=host_path, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "initial buggy calculator"], cwd=host_path, check=True)
        yield host_path, container_path
    finally:
        shutil.rmtree(host_path, ignore_errors=True)


# ---------------------------------------------------------------------------
# Phase 1: container hardening
# ---------------------------------------------------------------------------


def test_e2e_container_hardening_and_toolchain() -> None:
    container = _container_name()
    info = json.loads(
        subprocess.check_output(["docker", "inspect", container], text=True)
    )[0]
    host_config = info["HostConfig"]
    config = info["Config"]

    assert host_config["NetworkMode"] == "none"
    assert "ALL" in host_config["CapDrop"]
    assert "no-new-privileges:true" in host_config["SecurityOpt"]
    assert host_config["Memory"] == 4 * 1024**3
    assert host_config["NanoCpus"] == 2_000_000_000
    assert host_config["PidsLimit"] == 256
    assert host_config["ReadonlyRootfs"] is True
    assert host_config["Init"] is True
    assert "size=256m" in host_config["Tmpfs"]["/tmp"]

    user = config["User"]
    assert user not in {"", "0", "root", "0:0"}
    assert user.split(":")[0] == str(os.getuid())
    assert user.split(":")[1] == str(os.getgid())

    mounts = {mount["Destination"]: mount for mount in info["Mounts"]}
    assert set(mounts) == {"/workspace", "/tmp/mini-swe-logs"}
    assert Path(mounts["/workspace"]["Source"]).resolve() == _workspace_host()
    assert mounts["/workspace"]["RW"] is True
    assert mounts["/tmp/mini-swe-logs"]["Source"] == str(_log_dir())
    assert mounts["/tmp/mini-swe-logs"]["RW"] is False
    assert "/var/run/docker.sock" not in mounts

    script = (
        "id -u; id -g; "
        "command -v rg; command -v fd; command -v jq; command -v curl; "
        "command -v python3; command -v git; command -v setsid; "
        "git config --global --get-all safe.directory"
    )
    result = subprocess.run(
        ["docker", "exec", container, "/bin/bash", "-c", script],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.strip().splitlines()
    assert lines[0] == str(os.getuid())
    assert lines[1] == str(os.getgid())
    for path in lines[2:9]:
        assert path.startswith("/")
    assert lines[-1] == "*"


# ---------------------------------------------------------------------------
# DoD: stateless, isolation, ownership
# ---------------------------------------------------------------------------


def test_e2e_stateless_isolation_and_file_ownership(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path)
    app = create_server_app(settings)
    repo_host, repo_container = _workspace_repo("isolation")
    try:
        with _test_client(app) as client:
            first = _bash(client, "cd /tmp && export FOO=1 && pwd")
            assert header_value(first, "status") == "completed"
            assert header_value(first, "exit_code") == "0"
            assert body_text(first) == "/tmp\n"

            second = _bash(client, 'pwd; echo "FOO=${FOO:-}"')
            assert header_value(second, "status") == "completed"
            assert body_text(second) == "/workspace\nFOO=\n"

            cwd_call = _bash(client, "pwd", cwd=repo_container)
            assert body_text(cwd_call) == repo_container + "\n"

            invalid_cwd = _bash(client, "pwd", cwd="/etc")
            assert header_value(invalid_cwd, "status") == "error"
            assert header_value(invalid_cwd, "reason") == "invalid_cwd"

            created = _bash(client, "echo owned-by-container > owner.txt", cwd=repo_container)
            assert header_value(created, "exit_code") == "0"
            host_file = repo_host / "owner.txt"
            assert host_file.exists()
            assert host_file.stat().st_uid == os.getuid()
            assert host_file.stat().st_gid == os.getgid()
            assert host_file.stat().st_mode & 0o777 != 0

            host_home = str(Path.home())
            checks = _bash(
                client,
                "id -u; "
                f"test ! -e {shlex.quote(host_home)} && echo no-host-home; "
                "test ! -e /home/dev/.ssh && echo no-ssh; "
                "test ! -e /var/run/docker.sock && echo no-docker-sock; "
                "test -r /etc/shadow && echo shadow-readable || echo shadow-unreadable; "
                "echo probe > /tmp/ok && echo tmp-writable; "
                "echo probe > /tmp/mini-swe-logs/escape 2>/dev/null && echo bad-log-rw || echo log-readonly",
            )
            body = body_text(checks)
            assert body.splitlines()[0] == str(os.getuid())
            assert body.splitlines()[0] != "0"
            assert "no-host-home" in body
            assert "no-ssh" in body
            assert "no-docker-sock" in body
            assert "shadow-unreadable" in body
            assert "tmp-writable" in body
            assert "log-readonly" in body
    finally:
        shutil.rmtree(repo_host, ignore_errors=True)


# ---------------------------------------------------------------------------
# DoD: output truncation, full log, read-only mount, log cap
# ---------------------------------------------------------------------------


def test_e2e_truncation_50k_and_read_log_slices(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path)
    app = create_server_app(settings)
    with _test_client(app) as client:
        command = (
            "python3 - <<'PY'\n"
            "import sys\n"
            "lines = ['A' * 99] * 50 + ['M' * 99] * 400 + ['Z' * 99] * 50\n"
            "sys.stdout.write('\\n'.join(lines) + '\\n')\n"
            "PY"
        )
        text = _bash(client, command)
        assert header_value(text, "status") == "completed"
        assert header_value(text, "exit_code") == "0"
        assert header_value(text, "truncated") == "true"
        assert header_value(text, "omitted_chars") == "40000"
        assert header_value(text, "log_capped") == "false"
        log_path = header_value(text, "log_path")
        assert log_path.startswith("/tmp/mini-swe-logs/")
        body = body_text(text)
        assert body.startswith("A" * 99 + "\n")
        assert body.endswith("Z" * 99 + "\n")
        assert "omitted 40000 of 50000 characters" in body
        assert "M" * 99 not in body

        host_log = _log_dir() / Path(log_path).name
        assert host_log.exists()
        assert host_log.stat().st_size == 50000

        slice_text = _bash(client, f"nl -ba {log_path} | sed -n '200,202p'")
        assert header_value(slice_text, "exit_code") == "0"
        slice_body = body_text(slice_text)
        assert "200" in slice_body
        assert "M" * 99 in slice_body
        assert "A" * 99 not in slice_body
        assert "Z" * 99 not in slice_body

        tamper = _bash(client, f"echo tamper >> {log_path}")
        assert header_value(tamper, "exit_code") != "0"
        assert "Read-only" in body_text(tamper) or "read-only" in body_text(tamper)


def test_e2e_log_cap_marks_capped_and_stops_writing(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path, LOG_CAP_BYTES="4096")
    app = create_server_app(settings)
    with _test_client(app) as client:
        text = _bash(client, "python3 -c 'import sys; sys.stdout.write(\"y\" * 10000)'")
        assert header_value(text, "status") == "completed"
        assert header_value(text, "exit_code") == "0"
        assert header_value(text, "log_capped") == "true"
        host_log = _log_dir() / Path(header_value(text, "log_path")).name
        assert host_log.stat().st_size == 4096


# ---------------------------------------------------------------------------
# DoD: background job, true cancel, timeout
# ---------------------------------------------------------------------------


def test_e2e_running_cancel_kills_process_group_and_detached_tagged_child(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path)
    container = _container_name()
    app = create_server_app(settings)
    with _test_client(app) as client:
        text = _bash(client, "setsid sleep 47 & sleep 60", wait_seconds=1, timeout_seconds=60)
        assert header_value(text, "status") == "running"
        job_id = header_value(text, "job_id")
        assert header_value(text, "log_path") == f"/tmp/mini-swe-logs/{job_id}.log"

        before = subprocess.run(
            ["docker", "exec", container, "ps", "-eo", "pid,pgid,args"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "sleep 60" in before
        assert "sleep 47" in before

        status_text = _job(client, action="status", job_id=job_id, wait_seconds=0)
        assert header_value(status_text, "status") == "running"

        cancelled = _job(client, action="cancel", job_id=job_id)
        assert header_value(cancelled, "status") == "cancelled"
        assert header_value(cancelled, "exit_code") == "130"

        after = subprocess.run(
            ["docker", "exec", container, "ps", "-eo", "pid,pgid,args"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "sleep 60" not in after
        assert "sleep 47" not in after

        pgid_result = subprocess.run(
            ["docker", "exec", container, "test", "!", "-e", f"/tmp/mini-swe-pids/{job_id}.pgid"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert pgid_result.returncode == 0

        listed = _job(client, action="list")
        assert header_value(listed, "status") == "listed"
        assert f"job_id={job_id}" in body_text(listed)
        assert "status=cancelled" in body_text(listed)

        final_status = _job(client, action="status", job_id=job_id, wait_seconds=0)
        assert header_value(final_status, "status") == "cancelled"


def test_e2e_timeout_kills_process_group(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path)
    container = _container_name()
    app = create_server_app(settings)
    with _test_client(app) as client:
        text = _bash(client, "sleep 60", wait_seconds=10, timeout_seconds=5)
        assert header_value(text, "status") == "timeout"
        assert header_value(text, "exit_code") == "124"
        job_id = header_value(text, "log_path").rsplit("/", 1)[-1].removesuffix(".log")
        after = subprocess.run(
            ["docker", "exec", container, "ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "sleep 60" not in after
        pgid_result = subprocess.run(
            ["docker", "exec", container, "test", "!", "-e", f"/tmp/mini-swe-pids/{job_id}.pgid"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert pgid_result.returncode == 0


# ---------------------------------------------------------------------------
# DoD: real Streamable HTTP server, reconnect, complete coding workflow
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _running_server(tmp_path: Path) -> Iterator[tuple[str, str]]:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "MCP_HOST": "127.0.0.1",
            "PORT": str(port),
            "CONTAINER_NAME": _container_name(),
            "MINI_SWE_LOG_DIR": str(_log_dir()),
            "OAUTH_ISSUER_URL": base_url,
            "OAUTH_RESOURCE_URL": f"{base_url}/mcp",
            "OAUTH_STATIC_CLIENT_ID": CLIENT_ID,
            "OAUTH_STATIC_CLIENT_SECRET": CLIENT_SECRET,
            "OAUTH_STATIC_REDIRECT_URIS": REDIRECT_URI,
            "OAUTH_STATIC_TOKEN_AUTH_METHOD": "client_secret_post",
            "OAUTH_DCR_ENABLED": "false",
            "OAUTH_DCR_ALLOWED_REDIRECT_HOSTS": "",
            "OAUTH_APPROVAL_PASSWORD": APPROVAL_PASSWORD,
            "OAUTH_STATE_PATH": str(tmp_path / "oauth-state.json"),
            "MCP_AUTH_TOKEN": STATIC_TOKEN,
            "MCP_ALLOWED_HOSTS": "",
            "MCP_ALLOWED_ORIGINS": "",
            "LOG_LEVEL": "INFO",
        }
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "mini_swe_mcp"],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 20
    last_error: Exception | None = None
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                raise AssertionError(f"Server exited early with {proc.returncode}:\n{output}")
            try:
                response = httpx.get(f"{base_url}/healthz", headers={"Host": f"127.0.0.1:{port}"}, timeout=1.0)
                if response.status_code == 200:
                    break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
            time.sleep(0.1)
        else:
            raise AssertionError(f"Server did not start in time: {last_error}")
        yield f"{base_url}/mcp", STATIC_TOKEN
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


@asynccontextmanager
async def _mcp_http_session(url: str, token: str) -> AsyncIterator[ClientSession]:
    http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http_client:
        async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


async def test_e2e_streamable_http_reconnect_and_full_git_workflow(tmp_path: Path) -> None:
    settings = _e2e_settings(tmp_path)
    del settings
    with _git_repo() as (repo_host, repo_container):
        with _running_server(tmp_path) as (url, token):
            # First Streamable HTTP connection: full explore -> reproduce -> edit -> verify -> git diff workflow.
            async with _mcp_http_session(url, token) as session:
                tools = await session.list_tools()
                assert [tool.name for tool in tools.tools] == ["bash", "job_manage"]

                async def call(name: str, arguments: dict[str, Any]) -> str:
                    result = await session.call_tool(name, arguments)
                    assert not result.is_error
                    return result.content[0].text

                explore = await call(
                    "bash",
                    {"command": "rg -n 'return a - b' .", "cwd": repo_container},
                )
                assert "calc.py:2" in body_text(explore)

                reproduce = await call(
                    "bash",
                    {"command": "python3 check.py", "cwd": repo_container},
                )
                assert header_value(reproduce, "exit_code") == "1"
                assert "AssertionError" in body_text(reproduce)

                edit = await call(
                    "bash",
                    {
                        "command": (
                            "python3 - <<'PY'\n"
                            "from pathlib import Path\n"
                            "path = Path('calc.py')\n"
                            "source = path.read_text(encoding='utf-8')\n"
                            "old = '    return a - b\\n'\n"
                            "new = '    return a + b\\n'\n"
                            "if old not in source:\n"
                            "    raise SystemExit('target not found')\n"
                            "path.write_text(source.replace(old, new, 1), encoding='utf-8')\n"
                            "print('patched')\n"
                            "PY"
                        ),
                        "cwd": repo_container,
                    },
                )
                assert header_value(edit, "exit_code") == "0"
                assert body_text(edit) == "patched\n"

                verify = await call(
                    "bash",
                    {"command": "python3 check.py", "cwd": repo_container},
                )
                assert header_value(verify, "exit_code") == "0"
                assert body_text(verify) == "ok\n"

                diff = await call(
                    "bash",
                    {"command": "git --no-pager diff -- calc.py", "cwd": repo_container},
                )
                assert header_value(diff, "exit_code") == "0"
                assert "-    return a - b" in body_text(diff)
                assert "+    return a + b" in body_text(diff)

            # Reconnect with a brand new HTTP client/session (stateless server): calls still work.
            async with _mcp_http_session(url, token) as session:
                result = await session.call_tool("bash", {"command": "pwd", "cwd": repo_container})
                assert not result.is_error
                reconnect_text = result.content[0].text
                assert header_value(reconnect_text, "status") == "completed"
                assert body_text(reconnect_text) == repo_container + "\n"

                async def call_job(arguments: dict[str, Any]) -> str:
                    job_result = await session.call_tool("job_manage", arguments)
                    assert not job_result.is_error
                    return job_result.content[0].text

                listing = await call_job({"action": "list"})
                assert header_value(listing, "status") == "listed"

        host_source = (repo_host / "calc.py").read_text(encoding="utf-8")
        assert "return a + b" in host_source
        assert (repo_host / "calc.py").stat().st_uid == os.getuid()
