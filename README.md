**English** | [日本語](README.ja.md)

# Portico — Multi-Tenant MCP Gateway with Per-User OAuth

[![Python 3.14+](https://img.shields.io/badge/python-3.14+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.168+-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![FastMCP 4](https://img.shields.io/badge/FastMCP-4.2+-16A34A.svg)](https://github.com/PrefectHQ/fastmcp)
[![CI](https://github.com/kanmon-hq/portico/actions/workflows/test.yml/badge.svg)](https://github.com/kanmon-hq/portico/actions/workflows/test.yml)
[![GHCR](https://img.shields.io/badge/Docker-ghcr.io%2Fkanmon--hq%2Fportico-2496ED.svg?logo=docker&logoColor=white)](https://github.com/kanmon-hq/portico/pkgs/container/portico)
[![License: MPL-2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](LICENSE)

**Portico** is a self-hosted, multi-tenant **Model Context Protocol (MCP) gateway** built with Python (**FastAPI** + **FastMCP 4**) that aggregates multiple external MCP servers behind a single authenticated endpoint (MCP SSE and synchronous REST).
It provides **per-user OAuth 3LO delegation** (OAuth 2.0 + PKCE, MCP OAuth 2.1 Discovery with RFC 9728 / RFC 8414 / RFC 7591 DCR, and personal API key/PAT vaulting), **strict multi-tenant & per-user isolation** via cloud-agnostic partitioned storage (SQLite, AWS DynamoDB, GCP Firestore, Azure Cosmos DB) + AES-256-GCM/KMS envelope encryption + two-tier caching (L1 in-memory + L2 Valkey/Redis), **registration- and runtime-level SSRF protection**, and **Tollgate integration** for API key management and rate limiting.
Portico is designed as a **self-hosted, cloud-agnostic alternative to Amazon Bedrock AgentCore Gateway (+ Identity)** and an **enterprise / B2B SaaS upgrade** from single-user MCP aggregators and local proxies.

---

## Table of Contents

- [Quick Start (< 2 Minutes)](#quick-start--2-minutes)
- [Why Portico / Comparison](#why-portico--comparison)
- [When to Use Portico](#when-to-use-portico)
- [Security & Architecture](#security--architecture)
- [API & MCP Endpoint Reference](#api--mcp-endpoint-reference)
- [Configuration & Environment Variables](#configuration--environment-variables)
- [Performance & Benchmarks](#performance--benchmarks)
- [Development & Testing](#development--testing)
- [Documentation & AI Agent Resources](#documentation--ai-agent-resources)
- [License](#license)

---

## Quick Start (< 2 Minutes)

### Option A: Docker Compose (Portico + DynamoDB Local + Valkey)

```bash
git clone https://github.com/kanmon-hq/portico.git
cd portico
cp .env.example .env

# Start Portico (:8001), Valkey (:6379), and DynamoDB Local (:8000)
docker compose up -d --build

# Optional: include DynamoDB Admin (:8002) and Prometheus (:9090) + Grafana (:3000)
# docker compose --profile database --profile monitor up -d

# Verify liveness and storage readiness
curl -i http://localhost:8001/livez
curl -i http://localhost:8001/readyz
```

### Option B: Standalone Container (Zero-Dependency SQLite)

```bash
docker run -d --name portico \
  -p 8001:8001 \
  -e STORAGE_BACKEND=sqlite \
  -e SQLITE_PATH=/tmp/portico.db \
  -e CACHE_LAYER=memory \
  -e INSECURE_NO_GATEWAY_AUTH=true \
  -e ROOT_PATH="" \
  ghcr.io/kanmon-hq/portico:latest

curl -i http://localhost:8001/readyz
```

> [!WARNING]
> `INSECURE_NO_GATEWAY_AUTH=true` is strictly for local development. In production, set `ENVIRONMENT=production`, `INSECURE_NO_GATEWAY_AUTH=false`, a 32+ character `GATEWAY_SHARED_SECRET`, and either `KMS_KEY_ID` or `SECRET_ENCRYPTION_KEY`.

### Option C: Local Development with `uv` (Python 3.14+)

```bash
uv sync
# Optional cloud storage extras: uv add "portico[dynamodb]" | "portico[firestore]" | "portico[cosmos]" | "portico[all]"
uv run uvicorn portico.main:app --host 0.0.0.0 --port 8001 --reload
```

---

### Register an External MCP Server

Register a tenant's external MCP server (with SSRF validation and an automatic `tools/list` connectivity probe). Set `credential_scope: "user"` to require per-user OAuth 3LO or PAT credentials with zero fallback to shared tenant tokens:

```bash
curl -X POST http://localhost:8001/v1/servers \
  -H "X-Gateway-Secret: your_gateway_shared_secret_32_chars_min" \
  -H "X-Tenant-ID: tenant_acme" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Google Drive MCP",
    "url": "https://mcp-drive.example.com/mcp",
    "auth_type": "oauth2",
    "credential_scope": "user",
    "oauth_discovery": true,
    "scopes": ["drive:read"],
    "tool_scopes": {
      "delete_file": ["drive:admin"]
    },
    "timeout_seconds": 15.0
  }'
```

### Connect from MCP Clients

Portico exposes aggregated tools (namespaced as `{server_slug}__{tool_name}`) over **MCP SSE** (`/v1/sse`) and **synchronous REST** (`/v1/tools/{tool_name}/call`).

#### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "portico": {
      "url": "http://localhost:8001/v1/sse",
      "headers": {
        "X-Gateway-Secret": "your_gateway_shared_secret_32_chars_min",
        "X-Tenant-ID": "tenant_acme",
        "X-User-ID": "user_alice",
        "X-Scopes": "drive:read"
      }
    }
  }
}
```

#### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "portico": {
      "url": "http://localhost:8001/v1/sse",
      "headers": {
        "X-Gateway-Secret": "your_gateway_shared_secret_32_chars_min",
        "X-Tenant-ID": "tenant_acme",
        "X-User-ID": "user_alice",
        "X-Scopes": "drive:read"
      }
    }
  }
}
```

#### Python MCP SDK / LangGraph (`sse_client`)

```python
from mcp.client.session import ClientSession
from mcp.client.sse import sse_client

headers = {
    "X-Gateway-Secret": "your_gateway_shared_secret_32_chars_min",
    "X-Tenant-ID": "tenant_acme",
    "X-User-ID": "user_alice",
    "X-Scopes": "drive:read",
}

async with sse_client("http://localhost:8001/v1/sse", headers=headers) as (read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        print([t.name for t in tools.tools])
```

#### Synchronous REST Tool Call (No SSE Session Required)

```bash
curl -X POST http://localhost:8001/v1/tools/google_drive_mcp__list_files/call \
  -H "X-Gateway-Secret: your_gateway_shared_secret_32_chars_min" \
  -H "X-Tenant-ID: tenant_acme" \
  -H "X-User-ID: user_alice" \
  -H "X-Scopes: drive:read" \
  -H "X-Request-ID: req-01JXYZ" \
  -H "Idempotency-Key: idem-01JXYZ" \
  -H "Content-Type: application/json" \
  -d '{"parameters": {"folder_id": "root"}}'
```

---

## Why Portico / Comparison

| Capability | **Portico** | **AWS Bedrock AgentCore Gateway + Identity** | **Basic MCP Aggregators / Proxies** |
| :--- | :--- | :--- | :--- |
| **Self-Hosted & Cloud-Agnostic** | **Yes** — Run anywhere (Docker, ECS, Kubernetes, bare metal; AWS / GCP / Azure / on-prem) | No — Managed AWS-only service (AWS lock-in) | Yes — Typically local or single-node |
| **Multi-Tenancy Isolation** | **Strict** — Partitioned storage (`tenant_id`), `(tenant_id, user_id)` envelope encryption AAD/KMS context, isolated cache keys, Fail-Fast `403` conflict checks | Managed multi-tenant isolation inside AWS IAM/account boundaries | None or flat shared config |
| **Per-User OAuth Delegation (3LO)** | **Yes (Pattern B-1)** — Classic OAuth 2.0 + PKCE, MCP OAuth 2.1 Discovery (RFC 9728 / RFC 8414 / RFC 7591 DCR), PAT/API key vaulting, auto token refresh | Yes — Managed AgentCore Identity (3LO & API keys) | Rarely; usually static shared tokens |
| **SSRF & DNS Rebinding Protection** | **Built-in** — Validates registration, PATCH, runtime discovery/calls, and OAuth discovery/DCR/exchange; unconditional cloud metadata IP block + VPC allowlists | Managed within AWS network boundary | Usually none |
| **Rate Limiting & API Key Separation** | **Clean separation** — Sits behind [Tollgate](https://github.com/kanmon-hq/tollgate) / API gateway via `X-Gateway-Secret` (constant-time + zero-downtime rotation) | AWS API Gateway / IAM / Bedrock quotas | Ad-hoc or none |
| **Storage & Caching** | **Zero-ops multi-cloud** — SQLite, DynamoDB, Firestore, Cosmos DB + L1 In-Memory & L2 Valkey/Redis two-tier cache | AWS-managed proprietary backend | In-memory or local JSON/YAML file |
| **Inbound Interfaces** | **Dual** — MCP SSE (`/v1/sse`) + Synchronous REST (`/v1/tools/{name}/call`, `/v1/tools/execute`) + Admin REST (`/v1/servers`) | MCP Streamable HTTP / AWS SDK | Typically stdio or SSE only |
| **Deployment & License** | Lightweight Python 3.14 container (`ghcr.io/kanmon-hq/portico`, `amd64`/`arm64`) or `uv` wheel; **MPL-2.0** | Proprietary SaaS (usage-based AWS pricing) | Varies (MIT / Apache-2.0) |

---

## When to Use Portico

**Portico is built for B2B SaaS products and internal enterprise AI platforms** where you need to safely expose external MCP tools (such as GitHub, Slack, Google Drive, Notion, or internal corporate MCP servers) to **multiple tenants and end users** while avoiding AWS vendor lock-in and keeping **tenant isolation, per-user OAuth 3LO token custody, SSRF protection, and audit logging** entirely inside your own infrastructure.

Choose Portico when you need:
- **Multi-tenant B2B SaaS AI agents**: Each customer tenant registers its own external MCP servers, and each end user within a tenant authorizes personal OAuth / PAT access without ever sharing tokens across users or tenants.
- **Private-VPC OAuth custody (Pattern B-1)**: You want to keep your MCP gateway and all OAuth client secrets / refresh tokens inside a private VPC, using only a thin callback endpoint on your parent web app.
- **Granular scope enforcement**: Different AI agents or user roles need server-level (`scopes`) and tool-level (`tool_scopes`, e.g., restricting `delete_file` to `drive:admin`) authorization.
- **Cloud-agnostic zero-ops deployment**: You run on AWS (DynamoDB + KMS), GCP (Firestore), Azure (Cosmos DB), or on-prem / Docker (SQLite + Valkey) without maintaining a dedicated RDBMS cluster.

*When you may not need Portico*: If you are a single developer connecting local `stdio` MCP servers directly to Claude Desktop or Cursor on your laptop, a simple local MCP client configuration is sufficient.

---

## Security & Architecture

```mermaid
flowchart LR
    CLIENT["MCP Client / AI Agent / Parent B2B App<br/>(Claude Desktop, Cursor, LangGraph, Web App)"]
    TG["Tollgate / API Gateway<br/>(API Key Auth, Rate Limiting, Header Injection)"]

    subgraph Portico["Portico (Private VPC :8001 — FastAPI + FastMCP 4)"]
        AUTH["Gateway Auth & Context<br/>• X-Gateway-Secret (constant-time + rotation)<br/>• Fail-Fast 403 on Tenant/User Conflict<br/>• Server & Tool Scope Enforcement"]

        subgraph API["Inbound Interfaces"]
            SSE["MCP SSE<br/>GET /v1/sse<br/>POST /v1/messages"]
            REST["Sync Tool REST<br/>GET /v1/tools<br/>POST /v1/tools/{name}/call"]
            MGMT["Server & OAuth B-1 API<br/>/v1/servers<br/>/oauth/authorize & /exchange<br/>/user-credentials"]
        end

        SSRF["SSRF & DNS Rebinding Validator<br/>(Registration, PATCH, Runtime, OAuth)"]
        CRYPTO["Envelope Encryption (AES-256-GCM)<br/>AWS KMS or Local HMAC-SHA256 KEK<br/>Context: tenant_id + user_id"]
        CACHE["Two-Tier Cache<br/>L1 In-Memory + L2 Valkey/Redis<br/>(servers, tools, OAuth state)"]
        STORE["Zero-Ops Master Store<br/>SQLite | DynamoDB | Firestore | Cosmos DB"]
        AUDIT["Structured Audit Logger<br/>(portico.audit JSON)"]
    end

    EXT["External MCP Servers<br/>(JSON-RPC 2.0 Streamable HTTP)"]
    IDP["External IdP / MCP Auth Server<br/>(OAuth 2.0 / OAuth 2.1 Discovery + DCR)"]

    CLIENT -->|"API Key / Session"| TG
    TG -->|"X-Gateway-Secret, X-Tenant-ID,<br/>X-User-ID, X-Scopes, X-Request-ID"| AUTH
    AUTH --> SSE
    AUTH --> REST
    AUTH --> MGMT

    SSE --> CACHE
    REST --> CACHE
    MGMT --> CACHE
    CACHE -->|"Miss"| STORE
    MGMT --> CRYPTO
    SSE --> SSRF
    REST --> SSRF
    MGMT --> SSRF
    SSRF -->|"Streamable HTTP POST<br/>(JSON / SSE + Mcp-Session-Id)"| EXT
    MGMT -->|"Discovery / DCR / Token Exchange"| IDP
    REST --> AUDIT
    SSE --> AUDIT
```

### 1. Per-User OAuth Delegation (Pattern B-1) & Token Management

Portico does not store user accounts or RBAC tables; instead, it trusts the verified `X-Tenant-ID`, `X-User-ID`, and `X-Scopes` headers injected by your parent service or Tollgate, and takes full custody of external credentials:

- **Two credential scopes (`credential_scope`)**:
  - `"tenant"` (default): Shared credentials encrypted under `{"tenant_id": "<tid>", "purpose": "mcp_auth"}`.
  - `"user"`: Strict per-user credentials encrypted under `{"tenant_id": "<tid>", "user_id": "<uid>", "purpose": "mcp_user_auth"}`. **Zero fallback** to tenant credentials: missing `X-User-ID` or unlinked user returns `401 Unauthorized` with structured `error_code: "user_auth_required"` (`server_id`, `server_name`, `auth_flow`: `"oauth"` | `"manual_token"`).
- **Three per-user authentication flows**:
  1. **Manual PAT / API Key / Custom Headers**: `PUT /v1/servers/{server_id}/user-credentials`.
  2. **Classic OAuth 2.0 (+ PKCE `S256`)**: Admin configures `oauth_authorize_url`, `oauth_token_url`, `oauth_client_id`, `oauth_client_secret`, and `oauth_scopes` on the server.
  3. **MCP Standard OAuth 2.1 Discovery (+ PKCE `S256` + RFC 7591 DCR)**: Enable `oauth_discovery: true` (or omit OAuth URLs). Portico discovers endpoints via RFC 9728 Protected Resource Metadata (probing `WWW-Authenticate` `resource_metadata` and path-aware `.well-known/oauth-protected-resource`) → RFC 8414 Authorization Server Metadata (`.well-known/oauth-authorization-server` / `openid-configuration`) → optional RFC 7591 Dynamic Client Registration (DCR).
- **Pattern B-1 (Private VPC Custody)**: Portico never needs to be exposed to the public internet. Your parent app calls `POST /v1/servers/{id}/oauth/authorize`, redirects the user to `authorize_url`, receives the callback `code` & `state`, and forwards them to `POST /v1/servers/{id}/oauth/exchange`.
- **OAuth Hardening**:
  - 256-bit cryptographic `state` (`secrets.token_urlsafe(32)`) stored in cache with a **600-second TTL** and **one-time consumption** (read + immediate delete to prevent replay).
  - Strict `(tenant_id, user_id, server_id)` binding check on exchange — any mismatch returns **`403 Forbidden`** (CSRF / session mix-up prevention).
  - Optional `ALLOWED_OAUTH_REDIRECT_URIS` allowlist returns **`403 Forbidden`** for unlisted callback URIs.
  - **Automatic OAuth2 token refresh**: Tokens expiring within **5 minutes (300 seconds)** are automatically refreshed via `refresh_token` and re-encrypted back to storage.

### 2. Multi-Tenant Data & Cryptographic Isolation

Portico achieves defense-in-depth isolation without requiring an RDBMS cluster:

- **Partitioned Cloud-Agnostic Storage (`STORAGE_BACKEND`)**:
  - **SQLite** (`aiosqlite`): `portico_custom_servers` with `PRIMARY KEY (tenant_id, id)` and `portico_user_credentials` with `PRIMARY KEY (tenant_id, user_id, server_id)`.
  - **AWS DynamoDB**: Single-table design with `PK = TENANT#<tenant_id>`, `SK = SERVER#<server_id>` and `PK = TENANT#<tenant_id>#USER#<user_id>`, `SK = CRED#<server_id>` (auto-created with `PAY_PER_REQUEST` if missing).
  - **GCP Cloud Firestore**: `portico_servers` (doc ID `{tenant_id}_{server_id}`) and `{collection}_user_credentials` (doc ID `{tenant_id}__{user_id}__{server_id}`).
  - **Azure Cosmos DB**: Container partitioned by `/tenant_id` (`doc_type = "user_credential"` for user records).
- **Cryptographic Envelope Encryption (`src/portico/services/crypto.py`)**:
  - Every credential payload is encrypted with a per-record 256-bit DEK using **AES-256-GCM**, using either **AWS KMS** (`enc:v2:kms:...` with `EncryptionContext`) or **Local Envelope Encryption** (`enc:v2:local:...` deriving a KEK via HMAC-SHA256 over `SECRET_ENCRYPTION_KEY` + context JSON).
  - Because `tenant_id` (and `user_id` for user credentials) are cryptographically bound into the encryption context, credentials cannot be decrypted under another tenant or user context even if records were ever mixed at rest.
  - Fail-Fast startup check: In `ENVIRONMENT=production`, startup aborts if neither `KMS_KEY_ID` nor a non-default `SECRET_ENCRYPTION_KEY` is configured.
- **Cache Key Isolation & Fail-Fast Conflict Checks**:
  - Cache keys are strictly scoped: `servers:{tenant_id}`, `tools:{tenant_id}`, `tools:{tenant_id}:{user_id}`, `oauth_state:{state}`.
  - If both header (`X-Tenant-ID` / `X-User-ID`) and query parameter (`tenant_id` / `user_id`) are present and differ, Portico immediately rejects the request with **`403 Forbidden`** (Fail-Fast anti-spoofing).

### 3. SSRF & DNS Rebinding Protection

Every outbound URL is validated by `validate_mcp_url()` (`src/portico/services/url_validator.py`) across **all** entry points: server registration (`POST /v1/servers`), server update (`PATCH /v1/servers/{id}`), runtime tool discovery (`tools/list`), runtime tool execution (`tools/call`, mitigating DNS rebinding), and OAuth Discovery / DCR / token exchange:

- Only `http` and `https` schemes are permitted.
- **Cloud metadata IPs (`169.254.169.254`, `100.100.100.200`) are unconditionally blocked**, even when `ALLOW_LOCAL_MCP_SERVERS=true` or VPC allowlists are configured.
- Hostnames are resolved via `socket.getaddrinfo`, IPv4-mapped IPv6 addresses are unwrapped, and when `ALLOW_LOCAL_MCP_SERVERS=false` (default in `production`), `localhost`, `127.0.0.1`, `::1`, `metadata.google.internal`, unspecified (`0.0.0.0`, `::`), loopback, private (RFC 1918 / ULA), link-local, multicast, reserved, and non-global IPs are rejected.
- Internal VPC MCP servers can be explicitly allowlisted via `ALLOWED_PRIVATE_NETWORKS` (CIDRs) and `ALLOWED_PRIVATE_HOSTS` (hostnames).

### 4. Tollgate Integration & Governance

Portico separates **edge API key management & rate limiting** (handled by [Tollgate](https://github.com/kanmon-hq/tollgate) or your API gateway) from **MCP tool routing & credential custody**:

- **Shared Secret Auth & Zero-Downtime Rotation**: Requests are authenticated via `X-Gateway-Secret` (or `Authorization: Bearer <secret>`) using constant-time comparison (`secrets.compare_digest`). `GATEWAY_SHARED_SECRET_PREVIOUS` accepts the previous secret during rotation windows. In `production`, `GATEWAY_SHARED_SECRET` must be at least 32 characters (Fail-Fast startup check).
- **Proxy Context & Scope Enforcement**: Consumes `X-Tenant-ID`, `X-User-ID`, `X-Key-ID`, `X-Key-Prefix`, `X-Service-ID`, and `X-Scopes` (or `X-Scope`). Enforces both server-level `scopes` and per-tool `tool_scopes` with wildcard matching (`*`, `admin`, `prefix:*`).
- **End-to-End Tracing & Audit Logging**: Propagates `X-Request-ID`, `Idempotency-Key` (or `X-Idempotency-Key`), and `X-Workflow-Execution-ID` (or `X-Workflow-Run-ID`) to downstream external MCP servers and records structured JSON `AUDIT_EVENT` entries to `portico.audit` for every tool execution.

---

## API & MCP Endpoint Reference

| Category | Method | Path | Auth | Description |
| :--- | :--- | :--- | :--- | :--- |
| **MCP SSE** | `GET` | `/v1/sse` | `X-Gateway-Secret` | MCP Server-Sent Events stream (`tools/list`, `tools/call`) |
| **MCP SSE** | `POST` | `/v1/messages` | Active SSE session | JSON-RPC message endpoint for active MCP SSE sessions |
| **Sync Tools** | `GET` | `/v1/tools` | `X-Gateway-Secret` | List aggregated tools (filtered by `X-Scopes`, scoped to tenant/user) |
| **Sync Tools** | `POST` | `/v1/tools/sync` | `X-Gateway-Secret` | Invalidate tool cache and force refresh from external MCP servers |
| **Sync Tools** | `POST` | `/v1/tools/{tool_name}/call` | `X-Gateway-Secret` | Execute a tool synchronously in a single HTTP round-trip |
| **Sync Tools** | `POST` | `/v1/tools/execute` | `X-Gateway-Secret` | Generic synchronous tool execution (`{"tool_name", "parameters"}`) |
| **Servers** | `GET` | `/v1/servers` | `X-Gateway-Secret` | List registered external MCP servers (includes `user_connected` if `X-User-ID` set) |
| **Servers** | `POST` | `/v1/servers` | `X-Gateway-Secret` | Register an external MCP server (SSRF check + `tools/list` probe) |
| **Servers** | `PATCH` | `/v1/servers/{server_id}` | `X-Gateway-Secret` | Partially update server config (`scopes`, `tool_scopes`, OAuth, timeout, etc.) |
| **Servers** | `DELETE` | `/v1/servers/{server_id}` | `X-Gateway-Secret` | Delete server and cascade-delete associated user credentials |
| **Servers** | `GET` | `/v1/servers/credentials/expirations` | `X-Gateway-Secret` | List credential expiration metadata (no secret values returned) |
| **User Auth** | `PUT` | `/v1/servers/{server_id}/user-credentials` | `X-Gateway-Secret` + `X-User-ID` | Store/update encrypted per-user API key, PAT, or custom headers |
| **User Auth** | `GET` | `/v1/servers/{server_id}/user-credentials/status` | `X-Gateway-Secret` + `X-User-ID` | Check per-user connection status and expiration (no secrets returned) |
| **User Auth** | `DELETE` | `/v1/servers/{server_id}/user-credentials` | `X-Gateway-Secret` + `X-User-ID` | Disconnect / delete per-user credentials for a server |
| **OAuth B-1** | `POST` | `/v1/servers/{server_id}/oauth/authorize` | `X-Gateway-Secret` + `X-User-ID` | Generate OAuth `authorize_url` + one-time `state` (PKCE `S256` + Discovery/DCR) |
| **OAuth B-1** | `POST` | `/v1/servers/{server_id}/oauth/exchange` | `X-Gateway-Secret` + `X-User-ID` | Validate `state`, exchange `code` for tokens, and store encrypted user credentials |
| **Admin** | `GET` | `/v1/admin/servers` | `Bearer <ADMIN_API_KEY>` | List servers across all tenants (or filter by `tenant_id`), with `limit`/`cursor` pagination |
| **Admin** | `POST` | `/v1/admin/servers` | `Bearer <ADMIN_API_KEY>` | Register an external MCP server for a specified `tenant_id` |
| **Admin** | `PATCH` | `/v1/admin/servers/{tenant_id}/{server_id}` | `Bearer <ADMIN_API_KEY>` | Partially update a tenant's external MCP server |
| **Admin** | `DELETE` | `/v1/admin/servers/{tenant_id}/{server_id}` | `Bearer <ADMIN_API_KEY>` | Delete a tenant's external MCP server and cascade-delete user credentials |
| **Admin** | `GET` | `/v1/admin/servers/credentials/expirations` | `Bearer <ADMIN_API_KEY>` | List credential expiration metadata across all tenants (or filter by `tenant_id`) |
| **Admin** | `GET` | `/v1/admin/tools` | `Bearer <ADMIN_API_KEY>` | List aggregated tools across all tenants (or filter by `tenant_id`) |
| **Admin** | `POST` | `/v1/admin/tools/sync` | `Bearer <ADMIN_API_KEY>` | Invalidate cache and refresh tool catalogs across all tenants (or a single `tenant_id`) |
| **Admin** | `GET` | `/v1/admin/tenants` | `Bearer <ADMIN_API_KEY>` | List tenants with registered servers and per-tenant server counts |
| **Admin** | `DELETE` | `/v1/admin/tenants/{tenant_id}` | `Bearer <ADMIN_API_KEY>` | Delete all external MCP servers and credentials for a tenant |
| **Admin** | `DELETE` | `/v1/admin/tenants/{tenant_id}/users/{user_id}` | `Bearer <ADMIN_API_KEY>` | Delete all per-user credentials for a departing user |
| **Ops** | `GET` | `/livez` | None | Liveness probe (`{"status": "ok"}`) |
| **Ops** | `GET` | `/readyz` | None | Readiness probe (pings active storage backend; `503` if unavailable) |
| **Ops** | `GET` | `/healthz` | None | Basic health status (`status`, `service`, `mock`) |
| **Ops** | `GET` | `/metrics` | None | Prometheus text metrics (`portico_up`, `portico_ready`) |
| **Ops** | `GET` | `/openapi.json` | None | OpenAPI 3.1 schema (configurable via `OPENAPI_PATH`; optional `/docs`, `/redoc`, `/scalar`) |

---

## Configuration & Environment Variables

Portico is configured **exclusively via environment variables** (loaded from the process environment or a `.env` file via `python-dotenv`; there is no separate YAML/JSON application config file).

### Full `.env` Production Sample

```dotenv
# ── Core & HTTP ───────────────────────────────────────────────────────
ENVIRONMENT=production
LOG_LEVEL=INFO
ROOT_PATH=
OPENAPI_PATH=/openapi.json
# DOCS_PATH=/docs
# REDOC_URL=/redoc
# SCALAR_URL=/scalar

# ── Gateway & Admin Auth ──────────────────────────────────────────────
INSECURE_NO_GATEWAY_AUTH=false
GATEWAY_SHARED_SECRET="replace-with-at-least-32-char-random-secret-from-openssl-rand-hex-32"
# GATEWAY_SHARED_SECRET_PREVIOUS=""
GATEWAY_SECRET_HEADER=X-Gateway-Secret
DEFAULT_TENANT_ID=tenant_default
ADMIN_API_KEY="replace-with-admin-bearer-key-for-admin-endpoints"
# ADMIN_API_KEY_PREVIOUS=""

# ── Encryption (AWS KMS or Local Envelope Encryption) ─────────────────
CRYPTO_PROVIDER=auto
# Option 1: AWS KMS Envelope Encryption
# KMS_KEY_ID=arn:aws:kms:ap-northeast-1:123456789012:key/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
# KMS_ENDPOINT_URL=
# Option 2: Local Envelope Encryption (required in production if KMS_KEY_ID is unset)
SECRET_ENCRYPTION_KEY="replace-with-strong-32-byte-master-encryption-secret"

# ── SSRF & OAuth Security ─────────────────────────────────────────────
ALLOW_LOCAL_MCP_SERVERS=false
ALLOWED_PRIVATE_NETWORKS=10.0.0.0/8
ALLOWED_PRIVATE_HOSTS=internal-mcp.corp.local
ALLOWED_OAUTH_REDIRECT_URIS=https://app.example.com/oauth/callback
MOCK_EXTERNAL_APIS=false

# ── Master Storage Backend (sqlite | dynamodb | firestore | cosmosdb) ─
STORAGE_BACKEND=dynamodb
DYNAMODB_TABLE_NAME=portico_servers
AWS_REGION=ap-northeast-1
# DYNAMODB_ENDPOINT=http://dynamodb-local:8000
# SQLITE_PATH=portico.db
# FIRESTORE_COLLECTION=portico_servers
# FIRESTORE_PROJECT_ID=my-gcp-project
# COSMOSDB_ENDPOINT=https://my-cosmos.documents.azure.com:443/
# COSMOSDB_KEY=my-cosmos-primary-key
# COSMOSDB_DATABASE=portico_db
# COSMOSDB_CONTAINER=portico_servers

# ── Two-Tier Cache & Runtime Limits ───────────────────────────────────
CACHE_LAYER=two_tier
VALKEY_URL=redis://valkey:6379/0
CACHE_L1_TTL_SECONDS=30
CACHE_L1_MAXSIZE=1000
CACHE_L2_TTL_SECONDS=300
TOOL_CACHE_TTL_SECONDS=60
MAX_SERVERS_PER_TENANT=50
EXTERNAL_MCP_TIMEOUT_SECONDS=5.0
```

### Complete Environment Variables Reference

#### 1. Core & Documentation Endpoints

| Variable | Alias | Default | Required | Description |
| :--- | :--- | :--- | :---: | :--- |
| `ENVIRONMENT` | `ENV` | `development` | No | Runtime environment (`development` or `production`). Controls Fail-Fast security checks and defaults. |
| `LOG_LEVEL` | — | `INFO` | No | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). |
| `CORS_ALLOWED_ORIGINS` | — | `""` | No | Comma-separated allowed CORS origins or `*`. Disabled when empty. |
| `ROOT_PATH` | — | `/gateway` | No | ASGI `root_path` when deployed behind a reverse proxy (`compose.yaml` sets `""`). |
| `OPENAPI_PATH` | — | `/openapi.json` | No | OpenAPI 3.1 JSON path. Set to `""`, `none`, `false`, or `null` to disable. |
| `DOCS_PATH` | — | *(disabled)* | No | Swagger UI path (e.g., `/docs`). |
| `REDOC_URL` | — | *(disabled)* | No | ReDoc UI path (e.g., `/redoc`). |
| `SCALAR_URL` | `SCALAR_DOCS_URL` | *(disabled)* | No | Scalar API Reference UI path (e.g., `/scalar`). Requires `OPENAPI_PATH`. |

#### 2. Gateway & Admin Authentication

| Variable | Alias | Default | Required | Description |
| :--- | :--- | :--- | :---: | :--- |
| `GATEWAY_SHARED_SECRET` | — | *(unset)* | **Prod** | Shared secret verified against `X-Gateway-Secret` or `Authorization: Bearer`. Must be ≥ 32 chars in `production` (Fail-Fast). |
| `GATEWAY_SHARED_SECRET_PREVIOUS` | — | *(unset)* | No | Previous shared secret accepted concurrently during zero-downtime secret rotation. |
| `GATEWAY_SECRET_HEADER` | — | `X-Gateway-Secret` | No | Header name reported in auth error messages (`X-Gateway-Secret` and `Authorization` are inspected). |
| `INSECURE_NO_GATEWAY_AUTH` | — | `false` | No | Bypass shared secret verification (`true`/`1`/`yes`). Local development only. |
| `DEFAULT_TENANT_ID` | — | `tenant_default` | No | Fallback tenant ID when neither `X-Tenant-ID` nor `tenant_id` query param is provided. |
| `ADMIN_API_KEY` | — | *(unset)* | Recommended | Bearer / `X-Admin-Secret` token(s) protecting `/v1/admin/*` (comma-separated). When unset, admin endpoints return `401`. |
| `ADMIN_API_KEY_PREVIOUS` | — | *(unset)* | No | Previous admin API key(s) accepted during rotation. |

#### 3. Encryption & KMS

| Variable | Alias | Default | Required | Description |
| :--- | :--- | :--- | :---: | :--- |
| `CRYPTO_PROVIDER` | — | `auto` | No | Envelope encryption provider: `auto` (uses KMS if `KMS_KEY_ID` is set, else `local`), `kms`, or `local`. |
| `SECRET_ENCRYPTION_KEY` | — | *(dev salt)* | **Prod*** | Master secret for local HMAC-SHA256 KEK + AES-256-GCM envelope encryption. Required in `production` if `KMS_KEY_ID` is unset (Fail-Fast). |
| `KMS_KEY_ID` | — | *(unset)* | **Prod*** | AWS KMS Key ID or ARN for `KMSEnvelopeEncryptor` (`GenerateDataKey` / `Decrypt` with `EncryptionContext`). |
| `KMS_ENDPOINT_URL` | — | *(unset)* | No | Custom AWS KMS endpoint URL (e.g., LocalStack). |

#### 4. SSRF & OAuth Security

| Variable | Alias | Default | Required | Description |
| :--- | :--- | :--- | :---: | :--- |
| `ALLOW_LOCAL_MCP_SERVERS` | — | `true` (dev) / `false` (prod) | No | Allow localhost/private IPs in SSRF validation. Cloud metadata IPs (`169.254.169.254`, `100.100.100.200`) remain blocked regardless. |
| `ALLOWED_PRIVATE_NETWORKS` | — | `""` | No | Comma-separated CIDR ranges (e.g., `10.0.0.0/8,172.16.0.0/12`) allowlisted for VPC-internal MCP servers. |
| `ALLOWED_PRIVATE_HOSTS` | — | `""` | No | Comma-separated hostnames (case-insensitive) allowlisted for VPC-internal MCP servers. |
| `ALLOWED_OAUTH_REDIRECT_URIS` | — | `""` | Recommended | Comma-separated strict allowlist of permitted OAuth `redirect_uri` values. Unlisted URIs return `403`. |
| `MOCK_EXTERNAL_APIS` | — | `true` (dev) / `false` (prod) | No | Exposed in `/healthz` (`mock`) and relaxes unresolvable-hostname DNS errors in non-prod/mock mode. |

#### 5. Master Storage Backends (`STORAGE_BACKEND`)

| Variable | Alias | Default | Backend | Description |
| :--- | :--- | :--- | :---: | :--- |
| `STORAGE_BACKEND` | — | `sqlite` | All | Master store selector: `sqlite`, `dynamodb`, `firestore`, or `cosmosdb`. |
| `SQLITE_PATH` | — | `portico.db` | `sqlite` | SQLite database file path (use `:memory:` for in-memory mode). |
| `DYNAMODB_TABLE_NAME` | — | `portico_servers` | `dynamodb` | DynamoDB single-table name (auto-created if missing). |
| `AWS_REGION` | `AWS_DEFAULT_REGION` | `ap-northeast-1` | `dynamodb` / KMS | AWS region for DynamoDB and AWS KMS clients. |
| `DYNAMODB_ENDPOINT` | `AWS_ENDPOINT_URL` | *(unset)* | `dynamodb` | Custom DynamoDB endpoint URL (e.g., `http://dynamodb-local:8000`). |
| `FIRESTORE_COLLECTION` | — | `portico_servers` | `firestore` | Firestore servers collection (user credentials use `{FIRESTORE_COLLECTION}_user_credentials`). |
| `FIRESTORE_PROJECT_ID` | — | *(unset)* | `firestore` | GCP project ID for Firestore client. |
| `COSMOSDB_ENDPOINT` | — | *(unset)* | `cosmosdb` | Azure Cosmos DB account URI (**required** for `cosmosdb`). |
| `COSMOSDB_KEY` | — | *(unset)* | `cosmosdb` | Azure Cosmos DB primary key (**required** for `cosmosdb`). |
| `COSMOSDB_DATABASE` | — | `portico_db` | `cosmosdb` | Azure Cosmos DB database name. |
| `COSMOSDB_CONTAINER` | — | `portico_servers` | `cosmosdb` | Azure Cosmos DB container name (partition key `/tenant_id`). |

#### 6. Two-Tier Cache & Runtime Tuning

| Variable | Alias | Default | Required | Description |
| :--- | :--- | :--- | :---: | :--- |
| `CACHE_LAYER` | — | `two_tier` (if `VALKEY_URL`/`REDIS_URL` set) else `memory` | No | Cache mode: `two_tier` (L1+L2), `memory` (L1 only), `valkey` (or `redis`, L2 only), or `none`. |
| `VALKEY_URL` | `REDIS_URL` | `redis://localhost:6379/0` | No | Valkey / Redis connection URL for L2 cache and OAuth `state` storage. |
| `CACHE_L1_TTL_SECONDS` | — | `30` | No | L1 in-memory `TTLCache` TTL in seconds. |
| `CACHE_L1_MAXSIZE` | — | `1000` | No | Maximum entries in L1 in-memory `TTLCache`. |
| `CACHE_L2_TTL_SECONDS` | — | `300` | No | Default L2 Valkey / Redis TTL in seconds. |
| `TOOL_CACHE_TTL_SECONDS` | — | `60` | No | TTL (seconds) for aggregated external MCP tool definitions. |
| `MAX_SERVERS_PER_TENANT` | — | `50` | No | Maximum external MCP servers per tenant (`429` when exceeded; `<= 0` disables limit). |
| `EXTERNAL_MCP_TIMEOUT_SECONDS` | — | `5.0` | No | Default HTTP timeout (seconds) for outbound external MCP calls (overridable per server up to `300s`). |

---

## Performance & Benchmarks

Portico ships with a zero-dependency benchmark suite (`benchmarks/load_bench.py` for end-to-end HTTP load testing and `benchmarks/micro_bench.py` for hot-path microbenchmarks).

### Reference Results

**Environment**: `Python 3.14.5` / `Windows AMD64` / `AMD Ryzen 9 7950X 16-Core Processor`  
**Configuration**: Single Uvicorn worker (`--workers 1`), `STORAGE_BACKEND=sqlite` (`:memory:`), full gateway shared-secret authentication (`INSECURE_NO_GATEWAY_AUTH=false`), scope enforcement, local AES-256-GCM envelope decryption, runtime SSRF validation, structured audit logging, and a local pure-ASGI mock downstream MCP server (`benchmarks/mock_mcp_server.py`).

#### End-to-End HTTP Load Tests (`-c 50`)

| Scenario | Cache | Requests | Elapsed | Throughput (RPS) | Success Rate (HTTP 200) | Latency (Min / p50 / p90 / p99 / Max) | Server RSS (Before → After) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `GET /v1/tools` (`tools_list`, `tenant`) | `memory` | `10,000` | `4.446s` | **`2,249.05 req/sec`** | **`100.00%`** (`0` errors) | `1.59ms` / `22.19ms` / `23.81ms` / `25.59ms` / `183.40ms` | `116.95 MB` → **`120.33 MB`** |
| `POST /v1/tools/{name}/call` (`tool_call`, `tenant`) | `memory` | `5,000` | `8.872s` | **`563.56 req/sec`** | **`100.00%`** (`0` errors) | `1.34ms` / `63.47ms` / `176.62ms` / `336.62ms` / `761.30ms` | `117.16 MB` → **`124.34 MB`** |
| `POST /v1/tools/{name}/call` (`tool_call`, `user` worst-case) | `none` | `3,000` | `11.706s` | **`256.29 req/sec`** | **`100.00%`** (`0` errors) | `5.00ms` / `176.20ms` / `287.98ms` / `449.99ms` / `677.34ms` | `117.29 MB` → **`124.58 MB`** |

> [!NOTE]
> With `CACHE_LAYER=none` (`tool_call`, `user`), every request performs two downstream MCP round-trips (`tools/list` + `tools/call`) plus SQLite queries and per-user `(tenant_id, user_id)` envelope decryption. Enabling L1 cache (`CACHE_LAYER=memory`) more than doubles full-pipeline tool call throughput (`256.29` → `563.56 req/sec`) on a single worker.

#### Python Microbenchmarks (`benchmarks/micro_bench.py`)

| Benchmark | Iterations | Time/op | Throughput (ops/sec) | Peak Mem/op |
| :--- | :---: | :---: | :---: | :---: |
| `check_scope_authorized (Exact Hit)` | `3,571,400` | **`179.4 ns/op`** | `5,573,031` | `9 B/op` |
| `check_scope_authorized (Wildcard Hit)` | `2,764,400` | **`280.6 ns/op`** | `3,563,727` | `9 B/op` |
| `check_scope_authorized (Miss)` | `2,300,000` | **`276.5 ns/op`** | `3,616,357` | `9 B/op` |
| `verify_gateway_secret (Valid)` | `1,385,500` | **`479.5 ns/op`** | `2,085,666` | `10 B/op` |
| `LocalEnvelopeEncryptor.encrypt` | `57,400` | **`9.58 µs/op`** | `104,433` | `343 B/op` |
| `LocalEnvelopeEncryptor.decrypt` | `79,600` | **`10.19 µs/op`** | `98,147` | `150 B/op` |
| `decrypt_auth_config (User-Scoped)` | `51,500` | **`11.64 µs/op`** | `85,909` | `659 B/op` |
| `validate_mcp_url (IP literal)` | `84,800` | **`7.27 µs/op`** | `137,553` | `11 B/op` |

### Reproduce Locally

```bash
# 1. Aggregated tool catalog load test (L1 memory cache enabled)
uv run python benchmarks/load_bench.py --scenario tools_list --cache memory -n 10000 -c 50

# 2. Full-pipeline synchronous tool execution (tenant-scoped credential, L1 cache enabled)
uv run python benchmarks/load_bench.py --scenario tool_call --credential-scope tenant --cache memory -n 5000 -c 50

# 3. Worst-case per-user credential tool execution (cache disabled)
uv run python benchmarks/load_bench.py --scenario tool_call --credential-scope user --cache none -n 3000 -c 50

# 4. Benchmark an external running Portico instance
uv run python benchmarks/load_bench.py --url http://localhost:8001 --secret <GATEWAY_SHARED_SECRET> --tool-name <TOOL_NAME> -n 5000 -c 50

# 5. Run Python hot-path microbenchmarks
uv run python benchmarks/micro_bench.py
```

---

## Development & Testing

```bash
# Run linter & formatter checks (Ruff)
uv run ruff check .
uv run ruff format --check .

# Run full pytest suite
uv run pytest

# Run tests with coverage
uv run pytest --cov=portico --cov-report=term-missing
```

---

## Documentation & AI Agent Resources

- **[AGENTS.md](AGENTS.md)** — Compact, token-efficient technical reference for coding agents and MCP client developers.
- **[llms.txt](llms.txt)** — `llmstxt.org`-compliant project index and quick-start snippets for LLMs.
- **[Documentation Index](docs/README.md)** ([日本語](docs/ja/README.md))
- **[01. Gateway Architecture & FastMCP Hub](docs/01_gateway_architecture.md)** ([日本語](docs/ja/01_gateway_architecture.md))
- **[02. Multi-Cloud Zero-Ops Storage & Two-Tier Cache](docs/02_mcp_database_schema.md)** ([日本語](docs/ja/02_mcp_database_schema.md))
- **[03. Reference Demo Tools Specification (Archived)](docs/03_builtin_tools_implementation.md)** ([日本語](docs/ja/03_builtin_tools_implementation.md))
- **[04. External Custom MCP Server Management & Dynamic Dispatch](docs/04_custom_server_dispatch.md)** ([日本語](docs/ja/04_custom_server_dispatch.md))
- **[05. Per-User Authorization & OAuth B-1 Flow](docs/05_user_auth_and_oauth_flow.md)** ([日本語](docs/ja/05_user_auth_and_oauth_flow.md))
- **[06. Zero-Downtime Secret Rotation Runbook](docs/operation_secret_rotation.md)** ([日本語](docs/ja/operation_secret_rotation.md))
- **[Security Policy](SECURITY.md)** | **[Contributing](CONTRIBUTING.md)** | **[Changelog](CHANGELOG.md)**

---

## License

Licensed under the [Mozilla Public License 2.0 (MPL-2.0)](LICENSE).
