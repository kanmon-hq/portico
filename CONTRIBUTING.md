# Contributing to Portico

Thank you for considering contributing to **Portico**!
Portico is a self-hosted, multi-tenant Model Context Protocol (MCP) gateway with per-user OAuth 3LO delegation, cryptographic tenant/user isolation, and SSRF protection. Bug reports, feature proposals, documentation improvements, and pull requests are all welcome.

> 日本語版は [CONTRIBUTING.ja.md](CONTRIBUTING.ja.md) を参照してください。

---

## Table of Contents

1. [Code of Conduct](#1-code-of-conduct)
2. [Development Workflow](#2-development-workflow)
3. [Local Development Setup](#3-local-development-setup)
4. [Architecture & Security Invariants](#4-architecture--security-invariants)
5. [Coding Standards](#5-coding-standards)
6. [Testing](#6-testing)
7. [Pull Request Checklist](#7-pull-request-checklist)

---

## 1. Code of Conduct

Please maintain a welcoming, respectful, and constructive environment for all contributors.

---

## 2. Development Workflow

- **Issues**: Open or check existing [GitHub Issues](https://github.com/kanmon-hq/portico/issues) before starting major changes.
- **Branches**: Branch from `main` using prefixes such as `feature/<name>`, `fix/<issue>`, `docs/<topic>`, or `refactor/<area>`.
- **Commit Messages**: Follow [Conventional Commits](https://www.conventionalcommits.org/) (`<type>(<scope>): <description>`, e.g. `feat(servers): ...`, `fix(validator): ...`, `docs: ...`, `test(auth): ...`, `chore(ci): ...`).

---

## 3. Local Development Setup

### Prerequisites

- **Python**: 3.14+
- **uv**: Fast Python package manager ([installation](https://github.com/astral-sh/uv))
- **Docker** & **Docker Compose** (optional, for Valkey/Redis or cloud emulators)

### Quick Start

```bash
git clone https://github.com/kanmon-hq/portico.git
cd portico

uv sync
cp .env.example .env

# Run locally (defaults to zero-ops SQLite storage)
uv run uvicorn portico.main:app --host 0.0.0.0 --port 8001 --reload
```

Verify probes in another terminal:

```bash
curl -i http://localhost:8001/livez
curl -i http://localhost:8001/readyz
```

---

## 4. Architecture & Security Invariants

```text
src/portico/
├── api/        # FastAPI routers (/v1/*, /v1/admin/*, ops) & dependencies
├── core/       # Configuration & FastMCP 4 hub
├── cache/      # Two-tier cache (L1: in-memory, L2: Valkey/Redis)
├── storage/    # Zero-ops backends (SQLite, DynamoDB, Firestore, Cosmos DB)
├── schemas/    # Pydantic request/response & RFC 9457 error schemas
└── services/   # Server lifecycle, OAuth 2.0/2.1, crypto, SSRF validator, audit, metrics
```

All contributions must preserve these security invariants:

1. **Constant-time secret verification**: Always use `secrets.compare_digest` for `X-Gateway-Secret` and `ADMIN_API_KEY`.
2. **Fail-Fast identity conflicts**: Never silently overwrite mismatched `X-Tenant-ID`/`tenant_id` or `X-User-ID`/`user_id`; return `403 Forbidden`.
3. **Admin API protection**: `/v1/admin/*` requires `ADMIN_API_KEY` (`Authorization: Bearer` or `X-Admin-Secret`) and fails closed (`401`) when unconfigured.
4. **No hardcoded fallback secrets**: Production startup must Fail-Fast when `GATEWAY_SHARED_SECRET` or encryption keys (`KMS_KEY_ID` / `SECRET_ENCRYPTION_KEY`) are missing.
5. **Strict per-user credential isolation**: Never fall back to tenant credentials when `credential_scope == "user"`. Bind `(tenant_id, user_id)` in envelope encryption context.
6. **SSRF validation**: Every external MCP and OAuth URL must pass `validate_mcp_url()`, and cloud metadata IPs (`169.254.169.254`, `100.100.100.200`) must always be blocked.
7. **Structured audit logging**: Every tool execution must emit a `portico.audit` event without leaking raw tokens or secrets.

---

## 5. Coding Standards

Portico uses [Ruff](https://github.com/astral-sh/ruff) for linting and formatting:

```bash
uv run ruff format .
uv run ruff check .
```

- Use `from __future__ import annotations` and explicit type hints.
- Use `async` / `await` for all network and storage I/O (`httpx.AsyncClient` with explicit timeouts).
- Never expose raw stack traces or secrets in API responses or logs.

---

## 6. Testing

```bash
uv run pytest
uv run pytest --cov=portico --cov-report=term-missing
```

- Unit tests must run offline without external SaaS dependencies (use SQLite `:memory:` and mocks).
- Cover both happy paths and security edge cases (SSRF, auth failure, scope checks, timeouts).

---

## 7. Pull Request Checklist

- [ ] Rebased on or merged with the latest `main`
- [ ] `uv run pytest` passes
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass
- [ ] Tests added or updated for new behavior/fixes
- [ ] Commits follow Conventional Commits
- [ ] No hardcoded fallback secrets or leaked credentials
- [ ] Documentation updated (`README.md`, `docs/`, `llms.txt`) if applicable
