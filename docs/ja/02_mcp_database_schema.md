# Portico — マルチクラウド・ゼロ運用ストレージ & 二段キャッシュ仕様書

[English](../02_mcp_database_schema.md) | **日本語**

本ドキュメントは、Portico（MCP Gateway）におけるゼロ運用マスターストア（SQLite / DynamoDB / Firestore / Cosmos DB）の統一データモデル、および二段キャッシュ（L1: In-Memory + L2: Valkey/Redis）のアーキテクチャについて定義する。

---

## 目次

- [1. 永続化 & キャッシュの設計方針](#1-永続化--キャッシュの設計方針)
- [2. 二段キャッシュ (L1/L2) アーキテクチャ](#2-二段キャッシュ-l1l2-アーキテクチャ)
- [3. 各マスターストアのデータモデル](#3-各マスターストアのデータモデル)
  - [3-1. SQLite (ローカル / CI / 単体コンテナ)](#3-1-sqlite-ローカル--ci--単体コンテナ)
  - [3-2. AWS DynamoDB (AWS サーバーレス)](#3-2-aws-dynamodb-aws-サーバーレス)
  - [3-3. GCP Cloud Firestore (GCP サーバーレス)](#3-3-gcp-cloud-firestore-gcp-サーバーレス)
  - [3-4. Azure Cosmos DB (Azure サーバーレス)](#3-4-azure-cosmos-db-azure-サーバーレス)
- [4. 暗号化 & テナント分離](#4-暗号化--テナント分離)

---

## 1. 永続化 & キャッシュの設計方針

Portico はクラウド非依存のマイクロサービスとして、特定の RDBMS（PostgreSQL等）に依存せず、**「各クラウドネイティブなゼロ運用 NoSQL + ゼロ依存 SQLite」** をマスターストアとして採用する。

- **サーバーレス・ゼロ運用**:
  - AWS、GCP、Azure の各環境で接続プール枯渇やインスタンス管理が不要なサーバーレス NoSQL を利用可能。
- **ローカル・単体運用の手軽さ**:
  - 外部ミドルウェア不要な SQLite（ファイルまたは `:memory:`）により、単一バイナリ/コンテナで即座に動作。
- **二段キャッシュによるマイクロ秒応答**:
  - プロセス内インメモリキャッシュ（L1）と分散 Valkey/Redis キャッシュ（L2）を併用し、ツール実行時の DB 負荷を極小化。

---

## 2. 二段キャッシュ (L1/L2) アーキテクチャ

```mermaid
flowchart TD
    Req["ツール実行 / 一覧取得リクエスト"]
    
    subgraph App["Portico App Process"]
        L1["L1: プロセス内インメモリキャッシュ<br>(TTL: 10〜30秒 / LRU)"]
    end
    
    subgraph Distributed["分散インフラ"]
        L2["L2: Valkey / Redis 分散キャッシュ<br>(TTL: 5〜15分)"]
        L3["L3: ゼロ運用マスターストア<br>(SQLite / DynamoDB / Firestore / Cosmos DB)"]
    end

    Req --> L1
    L1 -- L1 Cache Miss --> L2
    L2 -- L2 Cache Miss --> L3

    L3 -.->|データ返却| L2
    L2 -.->|L1に補充| L1
```

- **読み取りフロー**:
  1. L1（In-Memory）を探索（0.001ms）
  2. L1 ミス時、L2（Valkey/Redis）を探索（0.5ms）し、L1 にキャッシュ補充
  3. L2 ミス時、マスターストア（L3）から読み出し、L2 および L1 の双方にキャッシュ補充
- **書き込み・更新・削除フロー**:
  - マスターストアへ書き込み後、L2 を更新/削除し、全インスタンスの L1 を無効化（または短時間 TTL で自動破棄）。

---

## 3. 各マスターストアのデータモデル

### 3-1. SQLite (ローカル / CI / 単体コンテナ)

テーブル `portico_custom_servers`:

```sql
CREATE TABLE IF NOT EXISTS portico_custom_servers (
    id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    url TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    auth_type TEXT NOT NULL DEFAULT 'none',
    encrypted_auth_config TEXT,
    scopes TEXT DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, id)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_portico_custom_servers_tenant_url 
ON portico_custom_servers (tenant_id, url);
```

### 3-2. AWS DynamoDB (AWS サーバーレス)

Kura 互換の 1 テーブル設計を採用。

| 属性名 | 型 | キー種別 | 説明 |
|:---|:---:|:---:|:---|
| `PK` | String | **Partition Key** | `TENANT#<tenant_id>` |
| `SK` | String | **Sort Key** | `SERVER#<server_id>` |
| `id` | String | Attribute | サーバー識別子 (`ext-...`) |
| `tenant_id` | String | Attribute | テナント識別子 |
| `name` | String | Attribute | サーバー表示名 |
| `url` | String | Attribute | SSE エンドポイント URL |
| `status` | String | Attribute | `active` / `connected` |
| `auth_type` | String | Attribute | `none` / `bearer` / `api_key` / `custom` |
| `encrypted_auth_config` | String | Attribute | AES-256-GCM 暗号化済み認証ヘッダー |
| `scopes` | StringSet | Attribute | 認可スコープ一覧 |
| `created_at` | String | Attribute | ISO 8601 作成日時 |
| `updated_at` | String | Attribute | ISO 8601 更新日時 |

### 3-3. GCP Cloud Firestore (GCP サーバーレス)

- **コレクション**: `portico_servers`
- **ドキュメント ID**: `<tenant_id>_<server_id>`
- **フィールド**: `id`, `tenant_id`, `name`, `url`, `status`, `auth_type`, `encrypted_auth_config`, `scopes` (Array), `created_at`, `updated_at`

### 3-4. Azure Cosmos DB (Azure サーバーレス)

- **データベース**: `portico_db`
- **コンテナ**: `portico_servers` (パーティションキー: `/tenant_id`)
- **ドキュメント ID**: `<tenant_id>_<server_id>`

---

## 4. 暗号化 & テナント分離 (P-1, P-9)

### 4-1. DynamoDB テナント分離設計
Portico では AWS DynamoDB 上で **Kura 互換の 1 テーブル設計** を採用し、論理的・構造的な完全テナント分離を実現している。

- **パーティションキー (PK)**: `TENANT#<tenant_id>`
- **ソートキー (SK)**: `SERVER#<server_id>`
- **テナント境界の保証**:
  1. すべてのクエリおよび更新操作は `PK = :tenant_pk` の等値条件を必須とし、物理的に同一パーティション内でのみ実行される。
  2. テーブルスキャン（Scan API）は一切使用せず、他テナントのパーティションを走査することは不可能。
  3. 各 API エンドポイントはリクエストコンテキスト (`X-Tenant-ID`) から解決された `tenant_id` をリポジトリに渡し、明示的なパーティションキーを構成する。

### 4-2. テナント越境防止テスト (P-9, C-5)
CI / 契約テストにおいて以下の越境テストケースを常時検証する：
- **読み取り越境の阻止**: テナント A の認証コンテキストから、テナント B に存在するサーバー ID を指定して `GET /v1/servers/{server_id}` を実行した場合、データが存在していても 404 Not Found となること。
- **書き込み・削除越境の阻止**: テナント A からテナント B のサーバー ID を指定して `DELETE /v1/servers/{server_id}` を実行しても削除されず 404 となること。
- **全件一覧の分離**: テナント A の `GET /v1/servers` には、テナント A のサーバーのみが返却され、他テナントのサーバーが混入しないこと。

### 4-3. KMS 封筒暗号化 (Envelope Encryption: P-1)
- **テナント別暗号化コンテキスト**:
  暗号化コンテキストに `{"tenant_id": "<tenant_id>", "purpose": "mcp_auth"}` をバインド。
  別テナントの鍵コンテキストでは復号できないため、万一ストア層でデータが混入しても資格情報の復号は暗号学的に失敗する。
- **データ形式**:
  `enc:v2:kms:<key_id>:<version>:<encrypted_dek>:<nonce>:<ciphertext>`
  キー版と識別子を保持し、シームレスなローテーション・再暗号化（`reencrypt_auth_config`）に対応。
