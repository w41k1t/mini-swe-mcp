# MCP Client Setup Guide

`mini-swe-mcp` supports **every major MCP client** via two transports:

- **Local `stdio`** — zero OAuth setup, automatically launches and manages the hardened Docker/Podman sandbox.
- **Remote `Streamable HTTP`** — stateless HTTPS endpoint (`/mcp`) protected by fail-closed OAuth 2.1 (PKCE S256 + DCR / static client).

> **Important workspace rule:** Always point `--workspace` at a dedicated folder containing **only** the repositories you want the AI to inspect or edit (for example `~/mcp-workspace`). Never mount `$HOME`, `~/.ssh`, or `.env` secrets.

---

## 1. Claude Code

```bash
# Standard writable sandbox (offline by default)
claude mcp add mini-swe -- mini-swe-mcp stdio --workspace ~/mcp-workspace

# Read-only code review sandbox (use a distinct --container when running alongside writable mode)
claude mcp add mini-swe-review -- mini-swe-mcp stdio --workspace ~/mcp-workspace --container mini-swe-mcp-review --read-only
```

Verify inside Claude Code with `/mcp`. You will see strictly 2 tools (`bash`, `job_manage`), 3 opt-in prompts (`/mcp__mini-swe__swe_solve`, `/mcp__mini-swe__code_review`, `/mcp__mini-swe__debug_failure`), and the `sandbox://info` resource.

---

## 2. Claude Desktop

Add to `~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or `~/.config/Claude/claude_desktop_config.json` (Linux):

```json
{
  "mcpServers": {
    "mini-swe": {
      "command": "/absolute/path/to/mini-swe-mcp",
      "args": [
        "stdio",
        "--workspace",
        "/absolute/path/to/mcp-workspace"
      ]
    }
  }
}
```

---

## 3. Cursor

Add to `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global):

```json
{
  "mcpServers": {
    "mini-swe": {
      "command": "mini-swe-mcp",
      "args": [
        "stdio",
        "--workspace",
        "/absolute/path/to/mcp-workspace"
      ]
    }
  }
}
```

---

## 4. Windsurf

Add to `~/.codeium/windsurf/mcp_config.json`:

```json
{
  "mcpServers": {
    "mini-swe": {
      "command": "mini-swe-mcp",
      "args": [
        "stdio",
        "--workspace",
        "/absolute/path/to/mcp-workspace"
      ]
    }
  }
}
```

---

## 5. VS Code / GitHub Copilot

Add to `.vscode/mcp.json`:

```json
{
  "servers": {
    "mini-swe": {
      "type": "stdio",
      "command": "mini-swe-mcp",
      "args": [
        "stdio",
        "--workspace",
        "${workspaceFolder}"
      ]
    }
  }
}
```

---

## 6. Zed

Add to Zed `settings.json`:

```json
{
  "context_servers": {
    "mini-swe": {
      "command": {
        "path": "mini-swe-mcp",
        "args": ["stdio", "--workspace", "/absolute/path/to/mcp-workspace"]
      }
    }
  }
}
```

---

## 7. OpenCode

Add to `opencode.json`:

```json
{
  "mcp": {
    "mini-swe": {
      "type": "local",
      "command": ["mini-swe-mcp", "stdio", "--workspace", "/absolute/path/to/mcp-workspace"],
      "enabled": true
    }
  }
}
```

---

## 8. Gemini App (Custom Connected App — Remote HTTPS + OAuth 2.1)

1. Run `mini-swe-mcp init` and follow [Remote OAuth 2.1 Setup](remote-oauth.md) with `cloudflared` or Caddy.
2. Open **gemini.google.com** → **Settings** → **Connected Apps** → **Custom apps** → **Add a custom app** (or `gemini.google.com/devmode`).
3. Enter your MCP Server URL: `https://mcp.example.com/mcp`.
4. Gemini discovers `/.well-known/oauth-authorization-server`, registers via DCR (`POST /register`), and redirects your browser to `/oauth/consent`.
5. Enter your `OAUTH_APPROVAL_PASSWORD` and click **Approve**.

---

## 9. ChatGPT Remote MCP (Remote HTTPS + OAuth 2.1)

1. Configure your HTTPS tunnel and `mini-swe-mcp serve` as described in [Remote OAuth 2.1 Setup](remote-oauth.md).
2. Add ChatGPT's OAuth callback host to `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS` (or configure static client credentials).
3. Register `https://mcp.example.com/mcp` as a custom MCP connector in ChatGPT and complete the browser consent screen.
