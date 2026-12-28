# Remote HTTPS, `cloudflared`, and OAuth 2.1 Guide

When exposing `mini-swe-mcp` over HTTPS (for **Gemini App**, **ChatGPT Remote MCP**, or remote agents), the server runs in **stateless Streamable HTTP** mode (`mini-swe-mcp serve`), binds strictly to loopback (`127.0.0.1`), and enforces **fail-closed OAuth 2.1**.

---

## 1. Quick Setup

```bash
# Generate .env (0600) with cryptographically random secrets
mini-swe-mcp init

# Start hardened sandbox container
docker compose up -d --build

# Audit everything before exposing the tunnel
mini-swe-mcp doctor --mode http

# Run the server
mini-swe-mcp serve
```

The server refuses to start if:
- `OAUTH_ISSUER_URL` or `OAUTH_RESOURCE_URL` is missing, non-HTTPS (except loopback), or mismatched.
- `OAUTH_APPROVAL_PASSWORD` is shorter than 12 characters or contains placeholder text.
- Neither DCR (`OAUTH_DCR_ENABLED=true` with a non-empty `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS`) nor a valid static client is configured.
- `MCP_HOST` is not a loopback address (`0.0.0.0` is rejected).

---

## 2. `cloudflared` Named Tunnel & `httpHostHeader` (Preventing `421`)

`mini-swe-mcp` enables MCP `TransportSecuritySettings` (DNS rebinding protection) **and** wraps the ASGI app with `HostCheckMiddleware`. Allowed `Host` values automatically include loopback (`127.0.0.1`, `127.0.0.1:*`, `localhost`, `localhost:*`, `[::1]`, `[::1]:*`), the `OAUTH_ISSUER_URL` hostname, and any extra `MCP_ALLOWED_HOSTS`.

Configure `httpHostHeader` in `~/.cloudflared/config.yml` so Cloudflare forwards your public hostname:

```yaml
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

Endpoints exposed through your tunnel:
- MCP endpoint: `https://mcp.example.com/mcp`
- Authorization Server Metadata: `https://mcp.example.com/.well-known/oauth-authorization-server`
- Protected Resource Metadata: `https://mcp.example.com/.well-known/oauth-protected-resource/mcp`
- Consent UI: `https://mcp.example.com/oauth/consent`
- Health check: `https://mcp.example.com/healthz`

---

## 3. OAuth 2.1 Modes

### Option A: Dynamic Client Registration (RFC 7591 — Default)

```dotenv
OAUTH_DCR_ENABLED=true
OAUTH_DCR_ALLOWED_REDIRECT_HOSTS=oauth-redirect.googleusercontent.com,oauth-redirect-sandbox.googleusercontent.com,oauth-redirect-test.googleusercontent.com,vertexaisearch.cloud.google.com
```

- Only clients whose `redirect_uris` match `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS` (exact or `*.domain`) can register.
- Registration alone grants **no tokens**: every authorization still requires interactive approval with `OAUTH_APPROVAL_PASSWORD` on `/oauth/consent`.

### Option B: Static OAuth Client

```dotenv
OAUTH_DCR_ENABLED=false
OAUTH_STATIC_CLIENT_ID=mini-swe-mcp
OAUTH_STATIC_CLIENT_SECRET=<at least 32 random characters>
OAUTH_STATIC_REDIRECT_URIS=https://oauth-redirect.googleusercontent.com/r/<callback>
OAUTH_STATIC_TOKEN_AUTH_METHOD=client_secret_post
```

Set `OAUTH_STATIC_TOKEN_AUTH_METHOD=client_secret_basic` if your client uses HTTP Basic authentication at `/token`.

### Optional Local Static Bearer Token (for `curl` / CI smoke tests)

Set `MCP_AUTH_TOKEN` (≥32 chars, no whitespace) to allow direct `Authorization: Bearer <token>` calls alongside OAuth.

---

## 4. Token Storage & Persistent Linking

- All OAuth state is stored atomically in `OAUTH_STATE_PATH` (default `data/oauth-store.json`, mode `0600`).
- Authorization codes, access tokens, and refresh tokens are stored **SHA-256 hashed at rest**.
- **Non-rotating refresh tokens**: Refreshing issues a new access token (default TTL 1 hour) and returns the same refresh token with its expiry slid forward (default 30 days) for reliable Persistent Linking across reconnects.
- Revoke tokens via `POST /revoke` (RFC 7009), or delete `data/oauth-store.json` to invalidate all issued tokens and DCR clients.

---

## 5. Troubleshooting

| Error | Cause & Fix |
| --- | --- |
| `421 Misdirected Request` | `Host` header is not in allowlist. Verify `cloudflared` `httpHostHeader` matches `OAUTH_ISSUER_URL`, or add hosts to `MCP_ALLOWED_HOSTS`. |
| `401` + `WWW-Authenticate` | Missing, expired, or invalid Bearer token. Client should refresh or re-authorize via well-known metadata. |
| `invalid_redirect_uri` | Static client redirect URI does not match exactly, or DCR client's host is not in `OAUTH_DCR_ALLOWED_REDIRECT_HOSTS`. |
| `invalid_grant` / `incorrect code_verifier` | PKCE S256 mismatch or expired/reused authorization code (5-minute TTL, single use). |
| `401 Incorrect approval password` | Password entered on `/oauth/consent` does not match `OAUTH_APPROVAL_PASSWORD`. |
