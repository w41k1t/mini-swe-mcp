# Contributing to `mini-swe-mcp`

Thank you for helping improve `mini-swe-mcp`! Before opening a PR, please keep our core design invariants in mind:

## Core Design Principles

1. **Strictly 2 tools in `tools/list` (`bash` and `job_manage`)**: Please do not add specialized file, grep, or git tools. Simplicity and minimal schema overhead are the entire thesis of the project.
2. **Container-isolated by default**: Every command runs inside a hardened container (`read_only`, `cap_drop=ALL`, `no-new-privileges`, `network_mode=none`, non-root UID/GID). Do not weaken default isolation or add host-execution shortcuts.
3. **Fail-closed remote HTTP**: Streamable HTTP mode (`serve`) must refuse to start without valid OAuth 2.1 configuration and loopback binding.
4. **Minimal dependencies & hackable code**: Keep Python code clean, modern (3.11+), strongly typed, and free of heavy agent frameworks.

## Development Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'

# Lint & unit tests (no Docker required)
.venv/bin/ruff check src tests benchmarks
.venv/bin/pytest -q -m 'not e2e'

# Full Docker E2E tests
docker compose up -d --build
.venv/bin/pytest -q
```

## Pull Request Checklist

- [ ] Unit tests added/updated and passing (`pytest -q -m 'not e2e'`).
- [ ] `ruff check src tests benchmarks` passes with zero warnings.
- [ ] `tools/list` still returns strictly `bash` and `job_manage`.
- [ ] Documentation (`README.md`, `docs/`) updated if CLI flags, env vars, or security behavior changed.
- [ ] No secrets, `.env` files, or private tokens included.
