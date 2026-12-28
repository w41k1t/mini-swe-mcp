from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from mini_swe_mcp.config import Settings
from mini_swe_mcp.server import create_mcp_server
from tests.helpers import FakeRunner


def test_stdio_settings_do_not_require_oauth(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = Settings.for_stdio(
        workspace=ws,
        log_dir=tmp_path / "logs",
        sandbox_read_only=True,
        sandbox_network=False,
        sandbox_auto_start=False,
    )
    assert settings.transport == "stdio"
    assert settings.sandbox_read_only is True
    assert settings.oauth_issuer_url is None


def test_http_settings_remain_fail_closed_by_default(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAuth is required"):
        Settings.from_env({"MINI_SWE_LOG_DIR": str(tmp_path / "logs")})


def test_from_env_stdio_transport_skips_oauth(tmp_path: Path) -> None:
    settings = Settings.from_env(
        {
            "MCP_TRANSPORT": "stdio",
            "WORKSPACE_HOST_PATH": str(tmp_path),
            "MINI_SWE_LOG_DIR": str(tmp_path / "logs"),
            "MINI_SWE_READ_ONLY": "true",
            "MINI_SWE_TRAJECTORY_DIR": str(tmp_path / "traj"),
        }
    )
    assert settings.transport == "stdio"
    assert settings.sandbox_read_only is True
    assert settings.trajectory_dir == (tmp_path / "traj").resolve()


async def test_mcp_server_exposes_strictly_two_tools_plus_prompts_and_resource(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    traj_dir = tmp_path / "traj"
    settings = Settings.for_stdio(
        workspace=ws,
        log_dir=tmp_path / "logs",
        sandbox_read_only=True,
        sandbox_auto_start=False,
        trajectory_dir=traj_dir,
    )
    runner = FakeRunner()
    mcp, manager, provider = create_mcp_server(settings, runner=runner, include_auth=False)
    assert provider is None

    # Strictly 2 tools in tools/list
    tools = await mcp.list_tools()
    assert [t.name for t in tools] == ["bash", "job_manage"]

    # 3 opt-in MCP prompts
    prompts = await mcp.list_prompts()
    assert {p.name for p in prompts} == {"swe_solve", "code_review", "debug_failure"}

    swe_prompt = await mcp.get_prompt("swe_solve", {"task": "Fix off-by-one bug", "repo": "/workspace/demo"})
    assert swe_prompt.messages
    assert "Fix off-by-one bug" in swe_prompt.messages[0].content.text
    assert "/workspace/demo" in swe_prompt.messages[0].content.text

    review_prompt = await mcp.get_prompt("code_review", {"target": "git diff main"})
    assert "git diff main" in review_prompt.messages[0].content.text

    debug_prompt = await mcp.get_prompt("debug_failure", {"symptom": "pytest fails on test_auth"})
    assert "pytest fails on test_auth" in debug_prompt.messages[0].content.text

    # Read-only sandbox://info resource
    resources = await mcp.list_resources()
    assert [str(r.uri) for r in resources] == ["sandbox://info"]
    resource_result = await mcp.read_resource("sandbox://info")
    first = resource_result[0] if isinstance(resource_result, list) else resource_result.contents[0]
    info_text = getattr(first, "content", None) or getattr(first, "text")
    info = json.loads(info_text)
    assert info["tools"] == ["bash", "job_manage"]
    assert info["transport"] == "stdio"
    assert info["workspace_read_only"] is True
    assert info["network_enabled"] is False
    assert info["trajectory_recording"] is True

    # Execute a tool call and verify trajectory recording
    await manager.start()
    try:
        call_res = await mcp.call_tool("bash", {"command": "echo hello-stdio"})
        blocks = call_res.content if hasattr(call_res, "content") else (call_res[0] if isinstance(call_res, tuple) else call_res)
        text = blocks[0].text
        assert "status: completed" in text
        assert "exit_code: 0" in text
    finally:
        await manager.shutdown()

    jsonl_files = list(traj_dir.glob("*.jsonl"))
    assert len(jsonl_files) == 1
    records = [json.loads(line) for line in jsonl_files[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 1
    assert records[0]["command"] == "echo hello-stdio"
    assert records[0]["status"] == "completed"
    assert records[0]["exit_code"] == 0
