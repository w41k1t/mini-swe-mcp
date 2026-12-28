from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import Settings, _is_loopback_hostname

logger = logging.getLogger(__name__)

SCOPE = "mcp"
OWNER_SUBJECT = "owner"
AUTH_CODE_TTL_SECONDS = 300
CONSENT_TTL_SECONDS = 600
MAX_DCR_CLIENTS = 64
MAX_PENDING_AUTH = 256
MAX_CONSENT_FAILURES_PER_REQUEST = 5
GLOBAL_CONSENT_FAILURE_LIMIT = 20
GLOBAL_CONSENT_FAILURE_WINDOW_SECONDS = 300
DCR_RATE_LIMIT = 20
DCR_RATE_WINDOW_SECONDS = 60


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _host_matches_pattern(hostname: str, pattern: str) -> bool:
    hostname = hostname.lower()
    pattern = pattern.lower()
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return hostname.endswith(suffix) or hostname == pattern[2:]
    return fnmatchcase(hostname, pattern)


def _is_allowed_value(value: str, allowlist: list[str]) -> bool:
    value = value.lower()
    entries = {entry.lower() for entry in allowlist}
    if value in entries:
        return True
    base, colon, port = value.rpartition(":")
    return bool(colon and port.isascii() and port.isdigit() and f"{base}:*" in entries)


class HostCheckMiddleware:
    """Reject HTTP requests whose Host header is not explicitly allowlisted."""

    def __init__(self, app: Any, allowed_hosts: list[str]) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            host_values = [
                value.decode("latin-1")
                for key, value in scope.get("headers", [])
                if key.lower() == b"host"
            ]
            if len(host_values) != 1 or not _is_allowed_value(host_values[0], self.allowed_hosts):
                response = JSONResponse({"error": "invalid_host"}, status_code=421)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def build_transport_security(settings: Settings) -> TransportSecuritySettings:
    issuer = urlsplit(settings.oauth_issuer_url or "")
    hostname = issuer.hostname or ""
    scheme = issuer.scheme or "https"
    netloc = issuer.netloc
    allowed_hosts = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    if netloc:
        allowed_hosts.append(netloc)
    if hostname:
        bracketed = f"[{hostname}]" if ":" in hostname else hostname
        allowed_hosts.extend([bracketed, f"{bracketed}:*"])
    allowed_hosts.extend(settings.allowed_hosts)

    allowed_origins = [
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    ]
    if netloc:
        allowed_origins.append(f"{scheme}://{netloc}")
    if hostname and netloc and (":" not in netloc or netloc.endswith(":443") or netloc.endswith(":80")):
        allowed_origins.append(f"{scheme}://{hostname}")
    allowed_origins.extend(settings.allowed_origins)

    def _dedupe(items: list[str]) -> list[str]:
        return list(dict.fromkeys(item for item in items if item))

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_dedupe(allowed_hosts),
        allowed_origins=_dedupe(allowed_origins),
        validate_host=True,
        validate_origin=True,
    )


