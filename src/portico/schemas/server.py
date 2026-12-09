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


class ServerCreateRequest(BaseModel):
    name: str = Field(..., description="外部 MCP サーバー名 (例: Notion MCP)")
    url: str = Field(..., description="外部 MCP サーバーのエンドポイント URL")
    auth_type: AuthType = Field(AuthType.NONE, description="認証方式 (none, bearer, api_key, custom, oauth2)")
    auth_token: str | None = Field(None, description="APIキーまたはBearerトークン (保存時に封筒暗号化)")
    auth_header_name: str | None = Field(None, description="APIキー用のヘッダー名 (デフォルト: X-API-Key)")
    custom_headers: dict[str, str] = Field(default_factory=dict, description="追加のHTTPヘッダー")
    scopes: list[str] = Field(default_factory=list, description="実行に必要なスコープ一覧 (例: ['tools:read', 'tools:write'])")

    # P-2: OAuth2 クライアント設定
    oauth_token_url: str | None = Field(None, description="OAuth トークンリフレッシュ URL (例: https://login.microsoftonline.com/.../token)")
    oauth_client_id: str | None = Field(None, description="OAuth クライアントID")
    oauth_client_secret: str | None = Field(None, description="OAuth クライアントシークレット")
    oauth_refresh_token: str | None = Field(None, description="OAuth リフレッシュトークン")

    # P-6: タイムアウト設定
    timeout_seconds: float | None = Field(None, description="サーバー/ツール実行の個別タイムアウト秒数 (未指定時はシステム既定)")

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


class ServerResponse(BaseModel):
    id: str
    tenant_id: str
    name: str
    url: str
    status: str
    auth_type: str = "none"
    has_auth: bool = False
    scopes: list[str] = Field(default_factory=list)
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
    server_id: str = Field(..., description="サーバーID")
    server_name: str = Field(..., description="サーバー名")
    auth_type: str = Field(..., description="認証種別")
    expires_at: str | None = Field(None, description="有効期限 ISO 8601")
    days_remaining: int | None = Field(None, description="失効までの残り日数")
    is_expired: bool = Field(False, description="既に失効しているかどうか")
