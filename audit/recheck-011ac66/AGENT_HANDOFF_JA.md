# Creation Studio 引き継ぎ指示 — A16-D02

あなたは Creation Studio の実装・統合・QA 担当です。過去の会話を前提にせず、以下のリポジトリと資料から作業を開始してください。独立監査と最終判定は別担当の Codex が行います。あなたは実装、自己レビュー、試験、再現可能な証跡の提出まで担当してください。

## 現在の目標

既存の Stable Sound と同じ実装を使った専用インスタンスで、Creation Studio から Stable Audio 3 Medium の生成、成果物の保存と取得、取消、GPU 回収までを通すこと。実運用中の Stable Sound と ComfyUI は独立して利用できる状態を保ってください。

作業場所は `~/Desktop/Agentworks/creation-studio`。引き継ぎ時点のブランチは `fix/recheck-ddfcf78`、HEAD は `c8581bc` です。開始時に git status、履歴、worktree、HEAD と提案の差分を確認し、後続の変更があれば取り込んで判断してください。既存の未追跡 `audit/recheck-2bac20c/verify.py` は保全し、作業前後で SHA-256 が `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` と一致することを確認してください。コミットは対象ファイルを明示して行います。

## 最初に読む資料

1. `AGENTS.md`、`docs/MVP_SCOPE.md`、`docs/ARCHITECTURE.md`、`docs/TASKS.md`、`docs/ACCEPTANCE_TESTS.md`、`docs/IMPLEMENTATION_PLAN.md`
2. `docs/BACKEND_SPEC.md`、`docs/GPU_LIFECYCLE.md`、`contracts/openapi.yaml`、`contracts/schemas/`、`contracts/interfaces/`
3. `audit/recheck-011ac66/A16_D02_SPEC_CHANGE_PROPOSAL.md` の最新版全文。今回の変更範囲と受入条件の基準です。
4. 同ディレクトリの `FINDINGS.md`、`AUDIT_REPORT.md`、`OPENCODE_FIX_PROMPT.md` と `audit/a16-live/SHARED_POLICY_ACCEPTANCE.md`。旧指示と最新版が異なる箇所は最新版の承認済み内容を優先してください。

## 経緯と現状

- `4656e7c` が初期仕様。MVP は共有素材ストア、REST、MCP、Web、ジョブ管理、GPU 管理、mock と最初の実モデル Stable Audio 3 です。
- `678eb24` までに所有権、取消、永続化、容量管理、native worker、障害回復の多数の回帰を修正済みです。既存の回帰を維持してください。
- `c03a7af` で GPU 共有仕様を承認し、`011ac66` で実装。既定は strict。shared は明示選択時に外部 GPU プロセスを観測しつつ、空き VRAM、温度、観測の鮮度、所有権と隔離状態を確認します。Studio 内の GPU 排他は維持します。
- `f1a5075` の実機受入は RTX 3090 で外部 7 コンテキストを保持し、専用サービスの一時コピーに互換処理を追加して WAV 生成、再利用、取消、回収を確認しました。2 プロファイルは同じ Medium キャッシュを使用。物理 OOM は未実施です。
- `2446b71` の独立監査で共有ポリシーと実 CUDA ワーカーの回収を再確認。標準 pytest 1040 passed、ブラウザー 4 skipped、MCP 123 passed、Web 54 passed が比較基準です。今回の結果は改めて測定してください。
- 残るリリース阻害項目が A16-D02 です。現行アダプターは拡張 API を前提にし、既存サービスはモデル別の上限を /models に持ち、生成時に遅延ロードし、成果物を files[] で返します。上流 SHA-256 は提供されません。
- `5798345` は初回提案。最新版 `c8581bc` は未知の protocol を Core の設定読込み段階で拒否する条件を追加済みです。提案のコミットと承認記録を区別してください。

## 承認と進行手順

この指示書を引き継ぎ資料として受け取った場合は、承認記録を確認し、未承認なら現行仕様のまま読み取り調査、既存試験、作業計画を進めてください。運用者が以下の承認文を明示した場合は、記載の範囲で実装へ進み、同じ承認を再度求める必要はありません。

> A16-D02 の改訂提案 c8581bc を承認します。Core の起動前検証、Studio 側の native 対応、既存 extended の維持、仕様・fixture・回帰の更新、全オフライン試験を進めてください。実機受入は専用環境の条件を確認し、別途承認を得て実施してください。

