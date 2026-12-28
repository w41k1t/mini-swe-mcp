# Trajectory Recording & `.traj.json` Export

Inspired by `mini-swe-agent`'s linear trajectory format, `mini-swe-mcp` can record every sandbox command into append-only `0600` JSONL logs and export them as `.traj.json` files for **auditing, debugging, evaluation, or SFT/RL datasets**.

---

## 1. Enabling Recording

### In `stdio` mode
```bash
mini-swe-mcp stdio --workspace ~/mcp-workspace --traj-dir ./data/trajectories
```

### In HTTP `serve` mode
Set in `.env` (or pass `--traj-dir`):
```dotenv
MINI_SWE_TRAJECTORY_DIR=/path/to/mini-swe-mcp/data/trajectories
```

Each server run creates a new session file `<traj-dir>/session-YYYYMMDD-HHMMSS-<id>.jsonl` with permissions `0600`.

---

## 2. JSONL Event Schema

Every finished `bash` job (`completed`, `timeout`, `cancelled`, `failed`) appends one JSON object:

```json
{
  "schema_version": 1,
  "timestamp": 1766850000.123,
  "iso_time": "2026-12-28T02:30:00+00:00",
  "session_id": "session-20261228-023000-a1b2c3d4",
  "job_id": "job-8a1c3f02b9e41d77",
  "tool": "bash",
  "cwd": "/workspace/my-repo",
  "command": "pytest -q tests/test_parser.py",
  "status": "completed",
  "exit_code": 0,
  "elapsed_seconds": 0.412,
  "truncated": false,
  "omitted_chars": 0,
  "log_capped": false,
  "log_path": "/tmp/mini-swe-logs/job-8a1c3f02b9e41d77.log",
  "output": ".... [100%]\n4 passed in 0.18s\n"
}
```

Outputs recorded in JSONL are bounded by `OUTPUT_MAX_CHARS` (head/tail truncated), so audit logs stay compact and safe even if a command emits megabytes of output.

---

## 3. Exporting to `mini-swe-agent`-Style `.traj.json`

```bash
mini-swe-mcp traj export data/trajectories/session-20261228-023000-a1b2c3d4.jsonl \
  -o session.traj.json
```

The exported `.traj.json` contains a clean linear `messages` array (`system` → `assistant` fenced bash block → `user` `<returncode>`/`<output>` observation) compatible with downstream evaluation and training pipelines:

```json
{
  "trajectory_format": "mini-swe-mcp-v1",
  "info": {
    "mini_swe_mcp_version": "0.2.0",
    "session_id": "session-20261228-023000-a1b2c3d4",
    "total_steps": 6,
    "exported_at": "2026-12-28T02:35:00+00:00"
  },
  "messages": [
    { "role": "system", "content": "..." },
    { "role": "assistant", "content": "```bash\n# cwd: /workspace/my-repo\nrg -n \"bug\" src/\n```" },
    { "role": "user", "content": "<returncode>0</returncode>\n<status>completed</status>\n<output>\n...\n</output>" }
  ]
}
```
