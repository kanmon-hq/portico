"""
Google Cloud Firestore ストレージリポジトリ実装
"""

from __future__ import annotations

import logging
from typing import Any

from portico.core.config import FIRESTORE_COLLECTION, FIRESTORE_DATABASE_ID, FIRESTORE_PROJECT_ID
from portico.storage.base import BaseServerRepository

logger = logging.getLogger(__name__)


class FirestoreServerRepository(BaseServerRepository):
    """GCP Cloud Firestore をバックエンドとするサーバーリポジトリ"""

    def __init__(
        self,
        collection_name: str = FIRESTORE_COLLECTION,
        project_id: str | None = FIRESTORE_PROJECT_ID,
        database_id: str = FIRESTORE_DATABASE_ID,
    ):
        self.collection_name = collection_name
        self.project_id = project_id
        self.database_id = database_id or "(default)"
        self._client = None

    def _get_client(self):
        if self._client is None:
            try:
                from google.cloud import firestore

                if self.database_id and self.database_id != "(default)":
                    self._client = firestore.AsyncClient(project=self.project_id, database=self.database_id)
                else:
                    self._client = firestore.AsyncClient(project=self.project_id)
            except ImportError as exc:
                raise RuntimeError("google-cloud-firestore is required to use Firestore storage backend. Install via: pip install 'portico[firestore]' (or uv add 'portico[firestore]')") from exc
        return self._client

    async def init_storage(self) -> None:
        logger.info("🔥 Firestore Storage initialized on collection '%s'", self.collection_name)

    async def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def _doc_to_dict(self, doc_data: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": doc_data.get("id"),
            "tenant_id": doc_data.get("tenant_id"),
            "name": doc_data.get("name"),
            "url": doc_data.get("url"),
            "status": doc_data.get("status", "active"),
            "auth_type": doc_data.get("auth_type", "none"),
            "encrypted_auth_config": doc_data.get("encrypted_auth_config"),
            "scopes": list(doc_data.get("scopes", [])),
            "credential_scope": doc_data.get("credential_scope", "tenant"),
            "tool_scopes": dict(doc_data.get("tool_scopes", {})),
            "oauth_discovery": bool(doc_data.get("oauth_discovery", False)),
            "timeout_seconds": doc_data.get("timeout_seconds"),
            "expires_at": doc_data.get("expires_at"),
            "created_at": str(doc_data.get("created_at")),
            "updated_at": str(doc_data.get("updated_at")),
        }

    async def list_servers(self, tenant_id: str) -> list[dict[str, Any]]:
        client = self._get_client()
        query = client.collection(self.collection_name).where("tenant_id", "==", tenant_id)
        docs = [d async for d in query.stream()]
        results: list[dict[str, Any]] = []
        for d in docs:
            data = d.to_dict()
            if data is not None:
                results.append(self._doc_to_dict(data))
        return results

    async def list_all_servers(self) -> list[dict[str, Any]]:
        client = self._get_client()
        docs = [d async for d in client.collection(self.collection_name).stream()]
        results: list[dict[str, Any]] = []
        for d in docs:
            data = d.to_dict()
            if data is not None:
                results.append(self._doc_to_dict(data))
        results.sort(key=lambda s: (str(s.get("tenant_id") or ""), str(s.get("created_at") or "")))
        return results

    async def get_server(self, tenant_id: str, server_id: str) -> dict[str, Any] | None:
        client = self._get_client()
        doc_id = f"{tenant_id}_{server_id}"
        doc_ref = client.collection(self.collection_name).document(doc_id)
        doc = await doc_ref.get()
        if doc.exists:
            data = doc.to_dict()
            if data is not None and data.get("tenant_id") == tenant_id:
                return self._doc_to_dict(data)
        return None

    async def create_server(self, tenant_id: str, server_data: dict[str, Any]) -> dict[str, Any]:
        client = self._get_client()
        server_id = server_data["id"]
        doc_id = f"{tenant_id}_{server_id}"
        doc_ref = client.collection(self.collection_name).document(doc_id)

        data = dict(server_data)
        data["tenant_id"] = tenant_id
        await doc_ref.set(data)
        return data

    async def update_server(self, tenant_id: str, server_id: str, update_data: dict[str, Any]) -> dict[str, Any] | None:
        client = self._get_client()
        doc_id = f"{tenant_id}_{server_id}"
        doc_ref = client.collection(self.collection_name).document(doc_id)
        doc = await doc_ref.get()
        if not doc.exists:
            return None
        await doc_ref.update(update_data)
        return await self.get_server(tenant_id, server_id)

    async def delete_server(self, tenant_id: str, server_id: str) -> bool:
        await self.delete_user_credentials_for_server(tenant_id, server_id)
        client = self._get_client()
        doc_id = f"{tenant_id}_{server_id}"
        doc_ref = client.collection(self.collection_name).document(doc_id)
        await doc_ref.delete()
        return True

    @property
    def _user_creds_collection(self) -> str:
        return f"{self.collection_name}_user_credentials"

    async def get_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> dict[str, Any] | None:
        client = self._get_client()
        doc_id = f"{tenant_id}__{user_id}__{server_id}"
        doc = await client.collection(self._user_creds_collection).document(doc_id).get()
        if doc.exists:
            data = doc.to_dict()
            if data is not None and data.get("tenant_id") == tenant_id and data.get("user_id") == user_id:
                return data
        return None

    async def list_user_credentials(self, tenant_id: str, user_id: str) -> list[dict[str, Any]]:
        client = self._get_client()
        query = client.collection(self._user_creds_collection).where("tenant_id", "==", tenant_id).where("user_id", "==", user_id)
        results: list[dict[str, Any]] = []
        async for d in query.stream():
            data = d.to_dict()
            if data is not None:
                results.append(data)
        return results

    async def upsert_user_credential(
        self,
        tenant_id: str,
        user_id: str,
        server_id: str,
        credential_data: dict[str, Any],
    ) -> dict[str, Any]:
        client = self._get_client()
        doc_id = f"{tenant_id}__{user_id}__{server_id}"
        existing = await self.get_user_credential(tenant_id, user_id, server_id)
        data = dict(credential_data)
        data["tenant_id"] = tenant_id
        data["user_id"] = user_id
        data["server_id"] = server_id
        if existing and "created_at" in existing:
            data["created_at"] = existing["created_at"]
        await client.collection(self._user_creds_collection).document(doc_id).set(data)
        return data

    async def delete_user_credential(self, tenant_id: str, user_id: str, server_id: str) -> bool:
        client = self._get_client()
        doc_id = f"{tenant_id}__{user_id}__{server_id}"
        await client.collection(self._user_creds_collection).document(doc_id).delete()
        return True

    async def delete_user_credentials_for_server(self, tenant_id: str, server_id: str) -> int:
        client = self._get_client()
        query = client.collection(self._user_creds_collection).where("tenant_id", "==", tenant_id).where("server_id", "==", server_id)
        docs = [d async for d in query.stream()]
        for d in docs:
            await d.reference.delete()
        return len(docs)

    async def delete_user_credentials_for_user(self, tenant_id: str, user_id: str) -> int:
        client = self._get_client()
        query = client.collection(self._user_creds_collection).where("tenant_id", "==", tenant_id).where("user_id", "==", user_id)
        docs = [d async for d in query.stream()]
        for d in docs:
            await d.reference.delete()
        return len(docs)
