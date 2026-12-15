"""
Azure Cosmos DB ストレージリポジトリ実装 (SQL API)
"""

from __future__ import annotations

import logging
from typing import Any

from portico.core.config import (
    COSMOSDB_CONNECTION_STRING,
    COSMOSDB_CONTAINER,
    COSMOSDB_DATABASE,
    COSMOSDB_ENDPOINT,
    COSMOSDB_KEY,
)
from portico.storage.base import BaseServerRepository

logger = logging.getLogger(__name__)


class CosmosDBServerRepository(BaseServerRepository):
    """Azure Cosmos DB をバックエンドとするサーバーリポジトリ"""

    def __init__(
        self,
        endpoint: str | None = COSMOSDB_ENDPOINT,
        key: str | None = COSMOSDB_KEY,
        database_name: str = COSMOSDB_DATABASE,
        container_name: str = COSMOSDB_CONTAINER,
        connection_string: str | None = COSMOSDB_CONNECTION_STRING,
    ):
        self.endpoint = endpoint
        self.key = key
        self.connection_string = connection_string
        self.database_name = database_name
        self.container_name = container_name
        self._container = None

    def _get_container(self) -> Any:
        if self._container is None:
            try:
                from azure.cosmos.aio import CosmosClient
            except ImportError as exc:
                raise RuntimeError("azure-cosmos is required to use Cosmos DB storage backend. Install via: pip install 'portico[cosmos]' (or uv add 'portico[cosmos]')") from exc
            if self.connection_string:
                client = CosmosClient.from_connection_string(self.connection_string)
            elif self.endpoint and self.key:
                client = CosmosClient(self.endpoint, credential=self.key)
            else:
                raise RuntimeError("COSMOSDB_CONNECTION_STRING or both COSMOSDB_ENDPOINT and COSMOSDB_KEY must be configured to use Cosmos DB storage backend.")
            database = client.get_database_client(self.database_name)
            self._container = database.get_container_client(self.container_name)
        return self._container

    async def init_storage(self) -> None:
        logger.info("🪐 Cosmos DB Storage initialized on container '%s'", self.container_name)

    async def close(self) -> None:
        self._container = None

    def _item_to_dict(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": item.get("server_id") or item.get("id"),
            "tenant_id": item.get("tenant_id"),
            "name": item.get("name"),
            "url": item.get("url"),
            "status": item.get("status", "active"),
            "auth_type": item.get("auth_type", "none"),
            "encrypted_auth_config": item.get("encrypted_auth_config"),
            "scopes": list(item.get("scopes", [])),
            "credential_scope": item.get("credential_scope", "tenant"),
            "tool_scopes": dict(item.get("tool_scopes", {})),
            "oauth_discovery": bool(item.get("oauth_discovery", False)),
            "timeout_seconds": item.get("timeout_seconds"),
            "expires_at": item.get("expires_at"),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
        }

    async def list_servers(self, tenant_id: str) -> list[dict[str, Any]]:
        container = self._get_container()
        query = "SELECT * FROM c WHERE c.tenant_id = @tenant_id AND (NOT IS_DEFINED(c.doc_type) OR c.doc_type = 'server')"
        parameters: list[dict[str, object]] = [{"name": "@tenant_id", "value": tenant_id}]
        items = [item async for item in container.query_items(query=query, parameters=parameters, partition_key=tenant_id)]
        return [self._item_to_dict(it) for it in items]

    async def list_all_servers(self) -> list[dict[str, Any]]:
        container = self._get_container()
        query = "SELECT * FROM c WHERE NOT IS_DEFINED(c.doc_type) OR c.doc_type = 'server'"
        items = [item async for item in container.query_items(query=query)]
        servers = [self._item_to_dict(it) for it in items]
        servers.sort(key=lambda s: (str(s.get("tenant_id") or ""), str(s.get("created_at") or "")))
        return servers

    async def get_server(self, tenant_id: str, server_id: str) -> dict[str, Any] | None:
        container = self._get_container()
        doc_id = f"{tenant_id}_{server_id}"
        try:
            item = await container.read_item(item=doc_id, partition_key=tenant_id)
            return self._item_to_dict(item)
        except Exception:
            return None

    async def create_server(self, tenant_id: str, server_data: dict[str, Any]) -> dict[str, Any]:
        container = self._get_container()
        server_id = server_data["id"]
        doc_id = f"{tenant_id}_{server_id}"

        item = dict(server_data)
        item["id"] = doc_id
        item["server_id"] = server_id
        item["tenant_id"] = tenant_id

        created = await container.upsert_item(item)
        return self._item_to_dict(created)

    async def update_server(self, tenant_id: str, server_id: str, update_data: dict[str, Any]) -> dict[str, Any] | None:
        curr = await self.get_server(tenant_id, server_id)
        if not curr:
            return None
        curr.update(update_data)
        return await self.create_server(tenant_id, curr)

    async def delete_server(self, tenant_id: str, server_id: str) -> bool:
        await self.delete_user_credentials_for_server(tenant_id, server_id)
        container = self._get_container()
        doc_id = f"{tenant_id}_{server_id}"
        try:
            await container.delete_item(item=doc_id, partition_key=tenant_id)
            return True
        except Exception:
            return False

    async def get_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> dict[str, Any] | None:
        container = self._get_container()
        doc_id = f"cred:{user_id}:{server_id}"
        try:
            return await container.read_item(item=doc_id, partition_key=tenant_id)
        except Exception:
            return None

    async def list_user_credentials(self, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        container = self._get_container()
        query = "SELECT * FROM c WHERE c.tenant_id = @tenant_id AND c.doc_type = 'user_credential' AND c.user_id = @user_id"
        parameters: list[dict[str, object]] = [
            {"name": "@tenant_id", "value": tenant_id},
            {"name": "@user_id", "value": user_id},
        ]
        return [item async for item in container.query_items(query=query, parameters=parameters, partition_key=tenant_id)]

    async def upsert_user_credential(
        self,
        tenant_id: str,
        user_id: str,
        server_id: str,
        credential_data: dict[str, Any],
    ) -> dict[str, Any]:
        container = self._get_container()
        doc_id = f"cred:{user_id}:{server_id}"
        existing = await self.get_user_credential(tenant_id, user_id, server_id)
        item = dict(credential_data)
        item["id"] = doc_id
        item["doc_type"] = "user_credential"
        item["tenant_id"] = tenant_id
        item["user_id"] = user_id
        item["server_id"] = server_id
        if existing and "created_at" in existing:
            item["created_at"] = existing["created_at"]
        return await container.upsert_item(item)

    async def delete_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> bool:
        container = self._get_container()
        doc_id = f"cred:{user_id}:{server_id}"
        try:
            await container.delete_item(item=doc_id, partition_key=tenant_id)
            return True
        except Exception:
            return False

    async def delete_user_credentials_for_server(self, tenant_id: str, server_id: str) -> int:
        container = self._get_container()
        query = "SELECT * FROM c WHERE c.tenant_id = @tenant_id AND c.doc_type = 'user_credential' AND c.server_id = @server_id"
        parameters: list[dict[str, object]] = [
            {"name": "@tenant_id", "value": tenant_id},
            {"name": "@server_id", "value": server_id},
        ]
        items = [item async for item in container.query_items(query=query, parameters=parameters, partition_key=tenant_id)]
        deleted_count = 0
        for it in items:
            if it.get("doc_type") == "user_credential":
                await container.delete_item(item=it["id"], partition_key=tenant_id)
                deleted_count += 1
        return deleted_count

    async def delete_user_credentials_for_user(self, tenant_id: str, user_id: str) -> int:
        items = await self.list_user_credentials(tenant_id, user_id)
        container = self._get_container()
        for it in items:
            await container.delete_item(item=it["id"], partition_key=tenant_id)
        return len(items)
