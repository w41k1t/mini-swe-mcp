from __future__ import annotations

import importlib.util
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from mini_swe_mcp.cli import main as cli_main
from mini_swe_mcp.config import Settings
from mini_swe_mcp.jobs import Job
from mini_swe_mcp.sandbox import (
    DEFAULT_GHCR_IMAGE,
    DEFAULT_LOCAL_IMAGE,
    ContainerStatus,
    SandboxError,
    WorkspaceSafetyError,
    build_sandbox_run_args,
    ensure_sandbox,
    resolve_sandbox_image,
    validate_workspace_path,
)
from mini_swe_mcp.trajectories import TrajectoryRecorder, export_mini_swe_trajectory
from mini_swe_mcp.truncation import StreamingOutputCapture, truncate_output

# ---------------------------------------------------------------------------
# Workspace safety preflight & hardened run args
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        Path("/"),
        Path("/etc"),
        Path("/etc/ssh"),
        Path("/var"),
        Path("/var/run"),
        Path("/run"),
        Path("/root/.ssh"),
        Path.home(),
        Path.home().parent,
        Path.home() / ".ssh",
        Path.home() / ".aws",
        Path.home() / ".docker",
    ],
)
def test_validate_workspace_rejects_dangerous_host_paths(bad_path: Path) -> None:
    with pytest.raises(WorkspaceSafetyError):
        validate_workspace_path(bad_path, must_exist=False)


def test_validate_workspace_accepts_clean_dir_and_warns_on_env_file(tmp_path: Path) -> None:
    ws = tmp_path / "clean-ws"
    ws.mkdir()
    assert validate_workspace_path(ws) == []

    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    warnings = validate_workspace_path(ws)
    assert len(warnings) == 1
    assert ".env" in warnings[0]


def test_validate_workspace_rejects_missing_or_file(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceSafetyError, match="does not exist"):
        validate_workspace_path(tmp_path / "does-not-exist", must_exist=True)

    f = tmp_path / "afile.txt"
    f.write_text("hi", encoding="utf-8")
    with pytest.raises(WorkspaceSafetyError, match="not a directory"):
        validate_workspace_path(f, must_exist=True)


