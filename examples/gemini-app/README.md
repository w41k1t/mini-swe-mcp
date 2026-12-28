# Using `mini-swe-mcp` from the Gemini App (Web & Mobile)

This walkthrough connects **Gemini App** (Custom Connected Apps) to your self-hosted `mini-swe-mcp` sandbox over HTTPS using **stateless Streamable HTTP** and **fail-closed OAuth 2.1 (PKCE S256 + DCR + non-rotating sliding refresh tokens)**.

## 1. Initialize `.env` and start the hardened sandbox

```bash
git clone https://github.com/w41k1t/mini-swe-mcp.git
cd mini-swe-mcp
python3 -m venv .venv
.venv/bin/pip install -e .

# Generates .env (mode 0600) with cryptographically random secrets & host UID/GID
.venv/bin/mini-swe-mcp init
```

When prompted, enter:
- **Workspace host directory**: e.g. `/home/<user>/mcp-workspace` (put standalone clones of repos you want Gemini to access here)
- **Public HTTPS OAuth issuer URL**: e.g. `https://mcp.example.com`
- **Enable Dynamic Client Registration**: `yes` (recommended for Gemini App)

Start the offline hardened Docker sandbox and verify everything with `doctor`:

```bash
docker compose up -d --build
.venv/bin/mini-swe-mcp doctor --mode http
```

## 2. Expose via `cloudflared` Named Tunnel

Copy [`cloudflared-config.yml`](cloudflared-config.yml) to `~/.cloudflared/config.yml`, fill in your tunnel UUID and hostname, and run:

```bash
cloudflared tunnel route dns <TUNNEL_NAME> mcp.example.com
cloudflared tunnel run <TUNNEL_NAME>
```

> **Important**: `httpHostHeader: mcp.example.com` must match `OAUTH_ISSUER_URL` in `.env`, otherwise `HostCheckMiddleware` returns `421 Misdirected Request`.

## 3. Start `mini-swe-mcp`

```bash
.venv/bin/mini-swe-mcp serve
```

Verify from another terminal:

```bash
curl -s -H "Host: mcp.example.com" http://127.0.0.1:8765/healthz
# {"status":"ok","version":"0.2.0"}
```

## 4. Add the Custom App in Gemini

1. Open [gemini.google.com](https://gemini.google.com) → **Settings** → **Connected Apps** → **Custom apps** → **Add a custom app** (or [gemini.google.com/devmode](https://gemini.google.com/devmode)).
2. Enter your MCP server URL:
   ```text
   https://mcp.example.com/mcp
   ```
3. Gemini fetches `/.well-known/oauth-authorization-server`, registers automatically via `POST /register` (verified against `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS`), and opens your `/oauth/consent` page in the browser.
4. Enter `OAUTH_APPROVAL_PASSWORD` from `.env` and click **Approve**.

Once linked, Gemini stays connected across sessions via Persistent Linking (non-rotating sliding refresh tokens stored SHA-256 hashed in `data/oauth-store.json`).

## 5. Example Prompts in Gemini (Web or Mobile)

- **Codebase triage from your phone**:
  > *"Use mini-swe-mcp to inspect `/workspace/api-server`, check the last 5 commits with `git log -n 5 --stat`, and run `pytest -q`."*
- **Read-only PR review** (first switch sandbox to read-only via `docker compose -f docker-compose.yml -f docker-compose.review.yml up -d --force-recreate`):
  > *"Review `git diff main...HEAD` in `/workspace/api-server` for bugs, auth issues, and missing edge-case tests. Cite exact file:line locations."*
- **Long-running test suite**:
  > *"Run the full integration test suite in `/workspace/api-server`. If it moves to a background job, poll with `job_manage` until complete and summarize any failures."*
