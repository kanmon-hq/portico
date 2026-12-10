"""
IT Context Platform — Secret Encryption & Authentication Utility
外部 MCP サーバーの認証ヘッダー等の機密情報を安全に暗号化・復号・組み立てる。
P-1: KMS 封筒暗号化 (Envelope Encryption) 対応。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from abc import ABC, abstractmethod
from typing import Any, Final

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from portico.core.config import (
    AWS_REGION,
    CRYPTO_PROVIDER,
    KMS_ENDPOINT_URL,
    KMS_KEY_ID,
)

logger = logging.getLogger(__name__)

PREFIX_V1: Final[str] = "enc:v1:"
PREFIX_V2_KMS: Final[str] = "enc:v2:kms:"
PREFIX_V2_LOCAL: Final[str] = "enc:v2:local:"
DEFAULT_KEY_SALT: Final[str] = "itcp_master_secret_encryption_salt_2026"
DEFAULT_PURPOSE: Final[str] = "mcp_auth"
DEFAULT_KEY_VERSION: Final[str] = "v1"


def validate_crypto_config() -> None:
    """
    暗号化キー設定の検証。
    本番環境において KMS_KEY_ID または SECRET_ENCRYPTION_KEY が適切に設定されているかを検証する (Fail-Fast)。
    """
    env = os.getenv("ENVIRONMENT", os.getenv("ENV", "development")).lower()
    env_key = os.getenv("SECRET_ENCRYPTION_KEY")
    kms_key = KMS_KEY_ID

    if env == "production":
        if not kms_key and (not env_key or not env_key.strip() or env_key == DEFAULT_KEY_SALT):
            raise RuntimeError("CRITICAL SECURITY CONFIGURATION ERROR: SECRET_ENCRYPTION_KEY must be set in production environment (or configure KMS_KEY_ID)!")
    else:
        if not kms_key and not env_key:
            logger.warning("Neither KMS_KEY_ID nor SECRET_ENCRYPTION_KEY is set. Using default fallback key for development. Do not use in production!")


def _get_key(custom_key: bytes | None = None) -> bytes:
    """32バイト (256ビット) の AES 鍵を取得または導出する (後方互換用)。"""
    if custom_key:
        if len(custom_key) == 32:
            return custom_key
        return hashlib.sha256(custom_key).digest()

    env_key = os.getenv("SECRET_ENCRYPTION_KEY")
    if env_key:
        return hashlib.sha256(env_key.encode()).digest()

    return hashlib.sha256(DEFAULT_KEY_SALT.encode()).digest()


def _get_fallback_master_key() -> bytes:
    """ローカル/フォールバック用の 32 バイト AES マスター鍵を取得する。"""
    return _get_key()


# ─── 旧形式 (v1: AES-GCM Direct) 復号・暗号化 ──────────────────────────


def encrypt_secret(plaintext: str, key: bytes | None = None) -> str:
    """平文文字列を AES-256-GCM (v1 形式) で暗号化する (後方互換用)。"""
    if not plaintext:
        return ""

    aes_key = key if (key and len(key) == 32) else _get_fallback_master_key()
    aesgcm = AESGCM(aes_key)
    nonce = os.urandom(12)

    data = plaintext.encode("utf-8")
    ciphertext = aesgcm.encrypt(nonce, data, None)

    nonce_b64 = base64.b64encode(nonce).decode("ascii")
    cipher_b64 = base64.b64encode(ciphertext).decode("ascii")

    return f"{PREFIX_V1}{nonce_b64}:{cipher_b64}"


def decrypt_secret(encrypted_text: str, key: bytes | None = None) -> str:
    """v1 暗号化シークレット文字列を復号する (後方互換用)。"""
    if not encrypted_text:
        return ""

    if not encrypted_text.startswith(PREFIX_V1):
        return encrypted_text

    payload = encrypted_text[len(PREFIX_V1) :]
    parts = payload.split(":")
    if len(parts) != 2:
        raise ValueError("Invalid encrypted secret format")

    nonce_b64, cipher_b64 = parts
    nonce = base64.b64decode(nonce_b64)
    ciphertext = base64.b64decode(cipher_b64)

    aes_key = key if (key and len(key) == 32) else _get_fallback_master_key()
    aesgcm = AESGCM(aes_key)

    decrypted_bytes = aesgcm.decrypt(nonce, ciphertext, None)
    return decrypted_bytes.decode("utf-8")


# ─── 封筒暗号化 (Envelope Encryption: P-1) ──────────────────────────────


class BaseEnvelopeEncryptor(ABC):
    """封筒暗号化の基底クラス"""

    @abstractmethod
    def encrypt(
        self,
        plaintext: str,
        context: dict[str, str],
        key_id: str | None = None,
    ) -> str:
        """平文を封筒暗号化し、ヘッダー・メタデータ付き暗号文文字列を返す。"""
        pass

    @abstractmethod
    def decrypt(
        self,
        encrypted_text: str,
        context: dict[str, str],
    ) -> str:
        """封筒暗号化文字列を復号して平文を返す。"""
        pass


class KMSEnvelopeEncryptor(BaseEnvelopeEncryptor):
    """
    AWS KMS を利用した封筒暗号化実装 (P-1)。
    - GenerateDataKey API で 256 ビット DEK を生成し、KMS 側暗号文と平文 DEK を取得。
    - 平文 DEK でペイロードを AES-256-GCM 暗号化。
    - 暗号化コンテキスト (tenant_id, purpose) をバインド。
    """

    def __init__(
        self,
        default_key_id: str | None = KMS_KEY_ID,
        region_name: str = AWS_REGION,
        endpoint_url: str | None = KMS_ENDPOINT_URL,
    ):
        self.default_key_id = default_key_id
        self.region_name = region_name
        self.endpoint_url = endpoint_url
        self._kms_client = None

    def _get_client(self):
        if self._kms_client is None:
            import boto3

            self._kms_client = boto3.client(
                "kms",
                region_name=self.region_name,
                endpoint_url=self.endpoint_url,
            )
        return self._kms_client

    def encrypt(
        self,
        plaintext: str,
        context: dict[str, str],
        key_id: str | None = None,
    ) -> str:
        target_key_id = key_id or self.default_key_id
        if not target_key_id:
            raise ValueError("KMS Key ID must be specified for KMS envelope encryption")

        kms = self._get_client()
        # 1. KMS で DEK (Data Encryption Key) を生成
        response = kms.generate_data_key(
            KeyId=target_key_id,
            KeySpec="AES_256",
            EncryptionContext=context,
        )
        plaintext_dek = response["Plaintext"]
        encrypted_dek = response["CiphertextBlob"]

        # 2. 平文 DEK で AES-256-GCM 暗号化
        aesgcm = AESGCM(plaintext_dek)
        nonce = os.urandom(12)
        ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)

        # 3. 各コンポーネントを Base64 エンコード
        enc_dek_b64 = base64.b64encode(encrypted_dek).decode("ascii")
        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        cipher_b64 = base64.b64encode(ciphertext).decode("ascii")

        # フォーマット: enc:v2:kms:<key_id>:<version>:<enc_dek>:<nonce>:<ciphertext>
        # key_id 内のスラッシュ等は URL セーフにエンコードするか識別子として保持
        safe_key_id = base64.urlsafe_b64encode(target_key_id.encode("utf-8")).decode("ascii")
        return f"{PREFIX_V2_KMS}{safe_key_id}:{DEFAULT_KEY_VERSION}:{enc_dek_b64}:{nonce_b64}:{cipher_b64}"

    def decrypt(
        self,
        encrypted_text: str,
        context: dict[str, str],
    ) -> str:
        if not encrypted_text.startswith(PREFIX_V2_KMS):
            raise ValueError("Invalid KMS envelope encrypted format")

        payload = encrypted_text[len(PREFIX_V2_KMS) :]
        parts = payload.split(":")
        if len(parts) != 5:
            raise ValueError(f"Invalid KMS envelope payload segments: expected 5, got {len(parts)}")

        safe_key_id, version, enc_dek_b64, nonce_b64, cipher_b64 = parts
        encrypted_dek = base64.b64decode(enc_dek_b64)
        nonce = base64.b64decode(nonce_b64)
        ciphertext = base64.b64decode(cipher_b64)

        # 1. KMS で DEK を復号
        kms = self._get_client()
        response = kms.decrypt(
            CiphertextBlob=encrypted_dek,
            EncryptionContext=context,
        )
        plaintext_dek = response["Plaintext"]

        # 2. DEK で AES-256-GCM 復号
        aesgcm = AESGCM(plaintext_dek)
        decrypted_bytes = aesgcm.decrypt(nonce, ciphertext, None)
        return decrypted_bytes.decode("utf-8")


class LocalEnvelopeEncryptor(BaseEnvelopeEncryptor):
    """
    ローカル・テスト環境向けの封筒暗号化実装 (P-1)。
    マスターシークレットとコンテキスト (tenant_id, purpose) から HMAC-SHA256 で
    テナント別擬似 DEK を安全に導出し、AES-256-GCM で暗号化する。
    """

    def __init__(self, key_id: str = "local-master-key"):
        self.key_id = key_id

    def _derive_keys(self, context: dict[str, str], key_id: str) -> tuple[bytes, bytes]:
        master = _get_fallback_master_key()
        ctx_str = json.dumps(context, sort_keys=True)
        # 鍵暗号化キー (KEK) を導出
        kek = hmac.new(master, f"kek:{key_id}:{ctx_str}".encode(), hashlib.sha256).digest()
        # ランダム擬似 DEK
        dek = os.urandom(32)
        # KEK で DEK を暗号化 (AES-GCM)
        kek_gcm = AESGCM(kek)
        dek_nonce = os.urandom(12)
        enc_dek_body = kek_gcm.encrypt(dek_nonce, dek, None)
        enc_dek = dek_nonce + enc_dek_body
        return dek, enc_dek

    def _unwrap_dek(self, enc_dek: bytes, context: dict[str, str], key_id: str) -> bytes:
        master = _get_fallback_master_key()
        ctx_str = json.dumps(context, sort_keys=True)
        kek = hmac.new(master, f"kek:{key_id}:{ctx_str}".encode(), hashlib.sha256).digest()
        kek_gcm = AESGCM(kek)
        dek_nonce = enc_dek[:12]
        enc_dek_body = enc_dek[12:]
        return kek_gcm.decrypt(dek_nonce, enc_dek_body, None)

    def encrypt(
        self,
        plaintext: str,
        context: dict[str, str],
        key_id: str | None = None,
    ) -> str:
        target_key_id = key_id or self.key_id
        dek, enc_dek = self._derive_keys(context, target_key_id)

        aesgcm = AESGCM(dek)
        nonce = os.urandom(12)
        ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)

        enc_dek_b64 = base64.b64encode(enc_dek).decode("ascii")
        nonce_b64 = base64.b64encode(nonce).decode("ascii")
        cipher_b64 = base64.b64encode(ciphertext).decode("ascii")
        safe_key_id = base64.urlsafe_b64encode(target_key_id.encode("utf-8")).decode("ascii")

        return f"{PREFIX_V2_LOCAL}{safe_key_id}:{DEFAULT_KEY_VERSION}:{enc_dek_b64}:{nonce_b64}:{cipher_b64}"

    def decrypt(
        self,
        encrypted_text: str,
        context: dict[str, str],
    ) -> str:
        if not encrypted_text.startswith(PREFIX_V2_LOCAL):
            raise ValueError("Invalid local envelope encrypted format")

        payload = encrypted_text[len(PREFIX_V2_LOCAL) :]
        parts = payload.split(":")
        if len(parts) != 5:
            raise ValueError(f"Invalid local envelope payload segments: expected 5, got {len(parts)}")

        safe_key_id, version, enc_dek_b64, nonce_b64, cipher_b64 = parts
        target_key_id = base64.urlsafe_b64decode(safe_key_id.encode("ascii")).decode("utf-8")
        enc_dek = base64.b64decode(enc_dek_b64)
        nonce = base64.b64decode(nonce_b64)
        ciphertext = base64.b64decode(cipher_b64)

        dek = self._unwrap_dek(enc_dek, context, target_key_id)
        aesgcm = AESGCM(dek)
        decrypted_bytes = aesgcm.decrypt(nonce, ciphertext, None)
        return decrypted_bytes.decode("utf-8")


def get_envelope_encryptor() -> BaseEnvelopeEncryptor:
    """設定に応じた暗号化プロバイダインスタンスを返却する。"""
    if CRYPTO_PROVIDER == "kms" or (CRYPTO_PROVIDER == "auto" and KMS_KEY_ID):
        return KMSEnvelopeEncryptor()
    return LocalEnvelopeEncryptor()


# ─── 高レベル認証設定暗号化 & 復号 API ─────────────────────────────────


def build_auth_headers(
    auth_type: str = "none",
    auth_token: str | None = None,
    auth_header_name: str | None = None,
    custom_headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """
    認証種別に応じた HTTP リクエストヘッダー辞書を構築する。
    """
    headers: dict[str, str] = {}

    if auth_type in ("bearer", "oauth2") and auth_token:
        headers["Authorization"] = f"Bearer {auth_token.strip()}"
    elif auth_type == "api_key" and auth_token:
        header_name = (auth_header_name or "X-API-Key").strip()
        headers[header_name] = auth_token.strip()
    elif auth_type == "custom" and custom_headers:
        headers.update({str(k): str(v) for k, v in custom_headers.items()})

    # custom_headers が追加指定されている場合はマージ
    if auth_type in ("bearer", "oauth2", "api_key") and custom_headers:
        headers.update({str(k): str(v) for k, v in custom_headers.items()})

    return headers


def encrypt_auth_config(
    auth_config: dict[str, Any],
    tenant_id: str = "default",
    purpose: str = DEFAULT_PURPOSE,
    key_id: str | None = None,
    user_id: str | None = None,
) -> str:
    """
    認証設定辞書を JSON 文字列化し、テナント別 (およびユーザー別) 封筒暗号化 (P-1) で暗号化する。
    """
    if not auth_config:
        return ""
    serialized = json.dumps(auth_config)
    encryptor = get_envelope_encryptor()
    context: dict[str, str] = {"tenant_id": tenant_id, "purpose": purpose}
    if user_id:
        context["user_id"] = user_id
        if purpose == DEFAULT_PURPOSE:
            context["purpose"] = "mcp_user_auth"
    return encryptor.encrypt(serialized, context=context, key_id=key_id)


def decrypt_auth_config(
    encrypted_text: str | None,
    tenant_id: str = "default",
    purpose: str = DEFAULT_PURPOSE,
    user_id: str | None = None,
) -> dict[str, Any]:
    """
    暗号化された認証設定文字列を復号して辞書に戻す。
    旧形式 (enc:v1:) のデータも自動検知して透過的に復号する (後方互換対応)。
    user_id 指定時は (tenant_id, user_id) の厳格な AAD / コンテキスト一致を要求し、他テナント・他ユーザーへのフォールバックを禁止する。
    """
    if not encrypted_text:
        return {}

    # ユーザー別資格情報の厳格復号 (フォールバック禁止)
    if user_id:
        eff_purpose = "mcp_user_auth" if purpose == DEFAULT_PURPOSE else purpose
        context = {"tenant_id": tenant_id, "user_id": user_id, "purpose": eff_purpose}
        try:
            if encrypted_text.startswith(PREFIX_V2_KMS):
                decrypted = KMSEnvelopeEncryptor().decrypt(encrypted_text, context=context)
                return json.loads(decrypted) if decrypted else {}
            if encrypted_text.startswith(PREFIX_V2_LOCAL):
                decrypted = LocalEnvelopeEncryptor().decrypt(encrypted_text, context=context)
                return json.loads(decrypted) if decrypted else {}
        except Exception:
            logger.warning("Failed to decrypt user auth config for tenant=%s user=%s", tenant_id, user_id)
            return {}
        return {}

    # 後方互換性: v1 形式の復号
    if encrypted_text.startswith(PREFIX_V1):
        try:
            decrypted = decrypt_secret(encrypted_text)
            return json.loads(decrypted) if decrypted else {}
        except Exception as exc:
            logger.warning("Failed to decrypt v1 auth config: %s", exc)
            return {}

    # v2 封筒暗号化の復号 (指定 tenant_id -> default フォールバック)
    candidate_tenants = [tenant_id]
    if tenant_id != "default":
        candidate_tenants.append("default")

    for cand_tenant in candidate_tenants:
        context = {"tenant_id": cand_tenant, "purpose": purpose}
        try:
            if encrypted_text.startswith(PREFIX_V2_KMS):
                encryptor = KMSEnvelopeEncryptor()
                decrypted = encryptor.decrypt(encrypted_text, context=context)
                return json.loads(decrypted) if decrypted else {}
            elif encrypted_text.startswith(PREFIX_V2_LOCAL):
                encryptor = LocalEnvelopeEncryptor()
                decrypted = encryptor.decrypt(encrypted_text, context=context)
                return json.loads(decrypted) if decrypted else {}
            else:
                # プレフィックスなし平文 JSON のフォールバック
                if encrypted_text.startswith("{"):
                    return json.loads(encrypted_text)
        except Exception:
            continue

    logger.warning("Failed to decrypt envelope auth config for tenant %s", tenant_id)
    return {}


def reencrypt_auth_config(
    encrypted_text: str,
    tenant_id: str,
    new_key_id: str | None = None,
    purpose: str = DEFAULT_PURPOSE,
) -> str:
    """
    既存の暗号化設定を復号し、最新の暗号化方式/キーIDで再暗号化する (ローテーション・マイグレーション用)。
    """
    decrypted_config = decrypt_auth_config(encrypted_text, tenant_id=tenant_id, purpose=purpose)
    if not decrypted_config:
        raise ValueError("Could not decrypt existing auth config for re-encryption")
    return encrypt_auth_config(decrypted_config, tenant_id=tenant_id, purpose=purpose, key_id=new_key_id)
