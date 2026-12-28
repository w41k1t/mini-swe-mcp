#!/usr/bin/env python3
"""Minimal programmatic MCP client connecting to mini-swe-mcp over stdio.

Usage:
    python examples/python_client.py /path/to/mcp-workspace
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run(workspace: Path) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mini_swe_mcp", "stdio", "--workspace", str(workspace.resolve()), "--read-only"],
    )
    async with stdio_client(server) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            tools = await session.list_tools()
            print("Tools:", [tool.name for tool in tools.tools])

            prompts = await session.list_prompts()
            print("Opt-in prompts:", [prompt.name for prompt in prompts.prompts])

            info = await session.read_resource("sandbox://info")
            print("\nSandbox info:\n", info.contents[0].text)

            result = await session.call_tool(
                "bash",
                {"command": "pwd && ls -la && id", "cwd": "/workspace"},
            )
            print("\nTool response:\n", result.content[0].text)


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(f"Usage: {sys.argv[0]} /path/to/mcp-workspace")
    asyncio.run(run(Path(sys.argv[1])))


if __name__ == "__main__":
    main()
