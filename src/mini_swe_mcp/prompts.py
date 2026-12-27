SERVER_INSTRUCTIONS = """\
You are connected to mini-swe-mcp, a minimal coding harness running commands inside an isolated Docker sandbox.
The sandbox exposes only /workspace (your mounted git checkouts) and a read-only /tmp/mini-swe-logs directory.
You have exactly two tools:
- bash: run a shell command, with an optional cwd and bounded synchronous wait; long commands become background jobs.
- job_manage: inspect, list, or cancel background jobs.

Each bash call is a fresh stateless subshell. Always inspect output, verify edits with tests and `git diff`, and
avoid dumping large files or logs into the conversation. If bash returns status: running, use job_manage instead of
resubmitting the same command.
"""

BASH_TOOL_DESCRIPTION = """\
Execute a shell command inside an isolated, resource-limited Docker sandbox. Repository checkouts are mounted
under /workspace. You cannot access the host filesystem, other projects, SSH keys, or Docker.

## Execution model (important)
- Every call runs in a NEW stateless subshell. `cd`, exported variables, shell functions, and background shell
  state do NOT persist between calls.
- Pass an absolute container path in `cwd` (for example `/workspace/my-repo/src`); it must resolve inside
  `/workspace`. The default is `/workspace`. Alternatively chain steps in one call: `cd /workspace/repo && ...`.
- stdin is closed (non-interactive). Commands like `vim`, `less`, `git add -p`, or anything waiting for keyboard
  input will fail or hang. Use non-interactive flags (`git --no-pager`, `-y`, `--batch`, etc.).
- The container has no outbound network by default. Do not rely on downloading dependencies unless the operator enabled it.

## Recommended workflow
1. Explore first: use `rg`, `fd`/`find`, and targeted line ranges instead of reading whole trees.
   Example: `rg -n "pattern" .` or `nl -ba path/to/file.py | sed -n '120,220p'`.
2. Reproduce the bug or establish a baseline with a small test command.
3. Edit precisely. Prefer inline `python3` for exact string replacement (safer than `sed` escaping):
   `python3 - <<'PY' ... PY`
   Inspect the before/after diff immediately.
4. Verify with the relevant test suite, edge cases, and `git diff` / `git status`.

## Reading files and logs without flooding context
- NEVER `cat` large files or print an unbounded log. Read slices with line numbers.
- Output is truncated at roughly 12,000 characters: when truncated, you receive the first 5,000 and last 5,000
  characters with a marker showing how many characters were omitted.
- The complete stream (up to a 10 MB hard cap) is written to the host-side `log_path`, mounted read-only in the
  container at `/tmp/mini-swe-logs/<job_id>.log`. Read specific sections with:
  `nl -ba /tmp/mini-swe-logs/<job_id>.log | sed -n '200,320p'`
- If the response says `log_capped: true`, writing stopped at the hard cap; narrow your command output and rerun
  if you need the missing portion.
- The log directory is read-only inside the sandbox; read it freely, but write scratch files to /tmp or /workspace.

## Parameters
- `command` (required): one non-empty shell command. Pipes, `&&`, heredocs, and inline Python are supported.
- `cwd` (optional): absolute working directory inside `/workspace` (default `/workspace`).
- `wait_seconds` (default 20, range 1..45): how long to wait synchronously. If the command is still running after
  this, the tool returns `status: running` plus a `job_id`; the process keeps running in the background.
- `timeout_seconds` (default 300, range 5..900): hard wall-clock limit for the whole task. On timeout the sandbox
  terminates the process group and returns `status: timeout` (exit_code 124).

## Output format
Responses are structured plain text, not JSON:
  status: completed | running | timeout | cancelled | failed | error
  exit_code: ...
  truncated: true|false
  log_path: /tmp/mini-swe-logs/<job_id>.log
  ...
  ---
  <raw command output>

## Background jobs
If a response has `status: running`, do NOT submit the same command again. Call
`job_manage(action="status", job_id="...")` to poll (optionally with wait_seconds for long polling) or
`job_manage(action="cancel", job_id="...")` to terminate the process group. While a job is still running,
status returns only the tail of its output (about 2,500 characters); once completed you receive the full
head/tail-truncated result and log path.
"""

JOB_MANAGE_TOOL_DESCRIPTION = """\
Inspect, list, or cancel background commands started by the bash tool. Jobs survive across HTTP requests
because the server tracks them even though the MCP transport is stateless.

## Actions
- `action="status"` (requires `job_id`): return current status, exit_code, log_path, truncation metadata, and
  output. While running, only the last ~2,500 characters are returned. Use `wait_seconds` (0..30, default 10)
  to long-poll until the job finishes or the wait expires. Once completed/timeout/cancelled, the full
  head/tail-truncated output is returned.
- `action="cancel"` (requires `job_id`): terminate the job's process group and all sandbox processes carrying
  its job tag. Waits briefly for cleanup, then returns the final job status.
- `action="list"` (no `job_id`): list running jobs and jobs finished within the one-hour TTL, newest first.

## Output format
Structured plain text with a header (`status`, `job_id`, `exit_code`, `truncated`, `log_path`, `log_capped`,
`elapsed_seconds`, `omitted_chars`, ...) followed by a `---` separator and raw output. Read omitted sections
of the complete log with `nl -ba <log_path> | sed -n 'start,endp'` inside the sandbox. Do not resubmit a
running job's command; poll or cancel it instead.
"""
