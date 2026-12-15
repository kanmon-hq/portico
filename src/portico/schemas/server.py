"""
MCP Gateway — Pydantic スキーマ定義
P-2: OAuth2 対応
P-5: 同期ツール実行 API スキーマ
P-6: タイムアウト設定
P-7: 資格情報有効期限メタデータ
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from portico.core.config import ALLOW_LOCAL_MCP_SERVERS
from portico.services.url_validator import SSRFValidationError, validate_mcp_url


class AuthType(StrEnum):
    NONE = "none"
    BEARER = "bearer"
    API_KEY = "api_key"
    CUSTOM = "custom"
    OAUTH2 = "oauth2"


class CredentialScope(StrEnum):
    TENANT = "tenant"
    USER = "user"


class ServerCreateRequest(BaseModel):
    name: str = Field(..., description="外部 MCP サーバー名 (例: Notion MCP)")
    url: str = Field(..., description="外部 MCP サーバーのエンドポイント URL")
    auth_type: AuthType = Field(AuthType.NONE, description="認証方式 (none, bearer, api_key, custom, oauth2)")
    auth_token: str | None = Field(None, description="APIキーまたはBearerトークン (保存時に封筒暗号化)")
    auth_header_name: str | None = Field(None, description="APIキー用のヘッダー名 (デフォルト: X-API-Key)")
    custom_headers: dict[str, str] = Field(default_factory=dict, description="追加のHTTPヘッダー")
    scopes: list[str] = Field(default_factory=list, description="実行に必要なスコープ一覧 (例: ['tools:read', 'tools:write'])")
    credential_scope: CredentialScope = Field(CredentialScope.TENANT, description="資格情報の適用範囲 (tenant: 共有 / user: ユーザー個別連携)")
    tool_scopes: dict[str, list[str]] = Field(default_factory=dict, description="ツール単位の追加必要スコープ (例: {'delete_file': ['drive:admin']})")

    # P-2 / OAuth2 クライアント設定 (従来型 & MCP OAuth 2.1 Discovery)
    oauth_authorize_url: str | None = Field(None, description="OAuth 認可エンドポイント URL (従来型 OAuth2)")
    oauth_token_url: str | None = Field(None, description="OAuth トークンリフレッシュ / 交換 URL")
    oauth_client_id: str | None = Field(None, description="OAuth クライアントID")
    oauth_client_secret: str | None = Field(None, description="OAuth クライアントシークレット")
    oauth_refresh_token: str | None = Field(None, description="OAuth リフレッシュトークン (tenant スコープ用)")
    oauth_scopes: list[str] = Field(default_factory=list, description="OAuth 認可時に外部 IdP へ要求するスコープ一覧")
    oauth_discovery: bool = Field(False, description="MCP 標準 OAuth 2.1 Discovery (.well-known 自動検出) を有効化")

    # P-6: タイムアウト設定
    timeout_seconds: float | None = Field(None, gt=0, le=300, description="サーバー/ツール実行の個別タイムアウト秒数 (0超〜300秒、未指定時はシステム既定)")

    # P-7: 資格情報有効期限
    expires_at: str | None = Field(None, description="資格情報の有効期限 (ISO 8601 文字列、例: '2026-11-15T00:00:00Z')")

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        try:
            validate_mcp_url(str(v), allow_local=ALLOW_LOCAL_MCP_SERVERS)
        except SSRFValidationError as exc:
            raise ValueError(f"SSRF validation failed: {exc}") from exc
        return str(v)


class ServerUpdateRequest(BaseModel):
    """既存外部 MCP サーバーの部分更新リクエスト (PATCH /v1/servers/{server_id})。"""

    name: str | None = Field(None, description="外部 MCP サーバー名")
    url: str | None = Field(None, description="外部 MCP サーバーのエンドポイント URL")
    auth_type: AuthType | None = Field(None, description="認証方式")
    auth_token: str | None = Field(None, description="APIキーまたはBearerトークン (指定時のみ更新)")
    auth_header_name: str | None = Field(None, description="APIキー用のヘッダー名")
    custom_headers: dict[str, str] | None = Field(None, description="追加のHTTPヘッダー")
    scopes: list[str] | None = Field(None, description="実行に必要なスコープ一覧")
    credential_scope: CredentialScope | None = Field(None, description="資格情報の適用範囲 (tenant / user)")
    tool_scopes: dict[str, list[str]] | None = Field(None, description="ツール単位の追加必要スコープ")
    oauth_authorize_url: str | None = Field(None, description="OAuth 認可エンドポイント URL")
    oauth_token_url: str | None = Field(None, description="OAuth トークン URL")
    oauth_client_id: str | None = Field(None, description="OAuth クライアントID")
    oauth_client_secret: str | None = Field(None, description="OAuth クライアントシークレット")
    oauth_refresh_token: str | None = Field(None, description="OAuth リフレッシュトークン")
    oauth_scopes: list[str] | None = Field(None, description="OAuth 要求スコープ一覧")
    oauth_discovery: bool | None = Field(None, description="MCP 標準 OAuth 2.1 Discovery 有効化")
    timeout_seconds: float | None = Field(None, description="個別タイムアウト秒数")
    expires_at: str | None = Field(None, description="資格情報の有効期限 (ISO 8601)")

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        try:
            validate_mcp_url(str(v), allow_local=ALLOW_LOCAL_MCP_SERVERS)
        except SSRFValidationError as exc:
            raise ValueError(f"SSRF validation failed: {exc}") from exc
        return str(v)


class ServerResponse(BaseModel):
    id: str
    tenant_id: str
    name: str
    url: str
    status: str
    auth_type: str = "none"
    has_auth: bool = False
    credential_scope: str = "tenant"
    scopes: list[str] = Field(default_factory=list)
    tool_scopes: dict[str, list[str]] = Field(default_factory=dict)
    oauth_discovery: bool = False
    user_connected: bool | None = None
    is_builtin: bool = False
    tools_count: int | None = None
    timeout_seconds: float | None = None
    expires_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class ServerDeleteResponse(BaseModel):
    status: str = Field("success", description="処理結果ステータス")
    message: str = Field(..., description="メッセージ")
    id: str = Field(..., description="削除されたサーバーID")


class TenantCleanupResponse(BaseModel):
    status: str = Field("success", description="処理結果ステータス")
    tenant_id: str = Field(..., description="対象テナントID")
    deleted_count: int = Field(..., description="削除された外部サーバー件数")


# P-5: 同期ツール実行リクエスト & レスポンス
class ToolCallRequest(BaseModel):
    params: dict[str, Any] = Field(default_factory=dict, description="実行パラメータ (後方互換)")


class ToolExecuteRequest(BaseModel):
    parameters: dict[str, Any] = Field(default_factory=dict, description="ツール実行引数 (parameters または params)")


class ToolExecuteResponse(BaseModel):
    status: str = Field("success", description="実行ステータス")
    tool_name: str = Field(..., description="実行ツール名")
    result: Any = Field(None, description="MCP ツール実行結果")
    duration_ms: float = Field(..., description="実行所要時間 (ミリ秒)")


# P-7: 資格情報有効期限一覧アイテム (機密情報非返却)
class CredentialExpirationItem(BaseModel):
    tenant_id: str | None = Field(None, description="所属テナントID")
    server_id: str = Field(..., description="サーバーID")
    server_name: str = Field(..., description="サーバー名")
    auth_type: str = Field(..., description="認証種別")
    expires_at: str | None = Field(None, description="有効期限 ISO 8601")
    days_remaining: int | None = Field(None, description="失効までの残り日数")
    is_expired: bool = Field(False, description="既に失効しているかどうか")


# ユーザー個別資格情報 & OAuth B-1 フロー スキーマ
class UserCredentialUpsertRequest(BaseModel):
    auth_type: AuthType | None = Field(None, description="認証方式 (未指定時はサーバー設定を継承)")
    auth_token: str | None = Field(None, description="ユーザー個別の API キー / PAT / Bearer トークン")
    auth_header_name: str | None = Field(None, description="APIキー用のヘッダー名 (デフォルト: X-API-Key)")
    custom_headers: dict[str, str] = Field(default_factory=dict, description="ユーザー個別のカスタム HTTP ヘッダー")
    expires_at: str | None = Field(None, description="資格情報の有効期限 (ISO 8601)")


class UserCredentialStatusResponse(BaseModel):
    server_id: str
    tenant_id: str
    user_id: str
    connected: bool
    auth_type: str
    auth_flow: str = Field(..., description="'oauth' | 'manual_token' | 'none'")
    expires_at: str | None = None
    updated_at: str | None = None


class UserCredentialDeleteResponse(BaseModel):
    status: str = "success"
    server_id: str
    user_id: str


class UserCleanupResponse(BaseModel):
    status: str = "success"
    tenant_id: str
    user_id: str
    deleted_count: int


class OAuthAuthorizeRequest(BaseModel):
    redirect_uri: str = Field(..., description="親サービスの OAuth コールバック URI")
    scopes: list[str] = Field(default_factory=list, description="追加要求スコープ (未指定時はサーバー設定の oauth_scopes を使用)")


class OAuthAuthorizeResponse(BaseModel):
    authorize_url: str = Field(..., description="ユーザーをリダイレクトさせる外部認可 URL")
    state: str = Field(..., description="CSRF / バインディング検証用ワンタイム state")
    expires_in: int = Field(600, description="state の有効秒数")


class OAuthExchangeRequest(BaseModel):
    code: str = Field(..., description="外部 IdP から返却された認可コード")
    state: str = Field(..., description="authorize で発行された state")
    redirect_uri: str | None = Field(None, description="コールバック URI (authorize 時と一致検証)")


class OAuthExchangeResponse(BaseModel):
    status: str = "connected"
    server_id: str
    user_id: str
    expires_at: str | None = None


# ─── Admin API (/v1/admin/*) スキーマ ────────────────────────────────────


class AdminServerCreateRequest(ServerCreateRequest):
    """Admin API 用の外部 MCP サーバー登録リクエスト (POST /v1/admin/servers)。"""

    tenant_id: str = Field(..., min_length=1, description="登録先テナントID")


class AdminServerListResponse(BaseModel):
    """Admin API 用の全テナント横断サーバー一覧レスポンス (GET /v1/admin/servers)。"""

    servers: list[ServerResponse] = Field(default_factory=list, description="サーバー一覧")
    next_cursor: str | None = Field(None, description="次ページ取得用カーソル")


class AdminTenantSummary(BaseModel):
    """Admin API 用のテナントサマリー。"""

    tenant_id: str = Field(..., description="テナントID")
    servers_count: int = Field(..., description="登録済み外部 MCP サーバー数")


class AdminTenantListResponse(BaseModel):
    """Admin API 用の登録済みテナント一覧レスポンス (GET /v1/admin/tenants)。"""

    tenants: list[AdminTenantSummary] = Field(default_factory=list, description="テナント一覧")


class AdminToolSyncResponse(BaseModel):
    """Admin API 用のツールカタログ同期レスポンス (POST /v1/admin/tools/sync)。"""

    status: str = Field("success", description="同期ステータス")
    tenant_id: str | None = Field(None, description="対象テナントID (未指定時は全テナント)")
    tools_count: int = Field(..., description="同期後のツール総数")
