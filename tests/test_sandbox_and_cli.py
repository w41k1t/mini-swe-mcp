from __future__ import annotations

import importlib.util
import json
import os
import stat
from pathlib import Path

import pytest

from mini_swe_mcp.cli import main as cli_main
from mini_swe_mcp.config import Settings
from mini_swe_mcp.jobs import Job
from mini_swe_mcp.sandbox import (
    WorkspaceSafetyError,
    build_sandbox_run_args,
    validate_workspace_path,
)
from mini_swe_mcp.trajectories import TrajectoryRecorder, export_mini_swe_trajectory
from mini_swe_mcp.truncation import StreamingOutputCapture


# ---------------------------------------------------------------------------
# Workspace safety preflight & hardened run args
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_path",
    [
        Path("/"),
        Path("/etc"),
        Path.home(),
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
    assert f"{ws.resolve()}:/workspace:ro" in args
    assert f"{logs.resolve()}:/tmp/mini-swe-logs:ro" in args
    assert "mini-swe-mcp.managed=true" in args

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
    assert f"{ws.resolve()}:/workspace" in args_net


# ---------------------------------------------------------------------------
# Trajectories & .traj.json export
# ---------------------------------------------------------------------------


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
    )
    recorder.record_job(job)

    assert recorder.path.exists()
    mode = stat.S_IMODE(recorder.path.stat().st_mode)
    assert mode == 0o600

    out_path = tmp_path / "exported.traj.json"
    exported = export_mini_swe_trajectory(recorder.path, out_path)
    assert out_path.exists()
    assert exported["trajectory_format"] == "mini-swe-mcp-v1"
    assert exported["info"]["total_steps"] == 1
    assert exported["info"]["session_id"] == "session-test-1"
    assert len(exported["messages"]) == 3
    assert exported["messages"][0]["role"] == "system"
    assert "pytest -q" in exported["messages"][1]["content"]
    assert "<returncode>0</returncode>" in exported["messages"][2]["content"]
    assert "all 5 tests passed" in exported["messages"][2]["content"]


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

    # Parse generated .env and verify it satisfies fail-closed HTTP Settings validation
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

    # Refuses to overwrite without --force
    with pytest.raises(SystemExit) as exc:
        cli_main(["init", "--non-interactive", "--output", str(env_file)])
    assert exc.value.code == 1
    out = capsys.readouterr()
    assert "mini-swe-mcp stdio" in out.out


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


def test_cli_bare_invocation_defaults_to_serve_and_prints_hints(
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


def test_cli_doctor_json_stdio_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    try:
        cli_main(
            [
                "doctor",
                "--mode",
                "stdio",
                "--workspace",
                str(ws),
                "--docker-bin",
                "definitely-missing-docker-bin-xyz",
                "--json",
            ]
        )
    except SystemExit as exc:
        # Missing binary causes exit code 1 while still outputting valid JSON report
        assert exc.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    check_names = {c["check"] for c in payload["checks"]}
    assert {"container_runtime", "workspace_safety", "stdio_config"} <= check_names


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
