<p align="center">
  <img src="assets/banner.svg" alt="mini-swe-mcp — The mini-swe-agent philosophy, as a hardened 2-tool Docker MCP server" width="100%"/>
</p>

<p align="center">
  <a href="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml"><img src="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"/></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+"/>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-TW.md">繁體中文</a> · <a href="docs/clients.md">Clients</a> · <a href="docs/remote-oauth.md">OAuth 2.1</a> · <a href="docs/security.md">Security</a> · <a href="examples/claude-desktop/README.md">Examples</a>
</p>

**[mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)** proved that a bash-only harness scores **>74% on SWE-bench Verified** without 25 custom tools. **`mini-swe-mcp`** brings that same philosophy to every MCP client—**strictly 2 tools** (`bash`, `job_manage`), inside a **hardened offline Docker/Podman sandbox**, over local **`stdio`** or remote **fail-closed OAuth 2.1 Streamable HTTP**.

> Independent MIT project inspired by [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent); not affiliated with the SWE-agent team. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## Quickstart

```bash
git clone https://github.com/w41k1t/mini-swe-mcp.git && cd mini-swe-mcp
docker compose build      # or: docker pull ghcr.io/w41k1t/mini-swe-sandbox:latest
pip install -e .
```

**Claude Code** (1 command):
```bash
claude mcp add mini-swe -- mini-swe-mcp stdio --workspace ~/mcp-workspace
```

**Claude Desktop / Cursor / Windsurf / VS Code / Zed** (`stdio`, zero OAuth setup):
```json
{
  "mcpServers": {
    "mini-swe": {
      "command": "mini-swe-mcp",
      "args": ["stdio", "--workspace", "/absolute/path/to/mcp-workspace"]
    }
  }
}
```
> Add `"--read-only"` for guaranteed read-only code review, `"--net"` for temporary package installs, or `"--traj-dir", "/path/to/trajs"` to record commands.

**Gemini App / ChatGPT Remote MCP** (Streamable HTTP + fail-closed OAuth 2.1):
```bash
mini-swe-mcp init             # Generates 0600 .env with random secrets & host UID/GID
docker compose up -d --build  # Starts hardened offline sandbox
mini-swe-mcp doctor           # Audits container hardening, UID log probe & OAuth
mini-swe-mcp serve            # Serves 127.0.0.1:8765/mcp behind cloudflared / Caddy
```

## Why 2 Tools Beat 25

| | **mini-swe-mcp** | Unsandboxed Bash MCP | Typical 20-Tool MCP | Cold `docker run` |
| --- | :---: | :---: | :---: | :---: |
| Tools in `tools/list` | **2 (`bash`, `job_manage`)** | 1–2 | 20–40+ | 1–2 |
| Schema overhead *(measured)* | **~1,198 tokens** *(4,792 chars)* | Low | ~3,300–15,000+ | Low |
| Hardened sandbox (`read_only`, `cap_drop=ALL`, `network=none`) | **Default** | No | Rarely | Yes |
| Latency + stateless subshell per call | **Fast (`docker exec`)** | Fast | N/A | Slow cold start |
| Background jobs + `setsid`/`/proc` child cleanup | **Yes** | Rarely | Rarely | Hard |
| Head/tail truncation + `:ro` 10 MB log slicing | **Yes** | No | Partial | No |
| Fail-closed OAuth 2.1 (PKCE + DCR) & `.traj.json` | **Yes** | No | No | No |

*Reproduce schema & latency numbers with `python benchmarks/token_overhead.py` and `python benchmarks/exec_latency.py` (`SERVER_INSTRUCTIONS` adds ~172 tokens).*

Tool output is structured plain text—never JSON-escaped `git diff` soup:

```text
status: completed
exit_code: 0
truncated: false
log_capped: false
elapsed_seconds: 0.14
log_path: /tmp/mini-swe-logs/job-8a1c3f02b9e41d77.log
---
src/app.py:42: return total + tax
```

## Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="mini-swe-mcp architecture" width="100%"/>
</p>

## What's Built In

- **Hardened container by default**: `read_only` rootfs, `cap_drop=ALL`, `no-new-privileges`, `network_mode=none`, `pids_limit=256`, `tmpfs /tmp (nosuid,nodev)`, non-root host UID/GID alignment, and workspace preflight refusing `/`, `$HOME`, `/etc/*`, `/var/run/*`, `~/.ssh` ([`docs/security.md`](docs/security.md)).
- **Bounded output + `:ro` log slicing**: Outputs >12,000 chars keep head 5k + tail 5k in memory; full logs (10 MB cap) mount read-only at `/tmp/mini-swe-logs/<job_id>.log` for `nl -ba | sed -n` slicing.
- **Real background jobs**: Commands exceeding `wait_seconds` (1–45s) move to background; `job_manage` polls (`status`) or kills both the `setsid` process group and detached `MINI_SWE_JOB_ID` children (`cancel`).
- **Fail-closed OAuth 2.1 (HTTP mode)**: PKCE S256, DCR redirect-host allowlist or static client, non-rotating sliding refresh tokens, SHA-256 hashed tokens/codes at rest, consent brute-force/Origin protection, and `HostCheckMiddleware` (`421`) ([`docs/remote-oauth.md`](docs/remote-oauth.md)).
- **Zero-token `mini-swe-agent` extras**: 3 opt-in MCP Prompts (`swe_solve`, `code_review`, `debug_failure`), read-only `sandbox://info` resource, and `0600` JSONL → `.traj.json` trajectory export ([`docs/trajectories.md`](docs/trajectories.md)).
- **Composable toolchains**: `--read-only`, `--net`, Node 24 (`docker-compose.node.yml`), `EXTRA_APT_PACKAGES`, and rootless Podman (`--docker-bin podman`) ([`docs/toolchains.md`](docs/toolchains.md)).

## CLI

```bash
mini-swe-mcp stdio --workspace ~/mcp-workspace [--read-only] [--net] [--traj-dir ./trajs]
mini-swe-mcp serve                                 # Streamable HTTP + OAuth 2.1 (default)
mini-swe-mcp init                                  # Interactive 0600 .env wizard
mini-swe-mcp doctor                                # Audit runtime, hardening, mounts & OAuth
mini-swe-mcp sandbox up|down|reset|status|shell    # Manage hardened sandbox container
mini-swe-mcp traj export <session.jsonl> -o out.traj.json
```

## Examples, Docs & Testing

- **Examples**: [Claude Desktop & Code](examples/claude-desktop/README.md) · [Gemini App (Web & Mobile)](examples/gemini-app/README.md) · [Python Client (`stdio`)](examples/python_client.py)
- **Docs**: [9 MCP Clients](docs/clients.md) · [Remote OAuth 2.1](docs/remote-oauth.md) · [Security Model](docs/security.md) · [Toolchains & Podman](docs/toolchains.md) · [Trajectories](docs/trajectories.md) · [Benchmarks](benchmarks/README.md)
- **Tests**: `.venv/bin/pytest -q -m 'not e2e'` (108 unit tests, no Docker) or `docker compose up -d --build && .venv/bin/pytest -q` (full E2E).

## License

MIT — see [`LICENSE`](LICENSE), [`CONTRIBUTING.md`](CONTRIBUTING.md), and [`SECURITY.md`](SECURITY.md).
