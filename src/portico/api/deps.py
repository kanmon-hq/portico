"""
MCP Gateway — 依存性注入 (DI) モジュール
"""

from __future__ import annotations

import secrets

from fastapi import Depends, Header, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from portico.core.config import (
    ADMIN_API_KEY as CONFIG_ADMIN_API_KEY,
)
from portico.core.config import (
    ADMIN_API_KEY_PREVIOUS as CONFIG_ADMIN_API_KEY_PREVIOUS,
)
from portico.core.config import (
    DEFAULT_TENANT_ID,
    GATEWAY_SECRET_HEADER,
    INSECURE_NO_GATEWAY_AUTH,
    get_valid_gateway_secrets,
)
from portico.schemas.context import RequestContext
from portico.services.metrics import record_auth_failure

# モジュールレベル変数（monkeypatch互換）
ADMIN_API_KEY: str | None = CONFIG_ADMIN_API_KEY
ADMIN_API_KEY_PREVIOUS: str | None = CONFIG_ADMIN_API_KEY_PREVIOUS

admin_bearer = HTTPBearer(auto_error=False)


def verify_gateway_secret(secret_value: str | None) -> bool:
    """
    Gateway 共有シークレット (X-Gateway-Secret または Bearer トークン) を検証する。
    INSECURE_NO_GATEWAY_AUTH=true の場合は常に True。
    新旧シークレット (ローテーション対応) のいずれかに一致すれば True を返す。
    """
    if INSECURE_NO_GATEWAY_AUTH:
        return True

    valid_secrets = get_valid_gateway_secrets()
    if not valid_secrets:
        return False

    if not secret_value:
        return False

    # "Bearer <token>" 形式にも対応
    token = secret_value.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    return any(secrets.compare_digest(token, s) for s in valid_secrets)


async def get_request_context(
    request: Request,
    x_gateway_secret: str | None = Header(None, alias="X-Gateway-Secret"),
    authorization: str | None = Header(None, alias="Authorization"),
    x_tenant_id: str | None = Header(None, alias="X-Tenant-ID"),
    x_user_id: str | None = Header(None, alias="X-User-ID"),
    x_key_id: str | None = Header(None, alias="X-Key-ID"),
    x_key_prefix: str | None = Header(None, alias="X-Key-Prefix"),
    x_service_id: str | None = Header(None, alias="X-Service-ID"),
    x_request_id: str | None = Header(None, alias="X-Request-ID"),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    x_idempotency_key: str | None = Header(None, alias="X-Idempotency-Key"),
    x_workflow_execution_id: str | None = Header(None, alias="X-Workflow-Execution-ID"),
    x_workflow_run_id: str | None = Header(None, alias="X-Workflow-Run-ID"),
    tenant_id: str | None = Query(None),
    user_id: str | None = Query(None),
) -> RequestContext:
    """
    Kura 仕様に準拠した Gateway リクエストコンテキスト解決 & 共有シークレット検証。
    - クライアント指定の tenant_id とプロキシ指定の X-Tenant-ID に不一致がある場合は 403 Forbidden (Fail-Fast)。
    - X-Gateway-Secret または Authorization ヘッダーによりゲートウェイ共有シークレットを検証。
    - INSECURE_NO_GATEWAY_AUTH=true 時はシークレット検証をバイパス。
    - リクエストID、冪等キー、ワークフロー実行IDを透過的に保持。
    """
    # 1. テナント・ユーザーコンフリクトの検証 (Fail-Fast)
    if x_tenant_id and tenant_id and x_tenant_id.strip() != tenant_id.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant ID conflict: Header X-Tenant-ID does not match query tenant_id",
        )
    if x_user_id and user_id and x_user_id.strip() != user_id.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User ID conflict: Header X-User-ID does not match query user_id",
        )

    # 2. Gateway 共有シークレットの検証 (Kura 準拠: GATEWAY_SECRET_HEADER で指定されたカスタムヘッダーも参照)
    import portico.api.deps as _deps

    configured_header = getattr(_deps, "GATEWAY_SECRET_HEADER", GATEWAY_SECRET_HEADER) or "X-Gateway-Secret"
    custom_header_val = request.headers.get(configured_header) if request is not None else None
    secret_candidate = custom_header_val or x_gateway_secret or authorization
    if not INSECURE_NO_GATEWAY_AUTH and not verify_gateway_secret(secret_candidate):
        record_auth_failure("gateway")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Unauthorized: Missing or invalid gateway shared secret ({configured_header})",
        )

    resolved_tenant = (x_tenant_id or tenant_id or DEFAULT_TENANT_ID).strip()
    resolved_user = (x_user_id or user_id or "").strip() or None
    is_proxied = bool(x_tenant_id and x_key_id)

    state_request_id = getattr(request.state, "request_id", None) if request is not None else None
    resolved_request_id = x_request_id.strip() if x_request_id and x_request_id.strip() else (str(state_request_id).strip() if state_request_id else None)
    resolved_idempotency = (idempotency_key or x_idempotency_key or "").strip() or None
    resolved_workflow_id = (x_workflow_execution_id or x_workflow_run_id or "").strip() or None

    return RequestContext(
        tenant_id=resolved_tenant,
        user_id=resolved_user,
        key_id=x_key_id,
        key_prefix=x_key_prefix,
        service_id=x_service_id,
        is_proxied=is_proxied,
        request_id=resolved_request_id,
        idempotency_key=resolved_idempotency,
        workflow_execution_id=resolved_workflow_id,
    )


