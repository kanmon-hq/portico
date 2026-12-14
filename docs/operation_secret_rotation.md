# Zero-Downtime Shared Secret & Internal API Key Rotation Runbook (C-2, P-4)

**English** | [日本語](ja/operation_secret_rotation.md)

This runbook describes how to rotate Portico's gateway shared secret (`GATEWAY_SHARED_SECRET`) and internal API key (`INTERNAL_API_KEY`) with **zero downtime** and **zero authentication errors**.

---

## 1. Dual-Secret Rotation Architecture

Portico verifies incoming secrets against both the current and previous values simultaneously using constant-time comparison (`secrets.compare_digest`):

- **Gateway Shared Secret** (`X-Gateway-Secret` / `Authorization: Bearer`):
  - `GATEWAY_SHARED_SECRET`: Current primary secret (≥ 32 characters in production).
  - `GATEWAY_SHARED_SECRET_PREVIOUS`: Previous secret accepted during the transition window.
- **Internal API Key** (`Authorization: Bearer` for `/v1/internal/*`):
  - `INTERNAL_API_KEY`: Current primary internal API key.
  - `INTERNAL_API_KEY_PREVIOUS`: Previous internal API key accepted during the transition window.

---

## 2. 4-Phase Rotation Flow

```mermaid
sequenceDiagram
    participant SM as AWS Secrets Manager
    participant Portico as Portico (ECS Fargate)
    participant Client as Tollgate / Calling Service

    Note over SM,Portico: Phase 1: Issue New Secret & Deploy Dual-Accept
    SM->>SM: Generate new secret (Version 2)
    Portico->>Portico: Update env vars<br/>GATEWAY_SHARED_SECRET = Ver 2<br/>GATEWAY_SHARED_SECRET_PREVIOUS = Ver 1
    Note over Portico: Rolling deploy (both Ver 1 and Ver 2 accepted)

    Note over Client,Portico: Phase 2: Switch Clients to New Secret
    Client->>Client: Update outbound X-Gateway-Secret to Ver 2
    Client->>Portico: Send requests with Ver 2 (200 OK)

    Note over SM,Portico: Phase 3: Remove Previous Secret
    Portico->>Portico: Update env vars<br/>GATEWAY_SHARED_SECRET = Ver 2<br/>GATEWAY_SHARED_SECRET_PREVIOUS = (unset/empty)
    Note over Portico: Rolling deploy (only Ver 2 accepted)

    Note over SM: Phase 4: Deprecate Ver 1 in Secrets Manager
```

---

## 3. Step-by-Step Operational Commands

### Step 1: Generate and Store the New Secret in AWS Secrets Manager

```bash
# Generate a cryptographically random secret (>= 32 chars)
NEW_SECRET=$(openssl rand -hex 32)

# Store the new secret version
aws secretsmanager put-secret-value \
    --secret-id "portico/gateway-shared-secret" \
    --secret-string "$NEW_SECRET"
```

### Step 2: Deploy Portico with Both Current and Previous Secrets

Update the ECS task definition environment variables:
- `GATEWAY_SHARED_SECRET`: `$NEW_SECRET` (new)
- `GATEWAY_SHARED_SECRET_PREVIOUS`: `$OLD_SECRET` (previous)

```bash
aws ecs update-service \
    --cluster portico-cluster \
    --service portico-service \
    --force-new-deployment
```

At this point, Portico accepts requests signed with **either** `$NEW_SECRET` or `$OLD_SECRET` without errors.

### Step 3: Update Callers (Tollgate / Upstream Proxies)

Update Tollgate or calling services to send `$NEW_SECRET` in `X-Gateway-Secret` and roll out the change. Monitor metrics and access logs to verify zero `401` / `403` errors.

### Step 4: Remove `GATEWAY_SHARED_SECRET_PREVIOUS` from Portico

Once all callers have migrated:
- `GATEWAY_SHARED_SECRET`: `$NEW_SECRET`
- `GATEWAY_SHARED_SECRET_PREVIOUS`: *(unset / empty)*

Trigger a final rolling deployment so only `$NEW_SECRET` is accepted. Repeat the same 4 steps with `INTERNAL_API_KEY` and `INTERNAL_API_KEY_PREVIOUS` when rotating internal cleanup credentials.

---

## 4. Emergency Rollback

If an issue occurs on the caller side during Step 3, simply revert the caller's outbound header back to `$OLD_SECRET`. Because Portico continues accepting `$OLD_SECRET` via `GATEWAY_SHARED_SECRET_PREVIOUS`, **no emergency Portico redeploy is required**.
