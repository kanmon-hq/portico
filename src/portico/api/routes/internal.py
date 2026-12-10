"""
MCP Gateway — 内部サービス間専用ルート
外部ロードバランサー (Nginx / ALB) で 404 遮断される非公開 API。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from portico.api.deps import require_internal_api_key
from portico.schemas.server import TenantCleanupResponse, UserCleanupResponse
from portico.services.server_service import (
    delete_all_servers_for_tenant,
    delete_all_user_credentials_for_user,
)

router = APIRouter(
    prefix="",
    tags=["internal"],
    dependencies=[Depends(require_internal_api_key)],
)


@router.delete("/tenants/{tenant_id}", response_model=TenantCleanupResponse)
async def delete_all_servers(tenant_id: str):
    """
    テナント削除時に呼ばれる内部専用 API。指定テナントの外部 MCP サーバーを全削除する。
    Authorization: Bearer <INTERNAL_API_KEY> 認証必須。
    """
    count = await delete_all_servers_for_tenant(tenant_id)
    return TenantCleanupResponse(status="success", tenant_id=tenant_id, deleted_count=count)


@router.delete("/tenants/{tenant_id}/users/{user_id}", response_model=UserCleanupResponse)
async def delete_all_user_credentials(tenant_id: str, user_id: str):
    """
    ユーザー退職・退会時に呼ばれる内部専用 API。該当ユーザーの全個別資格情報を一括削除する。
    Authorization: Bearer <INTERNAL_API_KEY> 認証必須。
    """
    count = await delete_all_user_credentials_for_user(tenant_id, user_id)
    return UserCleanupResponse(status="success", tenant_id=tenant_id, user_id=user_id, deleted_count=count)