async def get_tenant_id(
    ctx: RequestContext = Depends(get_request_context),
) -> str:
    """リクエストコンテキストからテナントIDを解決する（後方互換性用）。"""
    return ctx.tenant_id


async def require_user_id(
    ctx: RequestContext = Depends(get_request_context),
) -> str:
    """ユーザー個別操作エンドポイントで X-User-ID の存在を必須検証する (Fail-Fast)。"""
    if not ctx.user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Missing X-User-ID header for user-scoped operation",
        )
    return ctx.user_id


async def require_admin_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(admin_bearer),
    x_admin_secret: str | None = Header(None, alias="X-Admin-Secret"),
) -> str:
    """
    管理 API (/v1/admin/*) の認証トークン (ADMIN_API_KEY, カンマ区切り複数キー・新旧ローテーション対応) を検証する。
    Authorization: Bearer <token> または X-Admin-Secret ヘッダーを受理する。
    ADMIN_API_KEY / ADMIN_API_KEY_PREVIOUS が未設定の場合は 401 で Fail-Fast 拒絶する。
    """
    import portico.api.deps as _deps

    curr_key = getattr(_deps, "ADMIN_API_KEY", ADMIN_API_KEY)
    prev_key = getattr(_deps, "ADMIN_API_KEY_PREVIOUS", ADMIN_API_KEY_PREVIOUS)

    valid_keys: list[str] = []
    for raw in (curr_key, prev_key):
        if raw:
            for part in raw.split(","):
                k = part.strip()
                if k and k not in valid_keys:
                    valid_keys.append(k)

    if not valid_keys:
        record_auth_failure("admin")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin API is disabled: ADMIN_API_KEY is not configured",
            headers={"WWW-Authenticate": "Bearer"},
        )

    provided: str | None = None
    if credentials and credentials.credentials and credentials.credentials.strip():
        provided = credentials.credentials.strip()
    elif x_admin_secret and x_admin_secret.strip():
        candidate = x_admin_secret.strip()
        if candidate.lower().startswith("bearer "):
            candidate = candidate[7:].strip()
        if candidate:
            provided = candidate

    if not provided:
        record_auth_failure("admin")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Missing or invalid Authorization Bearer header",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not any(secrets.compare_digest(provided, k) for k in valid_keys):
        record_auth_failure("admin")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: Invalid admin API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return provided


async def get_scopes(
    x_scopes: str | None = Header(None, alias="X-Scopes"),
    x_scope: str | None = Header(None, alias="X-Scope"),
) -> list[str] | None:
    """
    リクエストヘッダーからクライアントの認可スコープ一覧を取得する。
    カンマ区切りまたはスペース区切りに対応。
    ヘッダーが存在しない場合は None を返す (未制限モード)。
    """
    raw = x_scopes or x_scope
    if raw is None:
        return None

    scopes: list[str] = []
    for chunk in raw.replace(",", " ").split():
        s = chunk.strip()
        if s and s not in scopes:
            scopes.append(s)
    return scopes
