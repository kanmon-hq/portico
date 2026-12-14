# Portico — Per-User Authorization & OAuth Delegation (Pattern B-1) Specification

**English** | [日本語](ja/05_user_auth_and_oauth_flow.md)

This document specifies how **Portico** enables B2B multi-tenant platforms to register external MCP servers at the tenant level while isolating access permissions and personal credentials (OAuth 2.0, MCP OAuth 2.1 Discovery/DCR, or API keys/PATs) per end user.

---

## Table of Contents

- [1. Design Principles & Separation of Concerns](#1-design-principles--separation-of-concerns)
- [2. Data Model Extensions](#2-data-model-extensions)
  - [2.1. Server Definition (`ServerCreateRequest` / `ServerResponse`)](#21-server-definition-servercreaterequest--serverresponse)
  - [2.2. Per-User Credential Store (`user_credentials`)](#22-per-user-credential-store-user_credentials)
  - [2.3. Envelope Encryption Context (AAD / KMS `EncryptionContext`)](#23-envelope-encryption-context-aad--kms-encryptioncontext)
- [3. Request Context & Authorization Rules (Fail-Fast)](#3-request-context--authorization-rules-fail-fast)
- [4. Per-User Connection Flows (Pattern B-1 × 3 Auth Methods)](#4-per-user-connection-flows-pattern-b-1--3-auth-methods)
  - [4.1. End-to-End OAuth B-1 Sequence](#41-end-to-end-oauth-b-1-sequence)
  - [4.2. Method 1: Per-User API Key / PAT / Custom Headers](#42-method-1-per-user-api-key--pat--custom-headers)
  - [4.3. Method 2: Classic OAuth 2.0 (+ PKCE `S256`)](#43-method-2-classic-oauth-20--pkce-s256)
  - [4.4. Method 3: MCP Standard OAuth 2.1 Discovery (+ PKCE `S256` / RFC 7591 DCR)](#44-method-3-mcp-standard-oauth-21-discovery--pkce-s256--rfc-7591-dcr)
  - [4.5. OAuth State & PKCE Security Requirements](#45-oauth-state--pkce-security-requirements)
- [5. REST API Specification](#5-rest-api-specification)
- [6. Cache Isolation & Audit Logging](#6-cache-isolation--audit-logging)
- [7. Portico UI (`@kanmon-hq/portico-ui`) Integration](#7-portico-ui-kanmon-hqportico-ui-integration)

---

## 1. Design Principles & Separation of Concerns

Portico does **not** maintain user accounts or an RBAC database. Instead, it acts as a dedicated gateway that trusts the identity context resolved by the parent B2B service / Tollgate and focuses on secure credential custody, authorization enforcement, and proxied tool execution.

| Component | Responsibilities | Data Held |
| :--- | :--- | :--- |
| **Parent B2B Service / Tollgate** | End-user authentication, role-to-scope mapping, thin OAuth callback endpoint | Users, roles, tenant memberships, browser sessions |
| **Portico (Private VPC)** | Tenant MCP server registry, encrypted per-user credential storage, OAuth `authorize`/`exchange`/refresh, server & tool scope checks, audit logging | Server configs, OAuth Client Secrets, encrypted user tokens |
| **External MCP Server** | Tool discovery (`tools/list`) and execution (`tools/call`) | External SaaS data and upstream ACLs |

### Adopted Pattern: Pattern B-1 (Parent Callback + Portico Exchange)
- **Zero token exposure to parent app**: OAuth `client_secret`, `access_token`, and `refresh_token` never pass through the parent service — they stay strictly inside Portico.
- **No public internet exposure for Portico**: Portico remains inside a private VPC; the parent web app exposes a single thin `/oauth/callback` route.
- **Unified model**: Classic OAuth 2.0, MCP OAuth 2.1 Discovery (+ DCR), and manual API key / PAT registration are handled through a single consistent model.

---

## 2. Data Model Extensions

### 2.1. Server Definition (`ServerCreateRequest` / `ServerResponse`)

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `credential_scope` | `"tenant" \| "user"` | `"tenant"` | Credential scope: `"tenant"` (shared token) or `"user"` (per-user credentials) |
| `tool_scopes` | `dict[str, list[str]]` | `{}` | Additional required scopes per tool (`original_name` or namespaced), e.g. `{"delete_file": ["drive:admin"]}` |
| `oauth_authorize_url` | `str \| None` | `None` | Authorization endpoint URL for classic OAuth 2.0 (`auth_type="oauth2"`) |
| `oauth_token_url` | `str \| None` | `None` | Token exchange & refresh endpoint URL |
| `oauth_client_id` | `str \| None` | `None` | OAuth client ID |
| `oauth_client_secret` | `str \| None` | `None` | OAuth client secret (stored envelope-encrypted) |
| `oauth_scopes` | `list[str]` | `[]` | Default OAuth scopes requested from the external IdP |
| `oauth_discovery` | `bool` | `False` | Enables MCP OAuth 2.1 `.well-known` discovery (RFC 9728 / RFC 8414 / RFC 7591 DCR) |

When `credential_scope == "user"` and `auth_type == "oauth2"`, the server record stores **only OAuth client configuration**; end-user access/refresh tokens are stored exclusively in `user_credentials`.

### 2.2. Per-User Credential Store (`user_credentials`)

Unique key: **`(tenant_id, user_id, server_id)`**, implemented uniformly across all 4 storage backends:

| Field | Type | Description |
| :--- | :--- | :--- |
| `tenant_id` | `str` | Tenant identifier |
| `user_id` | `str` | End-user identifier (from parent service `X-User-ID`) |
| `server_id` | `str` | Target external MCP server ID |
| `auth_type` | `str` | `bearer`, `api_key`, `custom`, or `oauth2` |
| `encrypted_auth_config` | `str` | Envelope-encrypted JSON (`headers`, `access_token`, `oauth_refresh_token`, `expires_at`, etc.) |
| `expires_at` | `str \| None` | Token expiration timestamp (ISO 8601) |
| `created_at` / `updated_at` | `str` | Timestamps (ISO 8601) |

#### Physical Backend Mapping
- **SQLite**: Table `portico_user_credentials` (`PRIMARY KEY (tenant_id, user_id, server_id)`, index on `(tenant_id, server_id)`).
- **AWS DynamoDB** (same single table): `PK = TENANT#{tenant_id}#USER#{user_id}`, `SK = CRED#{server_id}`, `entity_type = "user_credential"`.
- **GCP Cloud Firestore**: Collection `{FIRESTORE_COLLECTION}_user_credentials`, document ID `{tenant_id}__{user_id}__{server_id}`.
- **Azure Cosmos DB**: Same container partitioned by `/tenant_id`, document ID `cred:{user_id}:{server_id}`, `doc_type = "user_credential"`.

### 2.3. Envelope Encryption Context (AAD / KMS `EncryptionContext`)

User credentials bind both `tenant_id` and `user_id` into the encryption context:

```json
{"tenant_id": "<tenant_id>", "user_id": "<user_id>", "purpose": "mcp_user_auth"}
```

Decryption for `user_id` credentials is strict with **zero fallback** (legacy `enc:v1:` and cross-tenant/cross-user contexts are rejected).

---

## 3. Request Context & Authorization Rules (Fail-Fast)

### 3.1. `X-User-ID` Resolution & Conflict Validation
- `RequestContext` carries `user_id: str | None`.
- If both `X-User-ID` header and `user_id` query parameter are supplied and differ, Portico immediately rejects the request with **`403 Forbidden`** (`User ID conflict`).

### 3.2. Server-Level & Tool-Level Scope Enforcement
- Effective scopes for a tool merge `server.scopes` and `server.tool_scopes[tool_name]`.
- `GET /v1/tools` and MCP `tools/list` return only tools authorized by `X-Scopes`.
- `POST /v1/tools/{tool_name}/call`, `POST /v1/tools/execute`, and MCP `tools/call` enforce both server and tool scopes, returning **`403 Forbidden`** on insufficient scope.

### 3.3. Strict `credential_scope == "user"` Enforcement (Confused Deputy Prevention)
1. **Missing `X-User-ID`**: Immediately returns **`401 Unauthorized`**. Never falls back to tenant credentials.
2. **Unlinked User Credential**: Returns **`401 Unauthorized`** with a structured error payload:
   ```json
   {
     "detail": {
       "error_code": "user_auth_required",
       "message": "User authentication is required for MCP server 'Google Workspace MCP'.",
       "server_id": "ext-12345678",
       "server_name": "Google Workspace MCP",
       "auth_flow": "oauth"
     }
   }
   ```
   (`auth_flow` is `"oauth"` when `auth_type == "oauth2"`, otherwise `"manual_token"`.)
3. **OAuth2 Auto-Refresh**: When `expires_at` is within **300 seconds** (or `access_token` is absent), Portico automatically refreshes the token using `oauth_refresh_token` and writes the re-encrypted credential back to `user_credentials`.

---

## 4. Per-User Connection Flows (Pattern B-1 × 3 Auth Methods)

### 4.1. End-to-End OAuth B-1 Sequence

```mermaid
sequenceDiagram
    participant U as End User (Browser)
    participant App as Parent B2B Service
    participant P as Portico (Private VPC)
    participant V as Cache (Valkey / Memory)
    participant IdP as External IdP / MCP Auth Server

    U->>App: Click "Connect Google Workspace"
    App->>P: POST /v1/servers/{id}/oauth/authorize<br/>(X-Gateway-Secret, X-Tenant-ID, X-User-ID, redirect_uri)
    P->>P: Resolve endpoints (static config or .well-known Discovery + DCR)
    P->>V: Store oauth_state:{state} -> {tenant_id, user_id, server_id, code_verifier, redirect_uri} (TTL 600s)
    P-->>App: 200 { authorize_url, state, expires_in: 600 }
    App-->>U: 302 Redirect -> authorize_url
    U->>IdP: Sign in & grant scopes
    IdP-->>U: 302 Redirect -> App /oauth/callback?code=...&state=...
    U->>App: GET /oauth/callback?code=...&state=...
    App->>P: POST /v1/servers/{id}/oauth/exchange<br/>(X-Gateway-Secret, X-Tenant-ID, X-User-ID, code, state)
    P->>V: Get & immediately delete oauth_state:{state} (one-time)
    P->>P: Verify (tenant_id, user_id, server_id) & redirect_uri match (Fail-Fast 403)
    P->>IdP: POST token_endpoint (code + code_verifier + client_secret)
    IdP-->>P: access_token, refresh_token, expires_in
    P->>P: Encrypt under (tenant_id, user_id) & upsert user_credentials
    P-->>App: 200 { status: "connected", server_id, user_id, expires_at }
    App-->>U: Show "Connected" confirmation
```

### 4.2. Method 1: Per-User API Key / PAT / Custom Headers
- For external MCP servers that do not support OAuth (e.g. GitHub PATs or internal API keys).
- Parent app submits the user's token to `PUT /v1/servers/{server_id}/user-credentials`; Portico envelope-encrypts it under `(tenant_id, user_id)`.

### 4.3. Method 2: Classic OAuth 2.0 (+ PKCE `S256`)
- Admin configures `auth_type="oauth2"`, `credential_scope="user"`, `oauth_authorize_url`, `oauth_token_url`, `oauth_client_id`, `oauth_client_secret`, and `oauth_scopes`.
- `/oauth/authorize` generates a PKCE `S256` `(code_verifier, code_challenge)` pair and returns `authorize_url`.
- `/oauth/exchange` exchanges `code` + `code_verifier` (+ `client_secret` if configured) at `token_url`.

### 4.4. Method 3: MCP Standard OAuth 2.1 Discovery (+ PKCE `S256` / RFC 7591 DCR)
- Admin registers the server with `auth_type="oauth2"`, `credential_scope="user"`, and `oauth_discovery=true` (or omits `oauth_authorize_url` / `oauth_token_url`).
- On `/oauth/authorize`, Portico automatically executes:
  1. **RFC 9728 Protected Resource Metadata**: Probes the server URL for `401 WWW-Authenticate: ... resource_metadata="..."`, then checks `{origin}/.well-known/oauth-protected-resource{path}` and `{origin}/.well-known/oauth-protected-resource`.
  2. **RFC 8414 Authorization Server Metadata**: Fetches `{as_origin}/.well-known/oauth-authorization-server{as_path}` and `openid-configuration` variants to resolve `authorization_endpoint`, `token_endpoint`, and optional `registration_endpoint`.
  3. **RFC 7591 Dynamic Client Registration (DCR)**: If `oauth_client_id` is unset and `registration_endpoint` is advertised, registers `"Portico MCP Gateway"` (`token_endpoint_auth_method: "none"`) and persists the resolved endpoints and client credentials encrypted on the server record.

### 4.5. OAuth State & PKCE Security Requirements
- **Cryptographic `state`**: `secrets.token_urlsafe(32)` (256-bit entropy), `600s` TTL.
- **One-time consumption**: Deleted from cache immediately on `/oauth/exchange` to prevent replay attacks.
- **Strict binding (Fail-Fast `403`)**: `(tenant_id, user_id, server_id)` and `redirect_uri` must match the stored state exactly.
- **Redirect URI Allowlist**: When `ALLOWED_OAUTH_REDIRECT_URIS` is configured, unlisted `redirect_uri` values are rejected with `403 Forbidden`.
- **SSRF Validation**: Every discovered `authorization_endpoint`, `token_endpoint`, `registration_endpoint`, and exchanged `token_url` is validated through `validate_mcp_url()`.

---

## 5. REST API Specification

### Per-User Credentials & OAuth Endpoints (`X-Gateway-Secret` + `X-Tenant-ID` + `X-User-ID`)

| Method | Path | Description |
| :--- | :--- | :--- |
| `PUT` | `/v1/servers/{server_id}/user-credentials` | Store or update per-user API key / PAT / custom headers |
| `GET` | `/v1/servers/{server_id}/user-credentials/status` | Check connection status, `auth_flow`, and `expires_at` (no secrets returned) |
| `DELETE` | `/v1/servers/{server_id}/user-credentials` | Delete per-user credentials (disconnect) |
| `POST` | `/v1/servers/{server_id}/oauth/authorize` | Generate OAuth `authorize_url` and one-time `state` |
| `POST` | `/v1/servers/{server_id}/oauth/exchange` | Validate `state`, exchange `code`, and store encrypted user tokens |

### Internal Offboarding Endpoints (`Authorization: Bearer <INTERNAL_API_KEY>`)

| Method | Path | Description |
| :--- | :--- | :--- |
| `DELETE` | `/v1/internal/tenants/{tenant_id}/users/{user_id}` | Bulk-delete all per-user credentials for a departing user |
| `DELETE` | `/v1/internal/tenants/{tenant_id}` | Delete all tenant servers and cascade-delete associated user credentials |

---

## 6. Cache Isolation & Audit Logging

- **Per-User Cache Keys**: When `user_id` is present, tool catalogs are cached under `tools:{tenant_id}:{user_id}`. Updating/deleting user credentials or completing `/oauth/exchange` invalidates `tools:{tenant_id}:{user_id}` and `tools:{tenant_id}`.
- **Structured Audit Logs (`portico.audit`)**: Every tool execution logs `tenant_id`, `service_id`, `user_id`, `credential_scope` (`"tenant"` | `"user"`), `tool_name`, `success`, `duration_ms`, `request_id`, `idempotency_key`, `workflow_execution_id`, and `error`.

---

## 7. Portico UI (`@kanmon-hq/portico-ui`) Integration

- `<portico-console>` accepts a `user-id` attribute for per-user connection testing and status inspection.
- Server registration UI supports selecting `credential_scope` (`tenant` / `user`) and toggling classic OAuth 2.0 vs MCP OAuth 2.1 Discovery (`oauth_discovery`).
- Server and tool catalog views display `user_connected` status and allow initiating/revoking per-user PAT or OAuth connections.
