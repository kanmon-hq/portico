"""
MCP Gateway — API ルーター統合モジュール
Kanmon 共通統一パス体系 (Tollgate / Kura / Portico):
- 管理者・運用専用 API: /v1/admin/* (Authorization: Bearer <ADMIN_API_KEY>)
- データプレーン / テナント・利用者向け API: /v1/* (X-Gateway-Secret)
- ヘルスチェック / メトリクス: /livez, /readyz, /healthz, /metrics
"""

from __future__ import annotations

from fastapi import APIRouter

from portico.api.routes import admin, ops, servers

gateway_router = APIRouter()

# システム系ルート (/healthz, /livez, /readyz, /metrics)
gateway_router.include_router(ops.router)

# 管理者専用ルート (/v1/admin/*)
admin_router = APIRouter(prefix="/v1/admin")
admin_router.include_router(admin.router)
gateway_router.include_router(admin_router)

# 外部サービス提供用 v1 API ルート (/v1/*)
v1_router = APIRouter(prefix="/v1")
v1_router.include_router(servers.router)
gateway_router.include_router(v1_router)
