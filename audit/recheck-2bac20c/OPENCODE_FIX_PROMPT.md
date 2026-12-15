# OpenCode に渡す指示

Creation Studio の `e5e0b10`（実装 `2bac20c`）を対象に、独立監査で再現した U01〜U06 を修正してください。最初に `AGENTS.md`、`docs/{MVP_SCOPE,ARCHITECTURE,TASKS,ACCEPTANCE_TESTS,IMPLEMENTATION_PLAN}.md` と担当 `prompts/agent-*.md` を読み、次に `audit/recheck-2bac20c/{FINDINGS,TEST_RESULTS,REMEDIATION_PLAN}.md` を読んでください。過去の未追跡ファイルを含めユーザーの作業を保全してください。

1. Core と Backends は個別のブランチ／worktree で並行作業できます。Core は U01、U05、U06 を担当し、ロック解放と実際の書込み完了を順序付け、二つの fence から同時に進捗を更新しても 1 Hz を保ちます。DB の writer 待ちをイベントループから外し、争用時の終了と再試行も検証します。Backends は U03 と U04 を担当し、HTTP 応答ボディ全体と再試行を単調時計で制限し、資格確認を通った同一 probe の値だけを公開します。
2. U02 は Core、Backends、必要に応じて Runtime が保守担当と出力境界を決めます。ヘルパー経由の既存制限を維持し、native 子プロセスの直接書込みにも強制可能な予算を適用してください。内部境界の契約変更が必要なら公開・内部契約の変更手順を使い、該当ファイルの所有者へ引き渡してください。
3. 各担当は現実の競合窓を使う最小回帰を、修正前の失敗と修正後の成功の両方で記録してください。診断の `reproduce.py` は現コードの欠陥を確認するためのプログラムです。受入試験は所見に記載した期待値を assert してください。既存試験、受入条件、隔離、期限、cancel、POST 非再送、認可の要件を弱めないでください。
4. Tests 担当は統合後の同一コードで新旧回帰、契約検証、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium と Firefox の 2 解像度、実 stdio と wheel を実行してください。担当外のコードには手を入れず、Core が統合と配線の責任を持ちます。最大 3 担当を同時に動かしてください。
5. 最終報告に基点・最終 SHA、コマンドと結果、変更範囲、未検証項目を書いてください。実 GPU、既存 Stable Audio、物理 ENOSPC／電断、製品別 MCP、SSH/TLS、GitHub Actions は個別に記録してください。標準試験で外部サービスに接触せず、モデル重みの取得、既設サービスの操作、公開 bind を行わないでください。
