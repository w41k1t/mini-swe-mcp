# Benchmarks

Reproducible benchmarks for `mini-swe-mcp`'s two core claims:

1. **Minimal tool-schema token overhead** (2 tools vs typical 20-tool coding MCP servers)
2. **Low command latency** (persistent hardened container + stateless `docker exec` vs cold `docker run --rm`)

## 1. Tool-Schema Token Overhead (no Docker required)

```bash
python benchmarks/token_overhead.py
python benchmarks/token_overhead.py --json
```

Inspects the live `tools/list` JSON schema exposed by `mini-swe-mcp` (`bash` + `job_manage`) and compares it directly against a representative 20-tool coding MCP setup (filesystem + grep + git + shell).

## 2. Stateless Execution Latency (requires running sandbox container)

```bash
docker compose up -d --build
python benchmarks/exec_latency.py --iterations 20
```

Times 20 consecutive stateless commands (`echo ok`) via `docker exec` into the hardened persistent container versus cold `docker run --rm` with identical security flags (`--read-only`, `--cap-drop ALL`, `--security-opt no-new-privileges:true`, `--network none`, `--init`, `--pids-limit 256`, `--tmpfs /tmp:size=256m,mode=1777`).
