#!/usr/bin/env python3
"""Measure exact MCP tools/list schema size & estimated token overhead of mini-swe-mcp
versus a typical 20-tool multi-purpose coding MCP setup.

Run:
    python benchmarks/token_overhead.py
    python benchmarks/token_overhead.py --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import tempfile
from pathlib import Path
from typing import Any

from mini_swe_mcp.config import Settings
from mini_swe_mcp.prompts import SERVER_INSTRUCTIONS
from mini_swe_mcp.server import create_mcp_server


def _estimate_tokens(text: str) -> tuple[int, str]:
    try:
        import tiktoken  # type: ignore[import-not-found]

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text)), "tiktoken (cl100k_base)"
    except Exception:  # noqa: BLE001
        return math.ceil(len(text) / 4), "chars/4 estimate"


def _typical_20_tool_coding_mcp() -> list[dict[str, Any]]:
    """Representative 20-tool coding MCP surface (filesystem + search + git + shell)."""
    specs = [
        ("read_file", "Read the complete contents or a line range of a file from disk with optional encoding.", {"path": "string", "start_line": "integer", "end_line": "integer", "encoding": "string"}),
        ("read_multiple_files", "Read several files in a single batch call and return concatenated contents with headers.", {"paths": "array", "max_bytes_per_file": "integer"}),
        ("write_file", "Create a new file or completely overwrite an existing file with UTF-8 content.", {"path": "string", "content": "string", "create_parents": "boolean", "overwrite": "boolean"}),
        ("edit_file", "Perform exact search-and-replace edits on a file with optional dry-run unified diff preview.", {"path": "string", "edits": "array", "dry_run": "boolean", "expected_occurrences": "integer"}),
        ("delete_file", "Delete a file or empty directory at the given path inside the workspace.", {"path": "string", "recursive": "boolean", "force": "boolean"}),
        ("move_file", "Move or rename a file or directory to a new location inside the workspace.", {"source": "string", "destination": "string", "overwrite": "boolean"}),
        ("list_directory", "List files and subdirectories with optional recursion depth, hidden file toggle, and sizes.", {"path": "string", "max_depth": "integer", "include_hidden": "boolean", "sort_by": "string"}),
        ("create_directory", "Create a directory and any missing parent directories.", {"path": "string", "mode": "string"}),
        ("file_info", "Retrieve detailed file metadata including size, mtime, permissions, and MIME type.", {"path": "string", "follow_symlinks": "boolean"}),
        ("find_files", "Find files matching glob patterns with optional exclusion globs and max results.", {"root": "string", "pattern": "string", "exclude": "array", "max_results": "integer"}),
        ("grep_search", "Search file contents using regular expressions with context lines and file-type filters.", {"pattern": "string", "path": "string", "glob": "string", "case_sensitive": "boolean", "context_lines": "integer", "max_matches": "integer"}),
        ("git_status", "Return working tree status, branch tracking info, staged, unstaged, and untracked files.", {"repo_path": "string", "short": "boolean", "include_ignored": "boolean"}),
        ("git_diff", "Show unified diff for staged, unstaged, or commit-range changes with optional path filters.", {"repo_path": "string", "staged": "boolean", "base_ref": "string", "target_ref": "string", "paths": "array", "context_lines": "integer"}),
        ("git_log", "Show commit history with optional author, date range, path filters, and patch output.", {"repo_path": "string", "max_count": "integer", "since": "string", "author": "string", "path": "string", "stat": "boolean"}),
        ("git_add", "Stage specific file paths or all modified files for the next commit.", {"repo_path": "string", "paths": "array", "all": "boolean"}),
        ("git_commit", "Create a new git commit with a commit message and optional amend/signoff flags.", {"repo_path": "string", "message": "string", "amend": "boolean", "no_verify": "boolean"}),
        ("git_branch", "List, create, rename, or delete git branches in the repository.", {"repo_path": "string", "action": "string", "name": "string", "start_point": "string", "force": "boolean"}),
        ("git_checkout", "Switch branches or restore working tree files from a ref.", {"repo_path": "string", "target": "string", "create_branch": "boolean", "paths": "array"}),
        ("run_command", "Execute a shell command in a directory with environment variables and timeout.", {"command": "string", "cwd": "string", "env": "object", "timeout_seconds": "integer", "background": "boolean"}),
        ("manage_process", "Inspect logs, poll status, list active processes, or terminate a running process by ID.", {"action": "string", "process_id": "string", "tail_lines": "integer", "signal": "string"}),
    ]
    tools: list[dict[str, Any]] = []
    for name, desc, props in specs:
        schema_props = {
            key: {
                "type": typ,
                "description": f"Parameter `{key}` for `{name}` tool operation.",
            }
            for key, typ in props.items()
        }
        tools.append(
            {
                "name": name,
                "description": desc + " Always validate paths stay inside the allowed workspace root before mutating state.",
                "inputSchema": {
                    "type": "object",
                    "properties": schema_props,
                    "required": [next(iter(props))],
                },
            }
        )
    return tools


async def _measure_mini_swe_mcp() -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings.for_stdio(workspace=Path(tmp), log_dir=Path(tmp) / "logs", sandbox_auto_start=False)
        mcp, _manager, _provider = create_mcp_server(settings, include_auth=False)
        tools = await mcp.list_tools()
        return [tool.model_dump(mode="json", exclude_none=True) for tool in tools]


def run_benchmark() -> dict[str, Any]:
    mini_tools = asyncio.run(_measure_mini_swe_mcp())
    typical_tools = _typical_20_tool_coding_mcp()

    mini_json = json.dumps(mini_tools, separators=(",", ":"))
    typical_json = json.dumps(typical_tools, separators=(",", ":"))
    mini_tokens, method = _estimate_tokens(mini_json)
    typical_tokens, _ = _estimate_tokens(typical_json)
    instr_tokens, _ = _estimate_tokens(SERVER_INSTRUCTIONS)

    return {
        "token_counting_method": method,
        "mini_swe_mcp": {
            "tool_count": len(mini_tools),
            "tool_names": [t["name"] for t in mini_tools],
            "schema_chars": len(mini_json),
            "schema_tokens": mini_tokens,
            "instructions_tokens": instr_tokens,
            "total_tokens": mini_tokens + instr_tokens,
        },
        "typical_20_tool_mcp": {
            "tool_count": len(typical_tools),
            "schema_chars": len(typical_json),
            "schema_tokens": typical_tokens,
        },
        "schema_reduction_factor": round(typical_tokens / max(1, mini_tokens), 2),
        "schema_tokens_saved_per_turn": max(0, typical_tokens - mini_tokens),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark MCP tool-schema token overhead.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    args = parser.parse_args()

    result = run_benchmark()
    if args.json:
        print(json.dumps(result, indent=2))
        return

    mini = result["mini_swe_mcp"]
    typ = result["typical_20_tool_mcp"]
    print(f"Token counting method: {result['token_counting_method']}\n")
    print("| Server Surface | Tools | Schema Chars | Schema Tokens |")
    print("| --- | ---: | ---: | ---: |")
    print(f"| **mini-swe-mcp** (`{', '.join(mini['tool_names'])}`) | {mini['tool_count']} | {mini['schema_chars']:,} | **{mini['schema_tokens']:,}** |")
    print(f"| Typical 20-tool coding MCP | {typ['tool_count']} | {typ['schema_chars']:,} | {typ['schema_tokens']:,} |")
    print()
    print(
        f"Schema overhead reduction: **{result['schema_reduction_factor']}x smaller** "
        f"(saves ~{result['schema_tokens_saved_per_turn']:,} tokens on every turn; "
        f"server instructions add {mini['instructions_tokens']:,} tokens)."
    )


if __name__ == "__main__":
    main()
