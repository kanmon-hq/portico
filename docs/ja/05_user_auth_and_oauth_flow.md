# Portico — ユーザー単位認可 & 個人データ連携 (OAuth / User Credentials) 仕様書

[English](../05_user_auth_and_oauth_flow.md) | **日本語**

本ドキュメントは、BtoB マルチテナントサービスにおいて「管理者がテナント単位で MCP サーバーを登録し、テナント内のエンドユーザーごとにアクセス権限および個人資格情報を分離して実行する」ための Portico 拡張仕様を定義する。

---

## 目次

- [1. 設計方針と責務分離](#1-設計方針と責務分離)
- [2. データモデル拡張](#2-データモデル拡張)
  - [2-1. サーバー定義の拡張 (`ServerCreateRequest` / `ServerResponse`)](#2-1-サーバー定義の拡張-servercreaterequest--serverresponse)
  - [2-2. ユーザー資格情報ストア (`user_credentials`)](#2-2-ユーザー資格情報ストア-user_credentials)
  - [2-3. 封筒暗号化コンテキスト (AAD / KMS EncryptionContext)](#2-3-封筒暗号化コンテキスト-aad--kms-encryptioncontext)
- [3. リクエストコンテキスト & 認可ルール (Fail-Fast)](#3-リクエストコンテキスト--認可ルール-fail-fast)
- [4. ユーザー連携フロー (パターン B-1 × 全 3 認証方式)](#4-ユーザー連携フロー-パターン-b-1--全-3-認証方式)
  - [4-1. 全体シーケンス (OAuth B-1 フロー)](#4-1-全体シーケンス-oauth-b-1-フロー)
  - [4-2. 方式 1: API キー / PAT のユーザー個別登録](#4-2-方式-1-api-キー--pat-のユーザー個別登録)
  - [4-3. 方式 2: 従来型 OAuth 2.0 (+ PKCE)](#4-3-方式-2-従来型-oauth-20--pkce)
  - [4-4. 方式 3: MCP 標準 OAuth 2.1 Discovery (+ PKCE / DCR)](#4-4-方式-3-mcp-標準-oauth-21-discovery--pkce--dcr)
  - [4-5. OAuth State / PKCE セキュリティ要件](#4-5-oauth-state--pkce-セキュリティ要件)
- [5. REST API 仕様](#5-rest-api-仕様)
- [6. キャッシュ分離 & 監査ログ](#6-キャッシュ分離--監査ログ)
- [7. Portico UI (`@kanmon-hq/portico-ui`) 連携仕様](#7-portico-ui-kanmon-hqportico-ui-連携仕様)
- [8. 実装チェックリスト](#8-実装チェックリスト)

---

## 1. 設計方針と責務分離

Portico はユーザー管理・ロール管理（RBAC DB）を持たず、**「親の BtoB サービス / IdP が解決したコンテキストを信頼し、資格情報の安全な保管・認可・プロキシ実行に専念するゲートウェイ」** として設計する。

| コンポーネント | 責務 | 保持する情報 |
| --- | --- | --- |
| **親 BtoB サービス / Tollgate** | ユーザー認証、ロール→スコープ変換、OAuth リダイレクト受付（薄いコールバック） | ユーザー・ロール・所属テナント・セッション |
| **Portico (VPC 内 / 非公開)** | テナント別 MCP サーバー管理、ユーザー別資格情報の暗号化保管、OAuth `authorize` / `exchange` / リフレッシュ、ツール単位認可、監査ログ | サーバー定義、OAuth Client Secret、暗号化済みトークン |
| **外部 MCP サーバー** | 実際のツール一覧提供・ツール実行 | 外部 SaaS データ・外部 ACL |

### 採用パターン: B-1（親サービス受け ＋ Portico 交換型）
- **OAuth Client Secret およびアクセストークン／リフレッシュトークンは親サービスを通過させない**（Portico 内に完全隔離）。
- **Portico 自身をインターネット公開しない**（リダイレクト受け口は親サービスの汎用コールバック 1 本のみ）。
- 従来型 OAuth 2.0、MCP 標準 OAuth 2.1 Discovery、API キー / PAT 個別登録の **全 3 方式を統一モデルで吸収** する。

---

## 2. データモデル拡張

### 2-1. サーバー定義の拡張 (`ServerCreateRequest` / `ServerResponse`)

既存の外部 MCP サーバー定義に以下を追加する。

| フィールド | 型 | 既定値 | 説明 |
| --- | --- | --- | --- |
| `credential_scope` | `"tenant" \| "user"` | `"tenant"` | 資格情報の適用単位。`"tenant"` は共有トークン、`"user"` はユーザー個別資格情報 |
| `tool_scopes` | `dict[str, list[str]]` | `{}` | ツール名（`original_name` または名前空間付き）ごとの追加必要スコープ。例: `{"delete_file": ["drive:admin"]}` |
| `oauth_authorize_url` | `str \| None` | `None` | 従来型 OAuth 2.0 の認可エンドポイント URL（`auth_type="oauth2"` 時） |
| `oauth_scopes` | `list[str]` | `[]` | OAuth 認可時に外部 IdP へ要求するスコープ一覧 |
| `oauth_discovery` | `bool` | `False` | `True` または `oauth_authorize_url` / `oauth_token_url` 未指定の `oauth2` 時に `.well-known` 自動検出を有効化 |

- `credential_scope == "user"` かつ `auth_type == "oauth2"` の場合、サーバー定義には **OAuth クライアント情報（`oauth_client_id`, `oauth_client_secret`, `oauth_authorize_url`, `oauth_token_url`, `oauth_scopes`）のみ** を暗号化保管し、ユーザーごとのトークンは `user_credentials` に分離する。

### 2-2. ユーザー資格情報ストア (`user_credentials`)

一意キーは **`(tenant_id, user_id, server_id)`** とし、既存の 4 ストレージバックエンドすべてで同一インターフェースを提供する。

| カラム / 属性 | 型 | 説明 |
| --- | --- | --- |
| `tenant_id` | `str` | テナント ID |
| `user_id` | `str` | エンドユーザー ID（親サービス発行の一意 ID） |
| `server_id` | `str` | 対象外部 MCP サーバー ID |
| `auth_type` | `str` | 認証種別（`bearer`, `api_key`, `custom`, `oauth2`） |
| `encrypted_auth_config` | `str` | 封筒暗号化済み資格情報 JSON（`headers`, `access_token`, `refresh_token`, `expires_at` 等） |
| `expires_at` | `str \| None` | トークン有効期限（ISO 8601） |
| `created_at` | `str` | 作成日時（ISO 8601） |
| `updated_at` | `str` | 更新日時（ISO 8601） |

#### 各バックエンドの物理マッピング
- **SQLite**: 新規テーブル `portico_user_credentials`（`PRIMARY KEY (tenant_id, user_id, server_id)`、インデックス `(tenant_id, user_id)` / `(tenant_id, server_id)`）。
- **AWS DynamoDB**（既存 1 テーブル設計に統合）:
  - `PK = TENANT#{tenant_id}#USER#{user_id}`
  - `SK = CRED#{server_id}`
  - サーバー削除時のカスケード削除・テナント削除時のクリーンアップに対応するため、必要に応じ `GSI1PK = TENANT#{tenant_id}#SERVER#{server_id}` を付与（またはスキャン／クエリ削除）。
- **GCP Cloud Firestore**: コレクション `portico_user_credentials`、ドキュメント ID `{tenant_id}__{user_id}__{server_id}`。
- **Azure Cosmos DB**: パーティションキー `/tenant_id`、ドキュメント `id = cred:{user_id}:{server_id}`, `doc_type = "user_credential"`。

### 2-3. 封筒暗号化コンテキスト (AAD / KMS EncryptionContext)

`user_credentials.encrypted_auth_config` を暗号化・復号する際、既存の `tenant_id` 単体ではなく **`tenant_id` と `user_id` の複合コンテキスト** を AAD / KMS `EncryptionContext` にバインドする。

- 暗号化コンテキスト例: `{"tenant_id": tenant_id, "user_id": user_id, "purpose": "mcp_user_auth"}`
- これにより、仮に DB レベルでレコードが混線しても別テナント・別ユーザーのコンテキストでは暗号学的に復号不可となる。

---

## 3. リクエストコンテキスト & 認可ルール (Fail-Fast)

### 3-1. `X-User-ID` の解決とコンフリクト検証
- `RequestContext` に `user_id: str | None` を追加する。
- `X-User-ID` ヘッダーとクエリ/ボディ側の `user_id` が同時に指定され不一致の場合は、既存の `X-Tenant-ID` と同様に **`403 Forbidden`（Fail-Fast）** で即座に拒絶する。

### 3-2. サーバー単位 ＋ ツール単位スコープ認可
- ツールの必要スコープ = `server.scopes` と `server.tool_scopes.get(tool_name, [])` の両方（AND 条件、またはツール固有指定がある場合は両方満たすことを要求）。
- `GET /v1/tools` では `X-Scopes` を満たすツールのみ返却する。
- `POST /v1/tools/{tool_name}/call`、`POST /v1/tools/execute`、および MCP SSE (`tools/call`) では、認可不足時に **`403 Forbidden`** を返す。

### 3-3. `credential_scope == "user"` 時の厳格検証（Confused Deputy 防止）
1. **`X-User-ID` 未指定**: **`401 Unauthorized`**（または `403 Forbidden`）で即座に拒絶する。テナント共有トークンへの暗黙フォールバックは一切行わない。
2. **ユーザー資格情報が未登録**: **`401 Unauthorized`** で構造化エラーを返す：
   ```json
   {
     "detail": {
       "error_code": "user_auth_required",
       "message": "User authentication is required for this MCP server.",
       "server_id": "ext-12345678",
       "server_name": "Google Workspace MCP",
       "auth_flow": "oauth"
     }
   }
   ```
   （`auth_flow` は `auth_type == "oauth2"` なら `"oauth"`、それ以外は `"manual_token"`）
3. **OAuth2 トークン期限切れ**: 既存の P-2 リフレッシュ処理を実行し、成功すれば `user_credentials` を更新して続行。リフレッシュ失敗（失効・Revoke 済み）時は上記 `user_auth_required` を返す。

---

## 4. ユーザー連携フロー (パターン B-1 × 全 3 認証方式)

### 4-1. 全体シーケンス (OAuth B-1 フロー)

```mermaid
sequenceDiagram
    participant U as エンドユーザー (Browser)
    participant App as 親 BtoB サービス
    participant P as Portico (VPC 内)
    participant V as Valkey (State/PKCE)
    participant IdP as 外部 IdP / MCP Auth Server

    U->>App: 「Google Workspace と連携」クリック
    App->>P: POST /v1/servers/{id}/oauth/authorize<br/>(X-Gateway-Secret, X-Tenant-ID, X-User-ID, redirect_uri)
    P->>P: 従来型設定 or .well-known Discovery で認可情報解決
    P->>V: state -> {tenant_id, user_id, server_id, code_verifier, redirect_uri} (TTL 600s)
    P-->>App: 200 { authorize_url, state }
    App-->>U: 302 Redirect -> authorize_url
    U->>IdP: ログイン & スコープ同意
    IdP-->>U: 302 Redirect -> App /oauth/callback?code=...&state=...
    U->>App: GET /oauth/callback?code=...&state=...
    App->>P: POST /v1/servers/{id}/oauth/exchange<br/>(X-Gateway-Secret, X-Tenant-ID, X-User-ID, code, state)
    P->>V: state をワンタイム取得 & 削除 (GETDEL)
    P->>P: tenant_id / user_id / server_id 一致検証 (Fail-Fast)
    P->>IdP: POST token_endpoint (code + code_verifier + client_secret)
    IdP-->>P: access_token, refresh_token, expires_in
    P->>P: user_credentials に (tenant_id, user_id) 封筒暗号化保存
    P-->>App: 200 { status: "connected", expires_at: ... }
    App-->>U: 連携完了画面へ遷移
```

### 4-2. 方式 1: API キー / PAT のユーザー個別登録
- OAuth 非対応の外部 MCP（GitHub PAT、社内 API キー等）向け。
- 親サービスの画面でユーザーが入力したトークンを `PUT /v1/servers/{server_id}/user-credentials` で登録。
- Portico が `user_credentials` へ封筒暗号化保存し、必要に応じて `tools/list` プローブで疎通確認を行う。

### 4-3. 方式 2: 従来型 OAuth 2.0 (+ PKCE)
- 管理者がサーバー登録時に `auth_type="oauth2"`, `credential_scope="user"`, `oauth_authorize_url`, `oauth_token_url`, `oauth_client_id`, `oauth_client_secret`, `oauth_scopes` を設定。
- `/oauth/authorize` 時に `PKCE (S256)` の `code_challenge` を付与した認可 URL を生成。
- `/oauth/exchange` 時に `code` + `code_verifier` + `client_id` / `client_secret` でトークン交換を行う。

### 4-4. 方式 3: MCP 標準 OAuth 2.1 Discovery (+ PKCE / DCR)
- 管理者が `auth_type="oauth2"`, `credential_scope="user"`, `oauth_discovery=true`（または `oauth_authorize_url` / `oauth_token_url` 省略）で外部 MCP URL を登録。
- `/oauth/authorize` 時に Portico が以下を自動実行（結果はキャッシュ）：
  1. `GET {origin}/.well-known/oauth-protected-resource`（RFC 9728）で `authorization_servers` を取得。
  2. `GET {auth_server}/.well-known/oauth-authorization-server`（RFC 8414）で `authorization_endpoint`, `token_endpoint`, `registration_endpoint` を取得。
  3. `oauth_client_id` が未設定かつ `registration_endpoint` がある場合、Dynamic Client Registration（RFC 7591）を実行して取得した `client_id` / `client_secret` をサーバー設定に保存。
  4. PKCE (`S256`) 付きで `authorize_url` を生成。
- 以降の `/oauth/exchange` フローは方式 2 と完全に同一。

### 4-5. OAuth State / PKCE セキュリティ要件
- **`state` の暗号学的強度**: `secrets.token_urlsafe(32)`（256-bit 以上）。
- **ワンタイム消費**: `/oauth/exchange` 時にキャッシュから取得と同時に削除し、リプレイ攻撃を防止。
- **バインディング検証（Fail-Fast）**: 保存された `(tenant_id, user_id, server_id)` と `/oauth/exchange` リクエストの `(ctx.tenant_id, ctx.user_id, server_id)` が 1 つでも不一致なら **`403 Forbidden`** で即拒絶（CSRF / ログインセッション差し替え攻撃対策）。
- **SSRF 防御**: Discovery で取得した `authorization_endpoint` / `token_endpoint` / `registration_endpoint` もすべて `validate_mcp_url` で検証する。

---

## 5. REST API 仕様

### ユーザー資格情報 & OAuth API（`/v1` 配下、`X-Tenant-ID` + `X-User-ID` 必須）

| Method | Path | 説明 |
| --- | --- | --- |
| `PUT` | `/v1/servers/{server_id}/user-credentials` | API キー / PAT / カスタムヘッダーをユーザー単位で登録・更新 |
| `GET` | `/v1/servers/{server_id}/user-credentials/status` | 連携状態・認証方式・有効期限のみ返却（機密値は非返却） |
| `DELETE` | `/v1/servers/{server_id}/user-credentials` | 対象サーバーのユーザー資格情報を削除（連携解除） |
| `POST` | `/v1/servers/{server_id}/oauth/authorize` | OAuth 認可 URL (`authorize_url`, `state`) を発行 |
| `POST` | `/v1/servers/{server_id}/oauth/exchange` | `code` + `state` を検証・トークン交換し `user_credentials` に保存 |

### 内部管理 API（`/v1/internal` 配下、`INTERNAL_API_KEY` 必須）

| Method | Path | 説明 |
| --- | --- | --- |
| `DELETE` | `/v1/internal/tenants/{tenant_id}/users/{user_id}` | ユーザー退職・退会時に該当ユーザーの全資格情報を一括削除 |

※ 既存の `DELETE /v1/internal/tenants/{tenant_id}` および `DELETE /v1/servers/{server_id}` 実行時も、紐づく `user_credentials` をカスケード削除する。

### 既存 API へのレスポンス追加フィールド
- **`GET /v1/servers`**: `credential_scope`, `tool_scopes`, `oauth_discovery`、および `X-User-ID` 指定時は `user_connected: bool | None` を含める。
- **`GET /v1/tools`**: 各ツールに `requires_user_auth: bool` および `user_connected: bool | None` を含める。

---

## 6. キャッシュ分離 & 監査ログ

### キャッシュキー分離
- テナント内に `credential_scope == "user"` のサーバーが存在し、`user_id` が指定されている場合：
  - ツールキャッシュキーを `tools:{tenant_id}:{user_id}` に分離する。
  - ユーザー資格情報の登録・削除・OAuth 交換時は `tools:{tenant_id}:{user_id}` のみをピンポイント無効化する。
- `credential_scope == "tenant"` のみの場合：従来の `tools:{tenant_id}` を維持。

### 監査ログ (`portico.audit`)
ツール実行・資格情報操作の監査ログに以下を必須フィールドとして追加する：
- `tenant_id`
- `service_id`
- `user_id`（未指定時は `null`）
- `credential_scope`（`"tenant"` | `"user"`）
- `tool_name` / `server_id`
- `success` / `duration_ms` / `error_message`

---

## 7. Portico UI (`@kanmon-hq/portico-ui`) 連携仕様

- **Props 拡張**: `<portico-console>` に `user-id` 属性を追加（テスト・ユーザー連携確認用）。
- **サーバー登録モーダル（管理者向け）**:
  - `credential_scope`（テナント共有 / ユーザー個別連携）の選択 UI を追加。
  - `oauth2` 選択時に「従来型（Client ID/Secret 手動入力）」と「MCP OAuth 2.1 自動検出 (`oauth_discovery`)」を切替可能にする。
- **サーバー一覧・ツールカタログ**:
  - `credential_scope == "user"` のサーバーに「個人連携必須」バッジと連携状態（連携済み / 未連携）を表示。
  - `user-id` 指定時は、画面上から PAT 登録または OAuth 連携開始・解除をテストできるようにする。

---

## 8. 実装チェックリスト

1. **スキーマ & コンテキスト**
   - [ ] `schemas/context.py`: `RequestContext` に `user_id` 追加
   - [ ] `api/deps.py`: `X-User-ID` 解決とコンフリクト検証（403 Fail-Fast）
   - [ ] `schemas/server.py`: `CredentialScope`, `tool_scopes`, OAuth フィールド、ユーザー資格情報／OAuth リクエスト＆レスポンススキーマ追加
2. **暗号化 & ストレージ**
   - [ ] `services/crypto.py`: `(tenant_id, user_id)` 複合コンテキストでの封筒暗号化対応
   - [ ] `storage/base.py` & 全バックエンド (`sqlite`, `dynamodb`, `firestore`, `cosmosdb`): `user_credentials` CRUD・カスケード削除・ユーザー一括削除メソッド追加
3. **OAuth / ユーザー資格情報サービス**
   - [ ] `services/oauth_service.py`: PKCE 生成、Valkey/Cache での `state` 管理、従来型 OAuth 2.0 + MCP OAuth 2.1 Discovery (`.well-known` + DCR) + トークン交換
   - [ ] `services/server_service.py`: `credential_scope == "user"` 時の資格情報解決・未連携時 401 `user_auth_required`・`tool_scopes` 認可・キャッシュキー分離
   - [ ] `services/audit.py`: `user_id` / `credential_scope` の記録追加
4. **API ルート & テスト**
   - [ ] `api/routes/servers.py`: ユーザー資格情報 API・OAuth `authorize` / `exchange` API 追加
   - [ ] `api/routes/internal.py`: `DELETE /v1/internal/tenants/{tenant_id}/users/{user_id}` 追加
   - [ ] `tests/`: 単体・結合・セキュリティテスト（越境・`state` 改ざん・コンフリクト・フォールバック禁止・Discovery・リフレッシュ）
5. **Portico UI**
   - [ ] `portico-ui`: `credential_scope` / `user-id` / 連携ステータス表示・操作対応
