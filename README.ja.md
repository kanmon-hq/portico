[English](README.md) | **日本語**

# Portico — MCP Gateway Integration Hub

[![Python](https://img.shields.io/badge/python-3.14+-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.111+-009688.svg)](https://fastapi.tiangolo.com/)
[![FastMCP](https://img.shields.io/badge/FastMCP-3.2+-green.svg)](https://github.com/PrefectHQ/fastmcp)
[![SQLite](https://img.shields.io/badge/SQLite-3-003B57.svg?logo=sqlite)](https://www.sqlite.org/)
[![DynamoDB](https://img.shields.io/badge/DynamoDB-AWS_Serverless-4053D6.svg?logo=amazondynamodb)](https://aws.amazon.com/dynamodb/)
[![Valkey](https://img.shields.io/badge/Valkey-8_Distributed_Cache-FF4500.svg)](https://valkey.io/)
[![Prometheus](https://img.shields.io/badge/Prometheus-Metrics-E6522C.svg?logo=prometheus)](https://prometheus.io/)
[![OpenAPI](https://img.shields.io/badge/OpenAPI-3.1-6BA539.svg?logo=openapiinitiative)](https://spec.openapis.org/oas/v3.1.0)
[![License: MPL 2.0](https://img.shields.io/badge/License-MPL_2.0-brightgreen.svg)](LICENSE)

**Portico** は、Model Context Protocol (MCP) をベースとしたマルチテナント向け実行ゲートウェイ・統合ハブである。  
AI Engine や MCP クライアント（Claude Desktop, Cursor, LangGraph 等）と外部ツール（SaaS、顧客・テナント独自の外部カスタム MCP サーバー等）を安全に仲介し、動的ルーティング・プロキシ実行・監査ログ記録を行う。

前段に [**Tollgate**](https://github.com/northfieldzz/tollgate)（APIキー管理・レート制限プロキシ）を配置し、`X-Gateway-Secret` によるゲートウェイ共有シークレット認証で連携することを前提としている（姉妹プロジェクト [**Kura**](https://github.com/northfieldzz/kura) と同様の信頼モデルを採用）。

---

## 目次

- [主な機能](#主な機能)
- [アーキテクチャ](#アーキテクチャ)
- [ディレクトリ構成](#ディレクトリ構成)
- [API エンドポイント一覧](#api-エンドポイント一覧)
- [環境変数設定](#環境変数設定)
- [クイックスタート](#クイックスタート)
- [API & MCP 利用例](#api--mcp-利用例)
- [テスト実行](#テスト実行)
- [詳細仕様書 & ガイド](#詳細仕様書--ガイド)
- [ライセンス](#ライセンス)

---

## 主な機能

- **MCP 標準準拠 (SSE ストリーミング)**:
  - `/v1/sse` にて Model Context Protocol (MCP) 標準に準拠した Server-Sent Events ストリーミングを提供。
  - ツール一覧の探索（`tools/list`）およびツール実行（`tools/call`）を MCP プロトコルで完全サポート。
- **外部カスタム MCP サーバー管理 & 動的ルーティング**:
  - テナントごとに独自の MCP サーバー（社内 Active Directory、オンプレミスシステム等）を動的に登録・削除・管理。
  - 外部サーバーのツール一覧を並列フェッチし、二段キャッシュで高速返却。
- **マルチクラウド・ゼロ運用ストレージ & 二段キャッシュ**:
  - **マスターストア**: SQLite（ローカル・単体運用）、AWS DynamoDB、GCP Cloud Firestore、Azure Cosmos DB をサポート（クラウド非依存）。
  - **二段キャッシュ**: プロセス内インメモリキャッシュ (L1) ＋ 分散 Valkey/Redis キャッシュ (L2) によりマイクロ秒レイテンシで応答。
- **セキュリティ & ガバナンス (Kura / Tollgate 準拠)**:
  - **Gateway 共有シークレット認証**: 前段ゲートウェイ（Tollgate 等）からのアクセスを `X-Gateway-Secret` の定数時間比較で相互信頼確認。
  - **無停止シークレットローテーション**: `GATEWAY_SHARED_SECRET_PREVIOUS` による新旧シークレットの並行受付。
  - **Fail-Fast な整合性検証**: クライアント指定テナントとプロキシ指定 `X-Tenant-ID` の不一致（コンフリクト）時は `403 Forbidden` で即座に遮断。
  - **SSRF 防止 & 安全性検証**: 外部 MCP サーバー登録時のプライベート IP・ループバック・クラウドメタデータ IP 遮断。
  - **内部シークレット保護**: `X-Internal-Secret` の定数時間比較（`secrets.compare_digest`）によるタイミング攻撃防御。
  - **暗号化キー本番バリデーション**: 外部認証情報を AES-256-GCM で暗号化保管。本番環境でのキー未設定による脆弱性抑止 (Fail-Fast)。
  - **構造化監査ログ**: ツール実行ごとの結果、実行時間、テナント情報を `portico.audit` に記録。
- **PoC・デモ用リファレンスツール**:
  - Slack（招待、メッセージ送信）、Google Workspace（アカウント作成、グループ追加）。
  - `MOCK_EXTERNAL_APIS=true` により、実 API クレデンシャル不要で安全にデモ実行可能。

---

## アーキテクチャ

```mermaid
flowchart TD
    AI["AI Engine / MCP クライアント<br/>(Claude Desktop, Cursor, LangGraph 等)"]
    GW["認証ゲートウェイ (Tollgate / Proxy)"]
    
    subgraph Portico ["Portico (MCP Gateway : 8001)"]
        ROUTER["FastAPI Router / FastMCP Hub<br/>(X-Gateway-Secret 検証)"]
        
        subgraph Endpoints ["公開インターフェース"]
            SSE["MCP SSE<br/>• /v1/sse (tools/list, tools/call)"]
            MGMT["外部 MCP 管理 REST<br/>• GET/POST/DELETE /v1/servers"]
        end
        
        subgraph CacheLayer ["二段キャッシュ層 (L1 / L2)"]
            L1["L1: In-Memory (0.001ms)"]
            L2["L2: Valkey / Redis (0.5ms)"]
        end
        
        subgraph MasterStore ["ゼロ運用マスターストア"]
            SQLITE["SQLite (Local/Docker)"]
            DYNAMO["AWS DynamoDB"]
            GCP["GCP Firestore"]
            COSMOS["Azure Cosmos DB"]
        end
        
        subgraph CoreServices ["コアサービス"]
            DISPATCH["動的ディスパッチャー / ツール集約"]
            AUDIT["監査ログ・SSRF バリデーター"]
        end
    end
    
    EXT_MCP["顧客・外部 MCP サーバー"]

    AI -->|"リクエスト"| GW
    GW -->|"MCP (SSE) + X-Gateway-Secret"| SSE
    GW -.->|"管理 REST + X-Gateway-Secret"| MGMT
    
    SSE --> ROUTER
    MGMT --> ROUTER
    ROUTER --> CacheLayer
    CacheLayer -- キャッシュミス --> MasterStore
    CacheLayer --> CoreServices
    
    CoreServices -->|"プロキシ実行"| EXT_MCP
```

---

## ディレクトリ構成

```text
portico/
├── compose.yaml              # Docker Compose 定義 (Portico + Valkey)
├── Dockerfile                # マルチステージビルド Dockerfile
├── pyproject.toml            # プロジェクト定義 & 依存関係 (Hatchling)
├── uv.lock                   # uv ロックファイル
├── .env.example              # 環境変数サンプル
├── CHANGELOG.md              # 変更履歴
├── SECURITY.md               # セキュリティポリシー
├── CONTRIBUTING.md           # コントリビューションガイド
├── docs/                     # 詳細仕様書
│   ├── 01_gateway_architecture.md
│   ├── 02_mcp_database_schema.md
│   ├── 03_builtin_tools_implementation.md
│   └── 04_custom_server_dispatch.md
├── src/
│   └── portico/
│       ├── main.py           # FastAPI エントリポイント & ライフサイクル
│       ├── api/              # API ルーティング & 依存性注入 (Gateway Secret / RLS)
│       │   ├── deps.py       # Gateway 共有シークレット検証、テナント検証
│       │   ├── router.py     # ルーター集約
│       │   └── routes/       # 各機能エンドポイント (servers, internal, ops)
│       ├── core/             # 設定管理、FastMCP ハブ
│       ├── cache/            # 二段キャッシュ (L1: In-Memory, L2: Valkey)
│       ├── storage/          # ゼロ運用ストレージ (SQLite, DynamoDB, Firestore, Cosmos DB)
│       ├── schemas/          # Pydantic スキーマ
│       ├── services/         # サーバー管理、ツールディスパッチ、監査ログ、暗号化
│       └── tools/            # テスト・PoC 用リファレンスツール (Slack / Google)
├── tests/                    # pytest 単体・統合テストスイート
└── README.md                 # 本ドキュメント
```

---

## API エンドポイント一覧

> **認証モデル (Kura / Tollgate 準拠)**:
> - **本番運用 (Gateway-Backed)**: 前段の Tollgate 等がエンドユーザーの API キー（`Authorization: Bearer <key>`）を認証・レート制限し、Portico へは共有シークレット `X-Gateway-Secret` およびテナントヘッダー（`X-Tenant-ID`, `X-Key-ID` 等）を付与して中継します。
> - **ローカル開発 / スタンドアロン**: `INSECURE_NO_GATEWAY_AUTH=true` を設定することで、シークレット検証をバイパスして直接リクエスト可能です。

### 1. MCP SSE ストリーミング (`/v1/sse`)
| メソッド | パス | 説明 | 認証・要件 |
|:---|:---|:---|:---|
| `GET` | `/v1/sse` | Model Context Protocol 準拠の SSE 接続エンドポイント（ツール探索・実行） | `X-Gateway-Secret` |
| `POST` | `/v1/messages` | MCP SSE セッション向け JSON-RPC メッセージ送信 | アクティブセッション |

### 2. 外部 MCP サーバー管理 (`/v1/servers`)
| メソッド | パス | 説明 | 認証・要件 |
|:---|:---|:---|:---|
| `GET` | `/v1/servers` | テナントに登録されている外部 MCP サーバー一覧取得 | `X-Gateway-Secret` |
| `POST` | `/v1/servers` | 新規外部 MCP サーバーの登録（疎通確認プローブ & SSRF 防御検証付き） | `X-Gateway-Secret` |
| `DELETE` | `/v1/servers/{server_id}` | 外部 MCP サーバーの登録解除 | `X-Gateway-Secret` |

### 3. 管理者専用 API (`/v1/admin/*` — Tollgate / Kura 統一)
| メソッド | パス | 説明 | 認証・要件 |
|:---|:---|:---|:---|
| `GET` | `/v1/admin/servers` | 全テナント横断（または `tenant_id` 指定）の外部 MCP サーバー一覧（`limit`/`cursor` 対応） | `Authorization: Bearer <ADMIN_API_KEY>` |
| `POST` | `/v1/admin/servers` | 指定テナントへの外部 MCP サーバー登録 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `PATCH` | `/v1/admin/servers/{tenant_id}/{server_id}` | 指定テナントの外部 MCP サーバー部分更新 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `DELETE` | `/v1/admin/servers/{tenant_id}/{server_id}` | 指定テナントの外部 MCP サーバー削除 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `GET` | `/v1/admin/servers/credentials/expirations` | 全テナント（または指定テナント）の資格情報有効期限一覧 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `GET` | `/v1/admin/tools` | 全テナント（または指定テナント）のツールカタログ一覧 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `POST` | `/v1/admin/tools/sync` | 全テナント（または指定テナント）のツールカタログ再同期 | `Authorization: Bearer <ADMIN_API_KEY>` |
| `GET` | `/v1/admin/tenants` | 登録済みテナント一覧およびサーバー数サマリー | `Authorization: Bearer <ADMIN_API_KEY>` |
| `DELETE` | `/v1/admin/tenants/{tenant_id}` | テナント削除時の外部 MCP サーバー一括削除クリーンアップ | `Authorization: Bearer <ADMIN_API_KEY>` |
| `DELETE` | `/v1/admin/tenants/{tenant_id}/users/{user_id}` | ユーザー退職・退会時の個別資格情報一括削除 | `Authorization: Bearer <ADMIN_API_KEY>` |

### 4. 運用 & オブザーバビリティ
| メソッド | パス | 説明 |
|:---|:---|:---|
| `GET` | `/livez` | **Liveness プローブ** (プロセスの死活監視、即座に 200 返却) |
| `GET` | `/readyz` | **Readiness プローブ** (ストレージ疎通確認、受付準備完了判定) |
| `GET` | `/healthz` | **総合ヘルスチェック** (プロセス生存 + ストレージ疎通状態) |
| `GET` | `/metrics` | **Prometheus メトリクス** (ツール実行数、レイテンシ等) |
| `GET` | `/openapi.json` | OpenAPI 3.1 仕様 JSON (`OPENAPI_PATH` でパス変更可) |

---

## 環境変数設定

主要な環境変数（詳細は [`.env.example`](.env.example) を参照）：

### 1. 基本 & セキュリティ設定
| 変数名 | デフォルト値 | 必須 | 説明 |
|:---|:---|:---:|:---|
| `ENVIRONMENT` | `development` | 任意 | 実行環境 (`development` / `production`) |
| `GATEWAY_SHARED_SECRET` | *(未設定)* | 本番必須 | ゲートウェイ共有シークレット (32文字以上。本番環境で未設定時は起動時エラー) |
| `GATEWAY_SHARED_SECRET_PREVIOUS` | *(未設定)* | 任意 | シークレットローテーション移行期間用の旧シークレット |
| `GATEWAY_SECRET_HEADER` | `X-Gateway-Secret` | 任意 | シークレットを受け取るヘッダー名 |
| `INSECURE_NO_GATEWAY_AUTH` | `false` | 任意 | `true` の場合、シークレット検証をバイパス (開発・検証専用) |
| `ADMIN_API_KEY` | *(未設定)* | 推奨 | 管理者専用 API (`/v1/admin/*`) の Bearer / `X-Admin-Secret` 認証キー（カンマ区切り複数指定可） |
| `ADMIN_API_KEY_PREVIOUS` | *(未設定)* | 任意 | 管理者 API キー無停止ローテーション移行期間用の旧キー |
| `SECRET_ENCRYPTION_KEY` | *(未設定時ランダム生成)* | 本番必須 | 外部サーバー認証情報の AES-256 暗号化キー。本番環境で未設定時は起動時エラー (Fail-Fast) |
| `DEFAULT_TENANT_ID` | `tenant_default` | 任意 | テナント未指定時のフォールバックテナント ID |
| `ALLOW_LOCAL_MCP_SERVERS` | `true` (dev) / `false` (prod) | 任意 | ローカル / プライベート IP への外部 MCP サーバー登録可否 (SSRF 防御) |
| `MOCK_EXTERNAL_APIS` | `true` (dev) / `false` (prod) | 任意 | `true` の場合、実 SaaS を呼ばずにモック応答を返却 |
| `LOG_LEVEL` | `INFO` | 任意 | ログ出力レベル (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `CORS_ALLOWED_ORIGINS` | *(無効)* | 任意 | CORS 許可オリジン（カンマ区切りまたは `*`。空文字で無効） |
| `ROOT_PATH` | *(空)* | 任意 | リバースプロキシ配下運用のためのルートパス |
| `OPENAPI_PATH` | *(無効)* | 任意 | OpenAPI 3.1 仕様エンドポイントパス (例: `/openapi.json`、空文字で無効) |
| `DOCS_PATH` | *(無効)* | 任意 | Scalar API Reference ドキュメントパス (例: `/docs`、`OPENAPI_PATH` 有効時) |
| `REDOC_URL` | *(無効)* | 任意 | ReDoc ドキュメントパス (例: `/redoc`) |
| `SCALAR_URL` | *(無効)* | 任意 | Scalar API Reference ドキュメントパス (例: `/scalar`) |

### 2. マスターストア設定 (`STORAGE_BACKEND`)
| 変数名 | デフォルト値 | 対象バックエンド | 説明 |
|:---|:---|:---:|:---|
| `STORAGE_BACKEND` | `sqlite` | 共通 | マスターストア種別 (`sqlite` / `dynamodb` / `firestore` / `cosmosdb`) |
| `SQLITE_PATH` | `portico.db` | `sqlite` | SQLite データベースファイルパス（`:memory:` でインメモリ動作） |
| `DYNAMODB_TABLE_NAME` | `portico_servers` | `dynamodb` | AWS DynamoDB テーブル名 |
| `AWS_REGION` | `ap-northeast-1` | `dynamodb` | AWS リージョン |
| `DYNAMODB_ENDPOINT` | *(未設定)* | `dynamodb` | DynamoDB Local 接続用エンドポイント URL |
| `FIRESTORE_COLLECTION` | `portico_servers` | `firestore` | GCP Cloud Firestore コレクション名 |
| `FIRESTORE_PROJECT_ID` | *(未設定)* | `firestore` | GCP プロジェクト ID |
| `FIRESTORE_DATABASE_ID` | `(default)` | `firestore` | GCP Firestore データベース ID（`FIRESTORE_DATABASE` も可） |
| `COSMOSDB_CONNECTION_STRING` | *(未設定)* | `cosmosdb` | Azure Cosmos DB 接続文字列（`ENDPOINT`/`KEY` の代替） |
| `COSMOSDB_ENDPOINT` | *(未設定)* | `cosmosdb` | Azure Cosmos DB エンドポイント URI |
| `COSMOSDB_KEY` | *(未設定)* | `cosmosdb` | Azure Cosmos DB プライマリキー |
| `COSMOSDB_DATABASE` | `portico_db` | `cosmosdb` | Azure Cosmos DB データベース名 |
| `COSMOSDB_CONTAINER` | `portico_servers` | `cosmosdb` | Azure Cosmos DB コンテナ名 |

### 3. 二段キャッシュ & パフォーマンス設定
| 変数名 | デフォルト値 | 必須 | 説明 |
|:---|:---|:---:|:---|
| `CACHE_LAYER` | `two_tier` / `memory` | 任意 | キャッシュ階層 (`two_tier` / `memory` / `valkey` / `none`) |
| `VALKEY_URL` | `redis://localhost:6379/0` | 任意 | 分散キャッシュ Valkey / Redis 接続 URL (`REDIS_URL` も利用可) |
| `CACHE_L1_TTL_SECONDS` | `30` | 任意 | L1 インメモリキャッシュ保持秒数 |
| `CACHE_L1_MAXSIZE` | `1000` | 任意 | L1 インメモリキャッシュ最大保持エントリ数 |
| `CACHE_L2_TTL_SECONDS` | `300` | 任意 | L2 分散キャッシュ保持秒数 |
| `TOOL_CACHE_TTL_SECONDS` | `60` | 任意 | ツール集約定義のキャッシュ保持秒数 |
| `MAX_SERVERS_PER_TENANT` | `50` | 任意 | テナント毎に登録可能な外部 MCP サーバー最大数 |
| `EXTERNAL_MCP_TIMEOUT_SECONDS` | `5.0` | 任意 | 外部 MCP サーバー通信時のタイムアウト秒数 |

---

## クイックスタート

### 前提条件
- Docker & Docker Compose
- （ローカル実行時）Python 3.14+ および [uv](https://github.com/astral-sh/uv)

### 1. Docker Compose での起動 (Valkey 二段キャッシュ付き)

```bash
# 1. 環境変数の準備
cp .env.example .env

# 2. コンテナ起動 (Portico + Valkey + DynamoDB Local)
docker compose up -d --build

# (任意) データベース管理画面やメトリクス監視ツールも同時に起動する場合
# --profile database: DynamoDB Admin (http://localhost:8002)
# --profile monitor: Prometheus (http://localhost:9090), Grafana (http://localhost:3000)
docker compose --profile database --profile monitor up -d

# 3. ログ確認
docker compose logs -f portico

# 4. ヘルスチェック確認
curl -i http://localhost:8001/livez
curl -i http://localhost:8001/readyz
```

- **Portico ゲートウェイ**: `http://localhost:8001`
- **OpenAPI 仕様**: `http://localhost:8001/openapi.json`
- **DynamoDB Admin (GUI)**: `http://localhost:8002` (`--profile database` 有効時)
- **Grafana ダッシュボード**: `http://localhost:3000` (`--profile monitor` 有効時, 認証なし Admin 自動ログイン)
- **Prometheus**: `http://localhost:9090` (`--profile monitor` 有効時)


### 2. ローカル環境での起動 (uv, ゼロ依存 SQLite)

```bash
# 1. 依存関係のインストール (基本: SQLite / Valkey)
uv sync

# (任意) クラウド専用 SDK の追加インストール
# AWS DynamoDB:    pip install "portico[dynamodb]"    (uv add "portico[dynamodb]")
# GCP Firestore:   pip install "portico[firestore]"   (uv add "portico[firestore]")
# Azure Cosmos DB: pip install "portico[cosmos]"      (uv add "portico[cosmos]")
# 全クラウド対応:   pip install "portico[all]"         (uv add "portico[all]")

# 2. アプリケーション起動
uv run uvicorn portico.main:app --host 0.0.0.0 --port 8001 --reload
```

---

## API & MCP 利用例

### ① 外部 MCP サーバーの登録 (`POST /v1/servers`)

外部の MCP サーバーをテナント向けに登録する。エンドポイントの生存確認（`tools/list` プローブ）と SSRF バリデーションが自動実行される。

```bash
curl -X POST http://localhost:8001/v1/servers \
  -H "X-Gateway-Secret: your_gateway_shared_secret" \
  -H "X-Tenant-ID: tenant_demo" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Internal ActiveDirectory MCP",
    "url": "https://mcp-ad.internal.example.com/sse",
    "auth_type": "bearer",
    "auth_token": "eyJhbGciOi...",
    "scopes": ["admin:*", "users:read"]
  }'
```

### ② 外部 MCP サーバー一覧の取得 (`GET /v1/servers`)

```bash
curl -X GET http://localhost:8001/v1/servers \
  -H "X-Gateway-Secret: your_gateway_shared_secret" \
  -H "X-Tenant-ID: tenant_demo"
```

### ③ MCP クライアント連携 (`/v1/sse`)

Claude Desktop や Cursor、LangGraph の MCP 設定に追加することで、統合された全ツールへアクセス可能。

#### Claude Desktop 設定例 (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "portico": {
      "url": "http://localhost:8001/v1/sse",
      "headers": {
        "X-Gateway-Secret": "your_gateway_shared_secret",
        "X-Tenant-ID": "tenant_demo"
      }
    }
  }
}
```

#### LangGraph / Python クライアント例

```python
from mcp.client.sse import sse_client
from mcp.client.session import ClientSession

headers = {
    "X-Gateway-Secret": "your_gateway_shared_secret",
    "X-Tenant-ID": "tenant_demo",
}

async with sse_client("http://localhost:8001/v1/sse", headers=headers) as (read, write):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        print(f"利用可能なツール数: {len(tools.tools)}")
```

---

## パフォーマンス & ベンチマーク

Portico には追加依存なしで動作する組み込みベンチマークスイート（エンドツーエンド HTTP 負荷試験 `benchmarks/load_bench.py` およびホットパス・マイクロベンチマーク `benchmarks/micro_bench.py`）が含まれています。

### 参考実測結果

**計測環境**: `Python 3.14.5` / `Windows AMD64` / `AMD Ryzen 9 7950X 16-Core Processor`  
**計測条件**: 単一 Uvicorn ワーカー（`--workers 1`）、`STORAGE_BACKEND=sqlite`（`:memory:`）、共有シークレット認証有効（`INSECURE_NO_GATEWAY_AUTH=false`）、スコープ認可、ローカル AES-256-GCM 封筒暗号復号、実行時 SSRF 検証、監査ログ出力、ローカル Pure-ASGI モック外部 MCP サーバー（`benchmarks/mock_mcp_server.py`）のフルパイプライン構成。

#### エンドツーエンド HTTP ロードテスト（`-c 50`）

| シナリオ | キャッシュ | リクエスト数 | 総所要時間 | スループット (RPS) | 成功率 (HTTP 200) | レイテンシ (Min / p50 / p90 / p99 / Max) | サーバー RSS (Before → After) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `GET /v1/tools`（`tools_list`, `tenant`） | `memory` | `10,000` | `4.446s` | **`2,249.05 req/sec`** | **`100.00%`**（エラー `0` 件） | `1.59ms` / `22.19ms` / `23.81ms` / `25.59ms` / `183.40ms` | `116.95 MB` → **`120.33 MB`** |
| `POST /v1/tools/{name}/call`（`tool_call`, `tenant`） | `memory` | `5,000` | `8.872s` | **`563.56 req/sec`** | **`100.00%`**（エラー `0` 件） | `1.34ms` / `63.47ms` / `176.62ms` / `336.62ms` / `761.30ms` | `117.16 MB` → **`124.34 MB`** |
| `POST /v1/tools/{name}/call`（`tool_call`, `user` ワーストケース） | `none` | `3,000` | `11.706s` | **`256.29 req/sec`** | **`100.00%`**（エラー `0` 件） | `5.00ms` / `176.20ms` / `287.98ms` / `449.99ms` / `677.34ms` | `117.29 MB` → **`124.58 MB`** |

> [!NOTE]
> `CACHE_LAYER=none`（`tool_call`, `user`）では、リクエストごとに下流 MCP サーバーへ 2 往復（`tools/list` + `tools/call`）＋ SQLite 参照＋ユーザー単位 `(tenant_id, user_id)` 封筒暗号復号が発生します。L1 キャッシュ（`CACHE_LAYER=memory`）を有効化すると、単一ワーカーのままフルパイプラインのツール実行スループットが 2 倍以上（`256.29` → `563.56 req/sec`）に向上します。

#### Python マイクロベンチマーク（`benchmarks/micro_bench.py`）

| ベンチマーク | 実行回数 | 処理時間/op | スループット (ops/sec) | ピークメモリ/op |
| :--- | :---: | :---: | :---: | :---: |
| `check_scope_authorized (Exact Hit)` | `3,571,400` | **`179.4 ns/op`** | `5,573,031` | `9 B/op` |
| `check_scope_authorized (Wildcard Hit)` | `2,764,400` | **`280.6 ns/op`** | `3,563,727` | `9 B/op` |
| `check_scope_authorized (Miss)` | `2,300,000` | **`276.5 ns/op`** | `3,616,357` | `9 B/op` |
| `verify_gateway_secret (Valid)` | `1,385,500` | **`479.5 ns/op`** | `2,085,666` | `10 B/op` |
| `LocalEnvelopeEncryptor.encrypt` | `57,400` | **`9.58 µs/op`** | `104,433` | `343 B/op` |
| `LocalEnvelopeEncryptor.decrypt` | `79,600` | **`10.19 µs/op`** | `98,147` | `150 B/op` |
| `decrypt_auth_config (User-Scoped)` | `51,500` | **`11.64 µs/op`** | `85,909` | `659 B/op` |
| `validate_mcp_url (IP literal)` | `84,800` | **`7.27 µs/op`** | `137,553` | `11 B/op` |

### ローカルでの再現コマンド

```bash
# 1. ツール一覧取得ロードテスト（L1 メモリキャッシュ有効）
uv run python benchmarks/load_bench.py --scenario tools_list --cache memory -n 10000 -c 50

# 2. フルパイプライン同期ツール実行（テナント資格情報・L1 キャッシュ有効）
uv run python benchmarks/load_bench.py --scenario tool_call --credential-scope tenant --cache memory -n 5000 -c 50

# 3. ユーザー個別資格情報ツール実行（キャッシュ無効ワーストケース）
uv run python benchmarks/load_bench.py --scenario tool_call --credential-scope user --cache none -n 3000 -c 50

# 4. 起動中の外部 Portico インスタンスに対する負荷試験
uv run python benchmarks/load_bench.py --url http://localhost:8001 --secret <GATEWAY_SHARED_SECRET> --tool-name <TOOL_NAME> -n 5000 -c 50

# 5. Python ホットパス・マイクロベンチマーク
uv run python benchmarks/micro_bench.py
```

---

## テスト実行

```bash
# 全テスト実行
uv run pytest

# キャッシュを無視して詳細実行
uv run pytest -v -o cache_dir=.pytest_cache

# カバレッジレポート出力
uv run pytest --cov=portico
```

---

## 詳細仕様書 & ガイド

- [仕様書インデックス (docs/ja/README.md)](docs/ja/README.md) ([English](docs/README.md))
- [01. アーキテクチャ & FastMCP ハブ仕様書 (docs/ja/01_gateway_architecture.md)](docs/ja/01_gateway_architecture.md)
- [02. マルチクラウド・ゼロ運用ストレージ & 二段キャッシュ仕様書 (docs/ja/02_mcp_database_schema.md)](docs/ja/02_mcp_database_schema.md)
- [03. テスト・デモ用リファレンスツール実装仕様書 (docs/ja/03_builtin_tools_implementation.md)](docs/ja/03_builtin_tools_implementation.md)
- [04. 外部カスタム MCP サーバー管理 & 動的ディスパッチ仕様書 (docs/ja/04_custom_server_dispatch.md)](docs/ja/04_custom_server_dispatch.md)
- [05. ユーザー単位認可 & OAuth B-1 フロー仕様書 (docs/ja/05_user_auth_and_oauth_flow.md)](docs/ja/05_user_auth_and_oauth_flow.md)
- [06. 共有シークレット無停止ローテーション運用手順書 (docs/ja/operation_secret_rotation.md)](docs/ja/operation_secret_rotation.md)
- [コントリビューションガイド (CONTRIBUTING.md)](CONTRIBUTING.md)
- [セキュリティポリシー (SECURITY.md)](SECURITY.md)
- [変更履歴 (CHANGELOG.md)](CHANGELOG.md)

---

## ライセンス

本プロジェクトは [Mozilla Public License 2.0 (MPL-2.0)](LICENSE) の下で公開されています。
