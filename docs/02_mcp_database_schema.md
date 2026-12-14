# Portico — Multi-Cloud Zero-Ops Storage & Two-Tier Cache Specification

**English** | [日本語](ja/02_mcp_database_schema.md)

This document defines Portico's unified data model across its four cloud-agnostic zero-ops master storage backends (**SQLite**, **AWS DynamoDB**, **GCP Cloud Firestore**, and **Azure Cosmos DB**), its two-tier caching architecture (**L1 In-Memory + L2 Valkey/Redis**), and its cryptographic tenant/user isolation model.

---

## Table of Contents

- [1. Persistence & Caching Design Principles](#1-persistence--caching-design-principles)
- [2. Two-Tier Cache (L1/L2) Architecture](#2-two-tier-cache-l1l2-architecture)
- [3. Master Storage Data Models](#3-master-storage-data-models)
  - [3.1. SQLite (Local / CI / Single Container)](#31-sqlite-local--ci--single-container)
  - [3.2. AWS DynamoDB (Single-Table Design)](#32-aws-dynamodb-single-table-design)
  - [3.3. GCP Cloud Firestore](#33-gcp-cloud-firestore)
  - [3.4. Azure Cosmos DB](#34-azure-cosmos-db)
- [4. Encryption & Tenant/User Isolation](#4-encryption--tenantuser-isolation)

---

## 1. Persistence & Caching Design Principles

Portico is designed as a cloud-agnostic microservice with **no dependency on a dedicated RDBMS (such as PostgreSQL)**. Instead, it abstracts persistence behind `BaseServerRepository` (`src/portico/storage/base.py`) with four zero-ops backends:

- **Serverless & Zero-Ops**: Supports managed serverless NoSQL stores on AWS (DynamoDB), GCP (Firestore), and Azure (Cosmos DB) without connection-pool exhaustion or database instance management.
- **Zero-Dependency Local & Single-Container Mode**: Ships with async SQLite (`aiosqlite`, file-backed or `:memory:`) for instant local development, testing, and lightweight self-hosting.
- **Sub-Millisecond Hot Path via Two-Tier Caching**: Combines a process-local L1 `TTLCache` with a shared L2 Valkey/Redis cache to minimize storage reads during high-frequency tool discovery and execution.

---

## 2. Two-Tier Cache (L1/L2) Architecture

```mermaid
flowchart TD
    Req["Tool Execution / Catalog Lookup Request"]

    subgraph App["Portico App Process"]
        L1["L1: Process-Local In-Memory TTLCache<br/>(CACHE_L1_TTL_SECONDS, default 30s)"]
    end

    subgraph Distributed["Shared Infrastructure"]
        L2["L2: Valkey / Redis Distributed Cache<br/>(CACHE_L2_TTL_SECONDS, default 300s)"]
        L3["L3: Zero-Ops Master Store<br/>(SQLite / DynamoDB / Firestore / Cosmos DB)"]
    end

    Req --> L1
    L1 -- "L1 Cache Miss" --> L2
    L2 -- "L2 Cache Miss" --> L3

    L3 -.->|"Populate"| L2
    L2 -.->|"Populate"| L1
```

- **Read Flow**: Checks L1 (`MemoryCache`) → on miss, checks L2 (`ValkeyCache`) and backfills L1 → on miss, queries the master store (L3) and populates both L2 and L1.
- **Write / Invalidation Flow**: Mutations write to the master store and immediately invalidate the scoped keys in both L2 and L1.
- **Cache Keys**:
  - `servers:{tenant_id}` — Registered server metadata per tenant.
  - `tools:{tenant_id}` — Aggregated tool catalog (tenant-scoped).
  - `tools:{tenant_id}:{user_id}` — Aggregated tool catalog isolated per end user.
  - `oauth_state:{state}` — One-time OAuth B-1 state & PKCE payload (TTL `600s`).

---

## 3. Master Storage Data Models

All four backends store both **external MCP server definitions** and **per-user credentials** (`user_credentials`), with cascading deletion of user credentials whenever a server is deleted.

### 3.1. SQLite (Local / CI / Single Container)

Implemented in `src/portico/storage/sqlite.py`:

```sql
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

CREATE UNIQUE INDEX IF NOT EXISTS uq_portico_custom_servers_tenant_url
ON portico_custom_servers (tenant_id, url);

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

CREATE INDEX IF NOT EXISTS idx_portico_user_credentials_server
ON portico_user_credentials (tenant_id, server_id);
```

### 3.2. AWS DynamoDB (Single-Table Design)

Implemented in `src/portico/storage/dynamodb.py` (auto-created with `PAY_PER_REQUEST` billing if missing):

| Entity | Partition Key (`PK`) | Sort Key (`SK`) | Key Attributes |
| :--- | :--- | :--- | :--- |
| **External Server** | `TENANT#<tenant_id>` | `SERVER#<server_id>` | `id`, `tenant_id`, `name`, `url`, `status`, `auth_type`, `credential_scope`, `encrypted_auth_config`, `scopes`, `tool_scopes`, `oauth_discovery`, `timeout_seconds`, `expires_at`, `created_at`, `updated_at` |
| **User Credential** | `TENANT#<tenant_id>#USER#<user_id>` | `CRED#<server_id>` | `entity_type="user_credential"`, `tenant_id`, `user_id`, `server_id`, `auth_type`, `encrypted_auth_config`, `expires_at`, `created_at`, `updated_at` |

### 3.3. GCP Cloud Firestore

Implemented in `src/portico/storage/firestore.py`:

- **Servers Collection**: `{FIRESTORE_COLLECTION}` (default `portico_servers`), document ID `{tenant_id}_{server_id}`.
- **User Credentials Collection**: `{FIRESTORE_COLLECTION}_user_credentials`, document ID `{tenant_id}__{user_id}__{server_id}`.

### 3.4. Azure Cosmos DB

Implemented in `src/portico/storage/cosmos.py`:

- **Database**: `COSMOSDB_DATABASE` (default `portico_db`).
- **Container**: `COSMOSDB_CONTAINER` (default `portico_servers`, partition key `/tenant_id`).
- **Servers**: Document ID `{tenant_id}_{server_id}`.
- **User Credentials**: Document ID `cred:{user_id}:{server_id}` with `doc_type = "user_credential"` inside the same `/tenant_id` partition.

---

## 4. Encryption & Tenant/User Isolation

### 4.1. Partition-Level Tenant Isolation

Every repository query requires an explicit `tenant_id` (and `user_id` for user credentials) resolved from the verified request context:

- On DynamoDB, reads and queries are strictly bound to `PK = TENANT#<tenant_id>` or `PK = TENANT#<tenant_id>#USER#<user_id>`.
- On Cosmos DB, every read, query, upsert, and delete passes `partition_key=tenant_id`.
- On SQLite and Firestore, composite primary keys and `WHERE` predicates enforce tenant and user boundaries on every operation.

### 4.2. Cross-Tenant Isolation Verification

Automated contract tests (`tests/test_contract.py`, `tests/test_storage_and_cache.py`, `tests/test_user_auth_and_oauth.py`) continuously verify:
- Reading or updating Tenant B's server from Tenant A returns `404 Not Found`.
- Deleting Tenant B's server from Tenant A has no effect and returns `404 Not Found`.
- `GET /v1/servers` returns exclusively the caller's tenant records.
- Decrypting User A's credentials under User B's or Tenant B's context fails cryptographically.

### 4.3. Envelope Encryption (AES-256-GCM / AWS KMS)

Implemented in `src/portico/services/crypto.py`:

- **Ciphertext Formats**:
  - AWS KMS: `enc:v2:kms:<b64url_key_id>:v1:<b64_enc_dek>:<b64_nonce>:<b64_ciphertext>`
  - Local Envelope: `enc:v2:local:<b64url_key_id>:v1:<b64_enc_dek>:<b64_nonce>:<b64_ciphertext>`
  - Legacy v1 (read-only compatibility for tenant credentials only; never accepted for user credentials): `enc:v1:<b64_nonce>:<b64_ciphertext>`
- **Cryptographic Context Binding**:
  - Tenant credentials bind `{"tenant_id": "<tenant_id>", "purpose": "mcp_auth"}`.
  - Per-user credentials bind `{"tenant_id": "<tenant_id>", "user_id": "<user_id>", "purpose": "mcp_user_auth"}` with zero fallback.
- **Key Rotation**: `reencrypt_auth_config()` decrypts existing records and re-encrypts them under a new key ID or provider.
