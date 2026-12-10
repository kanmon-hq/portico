"""
MCP Gateway — 外部 MCP サーバー連携 & ツール同期実行ルート
P-5: 同期の実行API (POST /v1/tools/{tool_name}/call & POST /v1/tools/execute)
P-7: 資格情報有効期限メタデータAPI (GET /v1/servers/credentials/expirations)
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from portico.api.deps import get_request_context, get_scopes, get_tenant_id, require_user_id
from portico.schemas.context import RequestContext
from portico.schemas.server import (
    CredentialExpirationItem,
    OAuthAuthorizeRequest,
    OAuthAuthorizeResponse,
    OAuthExchangeRequest,
    OAuthExchangeResponse,
    ServerCreateRequest,
    ServerDeleteResponse,
    ServerResponse,
    ServerUpdateRequest,
    ToolExecuteRequest,
    ToolExecuteResponse,
    UserCredentialDeleteResponse,
    UserCredentialStatusResponse,
    UserCredentialUpsertRequest,
)
from portico.services.oauth_service import exchange_oauth_code, start_oauth_authorize
from portico.services.server_service import (
    add_external_server,
    check_scope_authorized,
    delete_user_credential_for_server,
    dispatch_tool_call,
    get_aggregated_tools,
    get_credential_expirations_for_tenant,
    get_user_credential_status,
    invalidate_tool_cache,
    list_servers_for_tenant,
    remove_external_server,
    update_external_server,
    upsert_user_credential_for_server,
)

router = APIRouter(tags=["servers"])


# ─── サーバー管理 ───────────────────────────────────────────────────────


@router.get("/servers", response_model=list[ServerResponse])
async def list_servers(ctx: RequestContext = Depends(get_request_context)):
    """テナント別の利用可能 MCP サーバー一覧 (ビルトイン + 外部) を取得する。"""
    return await list_servers_for_tenant(ctx.tenant_id, user_id=ctx.user_id)


@router.post("/servers", response_model=ServerResponse, status_code=status.HTTP_201_CREATED)
async def register_server(
    data: ServerCreateRequest,
    tenant_id: str = Depends(get_tenant_id),
):
    """外部 MCP サーバーを登録する (SSRF 防御バリデーションは Pydantic スキーマで自動実行)。"""
    return await add_external_server(data, tenant_id)


@router.patch("/servers/{server_id}", response_model=ServerResponse)
async def patch_server(
    server_id: str,
    data: ServerUpdateRequest,
    tenant_id: str = Depends(get_tenant_id),
):
    """既存外部 MCP サーバーの設定 (scopes / tool_scopes / OAuth クライアント情報 / タイムアウト等) を部分更新する。"""
    return await update_external_server(server_id, data, tenant_id)


@router.delete("/servers/{server_id}", response_model=ServerDeleteResponse)
async def delete_server(
    server_id: str,
    tenant_id: str = Depends(get_tenant_id),
):
    """外部 MCP サーバーを削除する。"""
    deleted = await remove_external_server(server_id, tenant_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="指定された外部 MCP サーバーが見つかりません。")

    return ServerDeleteResponse(status="success", message=f"Server {server_id} removed", id=server_id)


# ─── P-7: 資格情報有効期限メタデータ ────────────────────────────────────


@router.get("/servers/credentials/expirations", response_model=list[CredentialExpirationItem])
async def list_credential_expirations(tenant_id: str = Depends(get_tenant_id)):
    """
    テナント配下の全連携先資格情報の有効期限一覧を取得する (P-7)。
    機密情報本体 (トークンやシークレット) は返却せず、30日前の事前通知等に利用する。
    """
    return await get_credential_expirations_for_tenant(tenant_id)


# ─── ユーザー個別資格情報 & OAuth B-1 フロー ─────────────────────────────


@router.put("/servers/{server_id}/user-credentials", response_model=UserCredentialStatusResponse)
async def upsert_user_credentials(
    server_id: str,
    data: UserCredentialUpsertRequest,
    ctx: RequestContext = Depends(get_request_context),
    user_id: str = Depends(require_user_id),
):
    """ユーザー個別の API キー / PAT / カスタムヘッダーを封筒暗号化保存する。"""
    return await upsert_user_credential_for_server(ctx.tenant_id, user_id, server_id, data)


@router.get("/servers/{server_id}/user-credentials/status", response_model=UserCredentialStatusResponse)
async def get_user_credentials_status_endpoint(
    server_id: str,
    ctx: RequestContext = Depends(get_request_context),
    user_id: str = Depends(require_user_id),
):
    """対象サーバーに対するユーザーの連携状態と有効期限のみ返却する (機密値は非返却)。"""
    return await get_user_credential_status(ctx.tenant_id, user_id, server_id)


@router.delete("/servers/{server_id}/user-credentials", response_model=UserCredentialDeleteResponse)
async def delete_user_credentials(
    server_id: str,
    ctx: RequestContext = Depends(get_request_context),
    user_id: str = Depends(require_user_id),
):
    """対象サーバーのユーザー個別資格情報を削除 (連携解除) する。"""
    await delete_user_credential_for_server(ctx.tenant_id, user_id, server_id)
    return UserCredentialDeleteResponse(status="success", server_id=server_id, user_id=user_id)


@router.post("/servers/{server_id}/oauth/authorize", response_model=OAuthAuthorizeResponse)
async def oauth_authorize(
    server_id: str,
    req: OAuthAuthorizeRequest,
    ctx: RequestContext = Depends(get_request_context),
    user_id: str = Depends(require_user_id),
):
    """パターン B-1: OAuth 認可 URL とワンタイム state を発行する (従来型 OAuth2 & MCP OAuth 2.1 Discovery 対応)。"""
    return await start_oauth_authorize(
        tenant_id=ctx.tenant_id,
        user_id=user_id,
        server_id=server_id,
        redirect_uri=req.redirect_uri,
        requested_scopes=req.scopes,
    )


@router.post("/servers/{server_id}/oauth/exchange", response_model=OAuthExchangeResponse)
async def oauth_exchange(
    server_id: str,
    req: OAuthExchangeRequest,
    ctx: RequestContext = Depends(get_request_context),
    user_id: str = Depends(require_user_id),
):
    """パターン B-1: 親サービスから転送された code + state を検証・トークン交換し user_credentials へ保存する。"""
    return await exchange_oauth_code(
        tenant_id=ctx.tenant_id,
        user_id=user_id,
        server_id=server_id,
        code=req.code,
        state=req.state,
        redirect_uri=req.redirect_uri,
    )


# ─── ツールカタログ取得 & 手動同期 ──────────────────────────────────────


@router.get("/tools", response_model=list[dict[str, Any]])
async def list_tools(
    ctx: RequestContext = Depends(get_request_context),
    scopes: list[str] | None = Depends(get_scopes),
):
    """テナント配下の登録済み外部 MCP サーバーから集約したツール一覧を返却する。"""
    tools = await get_aggregated_tools(ctx.tenant_id, user_id=ctx.user_id)
    if scopes is None:
        return tools
    return [t for t in tools if check_scope_authorized(scopes, t.get("scopes", []))]


class ToolSyncResponse(BaseModel):
    status: str = Field("success", description="同期ステータス")
    tenant_id: str = Field(..., description="対象テナント ID")
    tools_count: int = Field(..., description="同期後のツール総数")


@router.post("/tools/sync", response_model=ToolSyncResponse)
async def sync_tools(ctx: RequestContext = Depends(get_request_context)):
    """テナントのツールキャッシュを破棄し、登録済み外部 MCP サーバーからツール一覧を再同期する。"""
    await invalidate_tool_cache(ctx.tenant_id, user_id=ctx.user_id)
    tools = await get_aggregated_tools(ctx.tenant_id, force_refresh=True, user_id=ctx.user_id)
    return ToolSyncResponse(status="success", tenant_id=ctx.tenant_id, tools_count=len(tools))


# ─── P-5: 同期ツール実行 API ───────────────────────────────────────────


@router.post("/tools/{tool_name}/call", response_model=ToolExecuteResponse)
async def execute_tool_by_name(
    tool_name: str,
    req: ToolExecuteRequest,
    ctx: RequestContext = Depends(get_request_context),
    scopes: list[str] | None = Depends(get_scopes),
):
    """
    MCP ツールを同期実行する (P-5)。
    SSE セッション不要で、冪等キー (Idempotency-Key) や リクエスト追跡 ID (X-Request-ID)
    を付与した単一の HTTP リクエスト/レスポンスで完結する。
    """
    start_time = time.perf_counter()
    result = await dispatch_tool_call(
        tool_name=tool_name,
        params=req.parameters,
        tenant_id=ctx.tenant_id,
        scopes=scopes,
        context=ctx,
    )
    duration_ms = (time.perf_counter() - start_time) * 1000

    return ToolExecuteResponse(
        status="success",
        tool_name=tool_name,
        result=result,
        duration_ms=round(duration_ms, 2),
    )


class GenericToolExecuteRequest(BaseModel):
    tool_name: str = Field(..., description="実行対象のツール名")
    parameters: dict[str, Any] = Field(default_factory=dict, description="実行パラメータ")


@router.post("/tools/execute", response_model=ToolExecuteResponse)
async def execute_tool_generic(
    req: GenericToolExecuteRequest,
    ctx: RequestContext = Depends(get_request_context),
    scopes: list[str] | None = Depends(get_scopes),
):
    """
    MCP ツール汎用同期実行エンドポイント (P-5)。
    リクエストボディでツール名を指定して単一ラウンドトリップで実行する。
    """
    start_time = time.perf_counter()
    result = await dispatch_tool_call(
        tool_name=req.tool_name,
        params=req.parameters,
        tenant_id=ctx.tenant_id,
        scopes=scopes,
        context=ctx,
    )
    duration_ms = (time.perf_counter() - start_time) * 1000

    return ToolExecuteResponse(
        status="success",
        tool_name=req.tool_name,
        result=result,
        duration_ms=round(duration_ms, 2),
    )
