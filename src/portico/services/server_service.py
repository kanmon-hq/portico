"""
MCP Gateway — 外部 MCP サーバー管理 & ツール集約サービス
P-1: KMS 封筒暗号化連携
P-2: OAuth2 トークン更新
P-6: ツール単位 / サーバー単位のタイムアウト
P-7: 資格情報有効期限メタデータ一覧
P-8: リクエストID・冪等キー・ワークフローIDのヘッダー透過
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any
from weakref import WeakKeyDictionary

import httpx
from fastapi import HTTPException
from fastapi import status as http_status

from portico.cache.factory import get_cache_service
from portico.core.config import (
    ALLOW_LOCAL_MCP_SERVERS,
    ENVIRONMENT,
    EXTERNAL_MCP_TIMEOUT_SECONDS,
    MAX_SERVERS_PER_TENANT,
    MOCK_EXTERNAL_APIS,
    TOOL_CACHE_TTL_SECONDS,
)
from portico.schemas.context import RequestContext
from portico.schemas.server import AuthType, CredentialScope, ServerCreateRequest, ServerUpdateRequest, UserCredentialUpsertRequest
from portico.services.audit import log_tool_execution
from portico.services.crypto import (
    build_auth_headers,
    decrypt_auth_config,
    encrypt_auth_config,
)
from portico.services.metrics import record_tool_execution
from portico.services.url_validator import validate_mcp_url_async
from portico.storage.factory import get_server_repository

logger = logging.getLogger(__name__)

_MCP_ACCEPT_HEADER = "application/json, text/event-stream"
_MCP_USER_AGENT = "portico-mcp-gateway/1.0"

# イベントループごとに共有する httpx.AsyncClient (コネクションプール / Keep-Alive 再利用)
_http_clients: WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = WeakKeyDictionary()
_httpcore_backend_patched = False


def _ensure_httpcore_async_backend_cached() -> None:
    """sniffio 未導入環境で httpcore が毎リクエスト import sniffio に失敗してディスク探索するのを防ぐ。"""
    global _httpcore_backend_patched
    if _httpcore_backend_patched:
        return
    _httpcore_backend_patched = True
    if importlib.util.find_spec("sniffio") is not None:
        return
    try:
        import httpcore._backends.auto as _hc_auto
        import httpcore._synchronization as _hc_sync

        def _cached_asyncio_library() -> str:
            return "asyncio"

        _hc_sync.current_async_library = _cached_asyncio_library
        _hc_auto.current_async_library = _cached_asyncio_library
    except Exception:
        pass


def get_shared_http_client() -> httpx.AsyncClient:
    """現在のイベントループに紐づく共有 httpx.AsyncClient を取得する。"""
    _ensure_httpcore_async_backend_cached()
    loop = asyncio.get_running_loop()
    client = _http_clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=200,
                max_keepalive_connections=100,
                keepalive_expiry=60.0,
            ),
            timeout=EXTERNAL_MCP_TIMEOUT_SECONDS,
        )
        _http_clients[loop] = client
    return client


async def close_shared_http_client() -> None:
    """現在のイベントループに紐づく共有 httpx.AsyncClient をクローズする。"""
    loop = asyncio.get_running_loop()
    client = _http_clients.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


def _build_mcp_headers(base_headers: dict[str, str] | None = None) -> dict[str, str]:
    """Streamable HTTP MCP サーバー向けの標準ヘッダーを補完する。"""
    headers = dict(base_headers or {})
    lower_keys = {k.lower() for k in headers}
    if "accept" not in lower_keys:
        headers["Accept"] = _MCP_ACCEPT_HEADER
    if "content-type" not in lower_keys:
        headers["Content-Type"] = "application/json"
    if "user-agent" not in lower_keys:
        headers["User-Agent"] = _MCP_USER_AGENT
    return headers


def _parse_mcp_response(resp: httpx.Response) -> dict[str, Any] | None:
    """JSON または Streamable HTTP の SSE (text/event-stream) レスポンスから JSON-RPC ペイロードを抽出する。"""
    resp_headers = getattr(resp, "headers", None) or {}
    content_type = str(resp_headers.get("content-type", "")).lower()

    if "text/event-stream" not in content_type:
        try:
            data = resp.json()
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    raw_text = getattr(resp, "text", "")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None

    last_payload: dict[str, Any] | None = None
    data_lines: list[str] = []

    def _flush_event() -> None:
        nonlocal last_payload
        if not data_lines:
            return
        chunk = "\n".join(data_lines).strip()
        data_lines.clear()
        if not chunk:
            return
        try:
            parsed = json.loads(chunk)
            if isinstance(parsed, dict):
                last_payload = parsed
        except Exception:
            pass

    for line in raw_text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            _flush_event()
    _flush_event()

    return last_payload


async def invalidate_tool_cache(tenant_id: str | None = None, user_id: str | None = None) -> None:
    """ツール・サーバー定義・暗号化済みレコードキャッシュを無効化する。tenant_id 未指定時は全パージ。"""
    cache = get_cache_service()
    if tenant_id:
        if user_id:
            await cache.delete(f"tools:{tenant_id}:{user_id}")
            await cache.delete(f"user_creds:{tenant_id}:{user_id}")
        await cache.delete(f"tools:{tenant_id}")
        await cache.delete(f"servers:{tenant_id}")
        await cache.delete(f"raw_servers:{tenant_id}")
    else:
        await cache.clear()


def to_server_slug(name: str) -> str:
    """サーバー名から名前空間用スラッグ (英数字と単一アンダースコア、連続 __ なし) を生成する。"""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", name.lower()).strip("_")
    return slug or "ext"


def _parse_scopes(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return [str(x) for x in parsed] if isinstance(parsed, list) else []
        except Exception:
            return [s.strip() for s in raw.split(",") if s.strip()]
    return []


def _parse_tool_scopes(raw: Any) -> dict[str, list[str]]:
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): _parse_scopes(v) for k, v in raw.items()}


def _format_server_record(r: dict[str, Any]) -> dict[str, Any]:
    """ストレージ生レコードを API レスポンス用のサーバー辞書へ整形する。"""
    atype = r.get("auth_type", "none")
    has_a = bool(r.get("encrypted_auth_config")) or atype != "none"
    created_val = r.get("created_at")
    updated_val = r.get("updated_at")
    timeout_val = r.get("timeout_seconds")
    return {
        "id": r["id"],
        "tenant_id": r["tenant_id"],
        "name": r["name"],
        "url": r["url"],
        "status": r.get("status", "active"),
        "auth_type": atype,
        "has_auth": has_a,
        "credential_scope": r.get("credential_scope", "tenant"),
        "scopes": _parse_scopes(r.get("scopes")),
        "tool_scopes": _parse_tool_scopes(r.get("tool_scopes")),
        "oauth_discovery": bool(r.get("oauth_discovery", False)),
        "user_connected": None,
        "timeout_seconds": float(timeout_val) if timeout_val is not None else None,
        "expires_at": r.get("expires_at"),
        "is_builtin": False,
        "created_at": created_val.isoformat() if isinstance(created_val, datetime) else str(created_val) if created_val else None,
        "updated_at": updated_val.isoformat() if isinstance(updated_val, datetime) else str(updated_val) if updated_val else None,
    }


async def list_servers_for_tenant(tenant_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
    """
    テナントの MCP サーバー一覧 (外部登録) を取得する (二段キャッシュ対応)。
    user_id 指定時は各サーバーの user_connected 状態を付与する。
    """
    cache = get_cache_service()
    cache_key = f"servers:{tenant_id}"
    cached = await cache.get(cache_key)
    servers: list[dict[str, Any]]
    if cached is not None and isinstance(cached, list):
        servers = [dict(s) for s in cached]
    else:
        repo = get_server_repository()
        raw_servers = await repo.list_servers(tenant_id)
        servers = [_format_server_record(r) for r in raw_servers]
        await cache.set(cache_key, servers)
        servers = [dict(s) for s in servers]

    if user_id:
        repo = get_server_repository()
        user_creds = await repo.list_user_credentials(tenant_id, user_id)
        connected_ids = {c["server_id"] for c in user_creds}
        for s in servers:
            if s.get("credential_scope") == CredentialScope.USER:
                s["user_connected"] = s["id"] in connected_ids

    return servers


def _encode_admin_cursor(offset: int) -> str:
    payload = json.dumps({"offset": offset}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_admin_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        offset = decoded.get("offset")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        return offset
    except Exception as exc:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="Invalid cursor parameter",
        ) from exc


async def list_servers_for_admin(
    tenant_id: str | None = None,
    user_id: str | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """
    Admin API 用のサーバー一覧を取得する (tenant_id 省略時は全テナント横断、カーソルページネーション対応)。
    """
    offset = _decode_admin_cursor(cursor)
    if tenant_id:
        all_servers = await list_servers_for_tenant(tenant_id, user_id=user_id)
    else:
        repo = get_server_repository()
        raw_servers = await repo.list_all_servers()
        all_servers = [_format_server_record(r) for r in raw_servers]
        if user_id:
            user_tenants = sorted({s["tenant_id"] for s in all_servers if s.get("credential_scope") == CredentialScope.USER})
            cred_lists = await asyncio.gather(*(repo.list_user_credentials(tid, user_id) for tid in user_tenants))
            connected_by_tenant: dict[str, set[str]] = {tid: {c["server_id"] for c in creds} for tid, creds in zip(user_tenants, cred_lists, strict=True)}
            for s in all_servers:
                if s.get("credential_scope") == CredentialScope.USER:
                    s["user_connected"] = s["id"] in connected_by_tenant.get(s["tenant_id"], set())

    page = all_servers[offset : offset + limit]
    next_cursor = _encode_admin_cursor(offset + limit) if (offset + limit) < len(all_servers) else None
    return page, next_cursor


async def list_tenants_for_admin() -> list[dict[str, Any]]:
    """Admin API 用の登録済みテナント一覧とサーバー数サマリーを取得する。"""
    repo = get_server_repository()
    raw_servers = await repo.list_all_servers()
    counts: dict[str, int] = {}
    for r in raw_servers:
        tid = str(r.get("tenant_id") or "")
        if tid:
            counts[tid] = counts.get(tid, 0) + 1
    return [{"tenant_id": tid, "servers_count": counts[tid]} for tid in sorted(counts)]


async def delete_all_servers_for_tenant(tenant_id: str) -> int:
    """
    テナント削除時に呼び出され、該当テナントの全外部 MCP サーバーを完全消去する (P-10)。
    """
    repo = get_server_repository()
    servers = await repo.list_servers(tenant_id)
    deleted_count = 0
    for s in servers:
        if await repo.delete_server(tenant_id, s["id"]):
            deleted_count += 1

    await invalidate_tool_cache(tenant_id)
    return deleted_count


async def add_external_server(data: ServerCreateRequest, tenant_id: str) -> dict[str, Any]:
    """
    外部 MCP サーバーを登録する。
    P-1: テナント別 KMS 封筒暗号化
    P-2: OAuth2 認証設定の暗号化
    P-6: タイムアウト設定
    P-7: 資格情報有効期限メタデータ
    """
    if MAX_SERVERS_PER_TENANT > 0:
        current_servers = await list_servers_for_tenant(tenant_id)
        ext_count = sum(1 for s in current_servers if not s.get("is_builtin"))
        if ext_count >= MAX_SERVERS_PER_TENANT:
            raise HTTPException(
                status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Tenant infrastructure limit reached ({ext_count}/{MAX_SERVERS_PER_TENANT} servers). Cannot register more MCP servers.",
            )

    server_id = f"ext-{uuid.uuid4().hex[:8]}"
    now = datetime.now(UTC)

    # 認証ヘッダー構築 (credential_scope='user' の場合は共有ヘッダーを持たない)
    is_user_scoped = data.credential_scope == CredentialScope.USER
    auth_headers = (
        {}
        if is_user_scoped
        else build_auth_headers(
            auth_type=data.auth_type,
            auth_token=data.auth_token,
            auth_header_name=data.auth_header_name,
            custom_headers=data.custom_headers,
        )
    )
    has_auth = bool(auth_headers) or data.auth_type != AuthType.NONE

    # 認証設定ペイロード
    auth_config_dict: dict[str, Any] = {
        "auth_type": str(data.auth_type),
        "headers": auth_headers,
    }
    if data.auth_header_name:
        auth_config_dict["auth_header_name"] = data.auth_header_name
    if data.auth_type == AuthType.OAUTH2:
        auth_config_dict.update(
            {
                "oauth_authorize_url": data.oauth_authorize_url,
                "oauth_token_url": data.oauth_token_url,
                "oauth_client_id": data.oauth_client_id,
                "oauth_client_secret": data.oauth_client_secret,
                "oauth_scopes": data.oauth_scopes,
                "oauth_refresh_token": None if is_user_scoped else data.oauth_refresh_token,
                "access_token": None if is_user_scoped else data.auth_token,
                "expires_at": None if is_user_scoped else data.expires_at,
            }
        )

    # P-1: テナント別封筒暗号化
    encrypted_auth = encrypt_auth_config(auth_config_dict, tenant_id=tenant_id) if has_auth else None

    # 接続確認テスト (MCP JSON-RPC 2.0 tools/list によるプローブ)
    normalized_url = data.url.rstrip("/")
    try:
        await validate_mcp_url_async(normalized_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
    except ValueError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid MCP server URL: {exc}",
        ) from exc

    probe_ok = False
    client = get_shared_http_client()
    try:
        rpc_req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        resp = await client.post(normalized_url, headers=_build_mcp_headers(auth_headers), json=rpc_req, timeout=3.0)
        if resp.status_code in (200, 401, 403):
            probe_ok = True
    except Exception:
        probe_ok = False

    status = "active" if probe_ok else "connected"

    server_data = {
        "id": server_id,
        "tenant_id": tenant_id,
        "name": data.name,
        "url": data.url,
        "status": status,
        "auth_type": str(data.auth_type),
        "credential_scope": str(data.credential_scope),
        "encrypted_auth_config": encrypted_auth,
        "scopes": data.scopes,
        "tool_scopes": data.tool_scopes,
        "oauth_discovery": bool(data.oauth_discovery),
        "timeout_seconds": data.timeout_seconds,
        "expires_at": data.expires_at,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }

    repo = get_server_repository()
    saved = await repo.create_server(tenant_id, server_data)

    await invalidate_tool_cache(tenant_id)
    return {
        "id": saved["id"],
        "tenant_id": tenant_id,
        "name": saved["name"],
        "url": saved["url"],
        "status": saved["status"],
        "auth_type": saved["auth_type"],
        "has_auth": has_auth,
        "credential_scope": saved.get("credential_scope", "tenant"),
        "scopes": _parse_scopes(saved.get("scopes")),
        "tool_scopes": _parse_tool_scopes(saved.get("tool_scopes")),
        "oauth_discovery": bool(saved.get("oauth_discovery", False)),
        "user_connected": False if is_user_scoped else None,
        "timeout_seconds": saved.get("timeout_seconds"),
        "expires_at": saved.get("expires_at"),
        "is_builtin": False,
        "created_at": saved.get("created_at"),
    }


async def update_external_server(
    server_id: str,
    data: ServerUpdateRequest,
    tenant_id: str,
) -> dict[str, Any]:
    """既存外部 MCP サーバーの設定を部分更新する (PATCH /v1/servers/{server_id})。"""
    repo = get_server_repository()
    existing = await repo.get_server(tenant_id, server_id)
    if not existing:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="指定された外部 MCP サーバーが見つかりません。",
        )

    fields_set = data.model_fields_set
    update_payload: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}

    for field in ("name", "url", "scopes", "tool_scopes", "oauth_discovery", "timeout_seconds", "expires_at"):
        if field in fields_set:
            update_payload[field] = getattr(data, field)

    eff_auth_type = str(data.auth_type) if "auth_type" in fields_set and data.auth_type is not None else str(existing.get("auth_type", "none"))
    eff_cred_scope = str(data.credential_scope) if "credential_scope" in fields_set and data.credential_scope is not None else str(existing.get("credential_scope", "tenant"))
    if "auth_type" in fields_set and data.auth_type is not None:
        update_payload["auth_type"] = eff_auth_type
    if "credential_scope" in fields_set and data.credential_scope is not None:
        update_payload["credential_scope"] = eff_cred_scope

    auth_fields = {
        "auth_type",
        "credential_scope",
        "auth_token",
        "auth_header_name",
        "custom_headers",
        "oauth_authorize_url",
        "oauth_token_url",
        "oauth_client_id",
        "oauth_client_secret",
        "oauth_refresh_token",
        "oauth_scopes",
        "expires_at",
    }
    if fields_set & auth_fields:
        auth_cfg = decrypt_auth_config(existing.get("encrypted_auth_config"), tenant_id=tenant_id)
        auth_cfg["auth_type"] = eff_auth_type
        is_user_scoped = eff_cred_scope == CredentialScope.USER

        if "auth_header_name" in fields_set:
            auth_cfg["auth_header_name"] = data.auth_header_name

        if is_user_scoped:
            auth_cfg["headers"] = {}
        elif fields_set & {"auth_token", "auth_header_name", "custom_headers", "auth_type"}:
            new_headers = build_auth_headers(
                auth_type=eff_auth_type,
                auth_token=data.auth_token,
                auth_header_name=data.auth_header_name or auth_cfg.get("auth_header_name"),
                custom_headers=data.custom_headers,
            )
            if new_headers or eff_auth_type == AuthType.NONE:
                auth_cfg["headers"] = new_headers

        for oa_field in (
            "oauth_authorize_url",
            "oauth_token_url",
            "oauth_client_id",
            "oauth_client_secret",
            "oauth_scopes",
        ):
            if oa_field in fields_set:
                auth_cfg[oa_field] = getattr(data, oa_field)

        if not is_user_scoped:
            if "oauth_refresh_token" in fields_set:
                auth_cfg["oauth_refresh_token"] = data.oauth_refresh_token
            if "auth_token" in fields_set:
                auth_cfg["access_token"] = data.auth_token
            if "expires_at" in fields_set:
                auth_cfg["expires_at"] = data.expires_at

        has_auth_cfg = bool(auth_cfg.get("headers")) or eff_auth_type != AuthType.NONE
        update_payload["encrypted_auth_config"] = encrypt_auth_config(auth_cfg, tenant_id=tenant_id) if has_auth_cfg else None

    saved = await repo.update_server(tenant_id, server_id, update_payload) or existing
    await invalidate_tool_cache(tenant_id)
    has_auth = bool(saved.get("encrypted_auth_config")) or saved.get("auth_type", "none") != "none"
    return {
        "id": saved["id"],
        "tenant_id": tenant_id,
        "name": saved["name"],
        "url": saved["url"],
        "status": saved.get("status", "active"),
        "auth_type": saved.get("auth_type", "none"),
        "has_auth": has_auth,
        "credential_scope": saved.get("credential_scope", "tenant"),
        "scopes": _parse_scopes(saved.get("scopes")),
        "tool_scopes": _parse_tool_scopes(saved.get("tool_scopes")),
        "oauth_discovery": bool(saved.get("oauth_discovery", False)),
        "user_connected": None,
        "timeout_seconds": saved.get("timeout_seconds"),
        "expires_at": saved.get("expires_at"),
        "is_builtin": False,
        "created_at": saved.get("created_at"),
        "updated_at": saved.get("updated_at"),
    }


async def remove_external_server(server_id: str, tenant_id: str) -> bool:
    """外部 MCP サーバーを削除する。"""
    repo = get_server_repository()
    deleted = await repo.delete_server(tenant_id, server_id)
    if deleted:
        await invalidate_tool_cache(tenant_id)
    return deleted


# ─── ユーザー個別資格情報管理 (credential_scope='user') ─────────────────


async def upsert_user_credential_for_server(
    tenant_id: str,
    user_id: str,
    server_id: str,
    data: UserCredentialUpsertRequest,
) -> dict[str, Any]:
    """API キー / PAT / カスタムヘッダーをユーザー単位で封筒暗号化保存する。"""
    repo = get_server_repository()
    server = await repo.get_server(tenant_id, server_id)
    if not server:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    eff_auth_type = str(data.auth_type) if data.auth_type else str(server.get("auth_type", "bearer"))
    server_auth_cfg = decrypt_auth_config(server.get("encrypted_auth_config"), tenant_id=tenant_id)
    eff_header_name = data.auth_header_name or server_auth_cfg.get("auth_header_name")

    headers = build_auth_headers(
        auth_type=eff_auth_type,
        auth_token=data.auth_token,
        auth_header_name=eff_header_name,
        custom_headers=data.custom_headers,
    )
    if not headers:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="User credential must provide auth_token or custom_headers",
        )

    now = datetime.now(UTC).isoformat()
    auth_cfg = {
        "auth_type": eff_auth_type,
        "headers": headers,
        "expires_at": data.expires_at,
    }
    encrypted = encrypt_auth_config(auth_cfg, tenant_id=tenant_id, user_id=user_id)
    saved = await repo.upsert_user_credential(
        tenant_id=tenant_id,
        user_id=user_id,
        server_id=server_id,
        credential_data={
            "auth_type": eff_auth_type,
            "encrypted_auth_config": encrypted,
            "expires_at": data.expires_at,
            "created_at": now,
            "updated_at": now,
        },
    )
    await invalidate_tool_cache(tenant_id, user_id=user_id)
    return {
        "server_id": server_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "connected": True,
        "auth_type": eff_auth_type,
        "auth_flow": "oauth" if eff_auth_type == "oauth2" else "manual_token",
        "expires_at": saved.get("expires_at"),
        "updated_at": saved.get("updated_at"),
    }


async def get_user_credential_status(tenant_id: str, user_id: str, server_id: str) -> dict[str, Any]:
    """指定サーバーに対するユーザーの連携ステータスのみ返却する (機密値は返却しない)。"""
    repo = get_server_repository()
    server = await repo.get_server(tenant_id, server_id)
    if not server:
        raise HTTPException(status_code=http_status.HTTP_404_NOT_FOUND, detail="MCP server not found")

    cred = await repo.get_user_credential(tenant_id, user_id, server_id)
    srv_auth_type = str(server.get("auth_type", "none"))
    auth_flow = "oauth" if srv_auth_type == "oauth2" else ("manual_token" if srv_auth_type != "none" else "none")
    return {
        "server_id": server_id,
        "tenant_id": tenant_id,
        "user_id": user_id,
        "connected": cred is not None,
        "auth_type": str(cred.get("auth_type")) if cred else srv_auth_type,
        "auth_flow": auth_flow,
        "expires_at": cred.get("expires_at") if cred else None,
        "updated_at": cred.get("updated_at") if cred else None,
    }


async def delete_user_credential_for_server(tenant_id: str, user_id: str, server_id: str) -> bool:
    """対象サーバーのユーザー資格情報を削除する。"""
    repo = get_server_repository()
    deleted = await repo.delete_user_credential(tenant_id, user_id, server_id)
    await invalidate_tool_cache(tenant_id, user_id=user_id)
    return deleted


async def delete_all_user_credentials_for_user(tenant_id: str, user_id: str) -> int:
    """ユーザー削除・退会時に該当ユーザーの全資格情報を一括削除する。"""
    repo = get_server_repository()
    count = await repo.delete_user_credentials_for_user(tenant_id, user_id)
    await invalidate_tool_cache(tenant_id, user_id=user_id)
    return count


# ─── P-2: OAuth2 トークン自動リフレッシュ ───────────────────────────────


async def _refresh_oauth_token_if_needed(
    server: dict[str, Any],
    auth_cfg: dict[str, Any],
    tenant_id: str,
    user_id: str | None = None,
) -> dict[str, str]:
    """
    OAuth2 認証情報が設定されている場合、有効期限を確認して必要に応じてリフレッシュを発行する。
    更新されたヘッダー辞書を返す。
    """
    headers = dict(auth_cfg.get("headers", {}))
    if auth_cfg.get("auth_type") != "oauth2":
        return headers

    token_url = auth_cfg.get("oauth_token_url")
    refresh_token = auth_cfg.get("oauth_refresh_token")
    client_id = auth_cfg.get("oauth_client_id")
    client_secret = auth_cfg.get("oauth_client_secret")
    expires_at_raw = auth_cfg.get("expires_at")

    if not token_url or not refresh_token:
        return headers

    needs_refresh = False
    if expires_at_raw:
        try:
            exp_dt = datetime.fromtimestamp(expires_at_raw, UTC) if isinstance(expires_at_raw, (int, float)) else datetime.fromisoformat(str(expires_at_raw).replace("Z", "+00:00"))
            # 失効の 5 分前 (300 秒) を超えていれば更新
            if (exp_dt - datetime.now(UTC)).total_seconds() < 300:
                needs_refresh = True
        except Exception:
            needs_refresh = True
    else:
        # expires_at が指定されていない場合は access_token がなければリフレッシュ
        if not auth_cfg.get("access_token"):
            needs_refresh = True

    if not needs_refresh:
        return headers

    logger.info("🔄 Refreshing OAuth token for server %s (tenant: %s)", server.get("id"), tenant_id)
    try:
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if client_id:
            data["client_id"] = client_id
        if client_secret:
            data["client_secret"] = client_secret

        client = get_shared_http_client()
        resp = await client.post(token_url, data=data, timeout=10.0)
        if resp.status_code == 200:
            tok_data = resp.json()
            new_token = tok_data.get("access_token")
            new_refresh = tok_data.get("refresh_token") or refresh_token
            expires_in = tok_data.get("expires_in", 3600)

            new_exp = datetime.fromtimestamp(time.time() + float(expires_in), UTC).isoformat()
            auth_cfg["access_token"] = new_token
            auth_cfg["oauth_refresh_token"] = new_refresh
            auth_cfg["expires_at"] = new_exp
            headers["Authorization"] = f"Bearer {new_token}"
            auth_cfg["headers"] = headers

            # 暗号化してストレージ書き戻し (user_id 指定時は user_credentials へ保存)
            repo = get_server_repository()
            cache = get_cache_service()
            if user_id:
                new_enc = encrypt_auth_config(auth_cfg, tenant_id=tenant_id, user_id=user_id)
                now_iso = datetime.now(UTC).isoformat()
                await repo.upsert_user_credential(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    server_id=server["id"],
                    credential_data={
                        "auth_type": "oauth2",
                        "encrypted_auth_config": new_enc,
                        "expires_at": new_exp,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
                await cache.delete(f"user_creds:{tenant_id}:{user_id}")
            else:
                new_enc = encrypt_auth_config(auth_cfg, tenant_id=tenant_id)
                await repo.update_server(
                    tenant_id,
                    server["id"],
                    {"encrypted_auth_config": new_enc, "expires_at": new_exp},
                )
                await cache.delete(f"raw_servers:{tenant_id}")
            logger.info("✅ OAuth token refreshed successfully for server %s", server.get("id"))
    except Exception as exc:
        logger.warning("Failed to refresh OAuth token for server %s: %s", server.get("id"), exc)

    return headers


async def _get_raw_servers_cached(tenant_id: str) -> list[dict[str, Any]]:
    """
    テナントの暗号化済み生サーバーレコードをキャッシュ経由で取得する。
    平文トークンは一切キャッシュに保存せず、DB の暗号化済みレコードのみ保持する。
    """
    cache = get_cache_service()
    cache_key = f"raw_servers:{tenant_id}"
    cached = await cache.get(cache_key)
    if cached is not None and isinstance(cached, list):
        return cached

    repo = get_server_repository()
    raw_servers = await repo.list_servers(tenant_id)
    await cache.set(cache_key, raw_servers)
    return raw_servers


async def _get_user_credentials_cached(tenant_id: str, user_id: str) -> list[dict[str, Any]]:
    """
    ユーザーの暗号化済み資格情報レコードをキャッシュ経由で取得する。
    平文トークンは一切キャッシュに保存しない。
    """
    cache = get_cache_service()
    cache_key = f"user_creds:{tenant_id}:{user_id}"
    cached = await cache.get(cache_key)
    if cached is not None and isinstance(cached, list):
        return cached

    repo = get_server_repository()
    creds = await repo.list_user_credentials(tenant_id, user_id)
    await cache.set(cache_key, creds)
    return creds


async def _build_server_with_auth(
    r: dict[str, Any],
    tenant_id: str,
    user_id: str | None = None,
    user_cred_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """単一サーバーレコードの認証設定を復号し、ディスパッチ用の辞書を構築する。"""
    cred_scope = r.get("credential_scope", "tenant")
    user_connected: bool | None = None
    if cred_scope == CredentialScope.USER:
        cred = user_cred_map.get(r["id"]) if (user_id and user_cred_map is not None) else None
        if cred and user_id:
            auth_cfg = decrypt_auth_config(cred.get("encrypted_auth_config"), tenant_id=tenant_id, user_id=user_id)
            headers = await _refresh_oauth_token_if_needed(r, auth_cfg, tenant_id, user_id=user_id)
            user_connected = bool(headers)
        else:
            headers = {}
            user_connected = False
    else:
        auth_cfg = decrypt_auth_config(r.get("encrypted_auth_config"), tenant_id=tenant_id)
        headers = await _refresh_oauth_token_if_needed(r, auth_cfg, tenant_id)

    s_name = r.get("name") or "External"
    timeout_val = r.get("timeout_seconds")
    return {
        "id": r["id"],
        "url": r["url"],
        "headers": headers,
        "name": s_name,
        "slug": to_server_slug(s_name),
        "auth_type": r.get("auth_type", "none"),
        "credential_scope": cred_scope,
        "user_connected": user_connected,
        "scopes": _parse_scopes(r.get("scopes")),
        "tool_scopes": _parse_tool_scopes(r.get("tool_scopes")),
        "timeout_seconds": float(timeout_val) if timeout_val is not None else None,
        "expires_at": r.get("expires_at"),
    }


async def get_external_servers_with_auth(tenant_id: str, user_id: str | None = None) -> list[dict[str, Any]]:
    """
    テナントの全外部 MCP サーバーの URL と復号された認証ヘッダー、スコープ、識別情報のリストを取得する。
    credential_scope='user' のサーバーは (tenant_id, user_id) の個別資格情報のみを使用し、共有トークンへフォールバックしない。
    """
    raw_servers = await _get_raw_servers_cached(tenant_id)
    user_cred_map: dict[str, dict[str, Any]] = {}
    if user_id and any(r.get("credential_scope") == CredentialScope.USER for r in raw_servers):
        for cred in await _get_user_credentials_cached(tenant_id, user_id):
            user_cred_map[cred["server_id"]] = cred

    results = []
    for r in raw_servers:
        results.append(await _build_server_with_auth(r, tenant_id, user_id=user_id, user_cred_map=user_cred_map))
    return results


# ─── P-7: 資格情報有効期限メタデータ一覧取得 ─────────────────────────────


def _build_expiration_item(r: dict[str, Any], now: datetime, fallback_tenant_id: str | None = None) -> dict[str, Any]:
    exp_raw = r.get("expires_at")
    days_rem = None
    is_exp = False

    if exp_raw:
        try:
            exp_dt = datetime.fromtimestamp(exp_raw, UTC) if isinstance(exp_raw, (int, float)) else datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
            diff_sec = (exp_dt - now).total_seconds()
            days_rem = int(diff_sec // 86400)
            is_exp = diff_sec <= 0
        except Exception:
            pass

    return {
        "tenant_id": r.get("tenant_id") or fallback_tenant_id,
        "server_id": r["id"],
        "server_name": r.get("name", "External"),
        "auth_type": r.get("auth_type", "none"),
        "expires_at": exp_raw,
        "days_remaining": days_rem,
        "is_expired": is_exp,
    }


async def get_credential_expirations_for_tenant(tenant_id: str) -> list[dict[str, Any]]:
    """
    テナントの全外部 MCP サーバーの資格情報有効期限一覧を取得する (P-7)。
    機密情報本体 (トークンやヘッダー) は一切返却しない。
    """
    repo = get_server_repository()
    raw_servers = await repo.list_servers(tenant_id)
    now = datetime.now(UTC)
    return [_build_expiration_item(r, now, fallback_tenant_id=tenant_id) for r in raw_servers]


async def get_credential_expirations_for_admin(tenant_id: str | None = None) -> list[dict[str, Any]]:
    """
    Admin API 用の資格情報有効期限一覧を取得する (tenant_id 省略時は全テナント)。
    """
    if tenant_id:
        return await get_credential_expirations_for_tenant(tenant_id)
    repo = get_server_repository()
    raw_servers = await repo.list_all_servers()
    now = datetime.now(UTC)
    return [_build_expiration_item(r, now) for r in raw_servers]


async def get_aggregated_tools_for_admin(
    tenant_id: str | None = None,
    force_refresh: bool = False,
    user_id: str | None = None,
) -> list[dict[str, Any]]:
    """Admin API 用のツールカタログ一覧を取得する (tenant_id 省略時は全テナント並列集約)。"""
    if tenant_id:
        tools = await get_aggregated_tools(tenant_id, force_refresh=force_refresh, user_id=user_id)
        return [{**t, "tenant_id": t.get("tenant_id") or tenant_id} for t in tools]

    repo = get_server_repository()
    raw_servers = await repo.list_all_servers()
    tenant_ids = sorted({str(r["tenant_id"]) for r in raw_servers if r.get("tenant_id")})
    if not tenant_ids:
        return []

    per_tenant_tools = await asyncio.gather(*(get_aggregated_tools(tid, force_refresh=force_refresh, user_id=user_id) for tid in tenant_ids))
    merged: list[dict[str, Any]] = []
    for tid, tools in zip(tenant_ids, per_tenant_tools, strict=True):
        for t in tools:
            merged.append({**t, "tenant_id": t.get("tenant_id") or tid})
    return merged


async def sync_tools_for_admin(
    tenant_id: str | None = None,
    user_id: str | None = None,
) -> list[dict[str, Any]]:
    """Admin API 用のツールカタログ再同期を実行する (tenant_id 省略時は全テナント)。"""
    if tenant_id:
        await invalidate_tool_cache(tenant_id, user_id=user_id)
    else:
        await invalidate_tool_cache(None)
    return await get_aggregated_tools_for_admin(tenant_id=tenant_id, force_refresh=True, user_id=user_id)


async def get_aggregated_tools(tenant_id: str, force_refresh: bool = False, user_id: str | None = None) -> list[dict[str, Any]]:
    """
    外部 MCP サーバーからクロールした全ツールを統合して返却する。
    user_id 指定時はキャッシュキーを tools:{tenant_id}:{user_id} に分離する。
    """
    cache = get_cache_service()
    cache_key = f"tools:{tenant_id}:{user_id}" if user_id else f"tools:{tenant_id}"
    if not force_refresh:
        cached = await cache.get(cache_key)
        if cached is not None and isinstance(cached, list):
            return cached

    servers = await get_external_servers_with_auth(tenant_id, user_id=user_id)
    if not servers:
        await cache.set(cache_key, [], ttl=TOOL_CACHE_TTL_SECONDS)
        return []

    async def _fetch_from_single_server(s: dict[str, Any], client: httpx.AsyncClient) -> list[dict[str, Any]]:
        normalized = s["url"].rstrip("/")
        headers = s["headers"]
        server_scopes = s.get("scopes", [])
        tool_scopes_map: dict[str, list[str]] = s.get("tool_scopes", {})
        cred_scope = s.get("credential_scope", "tenant")
        user_connected = s.get("user_connected")
        server_id = s.get("id")
        server_name = s.get("name", "External")
        server_slug = s.get("slug") or to_server_slug(server_name)
        server_timeout = s.get("timeout_seconds")

        # 実行時動的 SSRF / DNS Rebinding 再検証
        try:
            await validate_mcp_url_async(normalized, allow_local=ALLOW_LOCAL_MCP_SERVERS)
        except Exception as exc:
            if (MOCK_EXTERNAL_APIS or ENVIRONMENT != "production") and "Could not resolve hostname" in str(exc):
                logger.debug("DNS resolution bypassed for %s in dev/mock mode: %s", normalized, exc)
            else:
                logger.warning("SSRF / DNS Rebinding check blocked request to %s (%s): %s", server_name, normalized, exc)
                return []

        # MCP 公式仕様 (JSON-RPC 2.0 / Streamable HTTP POST tools/list) でツール一覧を取得
        try:
            rpc_req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
            req_timeout = server_timeout or EXTERNAL_MCP_TIMEOUT_SECONDS
            mcp_headers = _build_mcp_headers(headers)
            rpc_resp = await client.post(normalized, headers=mcp_headers, json=rpc_req, timeout=req_timeout)
            rdata = _parse_mcp_response(rpc_resp) if rpc_resp.status_code == 200 else None

            # セッション初期化必須サーバー向けフォールバック (initialize -> Mcp-Session-Id -> tools/list)
            if rdata is None or (isinstance(rdata, dict) and "error" in rdata and "result" not in rdata):
                init_req = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "portico", "version": "1.0.0"},
                    },
                }
                init_resp = await client.post(normalized, headers=mcp_headers, json=init_req, timeout=req_timeout)
                init_headers = getattr(init_resp, "headers", None) or {}
                session_id = init_headers.get("mcp-session-id")
                if session_id:
                    session_headers = {**mcp_headers, "Mcp-Session-Id": session_id}
                    rpc_resp = await client.post(
                        normalized,
                        headers=session_headers,
                        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                        timeout=req_timeout,
                    )
                    if rpc_resp.status_code == 200:
                        rdata = _parse_mcp_response(rpc_resp)

            if isinstance(rdata, dict):
                tools_list = []
                if "result" in rdata and isinstance(rdata["result"], dict):
                    tools_list = rdata["result"].get("tools", [])
                elif "tools" in rdata:
                    tools_list = rdata["tools"]
                server_tools = []
                for item in tools_list:
                    if isinstance(item, dict) and "name" in item:
                        orig_name = item["name"]
                        namespaced_name = f"{server_slug}__{orig_name}"
                        item["original_name"] = orig_name
                        item["name"] = namespaced_name
                        item["server_id"] = server_id
                        item["server_name"] = server_name
                        item["is_builtin"] = False
                        item["requires_user_auth"] = cred_scope == CredentialScope.USER
                        item["user_connected"] = user_connected
                        item.setdefault("app", server_name)
                        extra_tool_scopes = tool_scopes_map.get(orig_name) or tool_scopes_map.get(namespaced_name) or []
                        merged_scopes = list(dict.fromkeys([*server_scopes, *extra_tool_scopes]))
                        item.setdefault("scopes", merged_scopes)
                        if "inputSchema" in item and "parameters" not in item:
                            item["parameters"] = item["inputSchema"]
                        if server_timeout is not None:
                            item.setdefault("timeout_seconds", server_timeout)
                        server_tools.append(item)
                return server_tools
        except Exception as exc:
            logger.warning("Failed to fetch tools via MCP JSON-RPC from %s (%s): %s", server_name, normalized, exc)
        return []

    client = get_shared_http_client()
    tasks = [_fetch_from_single_server(s, client) for s in servers]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    all_tools: list[dict[str, Any]] = []
    for res in results:
        if isinstance(res, list):
            all_tools.extend(res)

    await cache.set(cache_key, all_tools, ttl=TOOL_CACHE_TTL_SECONDS)
    return all_tools


def check_scope_authorized(client_scopes: list[str] | None, required_scopes: list[str]) -> bool:
    """クライアントのスコープが必要スコープを満たしているか判定する。"""
    if client_scopes is None:
        return True
    if not required_scopes:
        return True
    if "*" in client_scopes or "admin" in client_scopes:
        return True

    for req in required_scopes:
        if req in client_scopes:
            return True
        prefix = req.split(":")[0] + ":*" if ":" in req else None
        if prefix and prefix in client_scopes:
            return True
    return False


async def dispatch_tool_call(
    tool_name: str,
    params: dict[str, Any],
    tenant_id: str,
    scopes: list[str] | None = None,
    context: RequestContext | None = None,
) -> Any:
    """
    ツール呼び出しのディスパッチ（ローカル実行または外部 MCP サーバーへのプロキシ）。
    P-6: ツール単位 / サーバー単位のタイムアウト適用
    P-8: リクエストID・冪等キー・ワークフロー実行IDのヘッダー透過 & 監査ログ出力
    """
    start_time = time.perf_counter()
    success = False
    err_detail = None
    resolved_credential_scope: str | None = None
    user_id = context.user_id if context else None

    try:
        aggregated = await get_aggregated_tools(tenant_id, user_id=user_id)
        target_tool = next(
            (t for t in aggregated if t.get("name") == tool_name or t.get("original_name") == tool_name),
            None,
        )
        required_scopes = target_tool.get("scopes", []) if target_tool else []

        if not check_scope_authorized(scopes, required_scopes):
            raise HTTPException(
                status_code=http_status.HTTP_403_FORBIDDEN,
                detail=f"Access forbidden: Insufficient scope for tool '{tool_name}'. Required: {required_scopes}, Provided: {scopes or []}",
            )

        # 外部 MCP サーバーの特定 (暗号化済みレコードをキャッシュ経由で取得し、対象サーバーのみ遅延復号)
        raw_servers = await _get_raw_servers_cached(tenant_id)

        raw_target = None
        exec_tool_name = tool_name
        if target_tool and target_tool.get("server_id"):
            for r in raw_servers:
                if r.get("id") == target_tool["server_id"]:
                    raw_target = r
                    exec_tool_name = target_tool.get("original_name") or tool_name
                    break

        if raw_target is None and "__" in tool_name:
            prefix, _, orig = tool_name.partition("__")
            for r in raw_servers:
                r_slug = to_server_slug(r.get("name") or "External")
                if r_slug == prefix or r.get("id") == prefix:
                    raw_target = r
                    exec_tool_name = orig
                    break

        target_server = None
        if raw_target is not None:
            user_cred_map: dict[str, dict[str, Any]] | None = None
            if raw_target.get("credential_scope") == CredentialScope.USER and user_id:
                user_cred_map = {c["server_id"]: c for c in await _get_user_credentials_cached(tenant_id, user_id)}
            target_server = await _build_server_with_auth(raw_target, tenant_id, user_id=user_id, user_cred_map=user_cred_map)

        if target_server:
            resolved_credential_scope = target_server.get("credential_scope", "tenant")
            # ツール単位スコープの厳格検証 (キャッシュ未取得時でも tool_scopes を強制)
            ts_map = target_server.get("tool_scopes") or {}
            extra_scopes = ts_map.get(exec_tool_name) or ts_map.get(tool_name) or []
            if extra_scopes and not check_scope_authorized(scopes, extra_scopes):
                raise HTTPException(
                    status_code=http_status.HTTP_403_FORBIDDEN,
                    detail=f"Access forbidden: Insufficient tool scope for '{tool_name}'. Required: {extra_scopes}, Provided: {scopes or []}",
                )

            # credential_scope='user' の厳格検証 (共有トークンへの暗黙フォールバック禁止)
            if resolved_credential_scope == CredentialScope.USER:
                if not user_id:
                    raise HTTPException(
                        status_code=http_status.HTTP_401_UNAUTHORIZED,
                        detail="Unauthorized: Missing X-User-ID header for user-scoped MCP server",
                    )
                if not target_server.get("user_connected"):
                    auth_flow = "oauth" if target_server.get("auth_type") == "oauth2" else "manual_token"
                    raise HTTPException(
                        status_code=http_status.HTTP_401_UNAUTHORIZED,
                        detail={
                            "error_code": "user_auth_required",
                            "message": f"User authentication is required for MCP server '{target_server.get('name')}'.",
                            "server_id": target_server.get("id"),
                            "server_name": target_server.get("name"),
                            "auth_flow": auth_flow,
                        },
                    )

        # P-6: タイムアウトの優先決定 (ツール個別 > サーバー個別 > 全体設定)
        tool_timeout = target_tool.get("timeout_seconds") if target_tool else None
        server_timeout = target_server.get("timeout_seconds") if target_server else None
        effective_timeout = tool_timeout or server_timeout or EXTERNAL_MCP_TIMEOUT_SECONDS

        # P-8: 外部 MCP へ透過するヘッダーを構築
        def _build_forward_headers(base_headers: dict[str, str]) -> dict[str, str]:
            forward_headers = dict(base_headers)
            if context:
                if context.request_id:
                    forward_headers["X-Request-ID"] = context.request_id
                if context.idempotency_key:
                    forward_headers["Idempotency-Key"] = context.idempotency_key
                if context.workflow_execution_id:
                    forward_headers["X-Workflow-Execution-ID"] = context.workflow_execution_id
            return forward_headers

        client = get_shared_http_client()
        # 2-A. 名前空間付きツール名の場合、対象サーバーにピンポイント送信
        if target_server:
            srv_scopes = target_server.get("scopes", [])
            if not check_scope_authorized(scopes, srv_scopes):
                raise HTTPException(
                    status_code=http_status.HTTP_403_FORBIDDEN,
                    detail=f"Access forbidden: Insufficient scope for server '{target_server.get('name')}'. Required: {srv_scopes}",
                )

            # 実行時動的 SSRF / DNS Rebinding 再検証
            target_url = target_server["url"].rstrip("/")
            try:
                await validate_mcp_url_async(target_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
            except Exception as exc:
                if (MOCK_EXTERNAL_APIS or ENVIRONMENT != "production") and "Could not resolve hostname" in str(exc):
                    logger.debug("DNS resolution bypassed for %s in dev/mock mode: %s", target_url, exc)
                else:
                    raise HTTPException(
                        status_code=http_status.HTTP_403_FORBIDDEN,
                        detail=f"Target MCP URL blocked by runtime SSRF validation: {exc}",
                    ) from exc

            headers = _build_mcp_headers(_build_forward_headers(target_server.get("headers", {})))
            try:
                rpc_body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": exec_tool_name, "arguments": params},
                }
                resp = await client.post(target_url, headers=headers, json=rpc_body, timeout=effective_timeout)
                if resp.status_code == 200:
                    payload = _parse_mcp_response(resp)
                    if isinstance(payload, dict):
                        if "error" in payload:
                            raise HTTPException(
                                status_code=http_status.HTTP_502_BAD_GATEWAY,
                                detail=f"External MCP server returned error: {payload['error']}",
                            )
                        if "result" in payload:
                            success = True
                            return payload["result"]
            except httpx.TimeoutException as exc:
                raise HTTPException(
                    status_code=http_status.HTTP_504_GATEWAY_TIMEOUT,
                    detail=f"Failed to communicate with external MCP server '{target_server.get('name')}': timed out after {effective_timeout}s: {exc}",
                ) from exc
            except HTTPException:
                raise
            except Exception as exc:
                logger.warning("Failed MCP JSON-RPC call to %s: %s", target_server.get("name"), exc)
                raise HTTPException(
                    status_code=http_status.HTTP_502_BAD_GATEWAY,
                    detail=f"Failed to communicate with external MCP server '{target_server.get('name')}': {exc}",
                ) from exc

        # 2-B. 汎用フォールバック (credential_scope='user' で未連携のサーバーはスキップ)
        fallback_servers = await get_external_servers_with_auth(tenant_id, user_id=user_id)
        for s in fallback_servers:
            if s.get("credential_scope") == CredentialScope.USER and (not user_id or not s.get("user_connected")):
                continue
            srv_scopes = s.get("scopes", [])
            if not check_scope_authorized(scopes, srv_scopes):
                continue

            fallback_url = s["url"].rstrip("/")
            try:
                await validate_mcp_url_async(fallback_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
            except Exception as exc:
                if (MOCK_EXTERNAL_APIS or ENVIRONMENT != "production") and "Could not resolve hostname" in str(exc):
                    pass
                else:
                    continue

            headers = _build_mcp_headers(_build_forward_headers(s.get("headers", {})))
            try:
                rpc_body = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": exec_tool_name, "arguments": params},
                }
                resp = await client.post(fallback_url, headers=headers, json=rpc_body, timeout=effective_timeout)
                if resp.status_code == 200:
                    payload = _parse_mcp_response(resp)
                    if isinstance(payload, dict) and "result" in payload and "error" not in payload:
                        success = True
                        return payload["result"]
            except Exception:
                continue

        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Unknown tool: '{tool_name}'. No matching registered tool or external MCP server found.",
        )
    except HTTPException as exc:
        err_detail = str(exc.detail)
        raise
    finally:
        elapsed_sec = time.perf_counter() - start_time
        duration_ms = elapsed_sec * 1000
        record_tool_execution(success=success, duration_seconds=elapsed_sec)
        ctx = context or RequestContext(tenant_id=tenant_id)
        log_tool_execution(
            tool_name=tool_name,
            duration_ms=duration_ms,
            success=success,
            context=ctx,
            error_message=err_detail,
            credential_scope=resolved_credential_scope,
        )
