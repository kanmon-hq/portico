# 共有シークレット & 内部 API キー 無停止ローテーション運用手順書 (C-2, P-4)

[English](../operation_secret_rotation.md) | **日本語**

本ドキュメントは、Portico (MCP Gateway) におけるゲートウェイ共有シークレット (`GATEWAY_SHARED_SECRET`) および内部 API キー (`INTERNAL_API_KEY`) を、ダウンタイムおよび認証エラーを一切発生させずに無停止でローテーションする手順を定義する。

---

## 1. ローテーションの前提とアーキテクチャ

Portico では「認証シークレットの無停止ローテーション方針」に基づき、現行キー（Current）と旧キー（Previous）の 2 本を同時に受容する二重検証アーキテクチャを備えている。

- **Gateway 共有シークレット**:
  - `GATEWAY_SHARED_SECRET`: 現在のメインシークレット
  - `GATEWAY_SHARED_SECRET_PREVIOUS`: 移行期間中に許容する直前の旧シークレット
- **内部 API キー**:
  - `INTERNAL_API_KEY`: 現在のメイン内部キー
  - `INTERNAL_API_KEY_PREVIOUS`: 移行期間中に許容する直前の旧内部キー

---

## 2. ローテーション実行フロー (4 ステップ)

```mermaid
sequenceDiagram
    participant SM as AWS Secrets Manager
    participant Portico as Portico (ECS Fargate)
    participant Client as Tollgate / 呼出元サービス

    Note over SM,Portico: Phase 1: 新キー生成 & PREVIOUS 併用デプロイ
    SM->>SM: 新シークレット (Version 2) を生成
    Portico->>Portico: 環境変数更新<br/>GATEWAY_SHARED_SECRET = Ver 2<br/>GATEWAY_SHARED_SECRET_PREVIOUS = Ver 1
    Note over Portico: ローリング再デプロイ (新旧両方を認証通過)

    Note over Client,Portico: Phase 2: クライアント側の切り替え
    Client->>Client: 送信ヘッダーを Ver 2 に切り替え
    Client->>Portico: Ver 2 でリクエスト送信 (正常受容)

    Note over SM,Portico: Phase 3: 旧キー (PREVIOUS) の撤去
    Portico->>Portico: 環境変数更新<br/>GATEWAY_SHARED_SECRET = Ver 2<br/>GATEWAY_SHARED_SECRET_PREVIOUS = (削除/空)
    Note over Portico: ローリング再デプロイ (Ver 2 のみ受容)

    Note over SM: Phase 4: Secrets Manager 旧バージョンの非推奨化
```

---

## 3. 具体的な運用手順コマンド

### ステップ 1: Secrets Manager で新シークレットを採番
```bash
# 新しい 32 文字以上の暗号ランダムシークレットを生成
NEW_SECRET=$(openssl rand -hex 32)

# Secrets Manager に新シークレットを登録 (または新バージョンを発行)
aws secretsmanager put-secret-value \
    --secret-id "portico/gateway-shared-secret" \
    --secret-string "$NEW_SECRET"
```

### ステップ 2: Portico 側へ新旧併用デプロイ
ECS タスク定義の環境変数を更新する：
- `GATEWAY_SHARED_SECRET`: `$NEW_SECRET` (新版)
- `GATEWAY_SHARED_SECRET_PREVIOUS`: `$OLD_SECRET` (直前版)

```bash
# ECS サービスのローリングアップデートを実行
aws ecs update-service \
    --cluster portico-cluster \
    --service portico-service \
    --force-new-deployment
```
※ この時点で Portico は新シークレット・旧シークレットの**いずれのリクエストも 200 OK** で受容する。

### ステップ 3: 呼び出し元 (Tollgate / クライアント) のシークレット更新
Tollgate 等のプロキシ設定側で、Portico 宛ての `X-Gateway-Secret` 送信値を `$NEW_SECRET` に切り替えてローリング再デプロイする。
メトリクス・アクセスログで 401/403 エラーが発生していないことを確認する。

### ステップ 4: Portico 側の旧シークレット (PREVIOUS) 撤去
すべてのクライアント移行が完了後、Portico の環境変数から `PREVIOUS` を削除する：
- `GATEWAY_SHARED_SECRET`: `$NEW_SECRET`
- `GATEWAY_SHARED_SECRET_PREVIOUS`: `""` (未設定)

再度 ECS サービスをローリングデプロイし、新シークレット単一運用へと遷移する。

---

## 4. 緊急切り戻し (ロールバック) 手順

もしステップ 3 の移行途中でクライアント起因の障害が発生した場合は、クライアント側の設定を旧シークレットに戻すだけで即座に復旧可能である（Portico 側は `PREVIOUS` で旧シークレットを受容し続けているため、Portico 側の緊急再デプロイは不要）。
