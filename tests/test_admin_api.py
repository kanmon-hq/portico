"""
Admin API (/v1/admin/*) 統合テスト。
Tollgate / Kura 統一プレフィックス & ADMIN_API_KEY 認証・横断管理・ページネーション・旧 /v1/internal/* 廃止を検証する。
"""

from __future__ import annotations

import socket
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _mock_public_dns(monkeypatch: pytest.MonkeyPatch):
    """テスト用の架空 *.example.com ドメインがパブリック IP へ解決されるようモックする。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )


@pytest.fixture
def admin_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    key = "test-admin-api-key-0123456789abcdef"
    monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY", key)
    monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY_PREVIOUS", None)
    return {"Authorization": f"Bearer {key}"}


class TestAdminAuth:
    """/v1/admin/* の認証・ローテーション・Fail-Fast 検証。"""

    def test_disabled_when_admin_key_not_configured(self, client: TestClient, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY", None)
        monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY_PREVIOUS", None)
        resp = client.get("/v1/admin/servers", headers={"Authorization": "Bearer any-key"})
        assert resp.status_code == 401

    def test_missing_or_invalid_key_rejected(self, client: TestClient, admin_headers: dict[str, str]):
        resp_missing = client.get("/v1/admin/servers")
        assert resp_missing.status_code == 401

        resp_invalid = client.get("/v1/admin/servers", headers={"Authorization": "Bearer wrong-key"})
        assert resp_invalid.status_code == 401

        resp_ok = client.get("/v1/admin/servers", headers=admin_headers)
        assert resp_ok.status_code == 200

    def test_x_admin_secret_header_and_multi_keys_and_rotation(self, client: TestClient, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY", "key-primary-1, key-primary-2")
        monkeypatch.setattr("portico.api.deps.ADMIN_API_KEY_PREVIOUS", "key-previous-1")

        assert client.get("/v1/admin/servers", headers={"Authorization": "Bearer key-primary-1"}).status_code == 200
        assert client.get("/v1/admin/servers", headers={"Authorization": "Bearer key-primary-2"}).status_code == 200
        assert client.get("/v1/admin/servers", headers={"X-Admin-Secret": "key-previous-1"}).status_code == 200
        assert client.get("/v1/admin/servers", headers={"X-Admin-Secret": "invalid-key"}).status_code == 401

    def test_legacy_internal_prefix_removed(self, client: TestClient, admin_headers: dict[str, str]):
        resp = client.delete("/v1/internal/tenants/t1", headers=admin_headers)
        assert resp.status_code == 404


class TestAdminServerAndTenantOperations:
    """/v1/admin/servers, /v1/admin/tenants, /v1/admin/tools の機能検証。"""

    def _mock_tools_list_response(self, tools: list[dict] | None = None) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": tools or []}})

    def test_cross_tenant_crud_pagination_and_tenants_summary(self, client: TestClient, admin_headers: dict[str, str]):
        with patch("httpx.AsyncClient.post", return_value=self._mock_tools_list_response()):
            r1 = client.post(
                "/v1/admin/servers",
                headers=admin_headers,
                json={"tenant_id": "tenant_alpha", "name": "Alpha One", "url": "https://alpha1.example.com/mcp", "auth_type": "none"},
            )
            assert r1.status_code == 201
            s1 = r1.json()
            assert s1["tenant_id"] == "tenant_alpha"

            r2 = client.post(
                "/v1/admin/servers",
                headers=admin_headers,
                json={
                    "tenant_id": "tenant_alpha",
                    "name": "Alpha Two",
                    "url": "https://alpha2.example.com/mcp",
                    "auth_type": "bearer",
                    "auth_token": "tok-alpha",
                    "expires_at": "2030-01-01T00:00:00Z",
                },
            )
            assert r2.status_code == 201
            s2 = r2.json()

            r3 = client.post(
                "/v1/admin/servers",
                headers=admin_headers,
                json={
                    "tenant_id": "tenant_beta",
                    "name": "Beta User Scoped",
                    "url": "https://beta1.example.com/mcp",
                    "auth_type": "bearer",
                    "credential_scope": "user",
                },
            )
            assert r3.status_code == 201
            s3 = r3.json()

        # 1. 全テナント横断取得 + ページネーション (limit=2)
        p1 = client.get("/v1/admin/servers?limit=2", headers=admin_headers)
        assert p1.status_code == 200
        body1 = p1.json()
        assert len(body1["servers"]) == 2
        assert body1["next_cursor"] is not None

        p2 = client.get(f"/v1/admin/servers?limit=2&cursor={body1['next_cursor']}", headers=admin_headers)
        assert p2.status_code == 200
        body2 = p2.json()
        assert len(body2["servers"]) == 1
        assert body2["next_cursor"] is None

        all_ids = {s["id"] for s in body1["servers"] + body2["servers"]}
        assert all_ids == {s1["id"], s2["id"], s3["id"]}

        # 不正カーソルは 400
        bad_cursor = client.get("/v1/admin/servers?cursor=not-valid-base64!!!", headers=admin_headers)
        assert bad_cursor.status_code == 400

        # 2. tenant_id 指定絞り込み
        filtered = client.get("/v1/admin/servers?tenant_id=tenant_beta", headers=admin_headers)
        assert filtered.status_code == 200
        assert [s["id"] for s in filtered.json()["servers"]] == [s3["id"]]

        # 3. user_id 指定で user_connected を確認 + コンフリクト時は 403
        user_put = client.put(
            f"/v1/servers/{s3['id']}/user-credentials",
            headers={"X-Tenant-ID": "tenant_beta", "X-User-ID": "alice"},
            json={"auth_token": "alice-pat-123"},
        )
        assert user_put.status_code == 200

        with_user = client.get("/v1/admin/servers?user_id=alice", headers=admin_headers)
        assert with_user.status_code == 200
        beta_srv = next(s for s in with_user.json()["servers"] if s["id"] == s3["id"])
        assert beta_srv["user_connected"] is True

        conflict_user = client.get(
            "/v1/admin/servers?user_id=alice",
            headers={**admin_headers, "X-User-ID": "bob"},
        )
        assert conflict_user.status_code == 403

        conflict_tenant = client.get(
            "/v1/admin/servers?tenant_id=tenant_alpha",
            headers={**admin_headers, "X-Tenant-ID": "tenant_beta"},
        )
        assert conflict_tenant.status_code == 403

        # 4. テナントサマリー
        tenants_resp = client.get("/v1/admin/tenants", headers=admin_headers)
        assert tenants_resp.status_code == 200
        assert tenants_resp.json()["tenants"] == [
            {"tenant_id": "tenant_alpha", "servers_count": 2},
            {"tenant_id": "tenant_beta", "servers_count": 1},
        ]

        # 5. 有効期限メタデータ (全テナント & テナント指定)
        exp_all = client.get("/v1/admin/servers/credentials/expirations", headers=admin_headers)
        assert exp_all.status_code == 200
        assert len(exp_all.json()) == 3
        alpha2_exp = next(e for e in exp_all.json() if e["server_id"] == s2["id"])
        assert alpha2_exp["tenant_id"] == "tenant_alpha"
        assert alpha2_exp["expires_at"] == "2030-01-01T00:00:00Z"

        exp_beta = client.get("/v1/admin/servers/credentials/expirations?tenant_id=tenant_beta", headers=admin_headers)
        assert exp_beta.status_code == 200
        assert len(exp_beta.json()) == 1
        assert exp_beta.json()[0]["tenant_id"] == "tenant_beta"

        # 6. PATCH & DELETE
        patched = client.patch(
            f"/v1/admin/servers/tenant_alpha/{s1['id']}",
            headers=admin_headers,
            json={"name": "Alpha One Renamed"},
        )
        assert patched.status_code == 200
        assert patched.json()["name"] == "Alpha One Renamed"

        deleted = client.delete(f"/v1/admin/servers/tenant_alpha/{s1['id']}", headers=admin_headers)
        assert deleted.status_code == 200
        assert deleted.json()["id"] == s1["id"]

        deleted_missing = client.delete(f"/v1/admin/servers/tenant_alpha/{s1['id']}", headers=admin_headers)
        assert deleted_missing.status_code == 404

        # 7. テナント一括削除 & ユーザー資格情報一括削除
        user_del = client.delete("/v1/admin/tenants/tenant_beta/users/alice", headers=admin_headers)
        assert user_del.status_code == 200
        assert user_del.json()["deleted_count"] == 1

        tenant_del = client.delete("/v1/admin/tenants/tenant_alpha", headers=admin_headers)
        assert tenant_del.status_code == 200
        assert tenant_del.json()["deleted_count"] == 1

    def test_admin_tools_list_and_sync_across_tenants(self, client: TestClient, admin_headers: dict[str, str]):
        mock_tools = [{"name": "ping", "description": "Ping tool", "inputSchema": {"type": "object", "properties": {}}}]
        with patch("httpx.AsyncClient.post", return_value=self._mock_tools_list_response(mock_tools)):
            client.post(
                "/v1/admin/servers",
                headers=admin_headers,
                json={"tenant_id": "t_one", "name": "Srv One", "url": "https://one.example.com/mcp", "auth_type": "none"},
            )
            client.post(
                "/v1/admin/servers",
                headers=admin_headers,
                json={"tenant_id": "t_two", "name": "Srv Two", "url": "https://two.example.com/mcp", "auth_type": "none"},
            )

            tools_all = client.get("/v1/admin/tools", headers=admin_headers)
            assert tools_all.status_code == 200
            data = tools_all.json()
            assert len(data) == 2
            assert {t["tenant_id"] for t in data} == {"t_one", "t_two"}

            tools_one = client.get("/v1/admin/tools?tenant_id=t_one", headers=admin_headers)
            assert tools_one.status_code == 200
            assert len(tools_one.json()) == 1
            assert tools_one.json()[0]["tenant_id"] == "t_one"

            sync_all = client.post("/v1/admin/tools/sync", headers=admin_headers)
            assert sync_all.status_code == 200
            assert sync_all.json() == {"status": "success", "tenant_id": None, "tools_count": 2}

            sync_one = client.post("/v1/admin/tools/sync?tenant_id=t_one", headers=admin_headers)
            assert sync_one.status_code == 200
            assert sync_one.json() == {"status": "success", "tenant_id": "t_one", "tools_count": 1}
