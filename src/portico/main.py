"""
Portico — MCP Gateway (Integration Hub)
FastAPI アプリケーション エントリポイント
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from portico.api.router import gateway_router
from portico.api.routes.ops import set_shutting_down
from portico.core.config import (
    CORS_ALLOWED_ORIGINS,
    DOCS_PATH,
    LOG_LEVEL,
    OPENAPI_PATH,
    REDOC_URL,
    ROOT_PATH,
    SCALAR_URL,
    validate_gateway_auth_config,
)
from portico.core.fastmcp_hub import gateway_mcp
from portico.schemas.error import ErrorResponse, HTTPValidationError
from portico.services.crypto import validate_crypto_config
from portico.services.metrics import record_http_request
from portico.services.server_service import close_shared_http_client
from portico.storage.factory import close_storage, init_storage

load_dotenv()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s  %(levelname)-8s  %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Portico 起動時のリソース初期化（ストレージ初期化）とクリーンアップ。"""
    logger.info("🚀 Starting Portico — MCP Gateway")
    set_shutting_down(False)
    validate_crypto_config()
    validate_gateway_auth_config()
    await init_storage()
    yield
    logger.info("🛑 Shutting down Portico")
    set_shutting_down(True)
    await close_shared_http_client()
    await close_storage()


COMMON_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorResponse, "description": "API キーが無効または未指定"},
    403: {"model": ErrorResponse, "description": "アクセス権限不足 (管理者またはテナント権限不足)"},
    404: {
        "model": ErrorResponse,
        "description": "指定されたツールまたはリソースが存在しない、または非公開 API へのアクセス遮断",
    },
    422: {"model": HTTPValidationError, "description": "リクエストパラメータまたはボディのバリデーションエラー"},
    429: {"model": ErrorResponse, "description": "レートリミットまたは実行回数上限到達"},
    500: {"model": ErrorResponse, "description": "サーバー内部エラー"},
    502: {"model": ErrorResponse, "description": "外部 MCP サーバーまたは SaaS への接続エラー"},
    504: {"model": ErrorResponse, "description": "外部 MCP サーバーからの応答タイムアウト"},
}


def _resolve_url(url: str | None) -> str | None:
    if url is None:
        return None
    cleaned = url.strip()
    if cleaned.lower() in ("", "none", "false", "null"):
        return None
    return cleaned


resolved_openapi_url = _resolve_url(OPENAPI_PATH)
resolved_docs_url = _resolve_url(DOCS_PATH)
resolved_scalar_url = _resolve_url(SCALAR_URL)

_app_kwargs: dict[str, Any] = {
    "title": "Portico — MCP Gateway",
    "description": "SaaS ツール連携および外部 MCP サーバーの統合ハブ・実行ゲートウェイ。",
    "version": "0.1.0",
    "lifespan": lifespan,
    "docs_url": None,
    "redoc_url": _resolve_url(REDOC_URL),
    "openapi_url": resolved_openapi_url,
    "responses": COMMON_RESPONSES,
}
if ROOT_PATH:
    _app_kwargs["root_path"] = ROOT_PATH

app = FastAPI(**_app_kwargs)


def _status_phrase(code: int) -> str:
    try:
        return HTTPStatus(code).phrase
    except ValueError:
        return "Error"


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """RFC 9457 (application/problem+json) 形式で HTTP エラーを返却する（FastAPI 互換 detail を保持）。"""
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "title": _status_phrase(exc.status_code),
            "status": exc.status_code,
            "detail": exc.detail,
        },
        headers=exc.headers,
        media_type="application/problem+json",
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """RFC 9457 (application/problem+json) 形式で 422 バリデーションエラーを返却する。"""
    errors = jsonable_encoder(exc.errors())
    return JSONResponse(
        status_code=422,
        content={
            "title": _status_phrase(422),
            "status": 422,
            "detail": errors,
            "errors": errors,
        },
        media_type="application/problem+json",
    )


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """全 HTTP リクエストに X-Request-ID を自動生成・透過付与し、メトリクスを記録する。"""
    req_id = (request.headers.get("X-Request-ID") or "").strip() or str(uuid.uuid4())
    request.state.request_id = req_id
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        response.headers["X-Request-ID"] = req_id
        return response
    finally:
        raw_path = request.url.path
        if raw_path != "/metrics":
            route = request.scope.get("route")
            route_path = getattr(route, "path", None)
            if route_path and not raw_path.startswith(route_path.split("{", 1)[0]):
                route_segs = [s for s in route_path.split("/") if s]
                raw_segs = [s for s in raw_path.split("/") if s]
                if len(raw_segs) > len(route_segs):
                    prefix = "/" + "/".join(raw_segs[: len(raw_segs) - len(route_segs)])
                    metric_path = prefix + route_path
                else:
                    metric_path = raw_path
            else:
                metric_path = route_path or raw_path
            record_http_request(request.method, metric_path, status_code, time.perf_counter() - start)


if CORS_ALLOWED_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ALLOWED_ORIGINS,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "X-Admin-Secret",
            "X-Gateway-Secret",
            "X-Tenant-ID",
            "X-Service-ID",
            "X-User-ID",
            "X-Scopes",
            "X-Scope",
            "X-Request-ID",
            "Idempotency-Key",
            "X-Idempotency-Key",
            "Content-Type",
            "Accept",
        ],
        max_age=86400,
    )


if resolved_openapi_url:
    _openapi_url: str = resolved_openapi_url
    _scalar_paths: list[str] = []
    for _p in (resolved_docs_url, resolved_scalar_url):
        if _p and _p not in _scalar_paths:
            _scalar_paths.append(_p)

    def _render_scalar_html() -> HTMLResponse:
        spec_url = f"{ROOT_PATH.rstrip('/')}{_openapi_url}" if ROOT_PATH and ROOT_PATH != "/" and not _openapi_url.startswith("http") else _openapi_url
        html = f"""<!doctype html>
<html>
  <head>
    <title>Portico — API Reference</title>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
  </head>
  <body>
    <script
      id="api-reference"
      type="application/json"
      data-url="{spec_url}">
    </script>
    <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script>
  </body>
</html>
"""
        return HTMLResponse(content=html)

    for _scalar_path in _scalar_paths:

        @app.get(_scalar_path, include_in_schema=False)
        async def scalar_docs() -> HTMLResponse:
            """Scalar API Reference ドキュメント UI を返却"""
            return _render_scalar_html()


# ── Include REST APIs & Admin Routes ─────────────────────────────────
app.include_router(gateway_router)


# ── Mount FastMCP SSE handler under /v1 (SSE at /v1/sse) ──
mcp_asgi = gateway_mcp.http_app(transport="sse")
app.mount("/v1", mcp_asgi)
