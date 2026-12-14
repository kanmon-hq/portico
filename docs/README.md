# Portico — Internal Architecture & Specification Index

**English** | [日本語](ja/README.md)

This directory (`docs/`) contains the internal architecture specifications, FastMCP hub design, multi-cloud zero-ops storage schemas, external MCP dispatch architecture, per-user OAuth 3LO (Pattern B-1) specification, and operational runbooks for **Portico (MCP Gateway)**.

---

## Specification Index

| # | Document | Scope |
| :---: | :--- | :--- |
| **01** | [Gateway Architecture & FastMCP Hub](01_gateway_architecture.md) | Dual MCP SSE & REST interfaces, FastAPI lifespan, and environment variable mapping |
| **02** | [Multi-Cloud Zero-Ops Storage & Two-Tier Cache](02_mcp_database_schema.md) | SQLite, AWS DynamoDB (single-table), GCP Firestore, Azure Cosmos DB, tenant/user isolation, L1/L2 cache, and KMS envelope encryption |
| **03** | [Reference Demo Tools Specification (Archived)](03_builtin_tools_implementation.md) | Historical PoC reference spec (Slack / Google Workspace) and `MOCK_EXTERNAL_APIS` behavior |
| **04** | [External Custom MCP Server Management & Dynamic Dispatch](04_custom_server_dispatch.md) | External MCP server CRUD (`/v1/servers`), SSRF validation, parallel tool aggregation, and Streamable HTTP dispatch |
| **05** | [Per-User Authorization & OAuth B-1 Flow](05_user_auth_and_oauth_flow.md) | `credential_scope` (`tenant`/`user`), `tool_scopes`, Pattern B-1 OAuth 2.0 + MCP OAuth 2.1 Discovery/DCR, and PAT vaulting |
| **06** | [Zero-Downtime Secret Rotation Runbook](operation_secret_rotation.md) | Rotating `GATEWAY_SHARED_SECRET` and `INTERNAL_API_KEY` without downtime using AWS Secrets Manager & ECS Fargate |

---

## Related Links

- [Portico README](../README.md) ([日本語](../README.ja.md))
- [AGENTS.md — Technical Reference for Coding Agents](../AGENTS.md)
- [Contributing Guidelines](../CONTRIBUTING.md)
- [Security Policy](../SECURITY.md)
