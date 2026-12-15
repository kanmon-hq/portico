# AGENTS.md — Portico Technical Reference

Compact, codebase-verified technical specification for coding agents, contributors, and MCP client integrators working with **Portico** (`https://github.com/kanmon-hq/portico`).

---

## 1. Project Identity & Stack

- **Role**: Self-hosted, multi-tenant **Model Context Protocol (MCP) gateway** aggregating external MCP servers behind a single authenticated endpoint with per-user OAuth 3LO delegation, cryptographic tenant/user isolation, and SSRF protection.
- **Runtime**: Python `>=3.14`, FastAPI (`>=0.168.0`), FastMCP 4 (`>=4.2.9`), Uvicorn (`portico.main:app`, port `8001`), `httpx`, `pydantic`, `cryptography`, `aiosqlite`, `redis`, `cachetools`.
- **Packaging**: `uv` + Hatchling (`pyproject.toml`, `fallback-version = "1.1.0"`). Optional extras: `dynamodb` (`boto3`), `firestore` (`google-cloud-firestore`), `cosmos` (`azure-cosmos`), `all`. Multi-arch Docker image: `ghcr.io/kanmon-hq/portico` (`linux/amd64`, `linux/arm64`).
- **License**: `MPL-2.0` (`LICENSE`).
- **Companion Systems**: Designed to sit behind **Tollgate** (API key auth & rate-limiting proxy) inside a private VPC; UI console package `@kanmon-hq/portico-ui`.

### Module Map (`src/portico/`)

| Path | Responsibility |
| :--- | :--- |
| `main.py` | FastAPI app factory, lifespan (`validate_crypto_config`, `validate_gateway_auth_config`, `init_storage`, `close_storage`), OpenAPI/Scalar docs, mounts `gateway_mcp.http_app(transport="sse")` at `/v1`. |
| `core/config.py` | All environment variable parsing, secret rotation helpers, Fail-Fast `validate_gateway_auth_config()`. |
| `core/fastmcp_hub.py` | `gateway_mcp = FastMCP("IT Context MCP Gateway")`, dynamic `tools/list` & `tools/call` handlers, SSE context extraction (`get_current_mcp_context`). |
| `api/deps.py` | `verify_gateway_secret`, `get_request_context`, `require_user_id`, `require_admin_api_key`, `get_scopes`. |
| `api/router.py` | Combines `ops.router`, `/v1/admin` (`admin.router`), and `/v1` (`servers.router`). |
| `api/routes/servers.py` | Tenant/user-facing server CRUD, credential expirations, per-user credentials, OAuth B-1 (`authorize`/`exchange`), tool catalog & sync execution. |
| `api/routes/admin.py` | Admin APIs (`/v1/admin/servers*`, `/v1/admin/tools*`, `/v1/admin/tenants*`) unified with Tollgate & Kura. |
| `api/routes/ops.py` | `/healthz`, `/livez`, `/readyz`, `/metrics`. |
| `services/server_service.py` | Server lifecycle, parallel tool aggregation, namespacing, scope authorization, OAuth2 token auto-refresh, runtime SSRF re-check, tool dispatch. |
| `services/oauth_service.py` | Pattern B-1 OAuth 2.0 + PKCE `S256`, MCP OAuth 2.1 Discovery (RFC 9728 / RFC 8414 / RFC 7591 DCR), one-time `state` management. |
| `services/crypto.py` | Envelope encryption (`KMSEnvelopeEncryptor`, `LocalEnvelopeEncryptor`), legacy `enc:v1:` decryption, `validate_crypto_config()`, auth header builder. |
| `services/url_validator.py` | `validate_mcp_url()` SSRF & DNS rebinding protection. |
| `services/audit.py` | Structured JSON `AUDIT_EVENT` logging to `portico.audit`. |
| `services/saas_limiter.py` | Standalone async token-bucket utility (`SaaSRateLimiter`; edge rate limiting is delegated to Tollgate). |
| `storage/` | `BaseServerRepository` + implementations: `sqlite.py`, `dynamodb.py`, `firestore.py`, `cosmos.py`, `factory.py`. |
| `cache/` | `BaseCache` + `memory_cache.py` (L1), `valkey_cache.py` (L2), `two_tier_cache.py` (L1+L2), `factory.py`. |
| `schemas/` | Pydantic models: `context.py`, `server.py`, `tools.py`, `error.py`. |

