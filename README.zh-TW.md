# mini-swe-mcp（繁體中文指南）

[English](README.md) · **繁體中文** · [客戶端設定](docs/clients.md) · [OAuth 2.1 與遠端部署](docs/remote-oauth.md) · [安全模型](docs/security.md)

以 `mini-swe-agent` 的極簡哲學打造的 **2-Tool Docker 沙盒 MCP Server**：`tools/list` 嚴格只暴露 `bash` 與 `job_manage` 兩顆工具，所有指令都在硬化受限的 Docker/Podman 沙盒中執行。同時支援：

- **本機 `stdio` 模式**（`mini-swe-mcp stdio --workspace ~/mcp-workspace`）：零 OAuth 設定，30 秒接入 Claude Desktop、Claude Code、Cursor、Windsurf、VS Code、Zed、OpenCode，自動啟動硬化沙盒。
- **遠端 Streamable HTTP + OAuth 2.1 模式**（`mini-swe-mcp serve`）：由 `cloudflared` Named Tunnel（或 Caddy）終結 HTTPS，Server 只綁 `127.0.0.1`；認證採用 **OAuth 2.1（PKCE S256 + DCR 或 static client + non-rotating refresh token）**，未完成認證設定時拒絕啟動（fail-closed），支援 Gemini App 與 ChatGPT Remote MCP。
- **零額外 Tool Token 的 `mini-swe-agent` 強化**：可選 MCP Prompts（`swe_solve`、`code_review`、`debug_failure`）、唯讀資源 `sandbox://info`，以及可選 JSONL 稽核與 `.traj.json` 軌跡匯出。

> 本專案受 [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)（MIT）啟發，與 SWE-agent 團隊沒有官方關聯；詳見 `THIRD_PARTY_NOTICES.md`。

---

## 快速開始

### 1. 本機 MCP Client（Claude Desktop / Claude Code / Cursor / VS Code）

```bash
git clone https://github.com/w41k1t/mini-swe-mcp.git
cd mini-swe-mcp
docker compose build
python3 -m venv .venv && .venv/bin/pip install -e .

# Claude Code 一行加入
claude mcp add mini-swe -- .venv/bin/mini-swe-mcp stdio --workspace ~/mcp-workspace

# 唯讀 code review 模式
.venv/bin/mini-swe-mcp stdio --workspace ~/mcp-workspace --read-only

# 啟用指令軌跡記錄（可匯出 mini-swe-agent 格式 .traj.json）
.venv/bin/mini-swe-mcp stdio --workspace ~/mcp-workspace --traj-dir ./data/trajectories
```

### 2. 遠端 HTTPS + OAuth 2.1（Gemini App / ChatGPT）

```bash
# 互動式產生 .env（0600 權限、自動產生高熵密碼與 UID/GID）
.venv/bin/mini-swe-mcp init

# 啟動硬化離線沙盒容器
docker compose up -d --build

# 一次檢查 Docker 硬化參數、UID/GID log 掛載與 OAuth 設定
.venv/bin/mini-swe-mcp doctor

# 啟動 Streamable HTTP Server（與直接執行 mini-swe-mcp 相同）
.venv/bin/mini-swe-mcp serve
```

---

## 核心設計重點

| 項目 | 實作細節 |
| --- | --- |
| **兩顆工具** | `bash`（同步等待 1..45s，逾時自動轉背景；硬上限 5..900s）與 `job_manage`（`status` / `cancel` / `list`，支援長輪詢 0..30s）。 |
| **常駐沙盒 + 每次獨立 `docker exec`** | 兼具低延遲與 stateless subshell 隔離；`cd` 與區域環境變數不跨次殘留。 |
| **容器硬化** | 非 root UID/GID 對齊、`read_only: true`、`cap_drop: [ALL]`、`no-new-privileges`、`network_mode: none`、`init: true`、`mem_limit: 4g`、`cpus: 2.0`、`pids_limit: 256`、`tmpfs /tmp (256m)`。 |
| **截斷與 `:ro` Log 切片** | 輸出超過 12,000 字元保留頭 5,000 + 尾 5,000；完整輸出由宿主機邊讀邊寫入（硬上限 10 MB）並以 `:ro` 掛進 `/tmp/mini-swe-logs`，可用 `nl -ba <log_path> \| sed -n '200,320p'` 精準讀取。 |
| **背景行程清理** | `setsid` PGID + `MINI_SWE_JOB_ID` `/proc/*/environ` 雙重清理，並驗證 `/proc/<pid>/stat` starttime 降低 PID 重用風險。 |
| **OAuth 2.1（HTTP 模式）** | PKCE S256、DCR（強制 redirect host allowlist）、static client、non-rotating sliding refresh token、`/revoke`、Token SHA-256 雜湊儲存、`HostCheckMiddleware`（421）。 |

---

## 常用 CLI 指令

```bash
mini-swe-mcp                     # 啟動 Streamable HTTP + OAuth 2.1 Server（預設）
mini-swe-mcp serve               # 同上，支援 --host / --port / --auto-start / --traj-dir
mini-swe-mcp stdio --workspace . # 啟動本機 stdio MCP Server（自動管理硬化沙盒）
mini-swe-mcp init                # 產生 0600 .env 設定檔與隨機秘密
mini-swe-mcp doctor              # 檢查 Docker/Podman、硬化設定、log probe、workspace 安全與 OAuth
mini-swe-mcp sandbox up|down|reset|status|shell
mini-swe-mcp traj export data/trajectories/session-*.jsonl -o session.traj.json
```

---

## 進階模式與文件

- **暫時開啟容器出網**：`docker compose -f docker-compose.yml -f docker-compose.net.yml up -d --force-recreate`（或 `stdio --net`）
- **唯讀 Review 模式**：`docker compose -f docker-compose.yml -f docker-compose.review.yml up -d --force-recreate`（或 `stdio --read-only`）
- **Node.js 24 工具鏈**：`docker compose -f docker-compose.yml -f docker-compose.node.yml up -d --build --force-recreate`
- **其他工具鏈（Go / Rust / Java）**：在 `.env` 設定 `EXTRA_APT_PACKAGES="golang-go cargo"` 後重建映像。
- 完整英文專題文件：
  - [各 MCP 客戶端接入設定（Claude / Cursor / Gemini / ChatGPT）](docs/clients.md)
  - [OAuth 2.1、cloudflared 與 421/401 排錯](docs/remote-oauth.md)
  - [威脅模型與安全架構](docs/security.md)
  - [自訂工具鏈與 Podman](docs/toolchains.md)
  - [軌跡記錄與 `.traj.json` 匯出](docs/trajectories.md)

---

## 測試

```bash
# 單元測試（不需 Docker）
.venv/bin/pytest -q -m 'not e2e'

# 端對端測試（需先啟動沙盒容器）
docker compose up -d --build
.venv/bin/pytest -q
```
