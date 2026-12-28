<p align="center">
  <img src="assets/banner.svg" alt="mini-swe-mcp — The mini-swe-agent philosophy, as a hardened 2-tool Docker MCP server" width="100%"/>
</p>

<p align="center">
  <a href="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml"><img src="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"/></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+"/>
  <img src="https://img.shields.io/badge/MCP-2.x%20stdio%20%2B%20Streamable%20HTTP-34d399.svg" alt="MCP 2.x"/>
  <img src="https://img.shields.io/badge/tools-strictly%202-38bdf8.svg" alt="Strictly 2 Tools"/>
  <img src="https://img.shields.io/badge/sandbox-Docker%20Hardened-fbbf24.svg" alt="Docker Hardened"/>
</p>

<p align="center">
  <strong>English</strong> · <a href="README.zh-TW.md">繁體中文</a> · <a href="docs/clients.md">Client Setup</a> · <a href="docs/remote-oauth.md">Remote OAuth 2.1</a> · <a href="docs/security.md">Security Model</a> · <a href="benchmarks/README.md">Benchmarks</a>
</p>

---

**[mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)** proved that a radically simple **bash-only** coding harness scores **>74% on SWE-bench Verified** without 25 brittle custom tools.

**`mini-swe-mcp`** brings that exact philosophy to **every MCP client**—Claude Desktop, Claude Code, Cursor, Windsurf, VS Code, Zed, OpenCode, Gemini App, and ChatGPT—backed by a **hardened Docker/Podman sandbox**, bulletproof background jobs, streaming log slicing, `.traj.json` trajectory export, and **fail-closed OAuth 2.1** for remote HTTPS.

