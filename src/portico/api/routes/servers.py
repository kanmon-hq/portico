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

from portico.api.deps import get_request_context, get_scopes, get_tenant_id
from portico.schemas.context import RequestContext
from portico.schemas.server import (
    CredentialExpirationItem,
    ServerCreateRequest,
    ServerDeleteResponse,
    ServerResponse,
    ToolExecuteRequest,
    ToolExecuteResponse,
)
from portico.services.server_service import (
    add_external_server,
    dispatch_tool_call,
    get_credential_expirations_for_tenant,
    list_servers_for_tenant,
    remove_external_server,
)

router = APIRouter(tags=["servers"])


# ─── サーバー管理 ───────────────────────────────────────────────────────


@router.get("/servers", response_model=list[ServerResponse])
async def list_servers(tenant_id: str = Depends(get_tenant_id)):
    """テナント別の利用可能 MCP サーバー一覧 (ビルトイン + 外部) を取得する。"""
    return await list_servers_for_tenant(tenant_id)


@router.post("/servers", response_model=ServerResponse, status_code=status.HTTP_201_CREATED)
async def register_server(
    data: ServerCreateRequest,
    tenant_id: str = Depends(get_tenant_id),
):
    """外部 MCP サーバーを登録する (SSRF 防御バリデーションは Pydantic スキーマで自動実行)。"""
    return await add_external_server(data, tenant_id)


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