---

## 2. MCP Transport Specifications

### Inbound (Client → Portico)

1. **MCP SSE (`FastMCP 4`)**:
   - `GET /v1/sse` — Establishes SSE session; extracts auth & tenant/user/scope context from request headers/query params.
   - `POST /v1/messages` — JSON-RPC 2.0 messages for an active SSE session (`tools/list`, `tools/call`).
2. **Synchronous REST (No SSE Session Required)**:
   - `GET /v1/tools` — Aggregated tools list (scope-filtered).
   - `POST /v1/tools/sync` — Invalidates cache and refreshes tool catalog.
   - `POST /v1/tools/{tool_name}/call` — Body `{"parameters": {...}}`, returns `{"status", "tool_name", "result", "duration_ms"}`.
   - `POST /v1/tools/execute` — Body `{"tool_name": "...", "parameters": {...}}`.

### Outbound (Portico → External MCP Servers)

- **Protocol**: MCP JSON-RPC 2.0 over **Streamable HTTP** (`POST` to server `url` with `Accept: application/json, text/event-stream`, `Content-Type: application/json`, `User-Agent: portico-mcp-gateway/1.0`).
- **Response Parsing**: `_parse_mcp_response()` accepts standard JSON (`application/json`) and SSE streams (`text/event-stream`, extracting the last valid JSON-RPC `data:` payload).
- **Session Handshake Fallback**: On `tools/list`, if direct `POST` returns non-200 or JSON-RPC error, Portico sends `initialize` (`protocolVersion: "2025-03-26"`), captures `Mcp-Session-Id` header, and retries `tools/list` with `Mcp-Session-Id`.
- **Tool Namespacing**: `{server_slug}__{original_tool_name}` where `server_slug = re.sub(r"[^a-zA-Z0-9]+", "_", name.lower()).strip("_") or "ext"`. Dispatch resolves by aggregated catalog match first, then `{slug}__{orig}` / `{server_id}__{orig}` prefix match, then fallback scan (skipping unlinked `user`-scoped servers).
- **Timeouts**: Precedence is `tool.timeout_seconds` > `server.timeout_seconds` (validated `0 < x <= 300`) > `EXTERNAL_MCP_TIMEOUT_SECONDS` (default `5.0`). Timeout returns `504 Gateway Timeout`; upstream error returns `502 Bad Gateway`.

---

## 3. Authentication, Context & Fail-Fast Rules

### Gateway Shared Secret (Tollgate / Proxy Contract)

- **Verification**: `verify_gateway_secret()` checks `X-Gateway-Secret` (or fallback `Authorization`, stripping `Bearer ` prefix) against `[GATEWAY_SHARED_SECRET, GATEWAY_SHARED_SECRET_PREVIOUS]` using `secrets.compare_digest`.
- **Startup Fail-Fast**: In `ENVIRONMENT=production` with `INSECURE_NO_GATEWAY_AUTH=false`, startup raises `RuntimeError` if `GATEWAY_SHARED_SECRET` is unset or `< 32` characters.
- **Admin API Auth**: `/v1/admin/*` requires `Authorization: Bearer <token>` (or `X-Admin-Secret`) matching any comma-separated value in `ADMIN_API_KEY` or `ADMIN_API_KEY_PREVIOUS` (constant-time). If neither is configured, returns `401` (Fail-Fast). Unified with Tollgate & Kura.

### Request Context Headers & Conflict Rules

