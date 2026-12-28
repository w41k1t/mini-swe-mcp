# Changelog

All notable changes to `mini-swe-mcp` are documented in this file.

## [0.2.0] - 2026-12-28

### Added
- **Local `stdio` transport (`mini-swe-mcp stdio`)** for zero-OAuth integration with Claude Desktop, Claude Code, Cursor, Windsurf, VS Code, Zed, and OpenCode.
- **Auto-managed hardened sandbox lifecycle (`sandbox.py`)** supporting Docker & Podman with `--workspace`, `--read-only`, `--net`, `--image`, and workspace safety preflight (refuses `/`, `$HOME`, `~/.ssh`, etc.).
- **CLI subcommands**: `serve` (backward-compatible default), `stdio`, `init` (0600 `.env` secret wizard), `doctor` (hardening/mount/OAuth auditor), `sandbox` (`up|down|reset|status|shell`), and `traj export`.
- **Opt-in MCP Prompts (`swe_solve`, `code_review`, `debug_failure`)** and read-only **`sandbox://info` MCP Resource** (zero extra tools in `tools/list`, zero extra tool schema tokens).
- **Trajectory & audit recording (`trajectories.py`)**: opt-in `0600` JSONL command logs (`--traj-dir` / `MINI_SWE_TRAJECTORY_DIR`) with `mini-swe-agent`-style `.traj.json` export.
- **Reproducible benchmarks (`benchmarks/`)** for MCP tool-schema token overhead and persistent `docker exec` vs cold `docker run` latency.
- **Visual assets & global docs**: English-first `README.md`, preserved `README.zh-TW.md`, modular `docs/` guides for 9 MCP clients, SVG banner & architecture diagram, VHS demo tape.
- **Distribution & CI**: Official MCP Registry `server.json`, multi-arch GHCR Docker workflow (`linux/amd64`, `linux/arm64`), PyPI Trusted Publishing release workflow, and live Docker E2E job in GitHub Actions CI.

## [0.1.0] - 2026-12-28

### Added
- Initial release of `mini-swe-mcp`: 2-tool (`bash`, `job_manage`) hardened Docker MCP server with stateless Streamable HTTP, fail-closed OAuth 2.1 (PKCE S256, DCR allowlist, static client, non-rotating sliding refresh tokens), streaming head/tail truncation, 10 MB host-side `:ro` log slicing, `setsid` + `/proc` env-tag job cancellation, and optional Node.js 24 / read-only / networked Docker Compose overlays.
