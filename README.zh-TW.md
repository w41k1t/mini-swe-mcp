<p align="center">
  <img src="assets/banner.svg" alt="mini-swe-mcp — 以 mini-swe-agent 哲學打造的 2-Tool Docker 硬化 MCP Server" width="100%"/>
</p>

<p align="center">
  <a href="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml"><img src="https://github.com/w41k1t/mini-swe-mcp/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT License"/></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+"/>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>繁體中文</strong> · <a href="docs/clients.md">客戶端設定</a> · <a href="docs/remote-oauth.md">OAuth 2.1</a> · <a href="docs/security.md">安全模型</a> · <a href="examples/claude-desktop/README.md">範例</a>
</p>

**[mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)** 證明了只靠 `bash` 就能在 **SWE-bench Verified 拿下 >74%**，完全不需要 25 顆臃腫的自訂工具。**`mini-swe-mcp`** 將這套極簡哲學帶到所有 MCP 客戶端——`tools/list` **嚴格只暴露 2 顆工具**（`bash`、`job_manage`），所有指令在**離線硬化 Docker/Podman 沙盒**中執行，同時支援本機 **`stdio`** 與遠端 **fail-closed OAuth 2.1 Streamable HTTP**。

> 本專案受 [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)（MIT）啟發，與 SWE-agent 團隊無官方關聯；詳見 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。

## 快速開始

```bash
git clone https://github.com/w41k1t/mini-swe-mcp.git && cd mini-swe-mcp
docker compose build      # 或：docker pull ghcr.io/w41k1t/mini-swe-sandbox:latest
pip install -e .
```

**Claude Code**（一行加入）：
```bash
claude mcp add mini-swe -- mini-swe-mcp stdio --workspace ~/mcp-workspace
```

**Claude Desktop / Cursor / Windsurf / VS Code / Zed**（本機 `stdio`，零 OAuth 設定）：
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
> 加上 `"--read-only"` 切換唯讀 review 模式、`"--net"` 暫時開放出網裝套件，或 `"--traj-dir", "/path/to/trajs"` 記錄完整軌跡。

**Gemini App / ChatGPT Remote MCP**（Streamable HTTP + fail-closed OAuth 2.1）：
```bash
mini-swe-mcp init             # 產生 0600 .env（隨機高熵秘密 + 自動偵測 UID/GID）
docker compose up -d --build  # 啟動離線硬化沙盒容器
mini-swe-mcp doctor           # 檢查容器硬化、UID/GID log 掛載與 OAuth 設定
mini-swe-mcp serve            # 監聽 127.0.0.1:8765/mcp，由 cloudflared / Caddy 終結 HTTPS
```

## 為什麼 2 顆工具勝過 25 顆

| 比較項目 | **mini-swe-mcp** | 無沙盒 Bash MCP | 常見 20+ 工具 MCP | 每次冷啟 `docker run` |
| --- | :---: | :---: | :---: | :---: |
| `tools/list` 工具數 | **2（`bash`、`job_manage`）** | 1–2 | 20–40+ | 1–2 |
| Schema Token 開銷 *（實測）* | **~1,198 tokens** *（4,792 字元）* | 低 | ~3,300–15,000+ | 低 |
| 預設硬化沙盒（`read_only`、`cap_drop=ALL`、`network=none`） | **預設開啟** | 無 | 極少 | 有 |
| 延遲 + 每次 stateless subshell | **快（常駐 `docker exec`）** | 快 | N/A | 冷啟動慢 |
| 背景任務 + `setsid`/`/proc` 逃逸子行程清理 | **有** | 極少 | 極少 | 困難 |
| 頭尾截斷 + 10 MB `:ro` Log 切片 | **有** | 無 | 部分 | 無 |
| Fail-closed OAuth 2.1（PKCE + DCR）與 `.traj.json` | **有** | 無 | 無 | 無 |

*執行 `python benchmarks/token_overhead.py` 與 `python benchmarks/exec_latency.py` 可重現基準數據（`SERVER_INSTRUCTIONS` 約另計 172 tokens）。*

