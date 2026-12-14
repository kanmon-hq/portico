# Portico — コンポーネント内部仕様書インデックス

[English](../README.md) | **日本語**

本ディレクトリ（`docs/ja/`）には、Portico (MCP Gateway) 固有の**内部アーキテクチャ、FastMCP ハブ設計、マルチクラウド・ゼロ運用ストレージ (DynamoDB/SQLite等) 仕様、標準 SaaS アダプター実装、および外部カスタム MCP サーバー連携**をまとめています。

---

## ドキュメント一覧

| # | ドキュメント名 | 概要・対象領域 |
|---|----------------|----------------|
| **01** | [アーキテクチャ & FastMCP ハブ仕様](01_gateway_architecture.md) | REST / SSE 二重インターフェース、FastAPI ライフサイクル、環境変数マッピング |
| **02** | [マルチクラウド・ゼロ運用ストレージ & DynamoDB テナント分離仕様](02_mcp_database_schema.md) | SQLite / DynamoDB (1テーブル設計) / Firestore / Cosmos DB、テナント分離 & 越境防止、二段キャッシュ |
| **03** | [テスト・デモ用ツール実装 & モック仕様](03_builtin_tools_implementation.md) | PoC 検証用リファレンス (Slack / Google Workspace)、OAuth スコープ、`MOCK_EXTERNAL_APIS` 分岐 |
| **04** | [外部カスタム MCP サーバー管理 & 動的ディスパッチ仕様](04_custom_server_dispatch.md) | 外部 MCP サーバー登録・ヘルスチェック (`/servers`)、動的ルーティング、プロキシ実行 |
| **05** | [ユーザー単位認可 & 個人データ連携 (OAuth / User Credentials) 仕様](05_user_auth_and_oauth_flow.md) | `credential_scope` (`tenant`/`user`)、`tool_scopes`、B-1 OAuth フロー (従来型 / MCP OAuth 2.1 Discovery / PAT) |
| **06** | [共有シークレット・運用手順書](operation_secret_rotation.md) | AWS Secrets Manager を用いた無停止ローテーション手順 (C-2) |

---

## 関連リンク
- [Portico README (日本語)](../../README.ja.md)
- [全体開発ガイドライン (CONTRIBUTING.md)](../../CONTRIBUTING.md)
