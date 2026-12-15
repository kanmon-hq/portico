# Portico コントリビューションガイド

Portico への貢献をご検討いただき、ありがとうございます！  
本プロジェクトは、Model Context Protocol (MCP) をベースとした、安全でスケーラブルなマルチテナント向け実行ゲートウェイ統合ハブを提供することを目指しています。新機能の提案、バグ報告、ドキュメントの改善など、あらゆる貢献を歓迎します。

> For the English version, see [CONTRIBUTING.md](CONTRIBUTING.md).

---

## 目次

1. [行動規範 (Code of Conduct)](#1-行動規範-code-of-conduct)
2. [開発ワークフロー](#2-開発ワークフロー)
3. [ローカル開発環境のセットアップ](#3-ローカル開発環境のセットアップ)
4. [アーキテクチャと設計原則](#4-アーキテクチャと設計原則)
5. [コーディング規約](#5-コーディング規約)
6. [テスト規約](#6-テスト規約)
7. [プルリクエスト (PR) チェックリスト](#7-プルリクエスト-pr-チェックリスト)

---

## 1. 行動規範 (Code of Conduct)

すべての参加者が安全かつ敬意を持ってコラボレーションできるよう、オープンで歓迎されるコミュニティの維持に努めてください。相手を尊重した建設的なフィードバックと対話を心がけてください。

---

## 2. 開発ワークフロー

### Issue の作成
- バグの報告や新機能の提案を行う場合は、まず [GitHub Issues](https://github.com/kanmon-hq/portico/issues) を作成してください。
- 既存の Issue や PR で類似の議論がないか事前に確認してください。

### ブランチ戦略
- `main` ブランチから作業用ブランチを作成してください。
- ブランチ名は以下のプレフィックスを使用してください：
  - `feature/<機能名>`: 新機能の追加
  - `fix/<バグ内容>`: バグ修正
  - `docs/<ドキュメント名>`: ドキュメント修正
  - `refactor/<リファクタ内容>`: 振る舞いを変えないコード整理

```bash
git checkout -b feature/external-server-health-monitor
```

### コミットメッセージ規約
コミットメッセージには [Conventional Commits](https://www.conventionalcommits.org/) 形式を採用しています。

形式: `<type>(<scope>): <description>`

| Type | 説明 | 例 |
|---|---|---|
| `feat` | 新機能の追加 | `feat(servers): add automatic health probe for external MCP servers` |
| `fix` | バグ修正 | `fix(validator): prevent ssrf bypass via ipv4-mapped ipv6 addresses` |
| `docs` | ドキュメントの変更 | `docs(readme): update gateway secret authentication and endpoints` |
| `test` | テストの追加・修正 | `test(auth): add gateway shared secret rotation resilience test` |
| `refactor`| リファクタリング | `refactor(dispatch): streamline namespaced tool proxy routing` |
| `chore` | ビルド設定や補助ツールの変更 | `chore(deps): bump fastmcp` |

主要な `<scope>` の例: `router`, `dispatch`, `servers`, `auth`, `admin`, `storage`, `tools`, `config`, `audit`, `metrics`

---

## 3. ローカル開発環境のセットアップ

### 前提ツール
- **Python**: 3.14+ (必須)
- **uv**: 高速な Python パッケージマネージャー ([インストール手順](https://github.com/astral-sh/uv))
- **Docker** & **Docker Compose** (任意: Valkey/Redis やクラウドエミュレータ起動用)
- **Git**

### セットアップ手順

```bash
# 1. リポジトリのクローン
git clone https://github.com/kanmon-hq/portico.git
cd portico

# 2. 仮想環境の作成と依存関係の同期
uv sync

# 3. 環境変数の設定
cp .env.example .env

# 4. ローカルサーバー起動 (デフォルトはゼロ運用 SQLite ストレージ)
uv run uvicorn portico.main:app --host 0.0.0.0 --port 8001 --reload
```

サーバーが起動したら、別ターミナルでヘルスチェックを確認します：
```bash
curl -i http://localhost:8001/livez
curl -i http://localhost:8001/readyz
```

---

## 4. アーキテクチャと設計原則

### ディレクトリ構成と役割

```text
src/portico/
├── api/              # API ルーティング (/v1/*, /v1/admin/*, ops) & 依存性注入 (deps)
├── core/             # グローバル設定 (config)、FastMCP 4 ハブ初期化
├── cache/            # 二段キャッシュ (L1: In-Memory, L2: Valkey/Redis)
├── storage/          # ゼロ運用ストレージ (SQLite, DynamoDB, Firestore, Cosmos DB)
├── schemas/          # Pydantic リクエスト/レスポンス & RFC 9457 エラースキーマ
└── services/         # サーバー管理、OAuth 2.0/2.1、ディスパッチ、監査ログ、メトリクス、URL 検証、暗号化
```

### 厳守すべき設計・セキュリティルール

Portico のコード変更時は、以下のルールを厳守してください：

1. **Gateway 共有シークレット照合（Tollgate / Kura 連携）**:
   - ゲートウェイからのリクエスト信頼確認には `X-Gateway-Secret` を使用し、タイミング攻撃防御のため必ず `secrets.compare_digest` で定数時間比較を行うこと。
2. **Fail-Fast 整合性検証（コンフリクト即時遮断）**:
   - クライアント指定の `tenant_id` / `user_id` とプロキシ指定の `X-Tenant-ID` / `X-User-ID` に不一致がある場合は、暗黙的に上書きせず `403 Forbidden` で即座に遮断すること。
3. **管理者 API 保護（`/v1/admin/*`）**:
   - 管理専用 API（`/v1/admin/*`）は `ADMIN_API_KEY`（`Authorization: Bearer` または `X-Admin-Secret`）の定数時間比較で保護し、未設定時は `401 Unauthorized` で Fail-Fast 拒絶すること。
4. **SSRF 防止・安全性検証**:
   - 外部 MCP サーバー登録・実行および OAuth 通信時は、プライベート IP、ループバック、クラウドメタデータ IP（`169.254.169.254`, `100.100.100.200`）、IPv4-Mapped IPv6 アドレスへのアクセスを即時検証・遮断すること。
5. **暗号化キー・シークレット未設定時の起動時エラー（Fail-Fast）**:
   - 外部サーバーの認証トークン暗号化キー（`KMS_KEY_ID` / `SECRET_ENCRYPTION_KEY`）や本番用ゲートウェイシークレット（`GATEWAY_SHARED_SECRET`）が未設定の場合、本番環境ではデフォルト値にフォールバックせず起動を拒否すること。
6. **ユーザー別資格情報の厳格分離**:
   - `credential_scope="user"` のサーバーではテナント共有資格情報へのフォールバックを一切行わず、`(tenant_id, user_id)` をエンベロープ暗号化コンテキストにバインドすること。
7. **構造化監査ログの必須記録**:
   - ツール実行ごとの結果、実行時間、テナント情報、キー ID を `portico.audit` に構造化ログとして必ず記録すること（生トークン・シークレットは出力しない）。

---

## 5. コーディング規約

### リント & フォーマット
Portico では [Ruff](https://github.com/astral-sh/ruff) をリントおよびフォーマッターとして採用しています。コミット前に必ず実行してください：

```bash
# フォーマット実行
uv run ruff format .

# 静的解析 & リント実行
uv run ruff check .
```

### 型ヒント & 非同期 I/O
- すべての関数およびメソッドに適切な型ヒントを付与してください（`from __future__ import annotations` を推奨）。
- I/O バウンドな処理（HTTP 通信、ストレージアクセス）は必ず `async` / `await` を使用し、ブロッキング処理を避けてください。
- 外部 HTTP 通信には `httpx.AsyncClient` を使用し、必ずタイムアウトを設定してください。

### エラーハンドリング & 機密情報マスキング
- API エラーは RFC 9457（`application/problem+json`）形式で返却し、生のスタックトレースやシークレットをレスポンスに露出させないでください。
- ログ出力時、API キーや外部トークンはマスキング処理を徹底してください。

---

## 6. テスト規約

```bash
# 全テスト実行
uv run pytest

# カバレッジレポート出力
uv run pytest --cov=portico --cov-report=term-missing
```

- SQLite `:memory:` やモックを活用し、外部 SaaS 接続なしで単体テストが完結できるように設計してください。
- 正常系だけでなく、SSRF 禁止 IP、認証不備、スコープ制限、タイムアウトなどのエッジケースを確実に検証してください。

---

## 7. プルリクエスト (PR) チェックリスト

- [ ] 最新の `main` ブランチを取り込んでいるか
- [ ] 全テストが成功するか（`uv run pytest`）
- [ ] リンター・フォーマッターを通過しているか（`uv run ruff check .` / `uv run ruff format --check .`）
- [ ] 新機能・修正内容に対応するテストが含まれているか
- [ ] コミットメッセージが Conventional Commits 規約に準拠しているか
- [ ] コード内にハードコードされたシークレットや既定値フォールバックが含まれていないか
- [ ] 必要に応じて `README.md`、`docs/`、`llms.txt` を更新しているか
