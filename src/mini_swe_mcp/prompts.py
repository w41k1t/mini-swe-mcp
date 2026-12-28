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

## Execution model
- Every call runs in a NEW stateless subshell. `cd`, exported variables, shell functions, and background shell
  state do NOT persist between calls.
- Pass an absolute container path in `cwd` (for example `/workspace/my-repo/src`); it must resolve inside
  `/workspace` (default `/workspace`). Alternatively chain steps in one call: `cd /workspace/repo && ...`.
- stdin is closed (non-interactive). Avoid `vim`, `less`, `git add -p`, or prompts waiting for keyboard input.
  Use non-interactive flags (`git --no-pager`, `-y`, `--batch`).
- No outbound network by default. Do not assume packages can be downloaded unless the operator enabled networking.

## Recommended workflow
1. Explore first with `rg`, `fd`/`find`, and bounded line ranges instead of dumping entire files:
   `rg -n "pattern" .` or `nl -ba path/to/file.py | sed -n '120,220p'`
2. Reproduce the issue or run a targeted baseline test.
3. Edit precisely. Prefer inline `python3` for exact string replacement (safer than `sed` escaping):
   `python3 - <<'PY' ... PY`
4. Verify with relevant tests, edge cases, and `git diff` / `git status`.

## Bounded output and log slicing
- Never `cat` huge files or unbounded logs. Output above ~12,000 chars keeps the first 5,000 + last 5,000 chars
  with an omission marker pointing to `/tmp/mini-swe-logs/<job_id>.log` (mounted read-only, capped at 10 MB).
- Read omitted sections with `nl -ba /tmp/mini-swe-logs/<job_id>.log | sed -n '200,320p'`.
- If `log_capped: true`, narrow your command output and rerun. Write scratch files to `/tmp` or `/workspace`.

## Parameters & background jobs
- `command` (required): single shell command (pipes, `&&`, heredocs, inline Python supported).
- `cwd` (optional): absolute path inside `/workspace` (default `/workspace`).
- `wait_seconds` (1..45, default 20): synchronous wait before moving to background (`status: running` + `job_id`).
- `timeout_seconds` (5..900, default 300): hard wall-clock limit; kills the process group (`status: timeout`, exit 124).
- Output is structured plain text (`key: value` header, `---`, raw output).
- If `status: running`, do NOT resubmit the command; poll or cancel it via `job_manage`.
"""

JOB_MANAGE_TOOL_DESCRIPTION = """\
Inspect, list, or cancel background commands started by `bash`. Jobs survive across stateless HTTP requests.

## Actions
- `status` (requires `job_id`): returns status, exit_code, log_path, truncation metadata, and output. While
  running, returns only the last ~2,500 chars; pass `wait_seconds` (0..30, default 10) to long-poll. Once finished,
  returns full head/tail-truncated output.
- `cancel` (requires `job_id`): terminates the job's process group and all env-tagged sandbox processes.
- `list` (no `job_id`): lists running jobs and jobs completed within the TTL (default 1 hour), newest first.

Responses use structured plain text (`header` + `---` + raw output). Read omitted log lines with
`nl -ba <log_path> | sed -n 'start,endp'`. Never resubmit a running command; poll or cancel it instead.
"""

SWE_SOLVE_PROMPT_TEMPLATE = """\
Solve the following software engineering task inside the /workspace sandbox using the disciplined mini-swe workflow.

Task:
{task}
{repo_section}
Follow these steps strictly using only `bash` and `job_manage`:
1. **Orient**: Inspect repository layout and git status (`git status -sb`, `fd`, `rg`). Do not dump large files.
2. **Reproduce**: Find and run the narrowest test or command that reproduces the bug or establishes a baseline.
3. **Read precisely**: Inspect only relevant slices with `nl -ba <file> | sed -n 'start,endp'`.
4. **Edit minimally**: Apply focused changes (prefer inline `python3` scripts for exact edits over fragile `sed`).
5. **Verify**: Re-run the targeted test, run the broader affected test suite, and review `git diff` + `git status`.
6. **Report**: Summarize the root cause, the exact files/lines changed, and the verification commands + results.
"""

CODE_REVIEW_PROMPT_TEMPLATE = """\
Perform a thorough, read-only code review in the /workspace sandbox. Do NOT modify any repository files.

Review target:
{target}

Workflow:
1. Inspect the relevant diff or files using `git diff`, `git log`, `rg`, and bounded `nl -ba | sed -n` slices.
2. Focus on real bugs, security vulnerabilities, race conditions, error-handling gaps, edge cases, and test coverage.
3. Avoid nitpicking formatting unless it impacts correctness or maintainability.
4. Report findings grouped by severity (Critical / High / Medium / Low) with exact `path:line` citations and
   concrete remediation suggestions.
"""

DEBUG_FAILURE_PROMPT_TEMPLATE = """\
Diagnose the failing command, test, or build inside the /workspace sandbox without flooding context.

Failure description:
{symptom}

Workflow:
1. Reproduce the failure with the smallest possible command (use `wait_seconds` and `job_manage` for long runs).
2. If output is truncated, inspect the exact error lines from `/tmp/mini-swe-logs/<job_id>.log` using
   `rg -n` and `nl -ba <log_path> | sed -n 'start,endp'`.
3. Trace the failure to its root cause in source code and verify your hypothesis with a targeted check.
4. Present the root cause with exact `file:line` references and a minimal, verified fix plan (or fix if requested).
"""
