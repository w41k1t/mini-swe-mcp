# Security Model & Container Hardening

`mini-swe-mcp` is designed around **defense in depth**: assume the connected model may receive prompt-injected input from repository files, issue trackers, or web pages, and enforce isolation at the OS/container boundary—never via prompt instructions alone.

---

## 1. Container Isolation Boundary

Every command executed through `bash` runs inside a hardened container (`docker-compose.yml` or `mini-swe-mcp stdio` auto-managed container):

| Control | Setting | Why it matters |
| --- | --- | --- |
| **Root filesystem** | `read_only: true` | Prevents tampering with system binaries or persisting malware across restarts. |
| **Linux capabilities** | `cap_drop: [ALL]` | Strips raw sockets, `CAP_SYS_ADMIN`, `CAP_NET_RAW`, etc. |
| **Privilege escalation** | `no-new-privileges:true` | Blocks setuid/setgid elevation inside the sandbox. |
| **Network** | `network_mode: none` *(default)* | Prevents data exfiltration or reverse shells unless explicitly opted in (`--net`). |
| **User identity** | Non-root `UID:GID` aligned | No root inside container; files created in `/workspace` have your host UID/GID. |
| **Resource limits** | `mem_limit: 4g`, `cpus: 2.0`, `pids_limit: 256` | Mitigates fork bombs and memory exhaustion. |
| **Zombie reaping** | `init: true` | `docker-init` reaps orphaned child processes. |
| **Ephemeral `/tmp`** | `tmpfs /tmp:size=256m,mode=1777` | Bounded scratch space, wiped completely on container recreate (`sandbox reset`). |
| **Scoped mounts** | Only `/workspace` and `/tmp/mini-swe-logs:ro` | Never mounts `$HOME`, `~/.ssh`, `~/.aws`, `~/.config`, or `/var/run/docker.sock`. |

---

## 2. Workspace Safety Preflight

`mini-swe-mcp` validates the host workspace path before launching a managed container:
- **Hard-refuses** mounting `/`, `$HOME`, `/etc`, `/root`, `/var`, `/usr`, `/bin`, `/sbin`, `/proc`, `/sys`, `/dev`, `/boot`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.kube`, `~/.config`, or `~/.docker`.
- **Warns** if sensitive files (`.env`, `.env.local`, `id_rsa`, `id_ed25519`, `credentials.json`) exist in the workspace root.
- **Standalone clones over git worktrees**: Do not place a `git worktree` pointing to a parent repo outside `/workspace`; its `.git` pointer won't resolve inside the container. Use standalone clones inside `~/mcp-workspace/`.
- **Read-only code review**: Pass `--read-only` (or `docker-compose.review.yml`) to mount `/workspace:ro`. Prompt instructions alone are not a write boundary.

---

## 3. Process Cleanup Guarantees

Every `bash` command is launched via `setsid --wait` inside the container, writing its PGID synchronously to `/tmp/mini-swe-pids/<job_id>.pgid` **and** injecting `MINI_SWE_JOB_ID=<job_id>`.

On `job_manage(action="cancel")` or `timeout_seconds`:
1. Sends `SIGTERM` to `-<pgid>` and all `/proc/<pid>/environ` processes carrying `MINI_SWE_JOB_ID=<job_id>` (verifying `/proc/<pid>/stat` `starttime` before signaling to narrow PID-reuse windows).
2. Waits up to 3 seconds for clean exit, then escalates to `SIGKILL` on both the process group and any remaining env-tagged processes.
3. Cleans up the `.pgid` file.

> Edge case: A command that intentionally runs `env -i setsid ...` can evade the env-tag scan while still remaining confined to the sandbox container. Run `mini-swe-mcp sandbox reset` (or `docker compose up -d --force-recreate`) to guarantee a fresh process table and clean `/tmp`.

---

## 4. Log & Output Safety

- Full output is streamed host-side to `MINI_SWE_LOG_DIR/<job_id>.log` (mode `0600`) with a **10 MB hard byte cap** (`LOG_CAP_BYTES`) to prevent disk exhaustion.
- The log directory is mounted **read-only** (`:ro`) into the container at `/tmp/mini-swe-logs`.
- At server startup, `DockerRunner.check_ready()` writes a random `0600` probe file on the host and reads it from inside the container, failing fast if mounts or UID/GID alignment are misconfigured.
- Expired job logs and `.pgid` files are pruned automatically on a TTL loop (`JOB_TTL_SECONDS`, default 1 hour).

---

## 5. HTTP & OAuth Security

- Remote HTTP mode binds strictly to loopback (`127.0.0.1` / `localhost` / `::1`) and relies on `cloudflared` or Caddy for TLS.
- `HostCheckMiddleware` + MCP `TransportSecuritySettings` block DNS rebinding and unrecognized `Host`/`Origin` headers with `421`.
- `/oauth/consent` sets `Cache-Control: no-store`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, strict CSP, checks same-origin `Origin` on `POST`, and enforces per-request and global password brute-force limits.
- See [`SECURITY.md`](../SECURITY.md) for responsible disclosure instructions.