def test_build_sandbox_run_args_enforces_hardening(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    logs = tmp_path / "logs"
    ws.mkdir()
    logs.mkdir()

    args = build_sandbox_run_args(
        container_name="test-box",
        image="mini-swe-sandbox:local",
        workspace_host_path=ws,
        log_dir_host=logs,
        read_only=True,
        network=False,
        uid=1234,
        gid=5678,
    )
    assert "--init" in args
    assert "--read-only" in args
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--security-opt") + 1] == "no-new-privileges:true"
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--user") + 1] == "1234:5678"
    assert args[args.index("--pids-limit") + 1] == "256"
    assert "/tmp:size=256m,mode=1777,nosuid,nodev" in args
    assert f"type=bind,source={ws.resolve()},target=/workspace,readonly" in args
    assert f"type=bind,source={logs.resolve()},target=/tmp/mini-swe-logs,readonly" in args
    assert "mini-swe-mcp.managed=true" in args
    assert f"mini-swe-mcp.log_dir={logs.resolve()}" in args

    args_net = build_sandbox_run_args(
        container_name="test-box",
        image="mini-swe-sandbox:local",
        workspace_host_path=ws,
        log_dir_host=logs,
        read_only=False,
        network=True,
        uid=1000,
        gid=1000,
    )
    assert args_net[args_net.index("--network") + 1] == "bridge"
    assert f"type=bind,source={ws.resolve()},target=/workspace" in args_net

    args_podman = build_sandbox_run_args(
        container_name="test-box",
        image="mini-swe-sandbox:local",
        workspace_host_path=ws,
        log_dir_host=logs,
        read_only=False,
        network=True,
        docker_bin="podman",
    )
    assert "--userns=keep-id" in args_podman
    assert "--network" not in args_podman


# ---------------------------------------------------------------------------
# Sandbox lifecycle (mocked docker runtime)
# ---------------------------------------------------------------------------


def _make_status(
    *,
    ws: Path,
    logs: Path,
    running: bool = True,
    managed: bool = False,
    ws_rw: bool = True,
    image: str = DEFAULT_LOCAL_IMAGE,
    network_mode: str = "none",
    read_only_rootfs: bool = True,
    cap_drop: list[str] | None = None,
    security_opt: list[str] | None = None,
    user: str = "1000:1000",
) -> ContainerStatus:
    labels: dict[str, str] = {}
    if managed:
        labels = {
            "mini-swe-mcp.managed": "true",
            "mini-swe-mcp.workspace": str(ws.resolve()),
            "mini-swe-mcp.log_dir": str(logs.resolve()),
            "mini-swe-mcp.read_only": "false" if ws_rw else "true",
            "mini-swe-mcp.network": "false" if network_mode == "none" else "true",
        }
    return ContainerStatus(
        name="mini-swe-mcp-sandbox",
        exists=True,
        running=running,
        image=image,
        user=user,
        read_only_rootfs=read_only_rootfs,
        network_mode=network_mode,
        cap_drop=["ALL"] if cap_drop is None else cap_drop,
        security_opt=["no-new-privileges:true"] if security_opt is None else security_opt,
        mounts=[
            {"Destination": "/workspace", "Source": str(ws.resolve()), "RW": ws_rw},
            {"Destination": "/tmp/mini-swe-logs", "Source": str(logs.resolve()), "RW": False},
        ],
        labels=labels,
    )


def test_ensure_sandbox_rejects_unmanaged_writable_container_when_read_only_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    logs = tmp_path / "logs"
    ws.mkdir()
    logs.mkdir()
    settings = Settings.for_stdio(workspace=ws, log_dir=logs, sandbox_read_only=True)
    unmanaged = _make_status(ws=ws, logs=logs, managed=False, ws_rw=True)
    monkeypatch.setattr("mini_swe_mcp.sandbox.inspect_container", lambda *_a, **_kw: unmanaged)

    with pytest.raises(SandboxError, match="--read-only was requested"):
        ensure_sandbox(settings)


def test_ensure_sandbox_rejects_unmanaged_wrong_workspace_or_unhardened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    other = tmp_path / "other"
    logs = tmp_path / "logs"
    ws.mkdir()
    other.mkdir()
    logs.mkdir()
    settings = Settings.for_stdio(workspace=ws, log_dir=logs)

    wrong_ws = _make_status(ws=other, logs=logs, managed=False)
    monkeypatch.setattr("mini_swe_mcp.sandbox.inspect_container", lambda *_a, **_kw: wrong_ws)
    with pytest.raises(SandboxError, match="/workspace is mounted from"):
        ensure_sandbox(settings)

    unhardened = _make_status(ws=ws, logs=logs, managed=False, read_only_rootfs=False, user="0:1000")
    monkeypatch.setattr("mini_swe_mcp.sandbox.inspect_container", lambda *_a, **_kw: unhardened)
    with pytest.raises(SandboxError, match="missing hardening"):
        ensure_sandbox(settings)


def test_ensure_sandbox_recreates_managed_container_on_image_or_log_dir_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    logs_old = tmp_path / "logs-old"
    logs_new = tmp_path / "logs-new"
    ws.mkdir()
    logs_old.mkdir()
    logs_new.mkdir()

    existing = _make_status(ws=ws, logs=logs_old, managed=True, image=DEFAULT_LOCAL_IMAGE)
    desired_status = _make_status(ws=ws, logs=logs_new, managed=True, image="mini-swe-sandbox-node:local")
    inspect_calls = iter([existing, desired_status])
    docker_calls: list[list[str]] = []

    def fake_run(_bin: str, args: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        docker_calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr("mini_swe_mcp.sandbox.inspect_container", lambda *_a, **_kw: next(inspect_calls))
    monkeypatch.setattr("mini_swe_mcp.sandbox.resolve_sandbox_image", lambda *_a, **_kw: "mini-swe-sandbox-node:local")
    monkeypatch.setattr("mini_swe_mcp.sandbox._run_docker", fake_run)

    settings = Settings.for_stdio(workspace=ws, log_dir=logs_new, sandbox_image="mini-swe-sandbox-node:local")
    result = ensure_sandbox(settings)
    assert result.image == "mini-swe-sandbox-node:local"
    assert docker_calls[0][:2] == ["rm", "-f"]
    assert docker_calls[1][0] == "run"
    assert "mini-swe-sandbox-node:local" in docker_calls[1]


def test_resolve_sandbox_image_falls_back_to_ghcr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mini_swe_mcp.sandbox.image_exists", lambda _b, img: img == DEFAULT_GHCR_IMAGE)
    assert resolve_sandbox_image("docker", DEFAULT_LOCAL_IMAGE) == DEFAULT_GHCR_IMAGE


# ---------------------------------------------------------------------------
# Trajectories, truncation & .traj.json export
# ---------------------------------------------------------------------------


def test_truncation_rejects_zero_head_or_tail() -> None:
    with pytest.raises(ValueError, match="positive"):
        truncate_output("abc", max_chars=10, head_chars=0, tail_chars=5)
    with pytest.raises(ValueError, match="positive"):
        StreamingOutputCapture(max_chars=10, head_chars=5, tail_chars=0)


def test_trajectory_recorder_and_export(tmp_path: Path) -> None:
    traj_dir = tmp_path / "trajs"
    recorder = TrajectoryRecorder(traj_dir, session_id="session-test-1")

    capture = StreamingOutputCapture()
    capture.feed("all 5 tests passed\n")
    job = Job(
        job_id="job-0001",
        command="pytest -q",
        cwd="/workspace/demo",
        timeout_seconds=60,
        log_path_host=tmp_path / "job-0001.log",
        log_path_container="/tmp/mini-swe-logs/job-0001.log",
        pgid_path_container="/tmp/mini-swe-pids/job-0001.pgid",
        capture=capture,
        status="completed",
        exit_code=0,
        error="minor note",
    )
    recorder.record_job(job)

    assert recorder.path.exists()
    assert stat.S_IMODE(recorder.path.stat().st_mode) == 0o600
    recorded = json.loads(recorder.path.read_text(encoding="utf-8").strip())
    assert recorded["error"] == "minor note"

    out_path = tmp_path / "exported.traj.json"
    exported = export_mini_swe_trajectory(recorder.path, out_path)
    assert out_path.exists()
    assert stat.S_IMODE(out_path.stat().st_mode) == 0o600
    assert exported["trajectory_format"] == "mini-swe-mcp-v1"
    assert exported["info"]["total_steps"] == 1
    assert exported["info"]["session_id"] == "session-test-1"
    assert len(exported["messages"]) == 3
    assert exported["messages"][0]["role"] == "system"
    assert "pytest -q" in exported["messages"][1]["content"]
    assert "<returncode>0</returncode>" in exported["messages"][2]["content"]
    assert "all 5 tests passed" in exported["messages"][2]["content"]

    bad_jsonl = tmp_path / "bad.jsonl"
    bad_jsonl.write_text('["not", "an", "object"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object"):
        export_mini_swe_trajectory(bad_jsonl)


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------


def test_cli_init_generates_valid_fail_closed_env(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / ".env"
    ws = tmp_path / "workspace"
    cli_main(
        [
            "init",
            "--non-interactive",
            "--output",
            str(env_file),
            "--workspace",
            str(ws),
            "--issuer",
            "https://mcp.example.com",
        ]
    )
    assert env_file.exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600

    parsed: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        parsed[k] = v
    settings = Settings.from_env(parsed, transport="http")
    assert settings.oauth_issuer_url == "https://mcp.example.com"
    assert settings.oauth_dcr_enabled is True
    assert ws.exists()

    with pytest.raises(SystemExit) as exc:
        cli_main(["init", "--non-interactive", "--output", str(env_file)])
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert "mini-swe-mcp stdio" in out.out


def test_cli_init_rejects_unsafe_workspace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    env_file = tmp_path / ".env"
    with pytest.raises(SystemExit) as exc:
        cli_main(["init", "--non-interactive", "--output", str(env_file), "--workspace", "/etc"])
    assert exc.value.code == 1
    assert not env_file.exists()
    assert "Invalid workspace path" in capsys.readouterr().err


def test_cli_init_static_client_mode(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.static"
    cli_main(
        [
            "init",
            "--non-interactive",
            "--static-client",
            "--output",
            str(env_file),
            "--workspace",
            str(tmp_path / "ws"),
            "--issuer",
            "https://mcp.example.com",
        ]
    )
    parsed = {
        k: v
        for line in env_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
        for k, v in [line.strip().split("=", 1)]
    }
    settings = Settings.from_env(parsed, transport="http")
    assert settings.oauth_dcr_enabled is False
    assert settings.has_static_oauth_client is True


def test_cli_bare_invocation_and_invalid_serve_overrides_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.startswith(("OAUTH_", "MCP_", "MINI_SWE_")):
            monkeypatch.delenv(key, raising=False)
    with pytest.raises(SystemExit) as exc:
        cli_main([])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "mini-swe-mcp stdio" in err
    assert "mini-swe-mcp init" in err

    # Write valid .env and verify invalid --host / --port 0 exit 2 cleanly without traceback
    cli_main(
        [
            "init",
            "--non-interactive",
            "--output",
            str(tmp_path / ".env"),
            "--workspace",
            str(tmp_path / "ws"),
            "--issuer",
            "https://mcp.example.com",
        ]
    )
    capsys.readouterr()
    for bad_args in (["serve", "--host", "0.0.0.0"], ["serve", "--port", "0"]):
        with pytest.raises(SystemExit) as exc2:
            cli_main(bad_args)
        assert exc2.value.code == 2


def test_cli_doctor_reads_dotenv_and_outputs_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / ".env").write_text(
        f"WORKSPACE_HOST_PATH={ws}\nDOCKER_BIN=definitely-missing-docker-bin-xyz\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    for key in ("WORKSPACE_HOST_PATH", "DOCKER_BIN"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(SystemExit) as exc:
        cli_main(["doctor", "--mode", "stdio", "--json"])
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    checks = {c["check"]: c for c in payload["checks"]}
    assert checks["workspace_safety"]["status"] == "pass"
    assert str(ws) in checks["workspace_safety"]["detail"]
    assert checks["container_runtime"]["status"] == "fail"


def test_cli_traj_export(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    jsonl = tmp_path / "session.jsonl"
    jsonl.write_text(
        json.dumps(
            {
                "session_id": "s1",
                "job_id": "job-1",
                "cwd": "/workspace",
                "command": "echo hi",
                "status": "completed",
                "exit_code": 0,
                "elapsed_seconds": 0.05,
                "output": "hi\n",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "out.traj.json"
    cli_main(["traj", "export", str(jsonl), "-o", str(out)])
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["info"]["total_steps"] == 1
    assert "Exported 1 steps" in capsys.readouterr().out


def test_token_overhead_benchmark_script() -> None:
    bench_path = Path(__file__).resolve().parents[1] / "benchmarks" / "token_overhead.py"
    spec = importlib.util.spec_from_file_location("token_overhead", bench_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    result = mod.run_benchmark()
    assert result["mini_swe_mcp"]["tool_count"] == 2
    assert result["mini_swe_mcp"]["tool_names"] == ["bash", "job_manage"]
    assert result["schema_reduction_factor"] > 2.0