工具回傳採**結構化純文字**（避免把 `git diff` 塞進 JSON 產生大量跳脫）：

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

## 架構

<p align="center">
  <img src="assets/architecture.svg" alt="mini-swe-mcp architecture" width="100%"/>
</p>

## 核心特性

- **預設硬化容器**：`read_only` rootfs、`cap_drop=ALL`、`no-new-privileges`、`network_mode=none`、`pids_limit=256`、`tmpfs /tmp (nosuid,nodev)`、非 root UID/GID 與宿主機對齊，並拒絕掛載 `/`、`$HOME`、`/etc/*`、`/var/run/*`、`~/.ssh`（[`docs/security.md`](docs/security.md)）。
- **串流截斷 + `:ro` Log 切片**：輸出超過 12,000 字元時保留頭 5,000 + 尾 5,000；完整輸出（硬上限 10 MB）寫在宿主機並唯讀掛進 `/tmp/mini-swe-logs/<job_id>.log`，可用 `nl -ba | sed -n` 精準讀取。
- **可靠背景任務**：超過 `wait_seconds`（1–45s）自動轉背景；`job_manage` 支援長輪詢 `status`，`cancel` 同時終止 `setsid` process group 與帶 `MINI_SWE_JOB_ID` 標籤的逃逸子行程。
- **Fail-closed OAuth 2.1（HTTP 模式）**：PKCE S256、DCR redirect host allowlist 或 static client、non-rotating sliding refresh token、token 與授權碼皆以 SHA-256 雜湊儲存、同意頁防暴力破解與同源檢查、`HostCheckMiddleware`（421）（[`docs/remote-oauth.md`](docs/remote-oauth.md)）。
- **零額外 Tool Token 的強化**：內建 3 個可選 MCP Prompts（`swe_solve`、`code_review`、`debug_failure`）、唯讀資源 `sandbox://info`，以及 `0600` JSONL 匯出 `mini-swe-agent` 格式 `.traj.json`（[`docs/trajectories.md`](docs/trajectories.md)）。
- **可組合工具鏈**：支援 `--read-only`、`--net`、Node.js 24（`docker-compose.node.yml`）、`EXTRA_APT_PACKAGES` 與 rootless Podman（`--docker-bin podman`）（[`docs/toolchains.md`](docs/toolchains.md)）。

## 常用 CLI

```bash
mini-swe-mcp stdio --workspace ~/mcp-workspace [--read-only] [--net] [--traj-dir ./trajs]
mini-swe-mcp serve                                 # 啟動 Streamable HTTP + OAuth 2.1（預設）
mini-swe-mcp init                                  # 互動式產生 0600 .env 與隨機秘密
mini-swe-mcp doctor                                # 一次檢查容器硬化、log 掛載與 OAuth
mini-swe-mcp sandbox up|down|reset|status|shell    # 管理硬化沙盒容器
mini-swe-mcp traj export <session.jsonl> -o out.traj.json
```

## 範例、文件與測試

- **實戰範例**：[Claude Desktop & Code](examples/claude-desktop/README.md) · [Gemini App（網頁／手機）](examples/gemini-app/README.md) · [Python 客戶端（`stdio`）](examples/python_client.py)
- **詳細文件（英文）**：[9 種 MCP 客戶端](docs/clients.md) · [遠端 OAuth 2.1](docs/remote-oauth.md) · [安全模型](docs/security.md) · [工具鏈與 Podman](docs/toolchains.md) · [軌跡匯出](docs/trajectories.md) · [基準測試](benchmarks/README.md)
- **執行測試**：`.venv/bin/pytest -q -m 'not e2e'`（108 項單元測試，免 Docker），或 `docker compose up -d --build && .venv/bin/pytest -q`（含完整 Docker E2E）。

## 授權

MIT — 詳見 [`LICENSE`](LICENSE)、[`CONTRIBUTING.md`](CONTRIBUTING.md) 與 [`SECURITY.md`](SECURITY.md)。
