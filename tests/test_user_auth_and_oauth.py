"""
Tests for user-scoped credentials, tool-level scopes, and OAuth B-1 flow
(Traditional OAuth2, MCP OAuth 2.1 Discovery + DCR + PKCE, and PAT/API-Key).
"""

from __future__ import annotations

import socket
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from portico.services.crypto import decrypt_auth_config, encrypt_auth_config


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch):
    """テスト用の架空 *.example.com ドメインがパブリック IP へ解決されるようモックする。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )


def test_user_id_conflict_fail_fast(client: TestClient):
    """X-User-ID ヘッダーとクエリ user_id が不一致なら 403 Forbidden (Fail-Fast)。"""
    resp = client.get(
        "/v1/servers?user_id=user_a",
        headers={"X-Tenant-ID": "tenant_u1", "X-User-ID": "user_b"},
    )
    assert resp.status_code == 403
    assert "User ID conflict" in resp.json()["detail"]


def test_user_envelope_encryption_isolation():
    """(tenant_id, user_id) 複合 AAD により別ユーザー・別テナントでは復号不可であること。"""
    enc = encrypt_auth_config(
        {"headers": {"Authorization": "Bearer secret-alice"}},
        tenant_id="tenant_a",
        user_id="alice",
    )
    assert decrypt_auth_config(enc, tenant_id="tenant_a", user_id="alice")["headers"]["Authorization"] == "Bearer secret-alice"
    assert decrypt_auth_config(enc, tenant_id="tenant_a", user_id="bob") == {}
    assert decrypt_auth_config(enc, tenant_id="tenant_b", user_id="alice") == {}


def test_user_scoped_pat_flow_and_isolation(client: TestClient):
    """credential_scope='user' の PAT 個別登録・分離・未連携 401・tool_scopes 検証・解除。"""
    with patch("httpx.AsyncClient.post", return_value=httpx.Response(200, json={"jsonrpc": "2.0", "result": {"tools": []}})):
        create_resp = client.post(
            "/v1/servers",
            headers={"X-Tenant-ID": "tenant_b2b"},
            json={
                "name": "Drive MCP",
                "url": "https://drive-mcp.example.com/mcp",
                "auth_type": "bearer",
                "credential_scope": "user",
                "scopes": ["drive:read"],
                "tool_scopes": {"delete_file": ["drive:admin"]},
            },
        )
    assert create_resp.status_code == 201
    server_id = create_resp.json()["id"]
    assert create_resp.json()["credential_scope"] == "user"
    assert create_resp.json()["tool_scopes"] == {"delete_file": ["drive:admin"]}

    # 1. X-User-ID 未指定での実行は 401 (共有トークンへのフォールバック禁止)
    no_user_resp = client.post(
        "/v1/tools/drive_mcp__list_files/call",
        headers={"X-Tenant-ID": "tenant_b2b", "X-Scopes": "drive:read"},
        json={"parameters": {}},
    )
    assert no_user_resp.status_code == 401

    # 2. ユーザー未連携での実行は 401 + user_auth_required
    unauth_resp = client.post(
        "/v1/tools/drive_mcp__list_files/call",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice", "X-Scopes": "drive:read"},
        json={"parameters": {}},
    )
    assert unauth_resp.status_code == 401
    detail = unauth_resp.json()["detail"]
    assert detail["error_code"] == "user_auth_required"
    assert detail["auth_flow"] == "manual_token"
    assert detail["server_id"] == server_id

    # 3. alice が PAT を登録
    put_resp = client.put(
        f"/v1/servers/{server_id}/user-credentials",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice"},
        json={"auth_token": "alice-pat-token-123"},
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["connected"] is True

    # ステータス確認 (alice=connected, bob=disconnected)
    st_alice = client.get(
        f"/v1/servers/{server_id}/user-credentials/status",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice"},
    )
    st_bob = client.get(
        f"/v1/servers/{server_id}/user-credentials/status",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "bob"},
    )
    assert st_alice.json()["connected"] is True
    assert st_bob.json()["connected"] is False

    # 4. alice の実行は alice のトークンで成功
    call_mock = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"files": ["a.pdf"]}})
    with patch("httpx.AsyncClient.post", return_value=call_mock) as mock_post:
        ok_resp = client.post(
            "/v1/tools/drive_mcp__list_files/call",
            headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice", "X-Scopes": "drive:read"},
            json={"parameters": {}},
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["result"]["files"] == ["a.pdf"]
        sent_headers = mock_post.call_args.kwargs.get("headers", {})
        assert sent_headers.get("Authorization") == "Bearer alice-pat-token-123"

    # 5. tool_scopes により drive:read のみの alice は delete_file を実行できない (403)
    forb_resp = client.post(
        "/v1/tools/drive_mcp__delete_file/call",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice", "X-Scopes": "drive:read"},
        json={"parameters": {"file_id": "1"}},
    )
    assert forb_resp.status_code == 403

    # 6. bob は未連携のままなので依然 401 user_auth_required
    bob_resp = client.post(
        "/v1/tools/drive_mcp__list_files/call",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "bob", "X-Scopes": "drive:read"},
        json={"parameters": {}},
    )
    assert bob_resp.status_code == 401
    assert bob_resp.json()["detail"]["error_code"] == "user_auth_required"

    # 7. alice 連携解除
    del_resp = client.delete(
        f"/v1/servers/{server_id}/user-credentials",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice"},
    )
    assert del_resp.status_code == 200
    st_after = client.get(
        f"/v1/servers/{server_id}/user-credentials/status",
        headers={"X-Tenant-ID": "tenant_b2b", "X-User-ID": "alice"},
    )
    assert st_after.json()["connected"] is False


def test_oauth_b1_traditional_flow_and_state_binding(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """従来型 OAuth2 の B-1 フロー (authorize -> state バインディング検証 -> exchange -> リプレイ拒絶 -> 内部一括削除)。"""
    monkeypatch.setattr("portico.api.deps.INTERNAL_API_KEY", "internal-secret-test")

    with patch("httpx.AsyncClient.post", return_value=httpx.Response(200, json={"jsonrpc": "2.0", "result": {"tools": []}})):
        srv = client.post(
            "/v1/servers",
            headers={"X-Tenant-ID": "tenant_oauth"},
            json={
                "name": "Google MCP",
                "url": "https://gws-mcp.example.com/mcp",
                "auth_type": "oauth2",
                "credential_scope": "user",
                "oauth_authorize_url": "https://accounts.example.com/o/oauth2/v2/auth",
                "oauth_token_url": "https://oauth2.example.com/token",
                "oauth_client_id": "client-123",
                "oauth_client_secret": "secret-xyz",
                "oauth_scopes": ["https://www.googleapis.com/auth/drive.readonly"],
            },
        ).json()
    server_id = srv["id"]

    # 1. authorize URL 発行
    auth_resp = client.post(
        f"/v1/servers/{server_id}/oauth/authorize",
        headers={"X-Tenant-ID": "tenant_oauth", "X-User-ID": "user_1"},
        json={"redirect_uri": "https://app.example.com/oauth/callback"},
    )
    assert auth_resp.status_code == 200
    auth_data = auth_resp.json()
    parsed = urlparse(auth_data["authorize_url"])
    qs = parse_qs(parsed.query)
    assert parsed.hostname == "accounts.example.com"
    assert qs["client_id"] == ["client-123"]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [auth_data["state"]]

    # 2. 別ユーザーで exchange を試みると 403 Forbidden (かつ state はワンタイム消費される)
    bad_exchange = client.post(
        f"/v1/servers/{server_id}/oauth/exchange",
        headers={"X-Tenant-ID": "tenant_oauth", "X-User-ID": "attacker_user"},
        json={"code": "auth-code-1", "state": auth_data["state"]},
    )
    assert bad_exchange.status_code == 403

    # 3. 再度 authorize -> 正しいユーザーで exchange 成功
    auth_resp2 = client.post(
        f"/v1/servers/{server_id}/oauth/authorize",
        headers={"X-Tenant-ID": "tenant_oauth", "X-User-ID": "user_1"},
        json={"redirect_uri": "https://app.example.com/oauth/callback"},
    )
    state2 = auth_resp2.json()["state"]

    token_mock = httpx.Response(
        200,
        json={"access_token": "oauth-access-999", "refresh_token": "oauth-refresh-999", "expires_in": 3600},
    )
    with patch("httpx.AsyncClient.post", return_value=token_mock):
        ex_resp = client.post(
            f"/v1/servers/{server_id}/oauth/exchange",
            headers={"X-Tenant-ID": "tenant_oauth", "X-User-ID": "user_1"},
            json={"code": "auth-code-2", "state": state2},
        )
    assert ex_resp.status_code == 200
    assert ex_resp.json()["status"] == "connected"
    assert ex_resp.json()["expires_at"] is not None

    # 4. 同じ state のリプレイは 400 Bad Request
    replay_resp = client.post(
        f"/v1/servers/{server_id}/oauth/exchange",
        headers={"X-Tenant-ID": "tenant_oauth", "X-User-ID": "user_1"},
        json={"code": "auth-code-2", "state": state2},
    )
    assert replay_resp.status_code == 400

    # 5. 内部 API によるユーザー退職時一括削除
    cleanup_resp = client.delete(
        "/v1/internal/tenants/tenant_oauth/users/user_1",
        headers={"Authorization": "Bearer internal-secret-test"},
    )
    assert cleanup_resp.status_code == 200
    assert cleanup_resp.json()["deleted_count"] == 1


def test_oauth_b1_mcp_discovery_and_dcr(client: TestClient):
    """MCP 標準 OAuth 2.1 Discovery (.well-known) + DCR の自動解決フローを検証。"""
    with patch("httpx.AsyncClient.post", return_value=httpx.Response(200, json={"jsonrpc": "2.0", "result": {"tools": []}})):
        srv = client.post(
            "/v1/servers",
            headers={"X-Tenant-ID": "tenant_disc"},
            json={
                "name": "Notion Remote MCP",
                "url": "https://mcp.notion.example.com/mcp",
                "auth_type": "oauth2",
                "credential_scope": "user",
                "oauth_discovery": True,
            },
        ).json()
    server_id = srv["id"]

    async def fake_get(self, url: str, *args, **kwargs):
        if url.endswith("/.well-known/oauth-protected-resource"):
            return httpx.Response(200, json={"authorization_servers": ["https://auth.notion.example.com"]})
        if url.endswith("/.well-known/oauth-authorization-server"):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": "https://auth.notion.example.com/authorize",
                    "token_endpoint": "https://auth.notion.example.com/token",
                    "registration_endpoint": "https://auth.notion.example.com/register",
                },
            )
        return httpx.Response(404)

    async def fake_post(self, url: str, *args, **kwargs):
        if url == "https://auth.notion.example.com/register":
            return httpx.Response(201, json={"client_id": "dcr-client-777"})
        return httpx.Response(404)

    with (
        patch("httpx.AsyncClient.get", new=fake_get),
        patch("httpx.AsyncClient.post", new=fake_post),
    ):
        resp = client.post(
            f"/v1/servers/{server_id}/oauth/authorize",
            headers={"X-Tenant-ID": "tenant_disc", "X-User-ID": "user_disc"},
            json={"redirect_uri": "https://app.example.com/oauth/callback"},
        )

    assert resp.status_code == 200
    parsed = urlparse(resp.json()["authorize_url"])
    qs = parse_qs(parsed.query)
    assert parsed.hostname == "auth.notion.example.com"
    assert qs["client_id"] == ["dcr-client-777"]
    assert qs["code_challenge_method"] == ["S256"]


def test_patch_server_partial_update_and_slug_normalization(client: TestClient):
    """PATCH /v1/servers/{server_id} による部分更新と、URL 形式サーバー名のスラッグ正規化を検証。"""
    from portico.services.server_service import to_server_slug

    assert to_server_slug("https://mcp.context7.com/mcp") == "https_mcp_context7_com_mcp"
    assert "__" not in to_server_slug("https://mcp.context7.com/mcp")

    with patch("httpx.AsyncClient.post", return_value=httpx.Response(200, json={"jsonrpc": "2.0", "result": {"tools": []}})):
        created = client.post(
            "/v1/servers",
            headers={"X-Tenant-ID": "tenant_patch"},
            json={
                "name": "Initial MCP",
                "url": "https://patch.example.com/mcp",
                "auth_type": "oauth2",
                "credential_scope": "user",
                "scopes": ["docs:read"],
                "oauth_discovery": True,
            },
        )
    assert created.status_code == 201
    server_id = created.json()["id"]

    patched = client.patch(
        f"/v1/servers/{server_id}",
        headers={"X-Tenant-ID": "tenant_patch"},
        json={
            "name": "Renamed MCP",
            "scopes": ["docs:read", "docs:write"],
            "tool_scopes": {"delete_doc": ["docs:admin"]},
            "timeout_seconds": 12.5,
            "oauth_client_id": "new-client-id",
            "oauth_client_secret": "new-client-secret",
        },
    )
    assert patched.status_code == 200
    body = patched.json()
    assert body["name"] == "Renamed MCP"
    assert body["scopes"] == ["docs:read", "docs:write"]
    assert body["tool_scopes"] == {"delete_doc": ["docs:admin"]}
    assert body["timeout_seconds"] == 12.5


def test_oauth_redirect_uri_allowlist_fail_fast(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """ALLOWED_OAUTH_REDIRECT_URIS に含まれない redirect_uri は 403 Forbidden で即拒絶されること。"""
    monkeypatch.setattr(
        "portico.core.config.ALLOWED_OAUTH_REDIRECT_URIS",
        ["https://app.example.com/oauth/callback"],
    )

    with patch("httpx.AsyncClient.post", return_value=httpx.Response(200, json={"jsonrpc": "2.0", "result": {"tools": []}})):
        srv = client.post(
            "/v1/servers",
            headers={"X-Tenant-ID": "tenant_allow"},
            json={
                "name": "Allowlist OAuth MCP",
                "url": "https://allow.example.com/mcp",
                "auth_type": "oauth2",
                "credential_scope": "user",
                "oauth_authorize_url": "https://auth.example.com/authorize",
                "oauth_token_url": "https://auth.example.com/token",
                "oauth_client_id": "cid-1",
            },
        ).json()

    blocked = client.post(
        f"/v1/servers/{srv['id']}/oauth/authorize",
        headers={"X-Tenant-ID": "tenant_allow", "X-User-ID": "u1"},
        json={"redirect_uri": "https://evil.example.com/steal"},
    )
    assert blocked.status_code == 403

    allowed = client.post(
        f"/v1/servers/{srv['id']}/oauth/authorize",
        headers={"X-Tenant-ID": "tenant_allow", "X-User-ID": "u1"},
        json={"redirect_uri": "https://app.example.com/oauth/callback"},
    )
    assert allowed.status_code == 200


def test_sse_context_resolves_user_id_and_rejects_conflict():
    """fastmcp_hub.get_current_mcp_context が X-User-ID を解決し、クエリ不一致時は 403 を返すこと。"""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from portico.core import fastmcp_hub

    class DummyCtx:
        def __init__(self, headers: dict[str, str], query_params: dict[str, str]):
            self.request = SimpleNamespace(headers=headers, query_params=query_params)

    # 正常解決
    tok1 = fastmcp_hub.request_ctx.set(DummyCtx({"x-tenant-id": "t1", "x-user-id": "u_sse"}, {}))
    try:
        t_id, _, req_ctx = fastmcp_hub.get_current_mcp_context()
        assert t_id == "t1"
        assert req_ctx.user_id == "u_sse"
    finally:
        fastmcp_hub.request_ctx.reset(tok1)

    # コンフリクト -> 403
    tok2 = fastmcp_hub.request_ctx.set(DummyCtx({"x-tenant-id": "t1", "x-user-id": "u_header"}, {"user_id": "u_query"}))
    try:
        with pytest.raises(HTTPException) as exc_info:
            fastmcp_hub.get_current_mcp_context()
        assert exc_info.value.status_code == 403
    finally:
        fastmcp_hub.request_ctx.reset(tok2)
