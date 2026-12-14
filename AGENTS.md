# Creation Studio

このリポジトリは現在、実装前の仕様ベースラインです。最初に [MVP](docs/MVP_SCOPE.md)、[アーキテクチャ](docs/ARCHITECTURE.md)、[作業割当](docs/TASKS.md)、[受入試験](docs/ACCEPTANCE_TESTS.md) を読む。実装担当は対応する `prompts/agent-*.md` を使用する。

- 公開 API は `contracts/openapi.yaml` と `contracts/schemas/`、ジョブ遷移・MCP 対応・内部境界は `contracts/interfaces/` を正とする。矛盾を見つけたら [変更手順](docs/IMPLEMENTATION_PLAN.md) に従う。
- 役割の所有範囲だけを編集する。アプリの配線は Core が担当する。テストのために契約や他担当のコードを無断で変更しない。
- 標準テストでは CUDA、モデル、既存サービス、外部 API、インターネット通信を使用しない。依存導入は事前のセットアップ工程で行う。重みの取得と実運用サービスの変更は別の承認済み工程で行う。
- 認証情報、プロンプト本文、実ファイルのパス、上流の生のエラーをログに出さない。外部リポジトリを書き換えない。
