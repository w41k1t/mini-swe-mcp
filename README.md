# mini-swe-mcp

以 `mini-swe-agent` 的極簡哲學打造的 **Tool-Only MCP Server**：只暴露 `bash` 與 `job_manage` 兩顆工具，所有指令都在受限 Docker 沙盒中執行；MCP 傳輸採用 **stateless Streamable HTTP**，由 `cloudflared` Named Tunnel（或 Caddy）終結 HTTPS，Server 本身只綁 `127.0.0.1`。認證採用 **OAuth 2.1（PKCE S256 + DCR 或 static client + non-rotating refresh token）**，未完成認證設定時拒絕啟動（fail-closed）。

> 本專案受 [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)（MIT）啟發，與 SWE-agent 團隊沒有官方關聯；詳見 `THIRD_PARTY_NOTICES.md`。

---

## 1. 架構

```
Gemini App / MCP Client
   │  HTTPS  POST /mcp  + OAuth Bearer access token
   ▼
cloudflared Named Tunnel（或 Caddy）
   │  http://127.0.0.1:8765/mcp（Host 需符合 allowlist）
   ▼
mini-swe-mcp Server（Python、mcp 2.x MCPServer、stateless_http=True）
   ├── HostCheckMiddleware + FastMCP TransportSecuritySettings
   ├── OAuth 2.1 Authorization Server / Token Verifier
   ├── JobManager（同步等待 → 背景 job、併發上限、TTL 清理）
   ├── DockerRunner（常駐容器 + 每次獨立 docker exec + setsid / env tag 清理）
   └── 2 tools：bash、job_manage
         │
         ▼
最小化受限 Docker 沙盒（非 root、UID/GID 對齊、cap-drop=ALL、read-only rootfs）
   ├── /workspace                ← 只掛載 ~/mcp-workspace
   ├── /tmp/mini-swe-logs:ro     ← 宿主機 data/logs，唯讀
   └── /tmp                      ← tmpfs 256m（pgid 檔、暫存）
```

### 為什麼是「常駐沙盒容器 + 每次獨立 `docker exec`」

- 避免每次 `docker run` 的冷啟動延遲；每次 tool call 仍透過獨立 `docker exec` 啟動新的 stateless subshell，`cd` 與區域環境變數不會跨次殘留。
- 容器可保留工作目錄與工具鏈狀態；需要乾淨環境時 `docker compose up -d --force-recreate` 重建即可（`/tmp` 是 tmpfs，重建即清空）。

### 兩顆工具

| 工具 | 用途 |
| --- | --- |
| `bash` | 在沙盒中執行單一 shell 指令；`wait_seconds`（1..45，預設 20）內同步等待，超時自動轉背景並回傳 `job_id`；`timeout_seconds`（5..900，預設 300）為硬性上限，超時殺掉整個 process group。`cwd` 必須正規化後位於 `/workspace` 內，透過 `docker exec -w` 傳遞。 |
| `job_manage` | `action`: `status` / `cancel` / `list`。`status` 支援 `wait_seconds`（0..30，預設 10）長輪詢；執行中只回最後 2,500 字元，完成後回完整頭尾截斷輸出。`cancel` 真正終止容器內 process group 與所有帶 `MINI_SWE_JOB_ID` tag 的逃逸子行程。`list` 列出執行中與 TTL（預設 1 小時）內完成的任務。 |

工具回傳是**結構化純文字**（避免把 `git diff` 等內容塞進 JSON 造成大量跳脫）：

```
status: completed
exit_code: 0
truncated: false
log_capped: false
elapsed_seconds: 0.13
log_path: /tmp/mini-swe-logs/job-xxxxxxxxxxxxxxxx.log
---
<原始輸出>
```

- 輸出超過 12,000 字元時，保留開頭 5,000 + 結尾 5,000 字元，中間標註省略字元數與完整 log 路徑。
- 完整輸出由宿主機邊讀邊寫入 `data/logs/<job_id>.log`，硬上限 10 MB；超過即停止寫入並標記 `log_capped: true`。
- `data/logs` 以 `:ro` 掛進容器 `/tmp/mini-swe-logs`，容器內可用
  `nl -ba /tmp/mini-swe-logs/<job_id>.log | sed -n '200,320p'` 精準讀取被省略的段落。
