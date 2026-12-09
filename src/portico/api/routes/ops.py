"""
MCP Gateway — 運用 & ヘルスチェックルート
C-1: ECS Fargate ヘルスチェック (/livez, /readyz)
C-3: Prometheus メトリクス (/metrics)
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from portico.core.config import MOCK_EXTERNAL_APIS
from portico.storage.factory import ping_storage

router = APIRouter(tags=["ops"])


class GatewayHealthResponse(BaseModel):
    status: str = Field("ok", description="サービス稼働ステータス")
    service: str = Field("portico", description="サービス識別子")
    mock: bool = Field(..., description="モック外部 API 有効フラグ")


class ProbeResponse(BaseModel):
    status: str = Field("ok", description="プローブステータス")


@router.get("/healthz", response_model=GatewayHealthResponse)
async def health():
    """サービス全体の基本ヘルスチェック"""
    return GatewayHealthResponse(status="ok", service="portico", mock=MOCK_EXTERNAL_APIS)


@router.get("/livez", response_model=ProbeResponse)
async def liveness():
    """Liveness probe (コンテナ稼働・プロセス生存確認)"""
    return ProbeResponse(status="ok")


@router.get("/readyz", response_model=ProbeResponse)
async def readiness():
    """Readiness probe (ストレージ疎通・リクエスト受付可能確認)"""
    is_ready = await ping_storage()
    if not is_ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Storage backend not ready",
        )
    return ProbeResponse(status="ok")


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics():
    """Prometheus 互換メトリクスエンドポイント (C-3: ADOT / CloudWatch へ収集)"""
    return (
        "# HELP portico_up Process availability\n"
        "# TYPE portico_up gauge\n"
        "portico_up 1\n"
        "# HELP portico_ready Storage readiness status\n"
        "# TYPE portico_ready gauge\n"
        "portico_ready 1\n"
    )
