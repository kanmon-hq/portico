# Portico — External Custom MCP Server Management & Dynamic Dispatch Specification

**English** | [日本語](ja/04_custom_server_dispatch.md)

This document defines how **Portico (MCP Gateway)** registers, updates, aggregates, and dynamically dispatches tool calls to external custom MCP servers (such as internal Active Directory MCPs, corporate procurement systems, or third-party SaaS MCP servers) over Streamable HTTP JSON-RPC 2.0.

---

## Table of Contents

- [1. External MCP Integration Architecture](#1-external-mcp-integration-architecture)
- [2. Server Management REST API (`api/routes/servers.py`)](#2-server-management-rest-api-apiroutesserverspy)
  - [2.1. Register Server (`POST /v1/servers`)](#21-register-server-post-v1servers)
  - [2.2. List Servers (`GET /v1/servers`)](#22-list-servers-get-v1servers)
  - [2.3. Update Server (`PATCH /v1/servers/{server_id}`)](#23-update-server-patch-v1serversserver_id)
  - [2.4. Delete Server (`DELETE /v1/servers/{server_id}`)](#24-delete-server-delete-v1serversserver_id)
  - [2.5. Credential Expirations (`GET /v1/servers/credentials/expirations`)](#25-credential-expirations-get-v1serverscredentialsexpirations)
- [3. Dynamic Tool Aggregation & Caching](#3-dynamic-tool-aggregation--caching)
- [4. Dynamic Dispatch & Outbound Protocol](#4-dynamic-dispatch--outbound-protocol)

---

## 1. External MCP Integration Architecture

Portico operates as an authenticated reverse proxy and dynamic tool aggregator for external MCP servers over **Streamable HTTP** (`POST` JSON-RPC 2.0, parsing both `application/json` and `text/event-stream` responses).

```mermaid
flowchart TD
    ADMIN["Admin / Control Plane"] -->|"1. Register: POST /v1/servers"| API["servers.py (Registration Handler)"]
    API -->|"2. SSRF Check & tools/list Probe"| EXT["External Custom MCP Server"]
    API -->|"3. Envelope-Encrypt & Persist"| DB[("Master Store<br/>(SQLite / DynamoDB / Firestore / Cosmos DB)")]

    CLIENT["MCP Client (Claude / Cursor / LangGraph)"] -->|"4. tools/list (/v1/sse or GET /v1/tools)"| HUB["FastMCP Hub / REST API"]
    HUB -->|"5. Parallel Fetch & L1/L2 Cache"| EXT
    HUB -->|"6. Return Namespaced Tool Catalog"| CLIENT

    CLIENT -->|"7. tools/call (/v1/sse or POST /v1/tools/{name}/call)"| HUB
    HUB -->|"8. Scope Check, Runtime SSRF Check & Auth Proxy"| EXT
    EXT -->|"9. JSON / SSE Result"| HUB
    HUB -->|"10. Audit Log (portico.audit) & Return"| CLIENT
```

---

## 2. Server Management REST API (`api/routes/servers.py`)

### 2.1. Register Server (`POST /v1/servers`)

- **Required Headers**: `X-Gateway-Secret`, `X-Tenant-ID`
- **Request Example**:
  ```json
  {
    "name": "Internal Active Directory MCP",
    "url": "https://ad-mcp.internal.example.com/mcp",
    "auth_type": "bearer",
    "auth_token": "secret-token-xyz",
    "credential_scope": "tenant",
    "scopes": ["ad:read", "ad:write"],
    "tool_scopes": {
      "delete_user": ["ad:admin"]
    },
    "timeout_seconds": 15.0,
    "expires_at": "2027-01-01T00:00:00Z"
  }
  ```
- **Processing Steps**:
  1. Enforces `MAX_SERVERS_PER_TENANT` (returns `429 Too Many Requests` when exceeded).
  2. Runs `validate_mcp_url()` SSRF validation (blocks non-HTTP(S) schemes, cloud metadata IPs `169.254.169.254` / `100.100.100.200`, and private/loopback/non-global IPs unless explicitly allowlisted).
  3. Encrypts authentication config via AES-256-GCM envelope encryption bound to `{"tenant_id": "<tid>", "purpose": "mcp_auth"}` (when `credential_scope="user"`, only OAuth client config is stored on the server record; never shared tokens).
  4. Executes a `tools/list` JSON-RPC 2.0 connectivity probe (`status="active"` on HTTP `200`/`401`/`403`, else `"connected"`).
  5. Persists to the active storage backend and invalidates tenant caches.

### 2.2. List Servers (`GET /v1/servers`)

- Returns all external MCP servers registered for the caller's `X-Tenant-ID` (backed by L1/L2 cache `servers:{tenant_id}`).
- When `X-User-ID` is provided, populates `user_connected: true | false` for every server with `credential_scope="user"`.

### 2.3. Update Server (`PATCH /v1/servers/{server_id}`)

- Partially updates `name`, `url` (re-validated against SSRF), `auth_type`, `credential_scope`, `scopes`, `tool_scopes`, OAuth settings, `timeout_seconds`, and `expires_at`.
- Re-encrypts updated credentials and invalidates tenant tool/server caches.

### 2.4. Delete Server (`DELETE /v1/servers/{server_id}`)

- Deletes the server record, **cascade-deletes all associated `user_credentials`** for `(tenant_id, server_id)`, and invalidates caches.

### 2.5. Credential Expirations (`GET /v1/servers/credentials/expirations`)

- Returns expiration metadata (`server_id`, `server_name`, `auth_type`, `expires_at`, `days_remaining`, `is_expired`) for all servers in the tenant without ever exposing secret values.

---

## 3. Dynamic Tool Aggregation & Caching

`get_aggregated_tools(tenant_id, force_refresh=False, user_id=None)` (`src/portico/services/server_service.py`) crawls all registered external MCP servers in parallel (`asyncio.gather`):

1. **Runtime SSRF Re-Validation**: Re-checks every server URL via `validate_mcp_url()` before connecting to defend against DNS rebinding.
2. **Streamable HTTP & Session Handshake Fallback**:
   - Sends `POST` `tools/list` with `Accept: application/json, text/event-stream`.
   - If the server requires session initialization (non-200 or JSON-RPC error), Portico automatically sends `initialize` (`protocolVersion: "2025-03-26"`), captures the `Mcp-Session-Id` header, and retries `tools/list`.
3. **Tool Namespacing**:
   - Every external tool is exposed as `{server_slug}__{original_tool_name}` (e.g. `internal_active_directory_mcp__user_search`), where `server_slug = re.sub(r"[^a-zA-Z0-9]+", "_", name.lower()).strip("_") or "ext"`.
   - Merges server-level `scopes` with tool-specific `tool_scopes`.
4. **Scoped Cache Keys**:
   - Cached for `TOOL_CACHE_TTL_SECONDS` (default `60s`) under `tools:{tenant_id}:{user_id}` (when `user_id` is set) or `tools:{tenant_id}`.
   - Force refresh anytime via `POST /v1/tools/sync`.

---

## 4. Dynamic Dispatch & Outbound Protocol

When a tool is invoked via MCP SSE (`tools/call`) or synchronous REST (`POST /v1/tools/{tool_name}/call` or `POST /v1/tools/execute`), `dispatch_tool_call()` executes:

1. **Target Resolution**: Matches the tool in the aggregated catalog, then falls back to `{server_slug}__{orig}` / `{server_id}__{orig}` prefix matching, and finally a safe fallback scan (skipping unlinked `user`-scoped servers).
2. **Authorization & Scope Enforcement**:
   - Verifies both server-level `scopes` and per-tool `tool_scopes` against client `X-Scopes` (`*`, `admin`, exact match, or `prefix:*`); returns `403 Forbidden` on failure.
   - For `credential_scope="user"`, enforces `X-User-ID` presence and linked user credentials with **zero fallback** to tenant credentials (returns `401 Unauthorized` with `error_code: "user_auth_required"`).
3. **OAuth2 Auto-Refresh & Runtime SSRF Check**:
   - Refreshes OAuth2 access tokens automatically when expiring within 300 seconds and writes re-encrypted tokens back to storage.
   - Re-validates the target URL via `validate_mcp_url()` (DNS rebinding protection).
4. **Header Propagation & Timeout**:
   - Forwards `X-Request-ID`, `Idempotency-Key`, and `X-Workflow-Execution-ID` to the external MCP server.
   - Timeout precedence: `tool.timeout_seconds` > `server.timeout_seconds` (max `300s`) > `EXTERNAL_MCP_TIMEOUT_SECONDS` (default `5.0s`). Returns `504 Gateway Timeout` on timeout and `502 Bad Gateway` on upstream errors.
5. **Structured Audit Logging (`portico.audit`)**:
   - Always emits a JSON `AUDIT_EVENT` containing `timestamp`, `tool_name`, `duration_ms`, `success`, `tenant_id`, `user_id`, `credential_scope`, `key_id`, `service_id`, `request_id`, `idempotency_key`, `workflow_execution_id`, and `error` (never logging raw tokens).
