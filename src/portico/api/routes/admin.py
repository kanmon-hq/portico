"""
MCP Gateway — 管理者専用 API ルート (/v1/admin/*)
Tollgate / Kura と統一された管理プレフィックス・認証体系 (ADMIN_API_KEY)。
外部ロードバランサー (Nginx / ALB) で外部遮断し、管理画面 BFF や運用基盤からのみ到達可能とする。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status

from portico.api.deps import require_admin_api_key
from portico.schemas.server import (
    AdminServerCreateRequest,
    AdminServerListResponse,
    AdminTenantListResponse,
    AdminTenantSummary,
    AdminToolSyncResponse,
    CredentialExpirationItem,
    ServerDeleteResponse,
    ServerResponse,
    ServerUpdateRequest,
    TenantCleanupResponse,
    UserCleanupResponse,
)
from portico.services.server_service import (
    add_external_server,
    delete_all_servers_for_tenant,
    delete_all_user_credentials_for_user,
    get_aggregated_tools_for_admin,
    get_credential_expirations_for_admin,
    list_servers_for_admin,
    list_tenants_for_admin,
    remove_external_server,
    sync_tools_for_admin,
    update_external_server,
)

router = APIRouter(
    prefix="",
    tags=["admin"],
    dependencies=[Depends(require_admin_api_key)],
)


def _resolve_optional_admin_filters(
    tenant_id: str | None,
    user_id: str | None,
    x_tenant_id: str | None,
    x_user_id: str | None,
) -> tuple[str | None, str | None]:
    """
    クエリ指定とヘッダー指定のコンフリクトを Fail-Fast (403) で検証する。
    - tenant_id と X-Tenant-ID が両方あり不一致の場合は 403 Forbidden。
      tenant_id クエリ未指定時は X-Tenant-ID を暗黙の絞り込みに使わず全テナント (None) とする。
    - user_id と X-User-ID が両方あり不一致の場合は 403 Forbidden。
    """
    q_tenant = tenant_id.strip() if tenant_id and tenant_id.strip() else None
    h_tenant = x_tenant_id.strip() if x_tenant_id and x_tenant_id.strip() else None
    if q_tenant and h_tenant and q_tenant != h_tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID conflict: Header X-Tenant-ID does not match query tenant_id",
        )

    q_user = user_id.strip() if user_id and user_id.strip() else None
    h_user = x_user_id.strip() if x_user_id and x_user_id.strip() else None
    if q_user and h_user and q_user != h_user:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User ID conflict: Header X-User-ID does not match query user_id",
        )

    return q_tenant, (q_user or h_user)


# ─── サーバー管理 (/v1/admin/servers) ────────────────────────────────────


@router.get("/servers", response_model=AdminServerListResponse)
async def admin_list_servers(
    tenant_id: str | None = Query(None, description="絞り込み対象テナント ID (省略時は全テナント取得)"),
    user_id: str | None = Query(None, description="user_connected 状態確認用のユーザー ID"),
    limit: int = Query(100, ge=1, le=500, description="1ページあたりの取得件数上限"),
    cursor: str | None = Query(None, description="次ページ取得用カーソル"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    x_user_id: str | None = Header(None, alias="X-User-ID"),
):
    """全テナント横断 (またはテナント指定) で登録済み MCP サーバー一覧を取得する。"""
    resolved_tenant, resolved_user = _resolve_optional_admin_filters(tenant_id, user_id, x_tenant_id, x_user_id)
    servers, next_cursor = await list_servers_for_admin(
        tenant_id=resolved_tenant,
        user_id=resolved_user,
        limit=limit,
        cursor=cursor,
    )
    return AdminServerListResponse(servers=servers, next_cursor=next_cursor)


@router.post("/servers", response_model=ServerResponse, status_code=status.HTTP_201_CREATED)
async def admin_register_server(
    data: AdminServerCreateRequest,
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
):
    """指定テナントに外部 MCP サーバーを登録する。"""
    target_tenant = data.tenant_id.strip()
    if not target_tenant:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="tenant_id must not be empty")
    if x_tenant_id and x_tenant_id.strip() and x_tenant_id.strip() != target_tenant:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID conflict: Header X-Tenant-ID does not match request body tenant_id",
        )
    return await add_external_server(data, target_tenant)


@router.get("/servers/credentials/expirations", response_model=list[CredentialExpirationItem])
async def admin_list_credential_expirations(
    tenant_id: str | None = Query(None, description="対象テナント ID (省略時は全テナント)"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
):
    """全テナント (または指定テナント) の資格情報有効期限メタデータ一覧を取得する。"""
    resolved_tenant, _ = _resolve_optional_admin_filters(tenant_id, None, x_tenant_id, None)
    return await get_credential_expirations_for_admin(resolved_tenant)


@router.patch("/servers/{tenant_id}/{server_id}", response_model=ServerResponse)
async def admin_patch_server(
    tenant_id: str,
    server_id: str,
    data: ServerUpdateRequest,
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
):
    """指定テナントの外部 MCP サーバー設定を部分更新する。"""
    if x_tenant_id and x_tenant_id.strip() and x_tenant_id.strip() != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID conflict: Header X-Tenant-ID does not match path tenant_id",
        )
    return await update_external_server(server_id, data, tenant_id)


@router.delete("/servers/{tenant_id}/{server_id}", response_model=ServerDeleteResponse)
async def admin_delete_server(
    tenant_id: str,
    server_id: str,
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
):
    """指定テナントの外部 MCP サーバーを削除する。"""
    if x_tenant_id and x_tenant_id.strip() and x_tenant_id.strip() != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID conflict: Header X-Tenant-ID does not match path tenant_id",
        )
    deleted = await remove_external_server(server_id, tenant_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定された外部 MCP サーバーが見つかりません。")
    return ServerDeleteResponse(status="success", message=f"Server {server_id} removed", id=server_id)


# ─── ツールカタログ管理 (/v1/admin/tools) ────────────────────────────────


@router.get("/tools", response_model=list[dict[str, Any]])
async def admin_list_tools(
    tenant_id: str | None = Query(None, description="対象テナント ID (省略時は全テナント集約)"),
    user_id: str | None = Query(None, description="ユーザー連携状態確認用のユーザー ID"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    x_user_id: str | None = Header(None, alias="X-User-ID"),
):
    """全テナント横断 (またはテナント指定) で集約ツール一覧を取得する。"""
    resolved_tenant, resolved_user = _resolve_optional_admin_filters(tenant_id, user_id, x_tenant_id, x_user_id)
    return await get_aggregated_tools_for_admin(tenant_id=resolved_tenant, user_id=resolved_user)


@router.post("/tools/sync", response_model=AdminToolSyncResponse)
async def admin_sync_tools(
    tenant_id: str | None = Query(None, description="対象テナント ID (省略時は全テナント再同期)"),
    user_id: str | None = Query(None, description="ユーザー連携状態確認用のユーザー ID"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    x_user_id: str | None = Header(None, alias="X-User-ID"),
):
    """キャッシュを破棄し、全テナント (または指定テナント) のツールカタログを再同期する。"""
    resolved_tenant, resolved_user = _resolve_optional_admin_filters(tenant_id, user_id, x_tenant_id, x_user_id)
    tools = await sync_tools_for_admin(tenant_id=resolved_tenant, user_id=resolved_user)
    return AdminToolSyncResponse(status="success", tenant_id=resolved_tenant, tools_count=len(tools))


# ─── テナント・ユーザー管理 (/v1/admin/tenants) ──────────────────────────


@router.get("/tenants", response_model=AdminTenantListResponse)
async def admin_list_tenants():
    """登録済み外部 MCP サーバーを持つテナント一覧とサーバー数サマリーを取得する。"""
    items = await list_tenants_for_admin()
    return AdminTenantListResponse(tenants=[AdminTenantSummary(**it) for it in items])


@router.delete("/tenants/{tenant_id}", response_model=TenantCleanupResponse)
async def admin_delete_all_servers(tenant_id: str):
    """
    テナント削除時に呼ばれる管理 API。指定テナントの外部 MCP サーバーを全削除する。
    Authorization: Bearer <ADMIN_API_KEY> 認証必須。
    """
    count = await delete_all_servers_for_tenant(tenant_id)
    return TenantCleanupResponse(status="success", tenant_id=tenant_id, deleted_count=count)


@router.delete("/tenants/{tenant_id}/users/{user_id}", response_model=UserCleanupResponse)
async def admin_delete_all_user_credentials(tenant_id: str, user_id: str):
    """
    ユーザー退職・退会時に呼ばれる管理 API。該当ユーザーの全個別資格情報を一括削除する。
    Authorization: Bearer <ADMIN_API_KEY> 認証必須。
    """
    count = await delete_all_user_credentials_for_user(tenant_id, user_id)
    return UserCleanupResponse(status="success", tenant_id=tenant_id, user_id=user_id, deleted_count=count)
