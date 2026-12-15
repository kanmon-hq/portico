"""
SQLite ストレージリポジトリ実装 (aiosqlite)
P-6: timeout_seconds 対応
P-7: expires_at 対応
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

import aiosqlite

from portico.core.config import SQLITE_PATH
from portico.storage.base import BaseServerRepository

logger = logging.getLogger(__name__)


class SQLiteServerRepository(BaseServerRepository):
    """SQLite をバックエンドとするカスタムサーバーリポジトリ"""

    def __init__(self, db_path: str = SQLITE_PATH):
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def _get_conn(self) -> aiosqlite.Connection:
        if self._db is None:
            self._db = await aiosqlite.connect(self.db_path)
            self._db.row_factory = aiosqlite.Row
            await self._create_tables()
        return self._db

    async def _create_tables(self) -> None:
        if self._db is None:
            return
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS portico_custom_servers (
                id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                auth_type TEXT NOT NULL DEFAULT 'none',
                encrypted_auth_config TEXT,
                scopes TEXT DEFAULT '[]',
                credential_scope TEXT NOT NULL DEFAULT 'tenant',
                tool_scopes TEXT DEFAULT '{}',
                oauth_discovery INTEGER NOT NULL DEFAULT 0,
                timeout_seconds REAL,
                expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, id)
            );
        """)
        await self._db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_portico_custom_servers_tenant_url
            ON portico_custom_servers (tenant_id, url);
        """)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS portico_user_credentials (
                tenant_id TEXT NOT NULL,
                user_id TEXT NOT NULL,
                server_id TEXT NOT NULL,
                auth_type TEXT NOT NULL DEFAULT 'none',
                encrypted_auth_config TEXT NOT NULL,
                expires_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (tenant_id, user_id, server_id)
            );
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_portico_user_credentials_server
            ON portico_user_credentials (tenant_id, server_id);
        """)

        # 既存 DB のためのカラム追加マイグレーション
        for col, col_type in (
            ("timeout_seconds", "REAL"),
            ("expires_at", "TEXT"),
            ("credential_scope", "TEXT NOT NULL DEFAULT 'tenant'"),
            ("tool_scopes", "TEXT DEFAULT '{}'"),
            ("oauth_discovery", "INTEGER NOT NULL DEFAULT 0"),
        ):
            with contextlib.suppress(Exception):
                await self._db.execute(f"ALTER TABLE portico_custom_servers ADD COLUMN {col} {col_type};")

        await self._db.commit()

    async def init_storage(self) -> None:
        await self._get_conn()
        await self._create_tables()
        logger.info("📁 SQLite Storage initialized at '%s'", self.db_path)

    async def close(self) -> None:
        if self._db:
            await self._db.close()
            self._db = None

    def _row_to_dict(self, row: aiosqlite.Row) -> dict[str, Any]:
        d = dict(row)
        scopes_raw = d.get("scopes")
        if isinstance(scopes_raw, str):
            try:
                d["scopes"] = json.loads(scopes_raw)
            except Exception:
                d["scopes"] = [s.strip() for s in scopes_raw.split(",") if s.strip()]
        tool_scopes_raw = d.get("tool_scopes")
        if isinstance(tool_scopes_raw, str):
            try:
                parsed_ts = json.loads(tool_scopes_raw)
                d["tool_scopes"] = parsed_ts if isinstance(parsed_ts, dict) else {}
            except Exception:
                d["tool_scopes"] = {}
        elif tool_scopes_raw is None:
            d["tool_scopes"] = {}
        d["credential_scope"] = d.get("credential_scope") or "tenant"
        d["oauth_discovery"] = bool(d.get("oauth_discovery", 0))
        return d

    async def list_servers(self, tenant_id: str) -> list[dict[str, Any]]:
        conn = await self._get_conn()
        async with conn.execute(
            """
            SELECT id, tenant_id, name, url, status, auth_type, encrypted_auth_config, scopes,
                   credential_scope, tool_scopes, oauth_discovery, timeout_seconds, expires_at, created_at, updated_at
            FROM portico_custom_servers
            WHERE tenant_id = ?
            ORDER BY created_at ASC;
            """,
            (tenant_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_dict(r) for r in rows]

    async def list_all_servers(self) -> list[dict[str, Any]]:
        conn = await self._get_conn()
        async with conn.execute(
            """
            SELECT id, tenant_id, name, url, status, auth_type, encrypted_auth_config, scopes,
                   credential_scope, tool_scopes, oauth_discovery, timeout_seconds, expires_at, created_at, updated_at
            FROM portico_custom_servers
            ORDER BY tenant_id ASC, created_at ASC;
            """
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._row_to_dict(r) for r in rows]

    async def get_server(self, tenant_id: str, server_id: str) -> dict[str, Any] | None:
        conn = await self._get_conn()
        async with conn.execute(
            """
            SELECT id, tenant_id, name, url, status, auth_type, encrypted_auth_config, scopes,
                   credential_scope, tool_scopes, oauth_discovery, timeout_seconds, expires_at, created_at, updated_at
            FROM portico_custom_servers
            WHERE tenant_id = ? AND id = ?;
            """,
            (tenant_id, server_id),
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                return self._row_to_dict(row)
            return None

    async def create_server(self, tenant_id: str, server_data: dict[str, Any]) -> dict[str, Any]:
        conn = await self._get_conn()
        scopes_json = json.dumps(server_data.get("scopes", []))
        tool_scopes_json = json.dumps(server_data.get("tool_scopes", {}))
        await conn.execute(
            """
            INSERT INTO portico_custom_servers (
                id, tenant_id, name, url, status, auth_type, encrypted_auth_config, scopes,
                credential_scope, tool_scopes, oauth_discovery, timeout_seconds, expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                server_data["id"],
                tenant_id,
                server_data["name"],
                server_data["url"],
                server_data.get("status", "active"),
                server_data.get("auth_type", "none"),
                server_data.get("encrypted_auth_config"),
                scopes_json,
                server_data.get("credential_scope", "tenant"),
                tool_scopes_json,
                1 if server_data.get("oauth_discovery") else 0,
                server_data.get("timeout_seconds"),
                server_data.get("expires_at"),
                server_data["created_at"],
                server_data["updated_at"],
            ),
        )
        await conn.commit()
        return await self.get_server(tenant_id, server_data["id"]) or server_data

    async def update_server(self, tenant_id: str, server_id: str, update_data: dict[str, Any]) -> dict[str, Any] | None:
        conn = await self._get_conn()
        fields = []
        values = []
        for k, v in update_data.items():
            if k in ("scopes", "tool_scopes"):
                fields.append(f"{k} = ?")
                values.append(json.dumps(v))
            elif k == "oauth_discovery":
                fields.append("oauth_discovery = ?")
                values.append(1 if v else 0)
            else:
                fields.append(f"{k} = ?")
                values.append(v)

        if not fields:
            return await self.get_server(tenant_id, server_id)

        values.extend([tenant_id, server_id])
        query = f"UPDATE portico_custom_servers SET {', '.join(fields)} WHERE tenant_id = ? AND id = ?;"
        await conn.execute(query, tuple(values))
        await conn.commit()
        return await self.get_server(tenant_id, server_id)

    async def delete_server(self, tenant_id: str, server_id: str) -> bool:
        conn = await self._get_conn()
        await conn.execute(
            "DELETE FROM portico_user_credentials WHERE tenant_id = ? AND server_id = ?;",
            (tenant_id, server_id),
        )
        async with conn.execute(
            "DELETE FROM portico_custom_servers WHERE tenant_id = ? AND id = ?;",
            (tenant_id, server_id),
        ) as cursor:
            await conn.commit()
            return cursor.rowcount > 0

    async def get_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> dict[str, Any] | None:
        conn = await self._get_conn()
        async with conn.execute(
            """
            SELECT tenant_id, user_id, server_id, auth_type, encrypted_auth_config, expires_at, created_at, updated_at
            FROM portico_user_credentials
            WHERE tenant_id = ? AND user_id = ? AND server_id = ?;
            """,
            (tenant_id, user_id, server_id),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_user_credentials(self, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        conn = await self._get_conn()
        async with conn.execute(
            """
            SELECT tenant_id, user_id, server_id, auth_type, encrypted_auth_config, expires_at, created_at, updated_at
            FROM portico_user_credentials
            WHERE tenant_id = ? AND user_id = ?
            ORDER BY updated_at DESC;
            """,
            (tenant_id, user_id),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def upsert_user_credential(
        self,
        tenant_id: str,
        user_id: str,
        server_id: str,
        credential_data: dict[str, Any],
    ) -> dict[str, Any]:
        conn = await self._get_conn()
        existing = await self.get_user_credential(tenant_id, user_id, server_id)
        created_at = existing["created_at"] if existing else credential_data["created_at"]
        await conn.execute(
            """
            INSERT INTO portico_user_credentials (
                tenant_id, user_id, server_id, auth_type, encrypted_auth_config, expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id, user_id, server_id) DO UPDATE SET
                auth_type = excluded.auth_type,
                encrypted_auth_config = excluded.encrypted_auth_config,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at;
            """,
            (
                tenant_id,
                user_id,
                server_id,
                credential_data.get("auth_type", "none"),
                credential_data["encrypted_auth_config"],
                credential_data.get("expires_at"),
                created_at,
                credential_data["updated_at"],
            ),
        )
        await conn.commit()
        return await self.get_user_credential(tenant_id, user_id, server_id) or credential_data

    async def delete_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> bool:
        conn = await self._get_conn()
        async with conn.execute(
            "DELETE FROM portico_user_credentials WHERE tenant_id = ? AND user_id = ? AND server_id = ?;",
            (tenant_id, user_id, server_id),
        ) as cursor:
            await conn.commit()
            return cursor.rowcount > 0

    async def delete_user_credentials_for_server(self, tenant_id: str, server_id: str) -> int:
        conn = await self._get_conn()
        async with conn.execute(
            "DELETE FROM portico_user_credentials WHERE tenant_id = ? AND server_id = ?;",
            (tenant_id, server_id),
        ) as cursor:
            await conn.commit()
            return cursor.rowcount

    async def delete_user_credentials_for_user(self, tenant_id: str, user_id: str) -> int:
        conn = await self._get_conn()
        async with conn.execute(
            "DELETE FROM portico_user_credentials WHERE tenant_id = ? AND user_id = ?;",
            (tenant_id, user_id),
        ) as cursor:
            await conn.commit()
            return cursor.rowcount