class OAuthStateStore:
    """Small file-backed OAuth state store; tokens are stored hashed at rest."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data: dict[str, Any] = self._load()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "version": 1,
            "clients": {},
            "auth_codes": {},
            "access_tokens": {},
            "refresh_tokens": {},
        }

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            data = self._empty()
            self.data = data
            self.save()
            return data
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read OAuth state store at {self.path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"OAuth state store at {self.path} is not a JSON object")
        for bucket in ("clients", "auth_codes", "access_tokens", "refresh_tokens"):
            if not isinstance(loaded.get(bucket), dict):
                raise ValueError(f"OAuth state store at {self.path} is missing object {bucket!r}")
        return loaded

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".oauth-store-", suffix=".tmp", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        finally:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass


@dataclass
class PendingAuthorization:
    request_id: str
    client_id: str
    client_name: str
    redirect_uri: str
    redirect_uri_provided_explicitly: bool
    scopes: list[str]
    code_challenge: str
    state: str | None
    resource: str
    expires_at: float
    failed_attempts: int = 0


class LocalOAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Self-contained OAuth 2.1 authorization server with PKCE, optional DCR and static client."""

    def __init__(self, settings: Settings) -> None:
        if not settings.oauth_issuer_url or not settings.oauth_resource_url:
            raise ValueError("OAuth URLs are required")
        self.settings = settings
        self.issuer_url = settings.oauth_issuer_url
        self.resource_url = settings.oauth_resource_url
        self.store = OAuthStateStore(settings.oauth_state_path)
        self.static_client = self._build_static_client()
        self._lock = asyncio.Lock()
        self._pending: dict[str, PendingAuthorization] = {}
        self._dcr_timestamps: deque[float] = deque()
        self._consent_failure_timestamps: deque[float] = deque()
        self.max_dcr_clients = MAX_DCR_CLIENTS
        self.max_pending_auth = MAX_PENDING_AUTH
        self.max_consent_failures_per_request = MAX_CONSENT_FAILURES_PER_REQUEST
        self.global_consent_failure_limit = GLOBAL_CONSENT_FAILURE_LIMIT
        self.dcr_rate_limit = DCR_RATE_LIMIT

    def _build_static_client(self) -> OAuthClientInformationFull | None:
        if not self.settings.has_static_oauth_client:
            return None
        return OAuthClientInformationFull(
            client_id=self.settings.oauth_static_client_id or "",
            client_secret=self.settings.oauth_static_client_secret,
            client_id_issued_at=int(time.time()),
            client_secret_expires_at=0,
            redirect_uris=[AnyUrl(uri) for uri in self.settings.oauth_static_redirect_uris],
            token_endpoint_auth_method=self.settings.oauth_static_token_auth_method,
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=SCOPE,
            client_name="mini-swe-mcp static client",
            application_type="web",
        )

    def _save_locked(self) -> None:
        now = time.time()
        for bucket in ("auth_codes", "access_tokens", "refresh_tokens"):
            records = self.store.data[bucket]
            for key, record in list(records.items()):
                expires_at = record.get("expires_at")
                if expires_at is not None and expires_at <= now:
                    del records[key]
        self.store.save()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if self.static_client is not None and hmac.compare_digest(
            client_id.encode("utf-8"), self.static_client.client_id.encode("utf-8")
        ):
            return self.static_client
        async with self._lock:
            record = self.store.data["clients"].get(client_id)
            if record is None:
                return None
            try:
                return OAuthClientInformationFull.model_validate(record)
            except Exception:  # noqa: BLE001 - corrupt record must not authenticate
                logger.exception("Ignoring malformed OAuth client record %r", client_id)
                return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not self.settings.oauth_dcr_enabled:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Dynamic client registration is disabled",
            )
        if not client_info.redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="redirect_uris is required",
            )
        allowed_hosts = self.settings.oauth_dcr_allowed_redirect_hosts
        for uri in client_info.redirect_uris:
            parsed = urlsplit(str(uri))
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.fragment:
                raise RegistrationError(error="invalid_redirect_uri", error_description=f"Invalid redirect URI: {uri}")
            if parsed.scheme != "https" and not _is_loopback_hostname(parsed.hostname):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description="redirect_uris must use https unless loopback",
                )
            if not any(_host_matches_pattern(parsed.hostname, pattern) for pattern in allowed_hosts):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"Redirect URI host is not allowed: {parsed.hostname}",
                )
        if client_info.token_endpoint_auth_method not in {
            "client_secret_post",
            "client_secret_basic",
            "none",
        }:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="Unsupported token_endpoint_auth_method",
            )
        scope = (client_info.scope or "").split()
        if not scope:
            client_info.scope = SCOPE
        elif set(scope) != {SCOPE}:
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description=f"Only the {SCOPE!r} scope is supported",
            )
        async with self._lock:
            now = time.monotonic()
            cutoff = now - DCR_RATE_WINDOW_SECONDS
            while self._dcr_timestamps and self._dcr_timestamps[0] < cutoff:
                self._dcr_timestamps.popleft()
            if len(self._dcr_timestamps) >= self.dcr_rate_limit:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="Too many registration requests; retry later",
                )
            if len(self.store.data["clients"]) >= self.max_dcr_clients:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="Maximum number of registered clients reached",
                )
            if client_info.client_id in self.store.data["clients"]:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description="client_id already exists",
                )
            self._dcr_timestamps.append(now)
            self.store.data["clients"][client_info.client_id] = client_info.model_dump(mode="json")
            self._save_locked()

    def _same_resource(self, candidate: str) -> bool:
        return candidate.rstrip("/") == self.resource_url.rstrip("/")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        requested = params.scopes or [SCOPE]
        if set(requested) != {SCOPE}:
            raise AuthorizeError(error="invalid_scope", error_description=f"Only the {SCOPE!r} scope is supported")
        if params.resource is not None and not self._same_resource(params.resource):
            raise AuthorizeError(error="invalid_target", error_description="resource does not match this MCP server")
        now = time.time()
        pending = PendingAuthorization(
            request_id=secrets.token_urlsafe(32),
            client_id=client.client_id,
            client_name=client.client_name or client.client_id,
            redirect_uri=str(params.redirect_uri),
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            scopes=[SCOPE],
            code_challenge=params.code_challenge,
            state=params.state,
            resource=self.resource_url,
            expires_at=now + CONSENT_TTL_SECONDS,
        )
        async with self._lock:
            for key, old in list(self._pending.items()):
                if old.expires_at <= now:
                    del self._pending[key]
            if len(self._pending) >= self.max_pending_auth:
                raise AuthorizeError(
                    error="temporarily_unavailable",
                    error_description="Too many pending authorization requests; retry later",
                )
            self._pending[pending.request_id] = pending
        consent_url = f"{self.issuer_url}/oauth/consent"
        return f"{consent_url}?{urlencode({'request_id': pending.request_id})}"

    async def get_pending(self, request_id: str) -> PendingAuthorization | None:
        async with self._lock:
            pending = self._pending.get(request_id)
            if pending is None:
                return None
            if pending.expires_at <= time.time():
                del self._pending[request_id]
                return None
            return pending

    def verify_approval_password(self, candidate: str) -> bool:
        expected = self.settings.oauth_approval_password or ""
        return bool(expected) and hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))

    def _prune_consent_failures_locked(self, now_mono: float) -> None:
        cutoff = now_mono - GLOBAL_CONSENT_FAILURE_WINDOW_SECONDS
        while self._consent_failure_timestamps and self._consent_failure_timestamps[0] < cutoff:
            self._consent_failure_timestamps.popleft()

    async def is_consent_rate_limited(self) -> bool:
        async with self._lock:
            self._prune_consent_failures_locked(time.monotonic())
            return len(self._consent_failure_timestamps) >= self.global_consent_failure_limit

    async def record_consent_failure(self, request_id: str) -> tuple[bool, bool]:
        """Record a failed consent password attempt.

        Returns (request_invalidated, globally_rate_limited).
        """
        async with self._lock:
            now_mono = time.monotonic()
            self._prune_consent_failures_locked(now_mono)
            self._consent_failure_timestamps.append(now_mono)
            globally_limited = len(self._consent_failure_timestamps) >= self.global_consent_failure_limit
            pending = self._pending.get(request_id)
            invalidated = False
            if pending is not None:
                pending.failed_attempts += 1
                if pending.failed_attempts >= self.max_consent_failures_per_request:
                    self._pending.pop(request_id, None)
                    invalidated = True
            return invalidated, globally_limited

    def is_valid_consent_origin(self, origin: str | None) -> bool:
        if not origin:
            return True
        parsed_origin = urlsplit(origin)
        parsed_issuer = urlsplit(self.issuer_url)
        return (
            parsed_origin.scheme.lower() == parsed_issuer.scheme.lower()
            and parsed_origin.netloc.lower() == parsed_issuer.netloc.lower()
        )

    async def complete_authorization(self, request_id: str) -> str | None:
        now = time.time()
        async with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None or pending.expires_at <= now:
                return None
            code = secrets.token_urlsafe(48)
            auth_code = AuthorizationCode(
                code=code,
                scopes=pending.scopes,
                expires_at=now + AUTH_CODE_TTL_SECONDS,
                client_id=pending.client_id,
                code_challenge=pending.code_challenge,
                redirect_uri=AnyUrl(pending.redirect_uri),
                redirect_uri_provided_explicitly=pending.redirect_uri_provided_explicitly,
                resource=pending.resource,
                subject=OWNER_SUBJECT,
            )
            self.store.data["auth_codes"][_hash_token(code)] = auth_code.model_dump(mode="json", exclude={"code"})
            self._save_locked()
        query: dict[str, str] = {"code": code}
        if pending.state is not None:
            query["state"] = pending.state
        return construct_redirect_uri(pending.redirect_uri, **query)

    async def deny_authorization(self, request_id: str) -> str | None:
        async with self._lock:
            pending = self._pending.pop(request_id, None)
        if pending is None or pending.expires_at <= time.time():
            return None
        query: dict[str, str] = {"error": "access_denied"}
        if pending.state is not None:
            query["state"] = pending.state
        return construct_redirect_uri(pending.redirect_uri, **query)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        async with self._lock:
            record = self.store.data["auth_codes"].get(_hash_token(authorization_code))
            if record is None or record.get("client_id") != client.client_id:
                return None
            try:
                return AuthorizationCode.model_validate({**record, "code": authorization_code})
            except Exception:  # noqa: BLE001
                logger.exception("Ignoring malformed authorization code record")
                return None

    def _issue_access_token_locked(
        self,
        *,
        client_id: str,
        scopes: list[str],
        resource: str | None,
        subject: str | None,
    ) -> tuple[str, int]:
        now = int(time.time())
        ttl = self.settings.oauth_access_token_ttl_seconds
        access_token = secrets.token_urlsafe(48)
        self.store.data["access_tokens"][_hash_token(access_token)] = {
            "client_id": client_id,
            "scopes": scopes,
            "expires_at": now + ttl,
            "resource": resource or self.resource_url,
            "subject": subject or OWNER_SUBJECT,
        }
        return access_token, ttl

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        async with self._lock:
            key = _hash_token(authorization_code.code)
            record = self.store.data["auth_codes"].get(key)
            if record is None or record.get("client_id") != client.client_id:
                raise TokenError(error="invalid_grant", error_description="authorization code does not exist")
            del self.store.data["auth_codes"][key]
            now = int(time.time())
            access_token, ttl = self._issue_access_token_locked(
                client_id=client.client_id,
                scopes=authorization_code.scopes,
                resource=authorization_code.resource,
                subject=authorization_code.subject,
            )
            refresh_token = secrets.token_urlsafe(64)
            refresh_ttl = self.settings.oauth_refresh_token_ttl_seconds
            self.store.data["refresh_tokens"][_hash_token(refresh_token)] = {
                "client_id": client.client_id,
                "scopes": authorization_code.scopes,
                "expires_at": now + refresh_ttl,
                "resource": authorization_code.resource or self.resource_url,
                "subject": authorization_code.subject or OWNER_SUBJECT,
            }
            self._save_locked()
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ttl,
            scope=" ".join(authorization_code.scopes),
            refresh_token=refresh_token,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        async with self._lock:
            record = self.store.data["refresh_tokens"].get(_hash_token(refresh_token))
            if record is None or record.get("client_id") != client.client_id:
                return None
            if record.get("expires_at") is not None and record["expires_at"] <= time.time():
                return None
            try:
                return RefreshToken.model_validate({**record, "token": refresh_token})
            except Exception:  # noqa: BLE001
                logger.exception("Ignoring malformed refresh token record")
                return None

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        async with self._lock:
            record = self.store.data["refresh_tokens"].get(_hash_token(refresh_token.token))
            if record is None or record.get("client_id") != client.client_id:
                raise TokenError(error="invalid_grant", error_description="refresh token does not exist")
            if record.get("expires_at") is not None and record["expires_at"] <= time.time():
                raise TokenError(error="invalid_grant", error_description="refresh token has expired")
            effective_scopes = scopes or record.get("scopes") or refresh_token.scopes
            access_token, ttl = self._issue_access_token_locked(
                client_id=client.client_id,
                scopes=effective_scopes,
                resource=record.get("resource"),
                subject=record.get("subject"),
            )
            # Persistent Linking: keep the same refresh token and slide its expiry forward.
            record["expires_at"] = int(time.time()) + self.settings.oauth_refresh_token_ttl_seconds
            self._save_locked()
        # Non-rotating refresh token: return the exact same refresh token string.
        return OAuthToken(
            access_token=access_token,
            token_type="Bearer",
            expires_in=ttl,
            scope=" ".join(effective_scopes),
            refresh_token=refresh_token.token,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        static = self.settings.mcp_auth_token
        if static is not None and hmac.compare_digest(token.encode("utf-8"), static.encode("utf-8")):
            return AccessToken(
                token=token,
                client_id="static-bearer",
                scopes=[SCOPE],
                expires_at=None,
                resource=self.resource_url,
                subject=OWNER_SUBJECT,
            )
        async with self._lock:
            record = self.store.data["access_tokens"].get(_hash_token(token))
            if record is None:
                return None
            if record.get("expires_at") is not None and record["expires_at"] <= time.time():
                return None
            try:
                return AccessToken.model_validate({**record, "token": token})
            except Exception:  # noqa: BLE001
                logger.exception("Ignoring malformed access token record")
                return None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        if isinstance(token, AccessToken):
            if token.client_id == "static-bearer":
                return
            bucket = "access_tokens"
        else:
            bucket = "refresh_tokens"
        async with self._lock:
            self.store.data[bucket].pop(_hash_token(token.token), None)
            self._save_locked()


def build_auth_settings(settings: Settings) -> AuthSettings:
    assert settings.oauth_issuer_url is not None
    assert settings.oauth_resource_url is not None
    return AuthSettings(
        issuer_url=settings.oauth_issuer_url,
        resource_server_url=settings.oauth_resource_url,
        required_scopes=[SCOPE],
        scopes_supported=[SCOPE],
        client_registration_options=ClientRegistrationOptions(
            enabled=settings.oauth_dcr_enabled,
            valid_scopes=[SCOPE],
            default_scopes=[SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
        validate_token_resource=True,
    )


# No form-action directive: browsers apply it to redirect chains after form submission,
# which blocks the cross-origin 302 redirect back to Gemini's oauth-redirect host.
_CONSENT_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
_CONSENT_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": _CONSENT_CSP,
}


def _render_consent_page(pending: PendingAuthorization, *, error: str | None = None, status_code: int = 200) -> HTMLResponse:
    error_html = ""
    if error:
        error_html = f'<p class="error" role="alert">{html.escape(error)}</p>'
    scopes = html.escape(", ".join(pending.scopes))
    client = html.escape(pending.client_name)
    client_id = html.escape(pending.client_id)
    redirect_uri = html.escape(pending.redirect_uri)
    request_id = html.escape(pending.request_id, quote=True)
    body = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Authorize mini-swe-mcp</title>
<style>
body {{ font-family: system-ui, sans-serif; max-width: 36rem; margin: 3rem auto; padding: 0 1rem; line-height: 1.5; }}
main {{ border: 1px solid #d0d7de; border-radius: 8px; padding: 1.5rem; }}
code {{ background: #f3f4f6; padding: 0.1rem 0.3rem; border-radius: 4px; word-break: break-all; }}
.error {{ color: #b42318; font-weight: 600; }}
button {{ padding: 0.55rem 1rem; border-radius: 6px; border: 1px solid #1f6feb; cursor: pointer; }}
button.approve {{ background: #1f6feb; color: white; }}
button.deny {{ background: white; color: #1f6feb; }}
input[type=password] {{ width: 100%; padding: 0.5rem; box-sizing: border-box; }}
</style>
</head>
<body>
<main>
<h1>Authorize mini-swe-mcp</h1>
{error_html}
<p><strong>{client}</strong> (<code>{client_id}</code>) is requesting access to the mini-swe-mcp coding sandbox.</p>
<p>Requested scope: <code>{scopes}</code></p>
<p>Redirect URI: <code>{redirect_uri}</code></p>
<form method="post" action="/oauth/consent">
<input type="hidden" name="request_id" value="{request_id}">
<p><label for="password">Approval password</label><br>
<input id="password" name="password" type="password" required autocomplete="current-password" autofocus></p>
<p>
<button class="approve" type="submit" name="decision" value="approve">Approve</button>
<button class="deny" type="submit" name="decision" value="deny" formnovalidate>Deny</button>
</p>
</form>
</main>
</body>
</html>"""
    return HTMLResponse(body, status_code=status_code, headers=_CONSENT_HEADERS)


def make_consent_handler(provider: LocalOAuthProvider):
    async def consent_endpoint(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request_id", "")
            pending = await provider.get_pending(request_id)
            if pending is None:
                return HTMLResponse(
                    "<h1>Invalid or expired authorization request</h1>",
                    status_code=400,
                    headers=_CONSENT_HEADERS,
                )
            return _render_consent_page(pending)

        origin = request.headers.get("origin")
        if origin is not None and not provider.is_valid_consent_origin(origin):
            return HTMLResponse(
                "<h1>Cross-origin consent submission rejected</h1>",
                status_code=403,
                headers=_CONSENT_HEADERS,
            )

        try:
            form = await request.form()
        except Exception:  # noqa: BLE001
            return HTMLResponse("Invalid request", status_code=400, headers=_CONSENT_HEADERS)
        request_id = str(form.get("request_id", ""))
        decision = str(form.get("decision", ""))
        pending = await provider.get_pending(request_id)
        if pending is None:
            return HTMLResponse(
                "<h1>Invalid or expired authorization request</h1>",
                status_code=400,
                headers=_CONSENT_HEADERS,
            )
        if decision == "deny":
            redirect_url = await provider.deny_authorization(request_id)
            if redirect_url is None:
                return HTMLResponse("Invalid or expired request", status_code=400, headers=_CONSENT_HEADERS)
            return RedirectResponse(url=redirect_url, status_code=302, headers=_CONSENT_HEADERS)
        if decision != "approve":
            return _render_consent_page(pending, error="Invalid decision.", status_code=400)
        if await provider.is_consent_rate_limited():
            return HTMLResponse(
                "<h1>Too many failed authorization attempts</h1><p>Please wait before retrying.</p>",
                status_code=429,
                headers={**_CONSENT_HEADERS, "Retry-After": "60"},
            )
        password = str(form.get("password", ""))
        if not provider.verify_approval_password(password):
            invalidated, globally_limited = await provider.record_consent_failure(request_id)
            if globally_limited:
                return HTMLResponse(
                    "<h1>Too many failed authorization attempts</h1><p>Please wait before retrying.</p>",
                    status_code=429,
                    headers={**_CONSENT_HEADERS, "Retry-After": "60"},
                )
            if invalidated:
                return HTMLResponse(
                    "<h1>Authorization request invalidated</h1><p>Too many failed password attempts; restart authorization.</p>",
                    status_code=400,
                    headers=_CONSENT_HEADERS,
                )
            return _render_consent_page(pending, error="Incorrect approval password.", status_code=401)
        redirect_url = await provider.complete_authorization(request_id)
        if redirect_url is None:
            return HTMLResponse(
                "<h1>Invalid or expired authorization request</h1>",
                status_code=400,
                headers=_CONSENT_HEADERS,
            )
        return RedirectResponse(url=redirect_url, status_code=302, headers=_CONSENT_HEADERS)

    return consent_endpoint
