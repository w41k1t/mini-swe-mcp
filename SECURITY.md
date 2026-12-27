# Security Policy

## Reporting a vulnerability

Please report security issues privately through GitHub Security Advisories on
the repository instead of opening a public issue. Include reproduction steps
and the potential impact.

## Security model and operational notes

- The Docker sandbox is the primary isolation boundary. `mini-swe-mcp` runs
  with `network_mode: none`, a non-root container user, dropped capabilities,
  a read-only root filesystem, and resource limits by default. Enabling
  `docker-compose.net.yml` grants outbound network access to the entire
  sandbox for as long as that override is active.
- Use `docker-compose.review.yml` to mount `/workspace` read-only for review
  sessions. Prompt instructions alone are not an enforcement boundary.
- Never place secrets, credentials, SSH keys, or private `.env` files inside
  `WORKSPACE_HOST_PATH`; the model can read everything under `/workspace` and
  may send it to the MCP client/model provider.
- OAuth is fail-closed: `OAUTH_APPROVAL_PASSWORD` is required, DCR is only
  allowed for explicitly allowlisted redirect hosts, and static client secrets
  must be high-entropy. Generate secrets with `secrets.token_urlsafe(...)`;
  placeholder values are rejected at startup.
- OAuth state is stored in `OAUTH_STATE_PATH` (mode `0600`). Access tokens,
  refresh tokens, and authorization codes are stored only as SHA-256 hashes;
  dynamically registered client metadata (including that client's secret) is
  stored in the same file. Protect and back up this file accordingly.
- Refresh tokens are intentionally non-rotating and slide their expiry on
  refresh for Gemini Persistent Linking. Revoke tokens through `/revoke` or
  remove `OAUTH_STATE_PATH` to invalidate them.
- Process cleanup combines process-group signaling with a `MINI_SWE_JOB_ID`
  environment-tag scan. A command that intentionally clears its environment
  and starts a new session (`env -i setsid ...`) can evade that best-effort
  cleanup, though it remains confined to the sandbox container. Recreate the
  container with `docker compose up -d --force-recreate` if needed.
