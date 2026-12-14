"""
新規機能要求 (P-1 〜 P-10) および共通要件 (C-1) の総合単体・結合テストスイート
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from portico.api.deps import require_internal_api_key
from portico.main import app
from portico.schemas.context import RequestContext
from portico.services.audit import log_tool_execution
from portico.services.crypto import (
    LocalEnvelopeEncryptor,
    decrypt_auth_config,
    encrypt_auth_config,
    reencrypt_auth_config,
)
from portico.services.server_service import (
    dispatch_tool_call,
    get_credential_expirations_for_tenant,
)
from portico.services.url_validator import SSRFValidationError, validate_mcp_url
from portico.storage.factory import get_server_repository


@pytest.fixture
def test_client() -> TestClient:
    return TestClient(app)


# ─── P-1: KMS / 封筒暗号化 (Envelope Encryption) ────────────────────────


def test_envelope_encryption_local_roundtrip():
    """LocalEnvelopeEncryptor による暗号化・復号の往復テスト (P-1)。"""
    encryptor = LocalEnvelopeEncryptor(key_id="test-key-01")
    context = {"tenant_id": "tenant_alpha", "purpose": "mcp_auth"}
    plaintext = "super-secret-oauth-token-xyz"

    ciphertext = encryptor.encrypt(plaintext, context=context)
    assert ciphertext.startswith("enc:v2:local:")
    # 暗号文にキーIDやバージョンが含まれること
    parts = ciphertext.split(":")
    assert len(parts) == 8  # enc:v2:local:<safe_key_id>:<ver>:<enc_dek>:<nonce>:<cipher>

    decrypted = encryptor.decrypt(ciphertext, context=context)
    assert decrypted == plaintext


def test_envelope_encryption_context_mismatch_fails():
    """暗号化コンテキスト (tenant_id) が不一致の場合は復号に失敗すること (P-1)。"""
    encryptor = LocalEnvelopeEncryptor(key_id="test-key-01")
    ctx_correct = {"tenant_id": "tenant_alpha", "purpose": "mcp_auth"}
    ctx_wrong = {"tenant_id": "tenant_beta", "purpose": "mcp_auth"}
    plaintext = "secret-payload"

    ciphertext = encryptor.encrypt(plaintext, context=ctx_correct)

    with pytest.raises(InvalidTag):
        encryptor.decrypt(ciphertext, context=ctx_wrong)


def test_auth_config_envelope_and_reencrypt():
    """encrypt_auth_config / decrypt_auth_config / reencrypt_auth_config の動作検証 (P-1)。"""
    auth_data = {"auth_type": "bearer", "headers": {"Authorization": "Bearer tok-123"}}
    tenant = "tenant_reenc"

    enc = encrypt_auth_config(auth_data, tenant_id=tenant)
    assert enc.startswith("enc:v2:")

    dec = decrypt_auth_config(enc, tenant_id=tenant)
    assert dec["auth_type"] == "bearer"
    assert dec["headers"]["Authorization"] == "Bearer tok-123"

    # 再暗号化 (ローテーション)
    reenc = reencrypt_auth_config(enc, tenant_id=tenant, new_key_id="new-rotated-key")
    assert reenc.startswith("enc:v2:")
    assert reenc != enc

    dec_rotated = decrypt_auth_config(reenc, tenant_id=tenant)
    assert dec_rotated["auth_type"] == "bearer"


# ─── P-3: プライベート接続の許可リスト (SSRF) ──────────────────────────


def test_private_connection_allowed_networks():
    """ALLOWED_PRIVATE_NETWORKS に合致するプライベート IP は許可される (P-3)。"""
    # 10.50.0.0/16 を許可リストに設定
    allowed_nets = ["10.50.0.0/16"]

    with patch("socket.getaddrinfo") as mock_dns:
        mock_dns.return_value = [(2, 1, 6, "", ("10.50.12.34", 443))]
        # 許可 CIDR 内の IP は例外が起きないこと
        validate_mcp_url(
            "https://internal-mcp.corp/sse",
            allow_local=False,
            allowed_networks=allowed_nets,
        )

    # 許可リスト外のプライベート IP は拒否されること
    with patch("socket.getaddrinfo") as mock_dns:
        mock_dns.return_value = [(2, 1, 6, "", ("192.168.1.100", 443))]
        with pytest.raises(SSRFValidationError, match="private network"):
            validate_mcp_url(
                "https://unauthorized-mcp.local/sse",
                allow_local=False,
                allowed_networks=allowed_nets,
            )


def test_metadata_ip_always_blocked():
    """クラウドメタデータ IP (169.254.169.254) は許可リストがあっても絶対拒否される (P-3)。"""
    allowed_nets = ["169.254.0.0/16", "0.0.0.0/0"]
    with patch("socket.getaddrinfo") as mock_dns:
        mock_dns.return_value = [(2, 1, 6, "", ("169.254.169.254", 80))]
        with pytest.raises(SSRFValidationError, match="cloud metadata"):
            validate_mcp_url(
                "http://metadata.aws/latest",
                allow_local=False,
                allowed_networks=allowed_nets,
            )


# ─── P-4: INTERNAL_API_KEY の無停止ローテーション ───────────────────────


@pytest.mark.asyncio
async def test_internal_api_key_previous_rotation(monkeypatch):
    """新キーおよび旧キー (INTERNAL_API_KEY_PREVIOUS) の双方が認証成功すること (P-4)。"""
    from fastapi.security import HTTPAuthorizationCredentials

    monkeypatch.setattr("portico.api.deps.INTERNAL_API_KEY", "new-current-key-2026")
    monkeypatch.setattr("portico.api.deps.INTERNAL_API_KEY_PREVIOUS", "old-previous-key-2025")

    # 新キーでの認証成功
    cred_new = HTTPAuthorizationCredentials(scheme="Bearer", credentials="new-current-key-2026")
    assert await require_internal_api_key(cred_new) == "new-current-key-2026"

    # 旧キーでの認証成功 (無停止ローテーション)
    cred_old = HTTPAuthorizationCredentials(scheme="Bearer", credentials="old-previous-key-2025")
    assert await require_internal_api_key(cred_old) == "old-previous-key-2025"

    # 不正キーは 403 拒絶
    cred_bad = HTTPAuthorizationCredentials(scheme="Bearer", credentials="completely-wrong-key")
    with pytest.raises(Exception) as exc:
        await require_internal_api_key(cred_bad)
    assert exc.value.status_code == 403


# ─── P-5: 同期の実行 API (REST) ─────────────────────────────────────────


def test_sync_tool_execution_endpoint(test_client: TestClient):
    """POST /v1/tools/{tool_name}/call による単一同期実行 (P-5)。"""
    import asyncio

    repo = get_server_repository()
    asyncio.run(
        repo.create_server(
            "tenant_sync_test",
            {
                "id": "srv-sync",
                "name": "Sync MCP",
                "url": "https://sync.example.com",
                "status": "active",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            },
        )
    )

    mock_rpc_resp = httpx.Response(200, json={"jsonrpc": "2.0", "result": {"output": "hello sync"}})

    with patch("httpx.AsyncClient.post", return_value=mock_rpc_resp):
        resp = test_client.post(
            "/v1/tools/sync_mcp__echo/call",
            headers={
                "X-Tenant-ID": "tenant_sync_test",
                "Idempotency-Key": "idemp-key-001",
                "X-Request-ID": "req-track-001",
            },
            json={"parameters": {"msg": "hello"}},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "success"
        assert data["tool_name"] == "sync_mcp__echo"
        assert data["result"] == {"output": "hello sync"}
        assert "duration_ms" in data


# ─── P-6: ツール単位 / サーバー単位タイムアウト ─────────────────────────


@pytest.mark.asyncio
async def test_tool_custom_timeout_applied():
    """個別タイムアウトが httpx.AsyncClient に適用され、タイムアウト時に 504 を返す (P-6)。"""
    repo = get_server_repository()
    await repo.create_server(
        "tenant_to_test",
        {
            "id": "srv-timeout",
            "name": "Slow MCP",
            "url": "https://slow.example.com",
            "timeout_seconds": 12.5,
            "status": "active",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )

    with patch("httpx.AsyncClient.post", side_effect=httpx.TimeoutException("Read timeout")):
        with pytest.raises(Exception) as exc_info:
            await dispatch_tool_call(
                "slow_mcp__heavy_work",
                {},
                tenant_id="tenant_to_test",
            )
        assert exc_info.value.status_code == 504
        assert "timed out after 12.5s" in exc_info.value.detail


# ─── P-7: 資格情報有効期限メタデータ API ─────────────────────────────────


@pytest.mark.asyncio
async def test_credential_expirations_metadata():
    """資格情報有効期限メタデータ一覧の取得 (P-7)。機密情報本体は返さないこと。"""
    repo = get_server_repository()
    await repo.create_server(
        "tenant_exp_test",
        {
            "id": "srv-exp-1",
            "name": "Expiring MCP",
            "url": "https://exp.example.com",
            "auth_type": "bearer",
            "encrypted_auth_config": "enc:v1:fake:data",
            "expires_at": "2026-12-31T23:59:59Z",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )

    items = await get_credential_expirations_for_tenant("tenant_exp_test")
    assert len(items) >= 1
    target = next(it for it in items if it["server_id"] == "srv-exp-1")
    assert target["server_name"] == "Expiring MCP"
    assert target["auth_type"] == "bearer"
    assert target["expires_at"] == "2026-12-31T23:59:59Z"
    assert target["days_remaining"] is not None
    assert "token" not in target
    assert "headers" not in target


# ─── P-8: リクエストID・冪等キー・ワークフローIDの透過 & 監査ログ ─────────


def test_request_id_audit_and_context(caplog):
    """RequestContext から監査ログへ request_id, idempotency_key, workflow_execution_id が記録される (P-8)。"""
    ctx = RequestContext(
        tenant_id="tenant_audit_test",
        request_id="req-uuid-9999",
        idempotency_key="idemp-key-8888",
        workflow_execution_id="wf-exec-7777",
    )

    with caplog.at_level(logging.INFO, logger="portico.audit"):
        record = log_tool_execution(
            tool_name="test_tool",
            duration_ms=15.3,
            success=True,
            context=ctx,
        )

    assert record["request_id"] == "req-uuid-9999"
    assert record["idempotency_key"] == "idemp-key-8888"
    assert record["workflow_execution_id"] == "wf-exec-7777"


# ─── C-1: ECS Fargate ヘルスチェック (/livez, /readyz) ──────────────────


def test_fargate_probes(test_client: TestClient):
    """/livez および /readyz のプローブ動作確認 (C-1)。"""
    live_resp = test_client.get("/livez")
    assert live_resp.status_code == 200
    assert live_resp.json()["status"] == "ok"

    ready_resp = test_client.get("/readyz")
    assert ready_resp.status_code == 200
    assert ready_resp.json()["status"] == "ok"