| Header | Query Fallback | Purpose |
| :--- | :--- | :--- |
| `X-Gateway-Secret` | — | Shared secret (or `Authorization: Bearer <secret>`) |
| `X-Tenant-ID` | `tenant_id` | Tenant identifier (defaults to `DEFAULT_TENANT_ID`) |
| `X-User-ID` | `user_id` | End-user identifier (required for `credential_scope="user"` & `/user-credentials`, `/oauth/*`) |
| `X-Scopes` / `X-Scope` | `scopes` (SSE) | Comma- or space-separated granted scopes; omitted = unrestricted (`None`) |
| `X-Key-ID`, `X-Key-Prefix`, `X-Service-ID` | — | Tollgate key metadata (`is_proxied = bool(x_tenant_id and x_key_id)` in REST, `bool(key_id)` in SSE) |
| `X-Request-ID` | — | Tracing ID forwarded downstream & logged in `portico.audit` |
| `Idempotency-Key` / `X-Idempotency-Key` | — | Forwarded downstream as `Idempotency-Key` & logged |
| `X-Workflow-Execution-ID` / `X-Workflow-Run-ID` | — | Forwarded downstream as `X-Workflow-Execution-ID` & logged |

- **Fail-Fast Conflict Checks**:
  - `X-Tenant-ID` != query `tenant_id` → **`403 Forbidden`** (`Tenant ID conflict`).
  - `X-User-ID` != query `user_id` → **`403 Forbidden`** (`User ID conflict`).
- **Scope Matching (`check_scope_authorized`)**:
  - Passes if `client_scopes is None`, `required_scopes` is empty, `"*"` or `"admin"` is in `client_scopes`, exact match, or prefix wildcard (`"drive:*"` matches `"drive:read"`).
  - Enforced at both server level (`server.scopes`) and tool level (`server.tool_scopes[orig_name]` / `[namespaced_name]`). Unauthorized call returns **`403 Forbidden`**.

---

## 4. Per-User OAuth 3LO (Pattern B-1) & User Credentials

### `credential_scope` Semantics

- `"tenant"` (default): Credentials stored on server record, encrypted with `{"tenant_id": tid, "purpose": "mcp_auth"}`.
- `"user"`: Server record stores only OAuth client config (never shared tokens). User tokens live in `user_credentials` encrypted with `{"tenant_id": tid, "user_id": uid, "purpose": "mcp_user_auth"}`.
- **Zero Fallback (Confused Deputy Prevention)**:
  - Calling a `user`-scoped server without `X-User-ID` → `401 Unauthorized`.
  - Calling a `user`-scoped server when the user has no credential → `401 Unauthorized` with structured `detail`:
    ```json
    {
      "error_code": "user_auth_required",
      "message": "User authentication is required for MCP server '<name>'.",
      "server_id": "<server_id>",
      "server_name": "<name>",
      "auth_flow": "oauth | manual_token"
    }
    ```

### Three User-Scoped Auth Flows

1. **Manual API Key / PAT / Custom Headers**: `PUT /v1/servers/{server_id}/user-credentials` (`auth_type`: `bearer` | `api_key` | `custom`, `auth_token`, `auth_header_name`, `custom_headers`, `expires_at`).
2. **Classic OAuth 2.0 (+ PKCE `S256`)**: Server configured with `auth_type="oauth2"`, `oauth_authorize_url`, `oauth_token_url`, `oauth_client_id`, `oauth_client_secret`, `oauth_scopes`.
3. **MCP Standard OAuth 2.1 Discovery (+ PKCE `S256` + RFC 7591 DCR)**: Server configured with `auth_type="oauth2"`, `oauth_discovery=true` (or omitted URLs):
   - Probes server URL for `401 WWW-Authenticate: ... resource_metadata="..."`, then `GET {origin}/.well-known/oauth-protected-resource{path}` and `{origin}/.well-known/oauth-protected-resource` (RFC 9728).
   - Fetches Authorization Server Metadata from `{as_origin}/.well-known/oauth-authorization-server{as_path}`, `openid-configuration` variants (RFC 8414).
   - If `oauth_client_id` is unset and `registration_endpoint` exists, executes RFC 7591 DCR (`token_endpoint_auth_method: "none"`) and persists discovered endpoints & client credentials encrypted on the server record.

### Pattern B-1 Flow & Security Invariants