- 非互動防卡死：`stdin=DEVNULL`、不帶 `-i`/`-t`，固定注入 `TERM=dumb`、`NO_COLOR=1`、`CI=1`、`PAGER=cat`、`GIT_PAGER=cat`。
- 所有背景 job 狀態只存在 Server 記憶體；Server 重啟後 job 清單會消失（graceful shutdown 會先取消執行中的 job）。OAuth 狀態則持久化在 `data/oauth-store.json`。

---

## 2. Phase 0：開工／連線前的人工確認

以下兩項**無法由程式自動確認**，請先在自己的帳號與網域完成：

1. **Gemini App 自訂 App / Developer Mode 資格**
   - Google 官方目前要求：年滿 18 歲、位於美國、使用**個人 Google 帳號**、開啟 Gemini Apps History；自訂 Connected Apps 目前僅支援英文與 Gemini 網頁／行動 App。
   - 開啟 [gemini.google.com](https://gemini.google.com) → Settings → Connected Apps（或 [Gemini Apps Developer Mode](https://gemini.google.com/devmode)）確認可新增自訂 App。若沒有此入口，先不要繼續設定 Gemini 端。
2. **HTTPS 公開網域**
   - 準備一個指向 `127.0.0.1:8765` 的 cloudflared Named Tunnel hostname，例如 `mcp.example.com`。下面的 `OAUTH_ISSUER_URL`、`OAUTH_RESOURCE_URL` 與 cloudflared ingress 都使用同一個公開 hostname。

### 掛載目錄

- 沙盒只掛載 `WORKSPACE_HOST_PATH`（compose 預設 `./mcp-workspace`，建議在 `.env` 設成獨立的絕對路徑，例如 `~/mcp-workspace`）→ `/workspace`。
- 請只把要暴露給模型的 repo 放在該目錄，不要放 SSH key、`.env` 秘密、其他專案。
- 建議在 `~/mcp-workspace/<repo>` 放 standalone clone。
  - 注意：若直接在主 repo 外使用 `git worktree add ~/mcp-workspace/<repo>`，該目錄的 `.git` 會指向主 repo 的 `.git/worktrees/...`，而主 repo 不在掛載範圍，容器內 git 會找不到 gitdir。請改用 standalone clone，或把主 repo 的 `.git` 參照路徑也納入掛載（會放寬隔離，不建議）。

---

## 3. 安裝與啟動

### 3.1 Python 環境

```bash
git clone <repo-url> mini-swe-mcp
cd mini-swe-mcp
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

需求：Python >= 3.11。套件使用 `mcp>=2.4,<3`（mcp 2.x 已將舊 `FastMCP` 更名為 `MCPServer`，本專案使用等價的 `MCPServer` 並設定 `stateless_http=True`）。

### 3.2 設定 `.env`

```bash
cp .env.example .env
```

產生隨機秘密：

```bash
python3 -c 'import secrets; print("OAUTH_APPROVAL_PASSWORD=" + secrets.token_urlsafe(24))'
python3 -c 'import secrets; print("OAUTH_STATIC_CLIENT_SECRET=" + secrets.token_urlsafe(48))'
```

至少需要修改：

```dotenv
OAUTH_ISSUER_URL=https://mcp.example.com
OAUTH_RESOURCE_URL=https://mcp.example.com/mcp
OAUTH_APPROVAL_PASSWORD=<上面產生的密碼>
```

`OAUTH_ISSUER_URL` 必須是公開 HTTPS 網域（localhost/127.0.0.1 測試時才允許 http）；`OAUTH_RESOURCE_URL` 必須以 `/mcp` 結尾且與 issuer 同 host。設定不完整、密碼少於 12 字元、static client secret 少於 32 字元、或仍含 `replace_with` 等佔位字串時，Server 會在綁定 port 前直接拒絕啟動。

### 3.3 啟動沙盒容器（Phase 1 硬化設定）

```bash
cd mini-swe-mcp
mkdir -p ~/mcp-workspace data/logs
# 確認 .env 的 WORKSPACE_HOST_PATH 與 MINI_SWE_LOG_DIR 指向這兩個目錄
docker compose up -d --build
```

`docker-compose.yml` 重點：

- `init: true`（docker-init 回收殭屍行程）、`read_only: true`、`cap_drop: [ALL]`、`security_opt: [no-new-privileges:true]`
- `mem_limit: 4g`、`cpus: 2.0`、`pids_limit: 256`
- `tmpfs: /tmp:size=256m,mode=1777`
- 非 root（`user: "${MINI_SWE_UID:-1000}:${MINI_SWE_GID:-1000}"`，Dockerfile build-arg 建立同 UID/GID 的 `dev` 使用者）
- `/workspace` 唯讀以外的唯一可寫掛載；`/tmp/mini-swe-logs:ro`；不掛 `~/.ssh`、`~/.config`、`/var/run/docker.sock`
- `network_mode: none`（預設純離線）
- 映像預裝 `git`、`rg`、`fd`、`jq`、`curl`、`python3`、`build-essential`、`setsid` 等，並設定 `git config --global --add safe.directory '*'`

> 若主機的 `docker compose` plugin 尚未安裝：請先安裝 Docker Compose v2 plugin（`docker compose version` 應可正常執行）。

驗證容器：

```bash
docker compose ps
docker exec mini-swe-mcp-sandbox id
# uid=1000(dev) gid=1000(dev) ...
```

容器內 `/tmp` 是 tmpfs，且 `data/logs` 是以宿主機 UID 建立的 0600 log 檔；Server 啟動時會寫入一個 probe 檔到 `MINI_SWE_LOG_DIR` 並從容器 `/tmp/mini-swe-logs` 讀回，確認掛載與 UID/GID 一致，不一致就拒絕啟動。

### 3.4 啟動 Server

```bash
cd mini-swe-mcp
.venv/bin/mini-swe-mcp
# 或：.venv/bin/python -m mini_swe_mcp
```

- 預設只監聽 `127.0.0.1:8765`；`MCP_HOST` 只接受 loopback（`127.0.0.1`、`localhost`、`::1`），填入 `0.0.0.0` 會被拒絕。
- 本機健康檢查：`curl http://127.0.0.1:8765/healthz`（`Host: 127.0.0.1:8765` 已預設允許）；公開網域則為 `curl -H 'Host: mcp.example.com' http://127.0.0.1:8765/healthz`。

### 3.5 暫時開啟容器出網（安裝套件用）

預設 `docker-compose.net.yml` 只是把 `network_mode` 覆寫成 `bridge`：

```bash
# 暫時允許出網（需重建容器才會套用網路模式）
docker compose -f docker-compose.yml -f docker-compose.net.yml up -d --force-recreate

# 安裝完套件後恢復純離線
docker compose up -d --force-recreate
```

容器 rootfs 是唯讀的；請把套件安裝在 `/workspace/<repo>/.venv` 或暫存於 `/tmp`（`XDG_CACHE_HOME`、`PIP_CACHE_DIR`、`NPM_CONFIG_CACHE` 已指向 `/tmp/.cache`）。

### 3.6 唯讀 review 模式

要做唯讀 code review 時，建議把乾淨的 repo 副本放進 `~/mcp-workspace/`（不要放入 `.env` 等機密），並用 override 把 `/workspace` 以 `:ro` 掛載：

```bash
# 切到唯讀（重建容器）
docker compose -f docker-compose.yml -f docker-compose.review.yml up -d --force-recreate

# review 完恢復可寫
docker compose up -d --force-recreate
```

`docker-compose.review.yml` 會同時把 `/workspace` 與 `/tmp/mini-swe-logs` 設為唯讀；容器內 `/tmp` 仍可作為暫存。Review 時仍建議在 prompt 明確要求模型不要修改檔案，但 Docker `:ro` 掛載才是真正防止寫入的邊界。

### 3.7 自訂沙盒工具鏈（選用 dev image）

預設映像保持精簡、通用（Python 3 + git/rg/fd/jq/curl 等）；不同專案可選用以下方式加入自己的工具鏈，不需要改動預設行為：

- **額外 Debian 套件**：在 `.env` 設定 `EXTRA_APT_PACKAGES`（空白分隔），例如：
  ```dotenv
  EXTRA_APT_PACKAGES="golang-go cargo openjdk-17-jdk"
  ```
  然後 `docker compose up -d --build --force-recreate`。
- **Node.js 24 範例（選用 override）**：
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.node.yml up -d --build --force-recreate
  docker exec mini-swe-mcp-sandbox node --version
  docker exec mini-swe-mcp-sandbox npm --version
  ```
  這會 build `sandbox-node` build target 並使用 `mini-swe-sandbox-node:local`；不會影響預設 `mini-swe-sandbox:local` 映像。可與 `docker-compose.net.yml`、`docker-compose.review.yml` 一起疊加使用。
- **其他工具鏈**：在 `Dockerfile` 增加自己的 `FROM base AS sandbox-xxx` target（或維護自己的 Dockerfile），再以自己的 compose override 指定 `build.target` 與 `image`。若只是需要系統套件，優先用 `EXTRA_APT_PACKAGES` 即可。

還原預設精簡映像：

```bash
docker compose up -d --force-recreate
```

---

## 4. cloudflared Named Tunnel 與 Host 標頭（避免 421）

FastMCP 的 `TransportSecuritySettings` 會檢查 `Host` 與 `Origin`；專案另外在 ASGI 最外層加了 `HostCheckMiddleware`。`allowed_hosts` 自動包含：

- `127.0.0.1:*`、`localhost:*`、`[::1]:*`
- `OAUTH_ISSUER_URL` 的公開 hostname（含 `:*` 萬用 port），以及 `MCP_ALLOWED_HOSTS` 的額外項目

`cloudflared` ingress 請設定 `httpHostHeader`，讓轉發進來的 `Host` 是公開網域（而不是 origin 位址）：

```yaml
# ~/.cloudflared/config.yml
tunnel: <TUNNEL_UUID>
credentials-file: /home/<user>/.cloudflared/<TUNNEL_UUID>.json
ingress:
  - hostname: mcp.example.com
    service: http://127.0.0.1:8765
    originRequest:
      httpHostHeader: mcp.example.com
  - service: http_status:404
```

```bash
cloudflared tunnel route dns <TUNNEL_NAME> mcp.example.com
cloudflared tunnel run <TUNNEL_NAME>
```

- 公開入口：`https://mcp.example.com/mcp`
- OAuth metadata：`https://mcp.example.com/.well-known/oauth-authorization-server`
- Protected Resource Metadata：`https://mcp.example.com/.well-known/oauth-protected-resource/mcp`

若外部網域送進來被擋成 `421 Misdirected Request`，先檢查 `httpHostHeader` 與 `OAUTH_ISSUER_URL` 是否一致；若你有其他合法 Host，可加在 `MCP_ALLOWED_HOSTS`（逗號分隔）。不要把 `8765` 直接 port-forward 到公網；HTTPS 由 cloudflared / Caddy 終結。

---

## 5. OAuth 2.1 與 Gemini App 接入

本 Server 是內建的 OAuth 2.1 Authorization Server + Resource Server（同一個 process）：

- 僅支援 `authorization_code` + `refresh_token`、`response_types=["code"]`、PKCE **S256**、scope `mcp`。
- 支援 **Dynamic Client Registration（RFC 7591）**（預設 `.env.example` 開啟）與 **static client**（client ID/secret 由環境變數設定）。
- **Refresh token 不輪替（non-rotating）**：每次 refresh 回傳相同 refresh token 字串，並把 expiry 往後展延（Persistent Linking）；access token 每次重新簽發，預設 1 小時；refresh token 預設 30 天。
- 授權碼 5 分鐘、單次使用；只有 `/authorize` 通過瀏覽器 consent 頁（需輸入 `OAUTH_APPROVAL_PASSWORD`）才會簽發。
- OAuth state 存在 `OAUTH_STATE_PATH`（預設 `data/oauth-store.json`，權限 0600）：access/refresh token 與 authorization code **只存 SHA-256 雜湊**，明文只回給 client；DCR client metadata（含 client secret）存在同一個 0600 檔案；static client secret 只留在 `.env`。
- 啟用 `/revoke`（RFC 7009）；支援 `/.well-known/oauth-authorization-server` 與 `/.well-known/oauth-protected-resource/mcp`。
- 失敗關閉：未設定 OAuth、沒有 static client 且未開 DCR、DCR 沒給 redirect host allowlist、密碼太短或仍是佔位字串，都會拒絕啟動。

### 5.1 方式 A：DCR（`.env.example` 預設，建議先試）

```dotenv
OAUTH_DCR_ENABLED=true
OAUTH_DCR_ALLOWED_REDIRECT_HOSTS=oauth-redirect.googleusercontent.com,oauth-redirect-sandbox.googleusercontent.com,oauth-redirect-test.googleusercontent.com,vertexaisearch.cloud.google.com
```

Gemini 官方 OAuth 文件列出的 redirect URL 為：

- `https://oauth-redirect.googleusercontent.com/r/*`
- `https://oauth-redirect-sandbox.googleusercontent.com/r/*`
- `https://oauth-redirect-test.googleusercontent.com/r/*`
- `https://oauth-redirect.googleusercontent.com/a/*`
- `https://oauth-redirect-sandbox.googleusercontent.com/a/*`
- `https://oauth-redirect-test.googleusercontent.com/a/*`
- Gemini Enterprise 另可能使用 `https://vertexaisearch.cloud.google.com/oauth-redirect`

本專案的 allowlist 比對的是 **hostname**（亦支援 `*.domain`）；只在 DCR 開啟時要求此清單非空。因為 `/authorize` 仍需輸入 `OAUTH_APPROVAL_PASSWORD`，即使有人註冊 client 也無法在未經你同意的情況下取得 token。

Gemini 端設定：

1. Gemini 網頁版 → Settings → **Connected Apps** → Custom apps → **Add a custom app**（或從 [gemini.google.com/devmode](https://gemini.google.com/devmode) 建立）。
2. MCP server URL 填入 `https://mcp.example.com/mcp`。
3. Gemini 會讀取 well-known metadata、透過 `POST /register` 自動註冊 client，然後把瀏覽器導到本 Server 的 `/authorize` → `/oauth/consent`。
4. 在同意頁輸入 `OAUTH_APPROVAL_PASSWORD` 並按 **Approve**；瀏覽器導回 Google 的 redirect URI，Gemini 後端用 PKCE `code_verifier` 到 `/token` 換 access/refresh token。
5. 之後 Gemini 連線若 access token 過期，會呼叫 `/token` 用同一個 refresh token 換新 access token；Server 重啟後 client/token 狀態仍在 `data/oauth-store.json`。

### 5.2 方式 B：Static Client（不使用 DCR）

若你想自己控制 client 憑證（Gemini UI 的 Advanced features 要求輸入 Client ID / Secret）：

```dotenv
OAUTH_DCR_ENABLED=false
OAUTH_STATIC_CLIENT_ID=mini-swe-mcp
OAUTH_STATIC_CLIENT_SECRET=<至少 32 字元的隨機字串>
OAUTH_STATIC_REDIRECT_URIS=https://oauth-redirect.googleusercontent.com/r/<Gemini 顯示的專屬 callback>
# 若 Gemini 使用 HTTP Basic 驗證，改成 client_secret_basic；預設 client_secret_post
OAUTH_STATIC_TOKEN_AUTH_METHOD=client_secret_post
```

- `OAUTH_STATIC_REDIRECT_URIS` 可放多個（逗號分隔），必須與 Gemini 要求的值**完全一致**；正式 redirect 只接受 HTTPS（loopback 測試可用 http）。
- 在 Gemini 自訂 App 的精簡設定中展開 **Advanced features / Show more**，填入同一組 Client ID / Client Secret 與 redirect URI。
- 靜態 client 模式不會在 metadata 提供 `registration_endpoint`；若你的 Gemini 帳號流程仍要求 DCR endpoint，請改用方式 A。

### 5.3 本機 curl / CLI 測試用 Static Bearer（可選）

OAuth 之外，若 `.env` 設定了 `MCP_AUTH_TOKEN`（至少 32 字元、無空白、非佔位字串），也可直接以 `Authorization: Bearer <MCP_AUTH_TOKEN>` 呼叫 `/mcp`（client_id 記為 `static-bearer`）。這不是 Gemini 認證所必需，只是方便本機測試；不設定也不影響 OAuth。

### 5.4 常見 OAuth 錯誤

- `421 Misdirected Request`：`Host` 不在 allowlist，請檢查 cloudflared `httpHostHeader` 與 `OAUTH_ISSUER_URL`。
- `401` + `WWW-Authenticate: Bearer resource_metadata=...`：未帶 access token、token 過期或無效；MCP client 應透過 metadata 走 OAuth。
- `302` 到 `/authorize` 後出現 `invalid_redirect_uri`：static client 的 redirect URI 不一致；DCR 則檢查 `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS`。
- `invalid_grant` / `incorrect code_verifier`：client 的 PKCE verifier 與 challenge 不符，或授權碼已用過／過期（5 分鐘）。
- 同意頁 `401 Incorrect approval password`：輸入的密碼不是 `.env` 的 `OAUTH_APPROVAL_PASSWORD`。

---

## 6. 開發與測試

### 單元測試（不需 Docker）

```bash
cd mini-swe-mcp
.venv/bin/pytest -q -m 'not e2e'
```

涵蓋：頭尾截斷與 streaming ring buffer、log 硬上限、OAuth/PKCE/DCR/static client/refresh 不輪替/401/421/fail-closed 設定、JobManager 同步等待轉背景/cancel/timeout/併發上限/TTL 清理、cwd 驗證。

### 端對端測試（需要執行中的沙盒容器）

先確認 `docker compose ps` 的沙盒容器是 running，且其 `MINI_SWE_LOG_DIR` 與 `.env`/環境變數一致（預設 `./data/logs`）：

```bash
.venv/bin/pytest -q
```

`tests/test_e2e_docker.py` 會實際：

- 檢查容器硬化參數（非 root UID/GID、`network_mode=none`、`cap_drop=ALL`、`no-new-privileges`、記憶體/CPU/PID 上限、read-only rootfs、tmpfs 256m、log 唯讀掛載、`git safe.directory`）。
- 驗證 stateless（第一次 `cd /tmp && export FOO=1`，第二次仍在 `/workspace` 且 `FOO` 為空）、容器新建檔案在宿主機為目前使用者所有、無法讀取宿主機家目錄／SSH／docker socket／`/etc/shadow`。
- 驗證 50,000 字元輸出的頭尾截斷、宿主機完整 log 存在、容器內可用 `nl | sed` 讀取被省略段、log 目錄唯讀、10 MB 硬上限（測試用 4096 bytes 覆寫）與 `log_capped`。
- 驗證 `sleep 60` 在 `wait_seconds=1` 後轉背景、`job_manage cancel` 真正殺掉 process group 與 `setsid` 逃逸但帶 env tag 的子行程、pgid 檔清除；`timeout_seconds=5` 逾時回 `status: timeout` / `exit_code: 124`。
- 啟動真正的 uvicorn Streamable HTTP Server，用 MCP Python client 連線兩次（模擬重連，stateless 無 session），完成一次「`rg` 搜尋 → 重現 bug → inline python 修改 → 測試通過 → `git diff`」流程。

E2E 測試會在宿主機 `~/mcp-workspace` 下建立暫存 repo（測試結束刪除），並在 `data/logs` 留下 job log（由 TTL 清理或手動刪除）。

---

## 7. 維運注意事項

- **重建沙盒**：`docker compose up -d --force-recreate`（必要時加 `--build`）會清空容器 `/tmp`（pgid 檔、暫存）並重建行程；`/workspace` 與宿主機 logs 不受影響。
- **停止**：`docker compose down` 只停沙盒；Server 用 Ctrl-C / systemd 停止。Server 結束時會嘗試取消所有執行中 job。
- **Log 清理**：每 `JOB_CLEANUP_INTERVAL_SECONDS`（預設 60 秒）掃描，終止超過 `JOB_TTL_SECONDS`（預設 3600 秒）的 job 會刪除宿主機 `.log` 與容器 `.pgid`；啟動時也會清掉超過 TTL 的孤兒 log/pgid。
- **OAuth state**：定期備份 `data/oauth-store.json`（0600）。刪除它等於撤銷所有 DCR client 與已發 token（static client 由 `.env` 重建）。靜態 bearer token 由 `.env` 控制，不在 state 檔內。
- **容器 UID/GID**：若更換執行使用者，請同步更新 `.env` 的 `MINI_SWE_UID`/`MINI_SWE_GID` 並執行 `docker compose up -d --build --force-recreate`；否則 Server 的 log mount probe 會失敗並拒絕啟動。
- **Log 目錄權限**：`data/logs` 由宿主機 Server 以目前使用者寫入（檔案 0600）；容器以相同 UID/GID 讀取。請勿手動把 log 改為其他 UID 擁有。
- **不暴露 Docker socket / 家目錄**：`docker-compose.yml` 只掛載 `WORKSPACE_HOST_PATH` 與 `MINI_SWE_LOG_DIR`；不要在 override 中加入 `~/.ssh`、`~/.config`、`/var/run/docker.sock`。

---

## 8. 驗收標準對照

| 驗收項 | 對應實作／測試 |
| --- | --- |
| 1. 未設認證設定啟動失敗；缺／錯 token 回 401 | `config.py` fail-closed 驗證；`test_settings_fail_closed_*`、`test_missing_and_wrong_bearer_token_return_401` |
| 2. `tools/list` 只有 `bash`、`job_manage` | `server.py` 僅註冊兩顆工具；`test_static_bearer_calls_tools_list_only_two_tools` |
| 3. Stateless subshell | `docker_runner.py` 每次新 `docker exec`；`test_e2e_stateless_isolation_and_file_ownership` |
| 4. 隔離與宿主機檔案擁有者 | Dockerfile UID/GID + compose 硬化；`test_e2e_stateless_isolation_and_file_ownership`、`test_e2e_container_hardening_and_toolchain` |
| 5. `sleep 60` 轉背景、cancel 後無殘留 | setsid PGID + env tag `/proc/*/environ` 清理；`test_e2e_running_cancel_kills_process_group_and_detached_tagged_child`、`test_e2e_timeout_kills_process_group` |
| 6. 50,000 字元截斷與 log 分段讀取 | `truncation.py` + `docker_runner.py`；`test_e2e_truncation_50k_and_read_log_slices` |
| 7. Streamable HTTP 重連與完整 coding 流程 | `server.py` stateless_http=True；`test_e2e_streamable_http_reconnect_and_full_git_workflow` |
| 補強 A：FastMCP TransportSecuritySettings + cloudflared `httpHostHeader` | `auth.py` `build_transport_security` + README 第 4 節；`test_host_middleware_rejects_bad_host_with_421` |
| 補強 B：即時串流截斷、10MB log 上限、`:ro` log 掛載 | `StreamingOutputCapture` / `CappedLogWriter` / `docker-compose.yml`；`test_streaming_capture_*`、`test_e2e_log_cap_*` |
| 補強 C：setsid 同步寫 pgid + env tag 雙重清理 | `LAUNCH_SCRIPT`、`ENV_SCAN_SCRIPT`、`_terminate_job` |
| 補強 D：非互動環境、`-w` cwd、純文字標頭、45s/status 2500 字元 | `docker_runner.py`、`jobs.py`、`server.py` |
| 補強 E：tmpfs `/tmp`、TTL 清宿主機與容器檔案 | compose `tmpfs`、`JobManager.cleanup_expired` / `_cleanup_orphan_files`；`test_ttl_cleanup_*` |
| OAuth 2.1 PKCE / DCR / static client / non-rotating refresh | `auth.py`；`test_oauth_pkce_flow_consent_password_and_non_rotating_refresh`、`test_dcr_registration_allowlist_and_full_flow` |