> Independent project inspired by [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent) (MIT); not affiliated with the SWE-agent team. See [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

---

## Why 2 Tools Beat 25

Most coding MCP servers bloat your context with 20–40 bespoke schemas (`read_file`, `edit_file`, `grep`, `git_diff`, `git_commit`, …) **and** execute directly on your host filesystem. `mini-swe-mcp` exposes **strictly two tools**—`bash` and `job_manage`—inside an isolated container:

| Capability | **mini-swe-mcp** | Unsandboxed Bash MCP | Typical 20-Tool MCP | Cold `docker run` MCP |
| --- | :---: | :---: | :---: | :---: |
| Tools in `tools/list` | **2 (`bash`, `job_manage`)** | 1–2 | 20–40+ | 1–2 |
| Tool-schema overhead | **~1,198 tokens** *(measured)* | Low | 3,300–15,000+ tokens | Low |
| Hardened isolation (`read_only`, `cap_drop=ALL`, `network=none`) | **Yes (default)** | No | Rarely | Yes |
| Command latency | **Fast (`docker exec` into warm container)** | Fast | Fast | Slow cold container start |
| Stateless subshell per call | **Yes** | Varies | N/A | Yes |
| Background jobs + runaway child cleanup (`setsid` + `/proc` tag) | **Yes** | Rarely | Rarely | Hard |
| Head/tail truncation + 10 MB `:ro` log slicing | **Yes** | No | Partial | No |
| Remote HTTPS with fail-closed OAuth 2.1 (PKCE + DCR) | **Yes** | No | Rarely | No |
| `mini-swe-agent` `.traj.json` trajectory export | **Yes** | No | No | No |

---

## 30-Second Quickstart

### 1. Build (or pull) the hardened sandbox image & install

```bash
git clone https://github.com/w41k1t/mini-swe-mcp.git
cd mini-swe-mcp
docker compose build          # or: docker pull ghcr.io/w41k1t/mini-swe-sandbox:latest
pip install -e .              # or once published on PyPI: uvx mini-swe-mcp stdio --workspace ~/mcp-workspace
```

### 2. Connect your favorite MCP client

#### Claude Code (1 command)
```bash
claude mcp add mini-swe -- mini-swe-mcp stdio --workspace ~/mcp-workspace
```

#### Claude Desktop / Cursor / Windsurf / Zed (`stdio`, zero OAuth ceremony)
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
> Add `"--read-only"` for guaranteed read-only code review, `"--net"` to temporarily allow package installs, or `"--traj-dir", "/path/to/trajectories"` to record every command for audit or SFT/RL export.

#### Gemini App / ChatGPT Remote MCP (Streamable HTTP + Fail-Closed OAuth 2.1)
```bash
mini-swe-mcp init             # Generates .env (0600) with random secrets & host UID/GID
docker compose up -d --build  # Starts hardened offline sandbox container
mini-swe-mcp doctor           # Verifies Docker hardening, UID log probe & OAuth config
mini-swe-mcp serve            # Serves stateless Streamable HTTP on 127.0.0.1:8765/mcp
```
Point your `cloudflared` Named Tunnel (or Caddy) at `http://127.0.0.1:8765` and connect `https://mcp.example.com/mcp`. Full step-by-step setup for **9 MCP clients** is in [`docs/clients.md`](docs/clients.md) and [`docs/remote-oauth.md`](docs/remote-oauth.md).

---

## Architecture

<p align="center">
  <img src="assets/architecture.svg" alt="mini-swe-mcp architecture" width="100%"/>
</p>

---

## What Makes It Production-Hardened

### 1. Persistent Hardened Sandbox + Stateless `docker exec`
- Avoids cold `docker run` overhead while launching a **fresh stateless subshell** on every `bash` call (`cd` and local exports never leak across calls).
- Hardened out of the box: `read_only` rootfs, `cap_drop: [ALL]`, `no-new-privileges`, `network_mode: none`, `init: true`, `mem_limit: 4g`, `cpus: 2.0`, `pids_limit: 256`, `tmpfs /tmp (256m)`, and **non-root UID/GID aligned** with your host user so created files never end up owned by `root`.
- **Workspace safety preflight**: refuses to mount `/`, `$HOME`, `/etc`, `~/.ssh`, `~/.aws`, or `~/.docker`, and warns if `.env` or key files sit in the workspace root.

### 2. Plain-Text Responses + Streaming Head/Tail Truncation + `:ro` Log Slicing
Tool responses use **structured plain text** (never JSON-escaped `git diff` soup):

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

- Output exceeding **12,000 chars** keeps the **first 5,000 + last 5,000 chars** in bounded memory via a streaming ring buffer.
- The complete stream (up to a **10 MB hard cap**) is written host-side and mounted **read-only** at `/tmp/mini-swe-logs/<job_id>.log` so the model can inspect exact omitted slices with `nl -ba /tmp/mini-swe-logs/<job_id>.log | sed -n '200,320p'`.
- Non-interactive by default (`stdin=DEVNULL`, `TERM=dumb`, `NO_COLOR=1`, `CI=1`, `PAGER=cat`, `GIT_PAGER=cat`) so `less` or `git` pagers never hang a session.

### 3. Bulletproof Background Jobs & Runaway Process Cleanup
- `bash` waits synchronously for `wait_seconds` (1..45, default 20). Long builds/tests seamlessly transition to background and return `status: running` + `job_id`.
- `job_manage(action="status" | "cancel" | "list")` supports long polling (`wait_seconds: 0..30`).
- Every command starts in its own `setsid` session/process group **and** carries a unique `MINI_SWE_JOB_ID` environment tag. `cancel` and hard `timeout_seconds` terminate both the process group **and** detached child processes found via `/proc/*/environ` with PID-reuse protection.

### 4. Fail-Closed OAuth 2.1 for Remote HTTPS
- Built-in OAuth 2.1 Authorization Server + Resource Server: **PKCE S256**, **Dynamic Client Registration (RFC 7591)** restricted by a fail-closed redirect host allowlist, **static client** support, `/revoke` (RFC 7009), and **non-rotating sliding refresh tokens** (Persistent Linking).
- Tokens and auth codes are stored **SHA-256 hashed at rest** (`0600`). HTTP mode binds strictly to loopback (`127.0.0.1`), enforces `HostCheckMiddleware` (`421 Misdirected Request`) + MCP `TransportSecuritySettings` DNS rebinding protection, rate-limits DCR and consent password attempts, and refuses to start if secrets are weak or placeholders.

---

## `mini-swe-agent` Superpowers (Zero Extra Tool Tokens)

While `tools/list` stays **strictly 2 tools (`bash`, `job_manage`)**, `mini-swe-mcp` ships three zero-token-cost ergonomics inspired directly by `mini-swe-agent`:

1. **Opt-in MCP Prompts** (available as slash commands in Claude Desktop, Claude Code, Cursor, Zed; 0 tokens unless invoked):
   - `swe_solve` — disciplined *explore → reproduce → minimal patch → test → `git diff`* loop
   - `code_review` — read-only bug/security audit with exact `file:line` citations
   - `debug_failure` — bounded log-slicing triage for failing tests or builds
2. **Read-Only MCP Resource (`sandbox://info`)** — lets clients inspect workspace mode (`rw`/`ro`), network state, limits, and active job count without spending a `bash` call.
3. **Audit & `.traj.json` Trajectory Export** — pass `--traj-dir ./trajectories` (or `MINI_SWE_TRAJECTORY_DIR`) to record every command as `0600` JSONL, then export `mini-swe-agent`-style linear trajectories for debugging or SFT/RL:
   ```bash
   mini-swe-mcp traj export trajectories/session-*.jsonl -o session.traj.json
   ```

---

## Composable Sandbox Modes & Toolchains

| Mode | Command |
| --- | --- |
| **Offline coding (default)** | `mini-swe-mcp stdio --workspace ~/mcp-workspace` |
| **Guaranteed read-only review** | `mini-swe-mcp stdio --workspace ~/mcp-workspace --read-only` *(or `docker-compose.review.yml`)* |
| **Temporary outbound network** | `mini-swe-mcp stdio --workspace ~/mcp-workspace --net` *(or `docker-compose.net.yml`)* |
| **Node.js 24 toolchain** | `docker compose -f docker-compose.yml -f docker-compose.node.yml up -d --build` |
| **Extra Debian packages (Go, Rust, Java…)** | Set `EXTRA_APT_PACKAGES="golang-go cargo"` in `.env` and rebuild |
| **Podman runtime** | Pass `--docker-bin podman` (or `DOCKER_BIN=podman`) |

---

## CLI Reference

```bash
mini-swe-mcp                     # Start Streamable HTTP + OAuth 2.1 server (alias for `serve`)
mini-swe-mcp serve               # Start Streamable HTTP + OAuth 2.1 server
mini-swe-mcp stdio --workspace . # Start local stdio MCP server (auto-starts hardened sandbox)
mini-swe-mcp init                # Interactive wizard: generates 0600 .env with random secrets
mini-swe-mcp doctor              # Audit Docker/Podman, container hardening, log probe & OAuth
mini-swe-mcp sandbox up|down|reset|status|shell
mini-swe-mcp traj export <file.jsonl> -o <out.traj.json>
```

---

## Reproducible Benchmarks

Run directly from the repository (see [`benchmarks/README.md`](benchmarks/README.md)):

```bash
python benchmarks/token_overhead.py          # No Docker required
python benchmarks/exec_latency.py --iterations 20
```

Measured `tools/list` schema overhead (`python benchmarks/token_overhead.py`; `SERVER_INSTRUCTIONS` adds ~172 tokens, for ~1,370 total):

| Server Surface | Tools | Schema Chars | Est. Schema Tokens |
| --- | ---: | ---: | ---: |
| **mini-swe-mcp** (`bash`, `job_manage`) *(measured)* | **2** | **4,792** | **~1,198** |
| Minimal 20-tool coding MCP baseline *(measured)* | 20 | 13,199 | ~3,300 |
| Multi-server MCP stack (30–50 tools) *(illustrative)* | 30–50 | ~32,000–60,000+ | ~8,000–15,000+ |

---

## Examples & Walkthroughs

Ready-to-run examples showing real end-to-end conversations, config files, and programmatic usage:
- **[Claude Desktop & Claude Code (`examples/claude-desktop/`)](examples/claude-desktop/README.md)** — Drop-in `claude_desktop_config.json` (writable + `--read-only` review servers) and a full bug-fix + log-slicing walkthrough.
- **[Gemini App Web & Mobile (`examples/gemini-app/`)](examples/gemini-app/README.md)** — Step-by-step `mini-swe-mcp init` + `cloudflared` + OAuth 2.1 consent walkthrough and mobile coding/review prompts.
- **[Programmatic Python Client (`examples/python_client.py`)](examples/python_client.py)** — 45-line MCP `stdio` client listing tools/prompts, reading `sandbox://info`, and executing a command in a read-only sandbox.

---

## Documentation

- **[Client Setup Guide (`docs/clients.md`)](docs/clients.md)** — Claude Desktop, Claude Code, Cursor, Windsurf, VS Code, Zed, OpenCode, Gemini App, ChatGPT.
- **[Remote HTTPS & OAuth 2.1 (`docs/remote-oauth.md`)](docs/remote-oauth.md)** — DCR vs Static Client, `cloudflared` / Caddy, `httpHostHeader`, troubleshooting `421`/`401`.
- **[Security Model (`docs/security.md`)](docs/security.md)** — Threat model, container hardening, UID/GID alignment, process cleanup guarantees.
- **[Custom Toolchains & Podman (`docs/toolchains.md`)](docs/toolchains.md)** — Node 24, Go, Rust, `EXTRA_APT_PACKAGES`, Podman.
- **[Trajectories & Audit Logs (`docs/trajectories.md`)](docs/trajectories.md)** — JSONL schema and `.traj.json` export for SFT/RL.
- **[繁體中文完整指南 (`README.zh-TW.md`)](README.zh-TW.md)** — Traditional Chinese documentation.

---

## Development & Testing

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Fast unit tests (no Docker required)
.venv/bin/pytest -q -m 'not e2e'

# Full suite including live hardened Docker E2E tests
docker compose up -d --build
.venv/bin/pytest -q
```

See [`CONTRIBUTING.md`](CONTRIBUTING.md) for guidelines and [`SECURITY.md`](SECURITY.md) for vulnerability reporting.

## License

MIT — see [`LICENSE`](LICENSE) and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
