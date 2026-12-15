from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class BaseResponseSchema(BaseModel):
    """全レスポンスモデル共通の基底クラス ($schema プロパティ対応)"""

    model_config = ConfigDict(populate_by_name=True)

    schema_: str | None = Field(
        default=None,
        alias="$schema",
        description="A URL to the JSON Schema for this object.",
        examples=["https://example.com/schemas/ResponseModel.json"],
    )


class ErrorResponse(BaseResponseSchema):
    """RFC 9457 (application/problem+json) 準拠の共通エラーレスポンスモデル"""

    title: str | None = Field(default=None, description="HTTP ステータスの短い要約 (RFC 9457)")
    status: int | None = Field(default=None, description="HTTP ステータスコード (RFC 9457)")
    detail: Any = Field(..., description="エラーメッセージまたは詳細情報")


class ValidationErrorDetail(BaseModel):
    """バリデーションエラー詳細"""

    loc: list[str | int] = Field(..., description="エラー発生箇所のパス")
    msg: str = Field(..., description="エラー内容メッセージ")
    type: str = Field(..., description="バリデーションエラー種別")


class HTTPValidationError(BaseResponseSchema):
    """HTTP 422 バリデーションエラーモデル (RFC 9457 準拠 + FastAPI detail 互換)"""

    title: str = Field(default="Unprocessable Entity", description="HTTP ステータスの短い要約 (RFC 9457)")
    status: int = Field(default=422, description="HTTP ステータスコード (RFC 9457)")
    detail: list[ValidationErrorDetail] = Field(..., description="バリデーションエラー詳細リスト")
    errors: list[ValidationErrorDetail] | None = Field(default=None, description="RFC 9457 互換バリデーションエラー詳細リスト")
