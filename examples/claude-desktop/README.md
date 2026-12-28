# Using `mini-swe-mcp` from Claude Desktop (or Claude Code)

This example connects Claude Desktop to a hardened, offline Docker sandbox exposing **only** `~/mcp-workspace`.

## 1. Prepare a clean workspace

Put only the repositories you want Claude to work on inside `~/mcp-workspace` (standalone clones, no SSH keys or `.env` secrets):

```bash
mkdir -p ~/mcp-workspace
git clone https://github.com/your-org/your-repo.git ~/mcp-workspace/your-repo
```

Pull or build the sandbox image once:

```bash
docker pull ghcr.io/w41k1t/mini-swe-sandbox:latest
# or from a local checkout: docker compose build
```

## 2. Configure Claude Desktop

Copy [`claude_desktop_config.json`](claude_desktop_config.json) into:
- **macOS**: `~/Library/Application Support/Claude/claude_desktop_config.json`
- **Linux**: `~/.config/Claude/claude_desktop_config.json`

Replace `/absolute/path/to/mcp-workspace` with your real path (for example `/Users/alice/mcp-workspace`) and restart Claude Desktop.

> **Tip**: If `mini-swe-mcp` is installed inside a virtualenv, use its full path (for example `/Users/alice/mini-swe-mcp/.venv/bin/mini-swe-mcp`).

For **Claude Code**, it's a single command:

```bash
claude mcp add mini-swe -- mini-swe-mcp stdio --workspace ~/mcp-workspace
```

## 3. Example Conversation

> **You**: In `/workspace/your-repo`, find why `test_invoice_total` fails, fix it cleanly, and show me `git diff`.

**Step 1 — Claude reproduces the failure (`bash`)**:
```json
{ "command": "pytest -q tests/test_invoice.py", "cwd": "/workspace/your-repo" }
```
```text
status: completed
exit_code: 1
truncated: false
log_capped: false
elapsed_seconds: 0.41
log_path: /tmp/mini-swe-logs/job-1a2b3c4d5e6f7890.log
---
FAILED tests/test_invoice.py::test_invoice_total - AssertionError: assert 107.99 == 108.00
```

**Step 2 — Claude inspects only the relevant lines (`bash`)**:
```json
{ "command": "rg -n 'def calculate_total' src/ && nl -ba src/billing.py | sed -n '35,60p'", "cwd": "/workspace/your-repo" }
```

**Step 3 — Claude applies a minimal edit with inline Python and verifies (`bash`)**:
```json
{
  "command": "python3 - <<'PY'\nfrom pathlib import Path\np = Path('src/billing.py')\np.write_text(p.read_text().replace('round(subtotal * rate, 2)', 'round(subtotal * rate + 1e-9, 2)'))\nPY\npytest -q && git diff",
  "cwd": "/workspace/your-repo"
}
```
```text
status: completed
exit_code: 0
truncated: false
log_capped: false
elapsed_seconds: 0.68
log_path: /tmp/mini-swe-logs/job-9f8e7d6c5b4a3210.log
---
14 passed in 0.24s
diff --git a/src/billing.py b/src/billing.py
...
```

**When a test suite runs longer than `wait_seconds`**:
`bash` automatically returns `status: running` with a `job_id`, and Claude polls with `job_manage(action="status", job_id="...", wait_seconds=15)` or cancels with `job_manage(action="cancel", job_id="...")`.

**When output exceeds 12,000 characters**:
Claude sees the first 5,000 + last 5,000 characters plus `log_path: /tmp/mini-swe-logs/<job_id>.log` (mounted read-only) and inspects exact omitted lines with:
```bash
nl -ba /tmp/mini-swe-logs/<job_id>.log | sed -n '220,280p'
```