1. Parent app calls `POST /v1/servers/{id}/oauth/authorize` (`redirect_uri`, optional `scopes`) with `X-Tenant-ID` + `X-User-ID`.
2. Portico validates `redirect_uri` against `ALLOWED_OAUTH_REDIRECT_URIS` (`403` if unlisted), generates `state = secrets.token_urlsafe(32)` and PKCE `S256` `(code_verifier, code_challenge)`, stores state payload in cache (`oauth_state:{state}`, TTL `600s`), and returns `{authorize_url, state, expires_in}`.
3. User authorizes at external IdP → IdP redirects to parent app callback → parent app calls `POST /v1/servers/{id}/oauth/exchange` (`code`, `state`, optional `redirect_uri`).
4. Portico reads and **immediately deletes** `oauth_state:{state}` (one-time consumption), verifies `(tenant_id, user_id, server_id)` exact match (`403` on mismatch), validates `redirect_uri` match (`403` on mismatch), SSRF-validates `token_url`, exchanges code + `code_verifier`, encrypts tokens under `(tenant_id, user_id)`, saves to `user_credentials`, and invalidates `tools:{tenant_id}:{user_id}` and `tools:{tenant_id}`.
5. **Auto-Refresh**: `_refresh_oauth_token_if_needed()` refreshes `oauth2` tokens whenever `expires_at` is `< 300s` away (or `access_token` is missing) and writes re-encrypted tokens back to storage.

---

## 5. Storage Schemas, Encryption & Cache Layout

### Master Storage Backends (`STORAGE_BACKEND`)

Portico does **not** use PostgreSQL or PostgreSQL RLS. It isolates tenants and users via partitioned keys across 4 zero-ops backends:

| Backend | Servers Storage | User Credentials Storage |
| :--- | :--- | :--- |
| `sqlite` | Table `portico_custom_servers`, `PRIMARY KEY (tenant_id, id)`, unique index `(tenant_id, url)` | Table `portico_user_credentials`, `PRIMARY KEY (tenant_id, user_id, server_id)`, index `(tenant_id, server_id)` |
| `dynamodb` | Single table (`DYNAMODB_TABLE_NAME`): `PK = TENANT#<tid>`, `SK = SERVER#<sid>` | Same table: `PK = TENANT#<tid>#USER#<uid>`, `SK = CRED#<sid>`, `entity_type = "user_credential"` |
| `firestore` | Collection `{FIRESTORE_COLLECTION}`, doc ID `{tid}_{sid}` | Collection `{FIRESTORE_COLLECTION}_user_credentials`, doc ID `{tid}__{uid}__{sid}` |
| `cosmosdb` | Container `{COSMOSDB_CONTAINER}`, partition key `/tenant_id`, doc ID `{tid}_{sid}` | Same container, partition key `/tenant_id`, doc ID `cred:{uid}:{sid}`, `doc_type = "user_credential"` |

Server deletion cascades to delete all associated `user_credentials` for `(tenant_id, server_id)`.

### Envelope Encryption (`src/portico/services/crypto.py`)

- **Cipher**: AES-256-GCM (12-byte random nonce, 256-bit per-record DEK).
- **Formats**:
  - `enc:v2:kms:<b64url_key_id>:v1:<b64_enc_dek>:<b64_nonce>:<b64_ciphertext>` (AWS KMS `GenerateDataKey` / `Decrypt`).
  - `enc:v2:local:<b64url_key_id>:v1:<b64_enc_dek>:<b64_nonce>:<b64_ciphertext>` (KEK derived via `HMAC-SHA256(master, "kek:<key_id>:<sorted_context_json>")`).
  - `enc:v1:<b64_nonce>:<b64_ciphertext>` (legacy read-only compatibility for tenant configs only; never accepted for `user_id` configs).
- **Encryption Context**:
  - Tenant credentials: `{"tenant_id": "<tid>", "purpose": "mcp_auth"}`.
  - User credentials: `{"tenant_id": "<tid>", "user_id": "<uid>", "purpose": "mcp_user_auth"}` (strict decryption, zero fallback).
- **Startup Fail-Fast**: In `ENVIRONMENT=production`, raises `RuntimeError` if neither `KMS_KEY_ID` nor a non-default `SECRET_ENCRYPTION_KEY` is set.

