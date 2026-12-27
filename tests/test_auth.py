from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from mini_swe_mcp.auth import (
    HostCheckMiddleware,
    LocalOAuthProvider,
    build_transport_security,
)
from mini_swe_mcp.config import Settings
from mini_swe_mcp.server import _format_settings_error, create_server_app
from tests.helpers import (
    APPROVAL_PASSWORD,
    CLIENT_ID,
    CLIENT_SECRET,
    REDIRECT_URI,
    FakeRunner,
    make_env,
    make_settings,
    mcp_headers,
    oauth_authorize,
    parse_mcp_response,
    pkce_pair,
    response_location_query,
)


def _client(app: object) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:8765", follow_redirects=False)


def _app_and_client(tmp_path: Path, **overrides: object) -> tuple[TestClient, FakeRunner, Settings]:
    settings = make_settings(tmp_path, **overrides)
    runner = FakeRunner()
    app = create_server_app(settings, runner=runner)
    return _client(app), runner, settings


# ---------------------------------------------------------------------------
# Fail-closed configuration
# ---------------------------------------------------------------------------


def test_settings_fail_closed_without_oauth(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAuth is required"):
        Settings.from_env(make_env(tmp_path, OAUTH_ISSUER_URL=None, OAUTH_RESOURCE_URL=None))


def test_settings_fail_closed_without_any_auth(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAuth is required"):
        Settings.from_env(
            make_env(
                tmp_path,
                MCP_AUTH_TOKEN=None,
                OAUTH_ISSUER_URL=None,
                OAUTH_RESOURCE_URL=None,
                OAUTH_STATIC_CLIENT_ID=None,
                OAUTH_STATIC_CLIENT_SECRET=None,
                OAUTH_STATIC_REDIRECT_URIS=None,
                OAUTH_APPROVAL_PASSWORD=None,
            )
        )


def test_settings_require_approval_password(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAUTH_APPROVAL_PASSWORD"):
        Settings.from_env(make_env(tmp_path, OAUTH_APPROVAL_PASSWORD=None))
    with pytest.raises(ValidationError, match="OAUTH_APPROVAL_PASSWORD"):
        Settings.from_env(make_env(tmp_path, OAUTH_APPROVAL_PASSWORD="short"))


def test_settings_reject_short_static_bearer_token(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="MCP_AUTH_TOKEN"):
        Settings.from_env(make_env(tmp_path, MCP_AUTH_TOKEN="too-short"))


def test_settings_require_static_client_or_dcr(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="static client"):
        Settings.from_env(
            make_env(
                tmp_path,
                OAUTH_STATIC_CLIENT_ID=None,
                OAUTH_STATIC_CLIENT_SECRET=None,
                OAUTH_STATIC_REDIRECT_URIS=None,
                OAUTH_DCR_ENABLED="false",
            )
        )


def test_settings_dcr_requires_redirect_host_allowlist(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAUTH_DCR_ALLOWED_REDIRECT_HOSTS"):
        Settings.from_env(
            make_env(
                tmp_path,
                OAUTH_STATIC_CLIENT_ID=None,
                OAUTH_STATIC_CLIENT_SECRET=None,
                OAUTH_STATIC_REDIRECT_URIS=None,
                OAUTH_DCR_ENABLED="true",
            )
        )


def test_settings_reject_non_loopback_bind_host(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="loopback"):
        Settings.from_env(make_env(tmp_path, MCP_HOST="0.0.0.0"))


def test_settings_reject_http_public_oauth_urls(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="https"):
        Settings.from_env(
            make_env(
                tmp_path,
                OAUTH_ISSUER_URL="http://mcp.example.com",
                OAUTH_RESOURCE_URL="http://mcp.example.com/mcp",
            )
        )


def test_settings_require_resource_path_mcp(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="/mcp"):
        Settings.from_env(
            make_env(
                tmp_path,
                OAUTH_RESOURCE_URL="http://127.0.0.1:8765/other",
            )
        )


def test_settings_require_matching_oauth_hosts(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="same host"):
        Settings.from_env(make_env(tmp_path, OAUTH_RESOURCE_URL="http://localhost:8765/mcp"))


def test_settings_reject_partial_static_client(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Settings.from_env(make_env(tmp_path, OAUTH_STATIC_CLIENT_SECRET=None))


def test_settings_reject_placeholder_secrets(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="placeholder"):
        Settings.from_env(make_env(tmp_path, OAUTH_APPROVAL_PASSWORD="replace_with_a_long_password"))
    with pytest.raises(ValidationError, match="placeholder"):
        Settings.from_env(make_env(tmp_path, OAUTH_STATIC_CLIENT_SECRET="replace_with_" + "x" * 40))
    with pytest.raises(ValidationError, match="placeholder"):
        Settings.from_env(make_env(tmp_path, MCP_AUTH_TOKEN="replace-with-" + "x" * 40))


def test_settings_error_message_does_not_leak_secrets(tmp_path: Path) -> None:
    secret = "very-secret-client-secret-" + "z" * 40
    with pytest.raises(ValidationError) as excinfo:
        Settings.from_env(
            make_env(
                tmp_path,
                OAUTH_STATIC_CLIENT_SECRET=secret,
                OAUTH_APPROVAL_PASSWORD="replace_with_a_long_password",
            )
        )
    formatted = _format_settings_error(excinfo.value)
    assert "placeholder" in formatted
    assert secret not in formatted


def test_settings_require_redirect_uri_for_static_client(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="OAUTH_STATIC_REDIRECT_URIS"):
        Settings.from_env(make_env(tmp_path, OAUTH_STATIC_REDIRECT_URIS=None))


def test_settings_reject_insecure_non_loopback_redirect_uri(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="https"):
        Settings.from_env(
            make_env(tmp_path, OAUTH_STATIC_REDIRECT_URIS="http://gemini.example.com/callback")
        )


def test_settings_accept_dcr_only_configuration(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        OAUTH_STATIC_CLIENT_ID=None,
        OAUTH_STATIC_CLIENT_SECRET=None,
        OAUTH_STATIC_REDIRECT_URIS=None,
        OAUTH_DCR_ENABLED="true",
        OAUTH_DCR_ALLOWED_REDIRECT_HOSTS="gemini.example.com,127.0.0.1",
    )
    assert settings.oauth_dcr_enabled is True
    assert settings.has_static_oauth_client is False


def test_corrupt_oauth_state_fails_closed(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings.oauth_state_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="OAuth state store"):
        LocalOAuthProvider(settings)


# ---------------------------------------------------------------------------
# Host / transport security
# ---------------------------------------------------------------------------


def test_transport_security_includes_public_host_and_localhost(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        OAUTH_ISSUER_URL="https://mcp.example.com",
        OAUTH_RESOURCE_URL="https://mcp.example.com/mcp",
    )
    security = build_transport_security(settings)
    assert security.enable_dns_rebinding_protection is True
    assert "mcp.example.com" in security.allowed_hosts
    assert "mcp.example.com:*" in security.allowed_hosts
    assert "127.0.0.1:*" in security.allowed_hosts
    assert "https://mcp.example.com" in security.allowed_origins
    assert "http://127.0.0.1:*" in security.allowed_origins


def test_host_middleware_rejects_bad_host_with_421(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(
        tmp_path,
        OAUTH_ISSUER_URL="https://mcp.example.com",
        OAUTH_RESOURCE_URL="https://mcp.example.com/mcp",
    )
    with client:
        assert client.get("/healthz", headers={"Host": "evil.example"}).status_code == 421
        assert client.get("/healthz", headers={"Host": "mcp.example.com"}).status_code == 200
        assert client.get("/healthz").status_code == 200  # base_url host 127.0.0.1:8765


def test_mcp_endpoint_rejects_wrong_host_header(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    with client:
        response = client.post(
            "/mcp",
            headers={**mcp_headers(), "Host": "attacker.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 421
        assert response.json() == {"error": "invalid_host"}


def test_host_check_middleware_passes_non_http_scopes() -> None:
    seen: list[str] = []

    async def app(scope: dict, receive: object, send: object) -> None:
        seen.append(scope["type"])

    middleware = HostCheckMiddleware(app, ["127.0.0.1:*"])
    import asyncio

    asyncio.run(middleware({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


# ---------------------------------------------------------------------------
# Bearer auth and tool listing
# ---------------------------------------------------------------------------


def test_missing_and_wrong_bearer_token_return_401(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    with client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        missing = client.post("/mcp", json=body, headers={"Accept": "application/json, text/event-stream"})
        assert missing.status_code == 401
        assert "resource_metadata=" in missing.headers.get("www-authenticate", "")

        wrong = client.post("/mcp", json=body, headers=mcp_headers("wrong-" + "x" * 40))
        assert wrong.status_code == 401

        short = client.post("/mcp", json=body, headers=mcp_headers(""))
        assert short.status_code == 401


def test_static_bearer_calls_tools_list_only_two_tools(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    with client:
        response = client.post(
            "/mcp",
            headers=mcp_headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 200
        payload = parse_mcp_response(response)
        tools = payload["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["bash", "job_manage"]

        bash = tools[0]
        assert "stateless" in bash["description"].lower()
        assert "job_manage" in bash["description"]
        assert "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" not in bash["description"]
        assert bash["annotations"]["destructiveHint"] is True
        assert bash["annotations"]["readOnlyHint"] is False
        assert bash["annotations"]["openWorldHint"] is False
        assert tools[1]["annotations"]["destructiveHint"] is True
        props = bash["inputSchema"]["properties"]
        assert props["wait_seconds"]["maximum"] == 45
        assert props["wait_seconds"]["default"] == 20
        assert props["timeout_seconds"]["minimum"] == 5
        assert props["timeout_seconds"]["maximum"] == 900
        assert bash["inputSchema"]["required"] == ["command"]

        job = tools[1]
        assert job["inputSchema"]["properties"]["action"]["enum"] == ["status", "cancel", "list"]
        assert job["inputSchema"]["properties"]["wait_seconds"]["maximum"] == 30
        assert job["inputSchema"]["properties"]["wait_seconds"]["default"] == 10


def test_initialize_returns_server_instructions(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    with client:
        response = client.post(
            "/mcp",
            headers=mcp_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert response.status_code == 200
        payload = parse_mcp_response(response)
        instructions = payload["result"]["instructions"]
        assert "stateless" in instructions.lower()
        assert "job_manage" in instructions


# ---------------------------------------------------------------------------
# OAuth 2.1 (PKCE + static client + non-rotating refresh tokens)
# ---------------------------------------------------------------------------


def _exchange_code(
    client: TestClient,
    *,
    code: str,
    verifier: str,
    client_id: str = CLIENT_ID,
    client_secret: str = CLIENT_SECRET,
    redirect_uri: str = REDIRECT_URI,
    resource: str = "http://127.0.0.1:8765/mcp",
    basic_auth: bool = False,
) -> object:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": resource,
    }
    kwargs: dict[str, object] = {"data": data}
    if basic_auth:
        kwargs["auth"] = (client_id, client_secret)
    else:
        data["client_secret"] = client_secret
    return client.post("/token", **kwargs)


def test_oauth_metadata_and_protected_resource_metadata(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    with client:
        meta = client.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200
        data = meta.json()
        assert data["issuer"] == "http://127.0.0.1:8765"
        assert data["authorization_endpoint"] == "http://127.0.0.1:8765/authorize"
        assert data["token_endpoint"] == "http://127.0.0.1:8765/token"
        assert data["code_challenge_methods_supported"] == ["S256"]
        assert data["grant_types_supported"] == ["authorization_code", "refresh_token"]
        assert "S256" in data["code_challenge_methods_supported"]

        resource = client.get("/.well-known/oauth-protected-resource/mcp")
        assert resource.status_code == 200
        rdata = resource.json()
        assert rdata["resource"] == "http://127.0.0.1:8765/mcp"
        assert rdata["authorization_servers"] == ["http://127.0.0.1:8765"]
        assert rdata["scopes_supported"] == ["mcp"]


def test_oauth_pkce_flow_consent_password_and_non_rotating_refresh(tmp_path: Path) -> None:
    client, _, settings = _app_and_client(tmp_path)
    verifier, challenge = pkce_pair()
    with client:
        consent = oauth_authorize(client, challenge=challenge, state="s-1")
        # oauth_authorize already submitted the approval; verify the redirect
        assert consent.status_code == 302
        location = urlsplit(consent.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == REDIRECT_URI
        query = parse_qs(location.query)
        assert query["state"] == ["s-1"]
        code = query["code"][0]

        # wrong PKCE verifier must fail and must not return tokens
        bad = _exchange_code(client, code=code, verifier="wrong-" + "v" * 40)
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_grant"

        # the code remains usable for the legitimate PKCE verifier
        token_response = _exchange_code(client, code=code, verifier=verifier)
        assert token_response.status_code == 200
        tokens = token_response.json()
        assert tokens["token_type"] == "Bearer"
        assert tokens["scope"] == "mcp"
        assert tokens["expires_in"] == settings.oauth_access_token_ttl_seconds
        access = tokens["access_token"]
        refresh = tokens["refresh_token"]
        assert access != refresh

        # authorization code is single-use
        replay = _exchange_code(client, code=code, verifier=verifier)
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # access token works on /mcp
        mcp = client.post(
            "/mcp",
            headers=mcp_headers(access),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp.status_code == 200
        assert [tool["name"] for tool in parse_mcp_response(mcp)["result"]["tools"]] == ["bash", "job_manage"]

        # refresh is non-rotating: same refresh token, a fresh access token
        refreshed = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200
        r1 = refreshed.json()
        assert r1["refresh_token"] == refresh
        assert r1["access_token"] != access
        assert r1["scope"] == "mcp"

        refreshed2 = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed2.status_code == 200
        r2 = refreshed2.json()
        assert r2["refresh_token"] == refresh
        assert r2["access_token"] not in {access, r1["access_token"]}

        # Non-rotating refresh slides expiry forward (Persistent Linking).
        stored_state = json.loads(settings.oauth_state_path.read_text(encoding="utf-8"))
        import hashlib

        refresh_key = hashlib.sha256(refresh.encode("utf-8")).hexdigest()
        assert refresh_key in stored_state["refresh_tokens"]
        assert stored_state["refresh_tokens"][refresh_key]["expires_at"] > int(time.time()) + 29 * 24 * 3600

        for token in (r1["access_token"], r2["access_token"]):
            check = client.post(
                "/mcp",
                headers=mcp_headers(token),
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert check.status_code == 200

        # persisted state has hashed tokens, not raw tokens; file is 0600
        stored = settings.oauth_state_path.read_text(encoding="utf-8")
        assert access not in stored
        assert r1["access_token"] not in stored
        assert refresh not in stored
        assert code not in stored
        assert settings.oauth_state_path.stat().st_mode & 0o777 == 0o600


def test_oauth_wrong_password_deny_and_expired_pending(tmp_path: Path) -> None:
    client, _, settings = _app_and_client(tmp_path)
    _, challenge = pkce_pair()
    with client:
        authorize = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "xyz",
                "scope": "mcp",
            },
        )
        assert authorize.status_code == 302
        request_id = parse_qs(urlsplit(authorize.headers["location"]).query)["request_id"][0]

        page = client.get("/oauth/consent", params={"request_id": request_id})
        assert page.status_code == 200
        assert "Authorize mini-swe-mcp" in page.text
        csp = page.headers["content-security-policy"]
        assert "default-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        # form-action 'self' would block the cross-origin 302 redirect back to Gemini
        # after the consent form is submitted (Approve or Deny).
        assert "form-action" not in csp
        assert page.headers["cache-control"] == "no-store"

        bad = client.post(
            "/oauth/consent",
            data={"request_id": request_id, "password": "wrong", "decision": "approve"},
        )
        assert bad.status_code == 401
        assert "Incorrect approval password" in bad.text

        denied = client.post(
            "/oauth/consent",
            data={"request_id": request_id, "password": APPROVAL_PASSWORD, "decision": "deny"},
        )
        assert denied.status_code == 302
        denied_query = parse_qs(urlsplit(denied.headers["location"]).query)
        assert denied_query["error"] == ["access_denied"]
        assert denied_query["state"] == ["xyz"]
        assert "code" not in denied_query

        # pending request was consumed
        gone = client.get("/oauth/consent", params={"request_id": request_id})
        assert gone.status_code == 400

        # changing the configured password invalidates an old pending request's approval
        authorize2 = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mcp",
            },
        )
        request_id2 = parse_qs(urlsplit(authorize2.headers["location"]).query)["request_id"][0]
        settings.oauth_approval_password = "another-approval-password"
        stale = client.post(
            "/oauth/consent",
            data={"request_id": request_id2, "password": APPROVAL_PASSWORD, "decision": "approve"},
        )
        assert stale.status_code == 401


def test_oauth_authorize_rejects_resource_scope_and_unicode_client(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    _, challenge = pkce_pair()
    with client:
        wrong_resource = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st",
                "scope": "mcp",
                "resource": "http://127.0.0.1:8765/other",
            },
        )
        assert wrong_resource.status_code == 302
        q = parse_qs(urlsplit(wrong_resource.headers["location"]).query)
        assert q["error"] == ["invalid_target"]
        assert q["state"] == ["st"]

        wrong_scope = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st2",
                "scope": "admin",
            },
        )
        assert wrong_scope.status_code == 302
        q2 = parse_qs(urlsplit(wrong_scope.headers["location"]).query)
        assert q2["error"] == ["invalid_scope"]

        unicode_client = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": "測試-client",
                "redirect_uri": REDIRECT_URI,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert unicode_client.status_code == 400
        assert unicode_client.json()["error"] == "invalid_request"

        unknown = client.get("/oauth/consent", params={"request_id": "does-not-exist"})
        assert unknown.status_code == 400


def test_oauth_static_client_secret_basic(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path, OAUTH_STATIC_TOKEN_AUTH_METHOD="client_secret_basic")
    verifier, challenge = pkce_pair()
    with client:
        consent = oauth_authorize(client, challenge=challenge)
        assert consent.status_code == 302
        code = response_location_query(consent)["code"][0]
        token_response = _exchange_code(client, code=code, verifier=verifier, basic_auth=True)
        assert token_response.status_code == 200
        assert token_response.json()["token_type"] == "Bearer"


def test_oauth_revocation_invalidates_access_token(tmp_path: Path) -> None:
    client, _, _ = _app_and_client(tmp_path)
    verifier, challenge = pkce_pair()
    with client:
        consent = oauth_authorize(client, challenge=challenge)
        code = response_location_query(consent)["code"][0]
        tokens = _exchange_code(client, code=code, verifier=verifier).json()
        access = tokens["access_token"]
        # valid before revocation
        ok = client.post(
            "/mcp",
            headers=mcp_headers(access),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert ok.status_code == 200
        revoke = client.post(
            "/revoke",
            data={"token": access, "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET},
        )
        assert revoke.status_code == 200
        after = client.post(
            "/mcp",
            headers=mcp_headers(access),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert after.status_code == 401


# ---------------------------------------------------------------------------
# Dynamic Client Registration (optional, fail-closed redirect allowlist)
# ---------------------------------------------------------------------------


def test_dcr_registration_allowlist_and_full_flow(tmp_path: Path) -> None:
    settings = make_settings(
        tmp_path,
        OAUTH_STATIC_CLIENT_ID=None,
        OAUTH_STATIC_CLIENT_SECRET=None,
        OAUTH_STATIC_REDIRECT_URIS=None,
        OAUTH_DCR_ENABLED="true",
        OAUTH_DCR_ALLOWED_REDIRECT_HOSTS="gemini.example.com,*.allowed.example,127.0.0.1",
    )
    app = create_server_app(settings, runner=FakeRunner())
    client = _client(app)
    with client:
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["registration_endpoint"] == "http://127.0.0.1:8765/register"

        disallowed = client.post(
            "/register",
            json={
                "client_name": "Evil",
                "redirect_uris": ["https://evil.example.com/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
                "scope": "mcp",
            },
        )
        assert disallowed.status_code == 400
        assert disallowed.json()["error"] in {"invalid_redirect_uri", "invalid_client_metadata"}

        insecure = client.post(
            "/register",
            json={
                "client_name": "Insecure",
                "redirect_uris": ["http://gemini.example.com/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
                "scope": "mcp",
            },
        )
        assert insecure.status_code == 400

        registered = client.post(
            "/register",
            json={
                "client_name": "<script>alert(1)</script> Gemini",
                "redirect_uris": ["https://gemini.example.com/cb", "https://sub.allowed.example/cb"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "client_secret_post",
                "scope": "mcp",
            },
        )
        assert registered.status_code == 201
        info = registered.json()
        client_id = info["client_id"]
        client_secret = info["client_secret"]
        assert client_secret

        verifier, challenge = pkce_pair()
        redirect = "https://gemini.example.com/cb"

        # consent page escapes client-controlled HTML
        auth = client.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "dcr-state",
                "scope": "mcp",
                "resource": "http://127.0.0.1:8765/mcp",
            },
        )
        assert auth.status_code == 302
        request_id = parse_qs(urlsplit(auth.headers["location"]).query)["request_id"][0]
        page = client.get("/oauth/consent", params={"request_id": request_id})
        assert "<script>alert(1)</script>" not in page.text
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text

        approved = client.post(
            "/oauth/consent",
            data={"request_id": request_id, "password": APPROVAL_PASSWORD, "decision": "approve"},
        )
        assert approved.status_code == 302
        q = parse_qs(urlsplit(approved.headers["location"]).query)
        assert q["state"] == ["dcr-state"]
        code = q["code"][0]

        token_response = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
                "client_id": client_id,
                "client_secret": client_secret,
                "code_verifier": verifier,
                "resource": "http://127.0.0.1:8765/mcp",
            },
        )
        assert token_response.status_code == 200
        access = token_response.json()["access_token"]
        mcp = client.post(
            "/mcp",
            headers=mcp_headers(access),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert mcp.status_code == 200

        # DCR disabled by default: endpoint is not mounted and provider rejects registration
        default_settings = make_settings(tmp_path / "default")
        default_app = create_server_app(default_settings, runner=FakeRunner())
        default_client = _client(default_app)
        with default_client:
            assert default_client.post("/register", json={}).status_code == 404


def test_oauth_state_persists_across_provider_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider1 = LocalOAuthProvider(settings)
    client1 = _client(create_server_app(settings, runner=FakeRunner(), provider=provider1))
    verifier, challenge = pkce_pair()
    with client1:
        consent = oauth_authorize(client1, challenge=challenge)
        code = response_location_query(consent)["code"][0]
        tokens = _exchange_code(client1, code=code, verifier=verifier).json()

    provider2 = LocalOAuthProvider(settings)
    client2 = _client(create_server_app(settings, runner=FakeRunner(), provider=provider2))
    with client2:
        ok = client2.post(
            "/mcp",
            headers=mcp_headers(tokens["access_token"]),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert ok.status_code == 200
        refreshed = client2.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
            },
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["refresh_token"] == tokens["refresh_token"]
