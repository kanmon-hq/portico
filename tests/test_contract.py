"""
サービス間契約テスト (Contract Tests: P-9, P-10, C-4, C-5)
- テナント越境の遮断
- ヘッダー信頼 & テナントコンフリクト即座拒絶 (403 Fail-Fast)
- 共有シークレット不一致の即座拒絶 (401 Fail-Fast)
- テナント解約クリーンアップ API の冪等性 (P-10 / C-4)
- シークレットローテーション併用検証
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from portico.main import app
from portico.storage.factory import get_server_repository


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


# ─── 1. テナント越境の遮断テスト (P-9, C-5) ───────────────────────────────


@pytest.mark.asyncio
async def test_tenant_isolation_cross_tenant_access_blocked(client: TestClient):
    """
    テナント A のコンテキストから、テナント B のデータにアクセスできないことを検証。
    DynamoDB / SQLite のパーティション分離保証。
    """
    repo = get_server_repository()
    # テナント B のサーバーを登録
    await repo.create_server(
        "tenant_victim_B",
        {
            "id": "srv-victim-01",
            "name": "Victim Private Server",
            "url": "https://victim.example.com",
            "status": "active",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )

    # テナント A のコンテキストでテナント B のサーバーを削除試行 -> 404
    resp_del = client.delete(
        "/v1/servers/srv-victim-01",
        headers={"X-Tenant-ID": "tenant_attacker_A"},
    )
    assert resp_del.status_code == 404

    # テナント A の一覧取得 -> テナント B のサーバーは含まれない
    resp_list = client.get(
        "/v1/servers",
        headers={"X-Tenant-ID": "tenant_attacker_A"},
    )
    assert resp_list.status_code == 200
    server_ids = [s["id"] for s in resp_list.json()]
    assert "srv-victim-01" not in server_ids


# ─── 2. ヘッダー信頼 & テナントコンフリクト即座拒絶 (Fail-Fast) ───────────


def test_tenant_conflict_rejected_fail_fast(client: TestClient, monkeypatch):
    """
    プロキシ指定ヘッダー (X-Tenant-ID) とクエリ (tenant_id) が不一致の場合、
    なりすまし防止のため即座に 403 Forbidden で拒絶する (Fail-Fast 規約)。
    """
    monkeypatch.setattr("portico.api.deps.INSECURE_NO_GATEWAY_AUTH", True)

    resp = client.get(
        "/v1/servers?tenant_id=tenant_forged",
        headers={"X-Tenant-ID": "tenant_legit"},
    )
    assert resp.status_code == 403
    assert "Tenant ID conflict" in resp.json()["detail"]


# ─── 3. 共有シークレット不一致の即座拒絶 (Fail-Fast) ─────────────────────


def test_shared_secret_mismatch_rejected(client: TestClient, monkeypatch):
    """
    共有シークレット不一致時は即座に 401 Unauthorized で拒絶する。
    """
    monkeypatch.setattr("portico.api.deps.INSECURE_NO_GATEWAY_AUTH", False)
    monkeypatch.setattr("portico.core.config.GATEWAY_SHARED_SECRET", "super-secret-key-32-chars-long!!")
    monkeypatch.setattr("portico.core.config.GATEWAY_SHARED_SECRET_PREVIOUS", None)

    # シークレットヘッダーなし
    resp_no_sec = client.get("/v1/servers", headers={"X-Tenant-ID": "t1"})
    assert resp_no_sec.status_code == 401

    # 不正シークレット
    resp_bad_sec = client.get(
        "/v1/servers",
        headers={
            "X-Tenant-ID": "t1",
            "X-Gateway-Secret": "wrong-secret-key-abcdef",
        },
    )
    assert resp_bad_sec.status_code == 401


# ─── 4. テナント解約 API の契約 & 冪等性テスト (P-10, C-4) ────────────────


def test_tenant_cleanup_idempotent_contract(client: TestClient, monkeypatch):
    """
    DELETE /v1/internal/tenants/{tenant_id} の契約検証。
    - INTERNAL_API_KEY 必須 (未認証時は 401/403)
    - 複数回呼び出しても安全に 200 OK を返す (冪等性)
    """
    test_key = "internal-master-key-xyz"
    monkeypatch.setattr("portico.api.deps.INTERNAL_API_KEY", test_key)

    headers = {"Authorization": f"Bearer {test_key}"}

    # 1 回目呼び出し (対象テナントクリーンアップ)
    resp1 = client.delete("/v1/internal/tenants/tenant_cancel_test", headers=headers)
    assert resp1.status_code == 200
    data1 = resp1.json()
    assert data1["status"] == "success"
    assert data1["tenant_id"] == "tenant_cancel_test"
    assert "deleted_count" in data1

    # 2 回目呼び出し (存在しない状態での再試行 -> 冪等に成功し deleted_count=0)
    resp2 = client.delete("/v1/internal/tenants/tenant_cancel_test", headers=headers)
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["status"] == "success"
    assert data2["deleted_count"] == 0

    # 認証なし呼び出しは 401 拒絶
    resp_no_auth = client.delete("/v1/internal/tenants/tenant_cancel_test")
    assert resp_no_auth.status_code == 401
