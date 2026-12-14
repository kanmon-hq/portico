"""
Portico — OAuth 2.0 / MCP OAuth 2.1 Discovery (パターン B-1) サービス
- 従来型 OAuth 2.0 (+ PKCE)
- MCP 標準 OAuth 2.1 Discovery (RFC 9728 / RFC 8414 / RFC 7591 DCR + PKCE)
- State のワンタイム消費および (tenant_id, user_id, server_id) 厳格バインディング検証
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import HTTPException, status

from portico.cache.factory import get_cache_service
from portico.core import config as portico_config
from portico.core.config import ALLOW_LOCAL_MCP_SERVERS
from portico.services.crypto import build_auth_headers, decrypt_auth_config, encrypt_auth_config
from portico.services.url_validator import validate_mcp_url
from portico.storage.factory import get_server_repository

logger = logging.getLogger(__name__)

OAUTH_STATE_TTL_SECONDS = 600


def _validate_redirect_uri(redirect_uri: str) -> None:
    """ALLOWED_OAUTH_REDIRECT_URIS が設定されている場合、許可リスト外の redirect_uri を 403 で拒絶する (Fail-Fast)。"""
    allowed = portico_config.ALLOWED_OAUTH_REDIRECT_URIS
    if allowed and redirect_uri.strip() not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="OAuth redirect_uri is not in ALLOWED_OAUTH_REDIRECT_URIS",
        )


def generate_pkce_pair() -> tuple[str, str]:
    """PKCE (S256) の (code_verifier, code_challenge) ペアを生成する。"""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


async def discover_oauth_metadata(server_url: str) -> dict[str, Any]:
    """
    MCP 標準 OAuth 2.1 Discovery (RFC 9728 -> RFC 8414) を実行して認可・トークン・DCR エンドポイントを解決する。
    パス付きリソース URL およびパス付き Issuer URL の Well-Known 挿入ルールに準拠する。
    """
    parsed = urlparse(server_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    req_headers = {"Accept": "application/json, text/event-stream", "User-Agent": "portico-mcp-gateway/1.0"}

    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. RFC 9728 Protected Resource Metadata 候補 URL を構築
        pr_candidates: list[str] = []

        # 1-a. 401 WWW-Authenticate の resource_metadata パラメータを最優先で取得
        try:
            validate_mcp_url(server_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
            probe_resp = await client.post(
                server_url,
                headers=req_headers,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            www_auth = probe_resp.headers.get("www-authenticate", "")
            m = re.search(r'resource_metadata="([^"]+)"', www_auth)
            if m:
                pr_candidates.append(m.group(1))
        except Exception as exc:
            logger.debug("WWW-Authenticate probe skipped for %s: %s", server_url, exc)

        # 1-b. RFC 9728 パス付き -> ルート候補
        clean_path = parsed.path.rstrip("/")
        if clean_path:
            pr_candidates.append(f"{origin}/.well-known/oauth-protected-resource{clean_path}")
        pr_candidates.append(f"{origin}/.well-known/oauth-protected-resource")

        auth_server_base = origin
        pr_scopes: list[str] = []
        seen_pr: set[str] = set()
        for pr_url in pr_candidates:
            if pr_url in seen_pr:
                continue
            seen_pr.add(pr_url)
            try:
                validate_mcp_url(pr_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
                pr_resp = await client.get(pr_url, headers={"Accept": "application/json", "User-Agent": "portico-mcp-gateway/1.0"})
                if pr_resp.status_code == 200:
                    pr_data = pr_resp.json()
                    servers = pr_data.get("authorization_servers")
                    if isinstance(servers, list) and servers:
                        auth_server_base = str(servers[0]).rstrip("/")
                    if isinstance(pr_data.get("scopes_supported"), list):
                        pr_scopes = pr_data["scopes_supported"]
                    break
            except Exception as exc:
                logger.debug("Protected resource metadata lookup failed for %s: %s", pr_url, exc)

        # 2. RFC 8414 Authorization Server Metadata (パス付き Issuer 対応)
        as_parsed = urlparse(auth_server_base)
        as_origin = f"{as_parsed.scheme}://{as_parsed.netloc}"
        as_path = as_parsed.path.rstrip("/")

        as_candidates: list[str] = []
        if as_path:
            as_candidates.append(f"{as_origin}/.well-known/oauth-authorization-server{as_path}")
            as_candidates.append(f"{as_origin}/.well-known/openid-configuration{as_path}")
            as_candidates.append(f"{auth_server_base}/.well-known/openid-configuration")
            as_candidates.append(f"{auth_server_base}/.well-known/oauth-authorization-server")
        else:
            as_candidates.append(f"{as_origin}/.well-known/oauth-authorization-server")
            as_candidates.append(f"{as_origin}/.well-known/openid-configuration")

        as_data: dict[str, Any] | None = None
        last_err = ""
        for as_url in as_candidates:
            try:
                validate_mcp_url(as_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)
                as_resp = await client.get(as_url, headers={"Accept": "application/json", "User-Agent": "portico-mcp-gateway/1.0"})
                if as_resp.status_code == 200:
                    candidate_json = as_resp.json()
                    if isinstance(candidate_json, dict) and candidate_json.get("authorization_endpoint") and candidate_json.get("token_endpoint"):
                        as_data = candidate_json
                        break
                last_err = f"{as_url} returned HTTP {as_resp.status_code}"
            except Exception as exc:
                last_err = f"{as_url}: {exc}"

        if as_data is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"OAuth discovery failed: {last_err}",
            )

    auth_endpoint = as_data.get("authorization_endpoint")
    token_endpoint = as_data.get("token_endpoint")
    reg_endpoint = as_data.get("registration_endpoint")

    for ep in (auth_endpoint, token_endpoint, reg_endpoint):
        if ep:
            try:
                validate_mcp_url(str(ep), allow_local=ALLOW_LOCAL_MCP_SERVERS)
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Discovered OAuth endpoint blocked by SSRF validation: {exc}",
                ) from exc

    return {
        "authorization_endpoint": str(auth_endpoint),
        "token_endpoint": str(token_endpoint),
        "registration_endpoint": str(reg_endpoint) if reg_endpoint else None,
        "scopes_supported": as_data.get("scopes_supported") or pr_scopes,
    }


async def _register_dcr_client(registration_endpoint: str, redirect_uri: str) -> tuple[str, str | None]:
    """RFC 7591 Dynamic Client Registration を実行し (client_id, client_secret) を取得する。"""
    validate_mcp_url(registration_endpoint, allow_local=ALLOW_LOCAL_MCP_SERVERS)
    payload = {
        "client_name": "Portico MCP Gateway",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(registration_endpoint, json=payload)
        if resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"OAuth Dynamic Client Registration failed: HTTP {resp.status_code}",
            )
        data = resp.json()
        client_id = data.get("client_id")
        if not client_id:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="OAuth Dynamic Client Registration response missing client_id",
            )
        return str(client_id), data.get("client_secret")


async def start_oauth_authorize(
    tenant_id: str,
    user_id: str,
    server_id: str,
    redirect_uri: str,
    requested_scopes: list[str] | None = None,
) -> dict[str, Any]:
    """
    パターン B-1: OAuth 認可 URL を生成し、state + PKCE + コンテキストをキャッシュに保存する。
    """
    _validate_redirect_uri(redirect_uri)
    repo = get_server_repository()
    server = await repo.get_server(tenant_id, server_id)
    if not server:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    if server.get("auth_type") != "oauth2":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Server '{server.get('name')}' is not configured with auth_type='oauth2'",
        )

    auth_cfg = decrypt_auth_config(server.get("encrypted_auth_config"), tenant_id=tenant_id)
    authorize_url = auth_cfg.get("oauth_authorize_url")
    token_url = auth_cfg.get("oauth_token_url")
    client_id = auth_cfg.get("oauth_client_id")
    client_secret = auth_cfg.get("oauth_client_secret")
    default_scopes = auth_cfg.get("oauth_scopes") or []

    # 従来型設定が不足しており Discovery が有効 (またはエンドポイント未指定) な場合は .well-known 自動検出
    if (not authorize_url or not token_url) and (server.get("oauth_discovery") or not authorize_url):
        meta = await discover_oauth_metadata(server["url"])
        authorize_url = authorize_url or meta["authorization_endpoint"]
        token_url = token_url or meta["token_endpoint"]
        if not client_id and meta.get("registration_endpoint"):
            client_id, dcr_secret = await _register_dcr_client(meta["registration_endpoint"], redirect_uri)
            client_secret = client_secret or dcr_secret
            # 解決結果をサーバー設定へ永続化
            auth_cfg.update(
                {
                    "oauth_authorize_url": authorize_url,
                    "oauth_token_url": token_url,
                    "oauth_client_id": client_id,
                    "oauth_client_secret": client_secret,
                }
            )
            enc = encrypt_auth_config(auth_cfg, tenant_id=tenant_id)
            await repo.update_server(
                tenant_id,
                server_id,
                {"encrypted_auth_config": enc, "updated_at": datetime.now(UTC).isoformat()},
            )

    if not authorize_url or not token_url or not client_id:
        if authorize_url and token_url and not client_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OAuth discovery resolved endpoints, but this provider does not support Dynamic Client Registration (DCR). Please configure oauth_client_id (and oauth_client_secret) on the MCP server.",
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth configuration incomplete: authorize_url, token_url, and client_id are required",
        )

    scopes = requested_scopes if requested_scopes else default_scopes
    state = secrets.token_urlsafe(32)
    code_verifier, code_challenge = generate_pkce_pair()

    state_payload = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "server_id": server_id,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "token_url": token_url,
        "client_id": client_id,
        "client_secret": client_secret,
    }
    cache = get_cache_service()
    await cache.set(f"oauth_state:{state}", state_payload, ttl=OAUTH_STATE_TTL_SECONDS)

    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if scopes:
        params["scope"] = " ".join(scopes)

    sep = "&" if "?" in authorize_url else "?"
    full_authorize_url = f"{authorize_url}{sep}{urlencode(params)}"
    return {
        "authorize_url": full_authorize_url,
        "state": state,
        "expires_in": OAUTH_STATE_TTL_SECONDS,
    }


async def exchange_oauth_code(
    tenant_id: str,
    user_id: str,
    server_id: str,
    code: str,
    state: str,
    redirect_uri: str | None = None,
) -> dict[str, Any]:
    """
    パターン B-1: 親サービスから転送された code + state を検証し、トークン交換して user_credentials へ保存する。
    """
    cache = get_cache_service()
    cache_key = f"oauth_state:{state}"
    stored = await cache.get(cache_key)
    # ワンタイム消費 (リプレイ防止)
    await cache.delete(cache_key)

    if not stored or not isinstance(stored, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired OAuth state",
        )

    # コンテキスト一致検証 (CSRF / アカウント混線防止 - Fail-Fast)
    if (
        stored.get("tenant_id") != tenant_id
        or stored.get("user_id") != user_id
        or stored.get("server_id") != server_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="OAuth state binding mismatch: tenant, user, or server does not match",
        )

    expected_redirect = stored.get("redirect_uri")
    if redirect_uri:
        _validate_redirect_uri(redirect_uri)
    if redirect_uri and expected_redirect and redirect_uri != expected_redirect:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="OAuth redirect_uri mismatch",
        )

    token_url = stored["token_url"]
    validate_mcp_url(token_url, allow_local=ALLOW_LOCAL_MCP_SERVERS)

    token_payload: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": expected_redirect or redirect_uri or "",
        "client_id": stored["client_id"],
        "code_verifier": stored["code_verifier"],
    }
    if stored.get("client_secret"):
        token_payload["client_secret"] = stored["client_secret"]

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            token_url,
            data=token_payload,
            headers={"Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"OAuth token exchange failed: HTTP {resp.status_code}",
            )
        token_data = resp.json()

    access_token = token_data.get("access_token")
    if not access_token:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="OAuth token exchange response missing access_token",
        )

    refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")
    now = datetime.now(UTC)
    expires_at: str | None = None
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        expires_at = (now + timedelta(seconds=int(expires_in))).isoformat()

    headers = build_auth_headers(auth_type="oauth2", auth_token=access_token)
    user_auth_cfg: dict[str, Any] = {
        "auth_type": "oauth2",
        "headers": headers,
        "access_token": access_token,
        "oauth_refresh_token": refresh_token,
        "oauth_token_url": token_url,
        "oauth_client_id": stored["client_id"],
        "oauth_client_secret": stored.get("client_secret"),
        "expires_at": expires_at,
    }

    encrypted = encrypt_auth_config(user_auth_cfg, tenant_id=tenant_id, user_id=user_id)
    repo = get_server_repository()
    await repo.upsert_user_credential(
        tenant_id=tenant_id,
        user_id=user_id,
        server_id=server_id,
        credential_data={
            "auth_type": "oauth2",
            "encrypted_auth_config": encrypted,
            "expires_at": expires_at,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        },
    )

    # ユーザー別ツールキャッシュ・資格情報キャッシュを無効化
    await cache.delete(f"tools:{tenant_id}:{user_id}")
    await cache.delete(f"user_creds:{tenant_id}:{user_id}")
    await cache.delete(f"tools:{tenant_id}")

    return {
        "status": "connected",
        "server_id": server_id,
        "user_id": user_id,
        "expires_at": expires_at,
    }