承認後は `docs/IMPLEMENTATION_PLAN.md` の手順に従い、影響範囲と承認を記録し、`contract/a16-d02-native-stable-audio` で仕様・対応資料・fixture を検証して先に統合してください。実装は Core 設定、Backends、QA の所有範囲に分け、該当する `prompts/agent-*.md` を使います。並行作業が可能なら独立した worktree を使い、保守担当が統合します。追加 worktree は `../creation-studio-worktrees/` 配下に置き、既存 worktree は保全してください。

## 実装の必須条件

1. `protocol: native | extended` を明示選択。省略時は extended。未知値、空値、型不正は設定読込みで ConfigError。実アプリの起動試験で Runtime.start、HTTP クライアント生成、HTTP 通信、unit 起動・停止が各 0 件であることを確認してください。既定の extended の挙動と検証を維持します。
2. native はサービス `90d1df244e613a47acd01950eac78fb506695f72`、実装 revision `4007b6f2987bcb760626c2b4ae3e3541753984e9`、Medium `d4d3579395a8ac0df4ab13b5b1d7138ce7290f81` を基準にします。ローカルのサービスソースと実際の OpenAPI を照合し、デプロイされたコードの同一性を証明できる範囲を記録してください。
3. native は /health の CUDA と状態、認証済み /models の一致するモデルの repo、revision、cache、実装 revision、有限な上限を確認します。設定上限と Studio 上限も適用し、劣化した観測で確定済みの能力を上書きしないこと。REST と MCP の公開上限と受付結果を照合してください。
4. native の load は準備確認です。/models/load を呼ばず、実ロードは /audio/generate のジョブ内で進行します。単調時計の期限、フェンス、取消、停止確認を維持し、応答が不確かな生成 POST は再送しません。404 による自動切替も禁止します。進捗は実際の stage と completed_steps から算出します。
5. 成功ジョブと metadata の ID、モデル、revision、実効パラメータ、seed、形式、サイズを照合してください。乱数 seed は上流が確定した値を照合します。固定パスで取得し、上流の path や download_url は使いません。WAV/OGG の独立検査、上限、全件検証後の公開を維持します。native のローカル SHA-256 と上流検証の有無を REST/MCP の inspection まで確認し、extended は上流 SHA-256 の一致を必須とします。
6. 取消未確認、通信断、異常終了では専用 unit の回収を確認し、失敗時の素材公開を防ぎます。公開契約、DB、GPU ポリシーの変更が必要と判明した場合は根拠と影響範囲を提示し、当該変更の承認を得てください。

## 試験と運用上の制約

標準試験は一時ストアと fixture を使い、外部通信、実 GPU、実サービス、重み取得を禁止します。認証情報、プロンプト本文、実ファイルパス、上流の生エラーをログやコミットに含めないでください。外部リポジトリを書き換えず、稼働中のサービスや他プロセスを停止・再起動しないでください。公開 bind、Docker ソケットの権限変更、実運用設定の変更は禁止します。

最低限の統合ゲートは以下です。新規 native 回帰、既存の Stable Audio・GPU 共有・取消・回収回帰、実 stdio MCP、wheel 試験も明示的に確認してください。

```bash
.venv/bin/python contracts/validate.py
UV_OFFLINE=1 .venv/bin/python -m pytest -q
(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py
uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit
uv build --offline --wheel
git diff --check c8581bc..HEAD
```

実機受入は別途承認された専用 unit、専用 token、ループバックの別ポート、分離した SQLite・出力・ストア、既存キャッシュの読み取り専用利用で実施します。既存サービスへの生成は禁止です。互換 shim を使わず、shared で実 REST と実 stdio MCP の生成・取得、上限、再利用、idle 解放、取消、障害復旧を確認します。外部プロセス保護、管理 cgroup、NVML、VRAM 前後、後片付けを記録してください。物理 OOM を意図的に起こさないでください。専用環境が不足する場合は不足項目と未検証範囲を明記してください。

## 完了報告と次の範囲

仕様、実装、実機証跡を別コミットにし、ブランチ、基点、各 SHA、変更ファイル、実行コマンド、結果、失敗・再試行・スキップ、未検証項目、再現手順、証跡のパスを日本語で提出してください。独立監査用に、実装 SHA と試験記録 SHA を明確に区別してください。

Irodori TTS、Kimodo、TRELLIS.2 は次の工程です。既存の `../creation-studio-model-lab/` と `audit/real-model-20261221/RESULTS.md` に実験記録があります。Irodori は WAV、Kimodo は NPZ/BVH、TRELLIS.2 は第1段階のボクセル生成まで検証済みです。正式アダプター、モーション形式、メッシュ・PBR は別途設計します。今回の作業は A16-D02 までです。