### Two-Tier Cache (`CACHE_LAYER`)

- **L1**: Process-local `cachetools.TTLCache` (`CACHE_L1_MAXSIZE`, `CACHE_L1_TTL_SECONDS`).
- **L2**: Valkey / Redis via `redis.asyncio` (`VALKEY_URL`, `CACHE_L2_TTL_SECONDS`).
- **Keys**: `servers:{tenant_id}`, `tools:{tenant_id}`, `tools:{tenant_id}:{user_id}`, `oauth_state:{state}`.

---

## 6. SSRF Protection Rules (`src/portico/services/url_validator.py`)

`validate_mcp_url(url, allow_local=ALLOW_LOCAL_MCP_SERVERS)` is enforced at: (1) `ServerCreateRequest` validation, (2) `ServerUpdateRequest` validation, (3) `add_external_server` probe, (4) runtime `get_aggregated_tools` & `dispatch_tool_call` (DNS rebinding defense), and (5) `discover_oauth_metadata`, `_register_dcr_client`, and `exchange_oauth_code`.

- Allowed schemes: `http`, `https` only.
- **Unconditionally blocked IPs** (even if `allow_local=True` or allowlisted): `169.254.169.254`, `100.100.100.200`.
- Resolves all addresses via `socket.getaddrinfo(hostname, None)` and unwraps IPv4-mapped IPv6 (`::ffff:x.x.x.x`).
- When `allow_local=False` (default in `production`):
  - Blocks `localhost`, `127.0.0.1`, `::1`, `metadata.google.internal`.
  - Blocks `is_unspecified` (`0.0.0.0`, `::`) and `is_loopback`.
  - Permits private IPs **only** if hostname matches `ALLOWED_PRIVATE_HOSTS` or IP falls within `ALLOWED_PRIVATE_NETWORKS` CIDRs.
  - Otherwise blocks `is_private`, `is_link_local`, `is_multicast`, `is_reserved`, and `not is_global`.

---

## 7. Complete Endpoint Table

