# 実装と統合計画

**最大 3 担当を同時に動かす。** 6 つの役割を分け、同じ担当者が別の波で役割を再使用できる。各波はファイルの存在とテスト結果で進行を判断する。

| 波 | 配置 | 終了条件 |
|---|---|---|
| 0 | 保守担当/Core 1 | ベースラインを固定。Python パッケージ、ロック、契約のコピーと fake API、標準開発コマンド、境界の import テスト。 |
| 1 | Core / Runtime / Backends | API、DB、スロット、仮想 GPU と mock を実装。先に独立テスト、Core が構成 root で組み合わせて mock の REST smoke。 |
| 2 | Frontend / MCP / Tests | REST smoke の統合ブランチから開始。クライアントはスキーマ fixture でも開発可。共有 mock E2E と GPU/キャンセル/回復の障害試験。 |
| 3 | Backends / Runtime、統合は Core | HTTP fixture の Stable Audio を検証し、運用者が許可した専用インスタンスで実機ゲート。失敗したらデフォルトは mock のままとする。 |
| 4 | Codex 監査と保守担当 | 統合済み commit に対し受入・監査で残件を記録。 |

SSOT を変更する手順は、要求を issue/PR に記録して影響する schema、operationId、state、移行、クライアント・テストを列挙し、保守担当が関係する所有者と確認する。保守担当専用 `contract/<topic>` ブランチで契約・対応資料・fixture を一括更新し、検証後に契約コミットを先に merge。担当者はそれを取り込んで追従する。承認待ちは現在の契約を保って独立作業を進める。設計の裁定者はリポジトリ保守担当であり、Codex のオンライン滞在を前提にしない。

## ワークツリー

初回は仕様コミットを起点に保守担当が `integration/mvp` ブランチを作成する。波 0 をそこに取り込み、その SHA を波 1 に通知。各担当の起点は通知された SHA。

```sh
git worktree add -b impl/runtime ../creation-studio-runtime <wave-base-sha>
cd ../creation-studio-runtime
opencode run --model '<configured-provider>/<deepseek-model-id>' "$(cat prompts/agent-runtime.md)"
```

他の担当も [TASKS](TASKS.md) のブランチ・プロンプトを使う。DeepSeek の識別子は当該 OpenCode で `opencode models` から選ぶ。初期依存セットアップ後のテストはネットワークなしで実行。各ブランチでコミットし、base SHA・HEAD・変更範囲・コマンド結果・未完了項目を PR/引渡し記録に記載。統合は Core → Runtime → Backends → Core wiring → Frontend/MCP → Tests。ブランチは各自の worktree だけで操作し、保守担当が integration の worktree で merge する。

衝突しやすい箇所は `pyproject.toml`、Python lock、構成 root、共有 fixture。依存追加は Core に宣言してもらい、各担当は自分の private fixture を使う。Frontend は web 内の独立ロック、MCP は mcp 内の独立ロック。Runtime と Backends の境界は明示的な factory に固定する。

## 実装開始時に用意するコマンド

波 0 の Core が `uv sync --locked --extra test`、`uv run pytest tests/core`、`uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765` を成立させる。標準一時データは `CREATION_DATA_DIR`、設定は `CREATION_CONFIG`、プロファイルは `CREATION_PROFILE=mock|fake-api|managed`。フロントは `npm ci && npm run build && npm test`（web）。MCP は `uv sync --locked && uv run pytest`（mcp）。統合試験は `uv run pytest tests/integration` と `npm ci && npm test`（tests/e2e）。実機試験は明示的に別マーカーと設定ファイルを要求し、標準コマンドに含めない。
