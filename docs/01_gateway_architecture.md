# Portico — Gateway Architecture & FastMCP Hub Specification

**English** | [日本語](ja/01_gateway_architecture.md)

This document defines the service structure of **Portico (MCP Gateway)**, the integration between **FastAPI** and **FastMCP 4**, inbound/outbound interfaces, application startup/shutdown lifecycle, and core environment variable mapping.

---

## Table of Contents

- [1. Service Overview & Architecture](#1-service-overview--architecture)
- [2. Interface Design](#2-interface-design)
- [3. Application Lifecycle (`lifespan`)](#3-application-lifecycle-lifespan)
- [4. Environment Variable Mapping (`core/config.py`)](#4-environment-variable-mapping-coreconfigpy)

---

## 1. Service Overview & Architecture

Portico acts as the authenticated execution and routing layer between AI engines / MCP clients (Claude Desktop, Cursor, LangGraph, B2B SaaS backends) and external MCP servers. It is designed to sit inside a private VPC behind an edge API gateway such as **Tollgate**.

```mermaid
flowchart TD
    AI["AI Engine / MCP Client<br/>(Claude Desktop, Cursor, LangGraph, B2B App)"]
    GW["Edge Auth Gateway (Tollgate / Reverse Proxy)"]

    subgraph Portico["Portico (MCP Gateway :8001)"]
        ROUTER["FastAPI Router / FastMCP 4 Hub<br/>(X-Gateway-Secret & Fail-Fast Conflict Check)"]

        subgraph Endpoints["Inbound Interfaces"]
            SSE["MCP SSE<br/>• GET /v1/sse<br/>• POST /v1/messages"]
            TOOLS["Synchronous Tool REST<br/>• GET /v1/tools, POST /v1/tools/sync<br/>• POST /v1/tools/{name}/call, /v1/tools/execute"]
            MGMT["Server & OAuth B-1 REST<br/>• /v1/servers, /user-credentials<br/>• /oauth/authorize, /oauth/exchange"]
            INT["Internal & Ops<br/>• DELETE /v1/internal/tenants/*<br/>• /livez, /readyz, /healthz, /metrics"]
        end

        subgraph CoreServices["Core Services"]
            DISPATCH["Dynamic Dispatcher & Parallel Tool Aggregator"]
            OAUTH["OAuth 2.0 / MCP OAuth 2.1 Discovery & Auto-Refresh"]
            CRYPTO["AES-256-GCM Envelope Encryption (AWS KMS / Local)"]
            AUDIT["Audit Logger (portico.audit) & SSRF Validator"]
        end

        CACHE["Two-Tier Cache (L1 In-Memory + L2 Valkey/Redis)"]
        STORE["Zero-Ops Master Store<br/>(SQLite / DynamoDB / Firestore / Cosmos DB)"]
    end

    EXT_MCP["External MCP Servers<br/>(Streamable HTTP JSON-RPC 2.0)"]

    AI -->|"Request"| GW
    GW -->|"MCP SSE + X-Gateway-Secret"| SSE
    GW -->|"Sync Tool REST + X-Gateway-Secret"| TOOLS
    GW -.->|"Mgmt / OAuth REST + X-Gateway-Secret"| MGMT

    SSE --> ROUTER
    TOOLS --> ROUTER
    MGMT --> ROUTER
    ROUTER --> CoreServices
    CoreServices --> CACHE
    CACHE -->|"Cache Miss"| STORE
    CoreServices -->|"Authenticated Proxy Call"| EXT_MCP
```

---

## 2. Interface Design

Portico exposes both **MCP protocol** endpoints (for stateful MCP clients) and **REST APIs** (for stateless tool execution, server administration, and per-user OAuth flows):

1. **MCP SSE Endpoint (`/v1/sse`, `/v1/messages`)**:
   - Mounted via `gateway_mcp.http_app(transport="sse")` under `/v1` (`src/portico/main.py`).
   - Dynamically handles `tools/list` and `tools/call` per tenant, end user (`X-User-ID`), and granted scopes (`X-Scopes`).
   - Authenticates requests via constant-time `X-Gateway-Secret` (or `Authorization: Bearer`) verification with zero-downtime secret rotation (`GATEWAY_SHARED_SECRET_PREVIOUS`).
2. **Synchronous Tool Execution REST API (`/v1/tools/*`)**:
   - `GET /v1/tools`, `POST /v1/tools/sync`, `POST /v1/tools/{tool_name}/call`, and `POST /v1/tools/execute`.
   - Enables single-round-trip tool execution without establishing an SSE session, forwarding `X-Request-ID`, `Idempotency-Key`, and `X-Workflow-Execution-ID`.
3. **External MCP Server & Per-User Auth Management (`/v1/servers/*`)**:
   - Full CRUD (`GET`, `POST`, `PATCH`, `DELETE`), credential expiration metadata (`GET /v1/servers/credentials/expirations`), per-user PAT/API key management (`/user-credentials`), and Pattern B-1 OAuth 3LO (`/oauth/authorize`, `/oauth/exchange`).
4. **Internal Cleanup & Operational Endpoints**:
   - `/v1/internal/tenants/{tenant_id}` and `/v1/internal/tenants/{tenant_id}/users/{user_id}` protected by `Authorization: Bearer <INTERNAL_API_KEY>`.
   - `/livez`, `/readyz`, `/healthz`, `/metrics`, `/openapi.json`, and optional `/docs`, `/redoc`, `/scalar`.

---

## 3. Application Lifecycle (`lifespan`)

During FastAPI startup and shutdown (`src/portico/main.py`), Portico executes the following Fail-Fast initialization sequence:

```mermaid
sequenceDiagram
    participant Main as FastAPI (main.py)
    participant Config as Crypto & Auth Validators
    participant Store as Master Store (SQLite / DynamoDB / Firestore / Cosmos DB)

    Note over Main: Startup
    Main->>Config: validate_crypto_config()
    Main->>Config: validate_gateway_auth_config()
    Main->>Store: init_storage()
    Store->>Store: Initialize tables / collections / connections
    Note over Main: Ready (listening on port 8001)

    Note over Main: Shutdown
    Main->>Store: close_storage()
    Note over Main: Shutdown complete
```

- **`validate_crypto_config()`**: In `ENVIRONMENT=production`, aborts startup if neither `KMS_KEY_ID` nor a non-default `SECRET_ENCRYPTION_KEY` is configured.
- **`validate_gateway_auth_config()`**: In `ENVIRONMENT=production` (when `INSECURE_NO_GATEWAY_AUTH=false`), aborts startup if `GATEWAY_SHARED_SECRET` is missing or shorter than 32 characters.

---

## 4. Environment Variable Mapping (`core/config.py`)

Core configuration variables loaded by `src/portico/core/config.py` and `src/portico/services/crypto.py` (see [README.md](../README.md#configuration--environment-variables) for the complete exhaustive list):

| Variable | Default | Required | Description |
| :--- | :--- | :---: | :--- |
| `ENVIRONMENT` (`ENV`) | `development` | Optional | Runtime environment (`development` / `production`) |
| `GATEWAY_SHARED_SECRET` | *(unset)* | **Prod** | Shared gateway secret (≥ 32 chars; Fail-Fast in production) |
| `GATEWAY_SHARED_SECRET_PREVIOUS` | *(unset)* | Optional | Previous shared secret accepted during rotation |
| `GATEWAY_SECRET_HEADER` | `X-Gateway-Secret` | Optional | Header name reported in auth error messages |
| `INSECURE_NO_GATEWAY_AUTH` | `false` | Optional | Bypass shared secret check (`true` for local dev only) |
| `INTERNAL_API_KEY` | *(unset)* | Recommended | Bearer token for `/v1/internal/*` cleanup APIs |
| `INTERNAL_API_KEY_PREVIOUS` | *(unset)* | Optional | Previous internal API key for rotation |
| `CRYPTO_PROVIDER` | `auto` | Optional | Envelope encryption provider (`auto` / `kms` / `local`) |
| `KMS_KEY_ID` | *(unset)* | **Prod*** | AWS KMS Key ID / ARN for envelope encryption |
| `SECRET_ENCRYPTION_KEY` | *(dev salt)* | **Prod*** | Local AES-256-GCM master secret (required in prod if `KMS_KEY_ID` is unset) |
| `DEFAULT_TENANT_ID` | `tenant_default` | Optional | Fallback tenant ID when omitted |
| `ALLOW_LOCAL_MCP_SERVERS` | `true` (dev) / `false` (prod) | Optional | Allow localhost/private IPs in SSRF validator (metadata IPs always blocked) |
| `ALLOWED_PRIVATE_NETWORKS` | `""` | Optional | Comma-separated allowlisted VPC CIDR ranges |
| `ALLOWED_PRIVATE_HOSTS` | `""` | Optional | Comma-separated allowlisted VPC hostnames |
| `ALLOWED_OAUTH_REDIRECT_URIS` | `""` | Recommended | Comma-separated allowlist of OAuth `redirect_uri` values |
| `STORAGE_BACKEND` | `sqlite` | Optional | Master store (`sqlite` / `dynamodb` / `firestore` / `cosmosdb`) |
| `CACHE_LAYER` | `two_tier` / `memory` | Optional | Cache mode (`two_tier` / `memory` / `valkey` / `none`) |
| `VALKEY_URL` (`REDIS_URL`) | `redis://localhost:6379/0` | Optional | Distributed L2 cache & OAuth state store URL |
| `ROOT_PATH` | `/gateway` | Optional | ASGI `root_path` behind reverse proxy |
| `OPENAPI_PATH` | `/openapi.json` | Optional | OpenAPI 3.1 schema path (empty/`none`/`false`/`null` disables) |
| `DOCS_PATH` / `REDOC_URL` / `SCALAR_URL` | *(disabled)* | Optional | Optional interactive API docs paths |
| `LOG_LEVEL` | `INFO` | Optional | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `MAX_SERVERS_PER_TENANT` | `50` | Optional | Maximum external MCP servers per tenant (`<= 0` disables) |
| `TOOL_CACHE_TTL_SECONDS` | `60` | Optional | Aggregated tool catalog cache TTL (seconds) |
| `EXTERNAL_MCP_TIMEOUT_SECONDS` | `5.0` | Optional | Default outbound HTTP timeout to external MCP servers (seconds) |