| Method | Path | Auth | Handler |
| :--- | :--- | :--- | :--- |
| `GET` | `/v1/sse` | `X-Gateway-Secret` | `fastmcp_hub.gateway_mcp` |
| `POST` | `/v1/messages` | Active SSE session | `fastmcp_hub.gateway_mcp` |
| `GET` | `/v1/servers` | `X-Gateway-Secret` | `routes/servers.py:list_servers` |
| `POST` | `/v1/servers` | `X-Gateway-Secret` | `routes/servers.py:register_server` |
| `PATCH` | `/v1/servers/{server_id}` | `X-Gateway-Secret` | `routes/servers.py:patch_server` |
| `DELETE` | `/v1/servers/{server_id}` | `X-Gateway-Secret` | `routes/servers.py:delete_server` |
| `GET` | `/v1/servers/credentials/expirations` | `X-Gateway-Secret` | `routes/servers.py:list_credential_expirations` |
| `PUT` | `/v1/servers/{server_id}/user-credentials` | `X-Gateway-Secret` + `X-User-ID` | `routes/servers.py:upsert_user_credentials` |
| `GET` | `/v1/servers/{server_id}/user-credentials/status` | `X-Gateway-Secret` + `X-User-ID` | `routes/servers.py:get_user_credentials_status_endpoint` |
| `DELETE` | `/v1/servers/{server_id}/user-credentials` | `X-Gateway-Secret` + `X-User-ID` | `routes/servers.py:delete_user_credentials` |
| `POST` | `/v1/servers/{server_id}/oauth/authorize` | `X-Gateway-Secret` + `X-User-ID` | `routes/servers.py:oauth_authorize` |
| `POST` | `/v1/servers/{server_id}/oauth/exchange` | `X-Gateway-Secret` + `X-User-ID` | `routes/servers.py:oauth_exchange` |
| `GET` | `/v1/tools` | `X-Gateway-Secret` | `routes/servers.py:list_tools` |
| `POST` | `/v1/tools/sync` | `X-Gateway-Secret` | `routes/servers.py:sync_tools` |
| `POST` | `/v1/tools/{tool_name}/call` | `X-Gateway-Secret` | `routes/servers.py:execute_tool_by_name` |
| `POST` | `/v1/tools/execute` | `X-Gateway-Secret` | `routes/servers.py:execute_tool_generic` |
| `GET` | `/v1/admin/servers` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_list_servers` |
| `POST` | `/v1/admin/servers` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_register_server` |
| `PATCH` | `/v1/admin/servers/{tenant_id}/{server_id}` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_patch_server` |
| `DELETE` | `/v1/admin/servers/{tenant_id}/{server_id}` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_delete_server` |
| `GET` | `/v1/admin/servers/credentials/expirations` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_list_credential_expirations` |
| `GET` | `/v1/admin/tools` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_list_tools` |
| `POST` | `/v1/admin/tools/sync` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_sync_tools` |
| `GET` | `/v1/admin/tenants` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_list_tenants` |
| `DELETE` | `/v1/admin/tenants/{tenant_id}` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_delete_all_servers` |
| `DELETE` | `/v1/admin/tenants/{tenant_id}/users/{user_id}` | `Bearer <ADMIN_API_KEY>` | `routes/admin.py:admin_delete_all_user_credentials` |
| `GET` | `/livez`, `/readyz`, `/healthz`, `/metrics` | None | `routes/ops.py` |
| `GET` | `/openapi.json` (plus optional `/docs`, `/redoc`, `/scalar`) | None | `main.py` |

---

## 8. Environment Variables (Exhaustive)

| Variable | Alias | Default | Notes |
| :--- | :--- | :--- | :--- |
| `ENVIRONMENT` | `ENV` | `development` | `development` \| `production` |
| `LOG_LEVEL` | — | `INFO` | `DEBUG` \| `INFO` \| `WARNING` \| `ERROR` |
| `CORS_ALLOWED_ORIGINS` | — | `""` | Comma-separated allowed origins or `*`; disabled when empty |
| `ROOT_PATH` | — | `""` | FastAPI `root_path` |
| `OPENAPI_PATH` | — | `""` | Disabled when empty; e.g. `/openapi.json` |
| `DOCS_PATH` | — | `""` | Scalar API Reference UI path (e.g. `/docs`); disabled when empty |
| `REDOC_URL` | — | `None` | ReDoc UI path |
| `SCALAR_URL` | `SCALAR_DOCS_URL` | `None` | Scalar UI path |
| `GATEWAY_SHARED_SECRET` | — | `None` | Prod required, >= 32 chars unless `INSECURE_NO_GATEWAY_AUTH=true` |
| `GATEWAY_SHARED_SECRET_PREVIOUS` | — | `None` | Rotation previous secret |
| `GATEWAY_SECRET_HEADER` | — | `X-Gateway-Secret` | Reported header name |
| `INSECURE_NO_GATEWAY_AUTH` | — | `false` | Dev-only auth bypass |
| `DEFAULT_TENANT_ID` | — | `tenant_default` | Fallback tenant |
| `ADMIN_API_KEY` | — | `None` | Bearer / `X-Admin-Secret` token(s) for `/v1/admin/*` (comma-separated) |
| `ADMIN_API_KEY_PREVIOUS` | — | `None` | Rotation previous admin key(s) |
| `CRYPTO_PROVIDER` | — | `auto` | `auto` \| `kms` \| `local` |
| `SECRET_ENCRYPTION_KEY` | — | *(dev salt)* | Prod required if `KMS_KEY_ID` unset |
| `KMS_KEY_ID` | — | `None` | AWS KMS Key ID / ARN |
| `KMS_ENDPOINT_URL` | — | `None` | Custom KMS endpoint |
| `ALLOW_LOCAL_MCP_SERVERS` | — | `true` (dev) / `false` (prod) | SSRF local/private bypass (metadata IPs always blocked) |
| `ALLOWED_PRIVATE_NETWORKS` | — | `""` | Comma-separated allowed private CIDRs |
| `ALLOWED_PRIVATE_HOSTS` | — | `""` | Comma-separated allowed private hostnames |
| `ALLOWED_OAUTH_REDIRECT_URIS` | — | `""` | Comma-separated OAuth callback URI allowlist |
| `MOCK_EXTERNAL_APIS` | — | `true` (dev) / `false` (prod) | `/healthz` flag & dev/mock unresolvable-DNS relaxation |
| `MAX_SERVERS_PER_TENANT` | — | `50` | `429` above limit (`<= 0` disables) |
| `TOOL_CACHE_TTL_SECONDS` | — | `60` | Aggregated tools cache TTL |
| `EXTERNAL_MCP_TIMEOUT_SECONDS` | — | `5.0` | Default outbound HTTP timeout (s) |
| `STORAGE_BACKEND` | — | `sqlite` | `sqlite` \| `dynamodb` \| `firestore` \| `cosmosdb` |
| `SQLITE_PATH` | — | `portico.db` | SQLite path or `:memory:` |
| `DYNAMODB_TABLE_NAME` | — | `portico_servers` | DynamoDB table name |
| `AWS_REGION` | `AWS_DEFAULT_REGION` | `ap-northeast-1` | Region for DynamoDB & KMS |
| `DYNAMODB_ENDPOINT` | `AWS_ENDPOINT_URL_DYNAMODB`, `AWS_ENDPOINT_URL` | `None` | Custom DynamoDB endpoint |
| `FIRESTORE_COLLECTION` | — | `portico_servers` | Firestore servers collection |
| `FIRESTORE_PROJECT_ID` | — | `None` | GCP project ID |
| `FIRESTORE_DATABASE_ID` | `FIRESTORE_DATABASE` | `(default)` | GCP Firestore database ID |
| `COSMOSDB_CONNECTION_STRING` | — | `None` | Cosmos DB connection string (alternative to endpoint + key) |
| `COSMOSDB_ENDPOINT` | — | `None` | Cosmos DB URI (required if `COSMOSDB_CONNECTION_STRING` unset) |
| `COSMOSDB_KEY` | — | `None` | Cosmos DB primary key (required if `COSMOSDB_CONNECTION_STRING` unset) |
| `COSMOSDB_DATABASE` | — | `portico_db` | Cosmos DB database name |
| `COSMOSDB_CONTAINER` | — | `portico_servers` | Cosmos DB container name |
| `CACHE_LAYER` | — | `two_tier` (if Valkey/Redis URL set) else `memory` | `two_tier` \| `memory` \| `valkey` (`redis`) \| `none` |
| `VALKEY_URL` | `REDIS_URL` | `redis://localhost:6379/0` | L2 cache & OAuth state store URL |
| `CACHE_L1_TTL_SECONDS` | — | `30` | L1 TTL (s) |
| `CACHE_L1_MAXSIZE` | — | `1000` | L1 max entries |
| `CACHE_L2_TTL_SECONDS` | — | `300` | L2 default TTL (s) |

---

## 9. Development Commands & Contribution Constraints

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run pytest --cov=portico --cov-report=term-missing
```

### Mandatory Security Invariants for Agents Editing This Repo

1. **No hardcoded fallback secrets**: Never add hardcoded default secrets that allow auth to succeed in production. Keep Fail-Fast checks in `validate_gateway_auth_config()` and `validate_crypto_config()`.
2. **Constant-time secret comparison**: Always use `secrets.compare_digest` for `X-Gateway-Secret` and `ADMIN_API_KEY`.
3. **Fail-Fast identity conflicts**: Never silently overwrite mismatched `X-Tenant-ID`/`tenant_id` or `X-User-ID`/`user_id`; always return `403 Forbidden`.
4. **Strict per-user credential isolation**: Never fall back to tenant-shared credentials when `credential_scope == "user"`. Always bind `(tenant_id, user_id)` in envelope encryption context.
5. **SSRF validation on all outbound URLs**: Every external MCP and OAuth URL must pass `validate_mcp_url()`, and cloud metadata IPs (`169.254.169.254`, `100.100.100.200`) must never be bypassable.
6. **Audit logging**: Every tool dispatch path must emit a structured `portico.audit` `AUDIT_EVENT` without leaking raw tokens or secrets.
