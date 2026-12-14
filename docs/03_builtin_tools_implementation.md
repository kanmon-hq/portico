# Portico — Reference Demo Tools Specification (Archived)

**English** | [日本語](ja/03_builtin_tools_implementation.md)

> [!NOTE]
> **Historical Reference**: In current Portico versions (`v1.1.0+`), built-in Slack and Google Workspace adapters have been removed from `src/portico/tools/` so that Portico operates purely as a tool-agnostic **Model Context Protocol (MCP)** gateway aggregating registered external MCP servers. The `MOCK_EXTERNAL_APIS` environment variable remains available (exposed in `/healthz` and used to relax unresolvable-hostname DNS errors in non-production/mock mode).

This document preserves the original PoC/demo reference specification for Slack and Google Workspace adapters and mock-mode behavior.

---

## Table of Contents

- [1. Reference Demo Tools Overview](#1-reference-demo-tools-overview)
- [2. Reference Parameter Contracts](#2-reference-parameter-contracts)
  - [2.1. Slack Adapter (`tools/slack_tool.py`)](#21-slack-adapter-toolsslack_toolpy)
  - [2.2. Google Workspace Adapter (`tools/google_tool.py`)](#22-google-workspace-adapter-toolsgoogle_toolpy)
- [3. Mock Mode Behavior (`MOCK_EXTERNAL_APIS=true`)](#3-mock-mode-behavior-mock_external_apistrue)

---

## 1. Reference Demo Tools Overview

| Module (Historical) | Tool Name | Demo Scenario | Target External API |
| :--- | :--- | :--- | :--- |
| `tools/slack_tool.py` | `slack_invite_user` | Invite new hire to Slack workspace | Slack Web API (`admin.users.invite` or SCIM) |
| `tools/slack_tool.py` | `slack_send_message` | Post welcome notification to a channel | Slack Web API (`chat.postMessage`) |
| `tools/google_tool.py` | `google_create_account` | Provision Google Workspace account | Google Admin SDK (`Directory.Users: insert`) |
| `tools/google_tool.py` | `google_assign_group` | Add user to department Google Group | Google Admin SDK (`Directory.Members: insert`) |

---

## 2. Reference Parameter Contracts

### 2.1. Slack Adapter (`tools/slack_tool.py`)

#### `slack_invite_user(email: str, channel: str = "#general")`
- **Parameters**:
  - `email`: Email address of the user to invite.
  - `channel`: Initial channel to join (default: `#general`).
- **Required Slack OAuth Scopes**: `users:read`, `users:write`, or `admin.users:write`.
- **Example Response JSON**:
  ```json
  {
    "status": "invited",
    "email": "jane.doe@example.com",
    "channel": "#general",
    "slack_user_id": "U0123456789"
  }
  ```

#### `slack_send_message(channel: str, text: str)`
- **Parameters**:
  - `channel`: Target channel name or ID.
  - `text`: Message body (Markdown supported).
- **Required Slack OAuth Scopes**: `chat:write`, `chat:write.public`.

---

### 2.2. Google Workspace Adapter (`tools/google_tool.py`)

#### `google_create_account(email: str, full_name: str, department: str)`
- **Authentication**: Google Cloud Service Account with Domain-Wide Delegation (`GOOGLE_SERVICE_ACCOUNT_FILE` impersonating `GOOGLE_ADMIN_EMAIL`).
- **Required OAuth Scope**: `https://www.googleapis.com/auth/admin.directory.user`.
- **Example Response JSON**:
  ```json
  {
    "status": "created",
    "email": "jane.doe@example.com",
    "full_name": "Jane Doe",
    "department": "engineering",
    "google_id": "10987654321"
  }
  ```

#### `google_assign_group(user_email: str, group_email: str)`
- **Required OAuth Scope**: `https://www.googleapis.com/auth/admin.directory.group.member`.

---

## 3. Mock Mode Behavior (`MOCK_EXTERNAL_APIS=true`)

In local development and demo environments, `MOCK_EXTERNAL_APIS=true` (the default when `ENVIRONMENT != "production"`) allows end-to-end testing without calling live external SaaS APIs:

```python
# Reference pattern for mock-aware tool adapters
from portico.core.config import MOCK_EXTERNAL_APIS


async def slack_invite_user(email: str, channel: str = "#general") -> dict:
    if MOCK_EXTERNAL_APIS:
        return {"status": "invited (mock)", "email": email, "channel": channel, "mock": True}

    # Live API call when real credentials are configured
    ...
```

- Returns structurally identical responses to live API calls so downstream AI engines can be validated safely without production credentials.
