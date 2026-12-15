# OpenCode — Creation Studio 0d9a9ea 再監査の修正指示

あなたは Creation Studio の修正・統合担当です。リポジトリは `~/Desktop/Agentworks/creation-studio`、被監査実装は `0d9a9ea4140faf1885fcd74358ccbac71a5e9a04` です。この監査を含む最新 main から作業を開始してください。作業ツリー、履歴、worktree を確認し、既存のユーザー変更を保持してください。

最初に `AGENTS.md`、`docs/MVP_SCOPE.md`、`docs/ARCHITECTURE.md`、`docs/TASKS.md`、`docs/ACCEPTANCE_TESTS.md`、`docs/IMPLEMENTATION_PLAN.md`、`contracts/` を読んでください。本監査の所見、再現、ファイルと行、期待結果、パッケージ別の受入は `audit/recheck-0d9a9ea/{FINDINGS,TEST_RESULTS,REQUIREMENTS_MATRIX,REMEDIATION_PLAN}.md` にあります。`verify.py` は監査時点の観測用です。修正後のテストには、失敗状態や容量上限などの期待結果を明示的な assert で入れてください。

## 修正すべき観測結果

1. **T01／P0**　ASGI shutdown 後、旧 Core がロックを解放し、次の Core が取得してからも、旧 `to_thread` が SQLite の成功 CAS と素材登録を完了する。ストアに触れる実 I/O を所有期間内に収める。バリアで collection、publication と claim/input 準備を止め、終了・次の所有者・後始末の順序を実 SQLite・ファイルと別プロセスで検証する。
2. **T02／P0**　上限 100 B の通常 mock で、出力 staging の `usage()` が収集前に 255 B、予約 0。書き込み前から発行元が守れる容量境界を設ける。生成、入出力コピー、upload の同時実行、失敗、取消、再起動の各ピークと回収を検証する。
3. **T03／P1**　Stable Audio の 50 ms 準備窓に 150 ms 応答が間に合わなくても load に進む。`/health` 401 に続く `/models` の切断が 401 を覆い、双方を再試行する。同じ単調時計の期限を GET と load 採否に適用し、auth failure と非再試行エラーを保持する。正規 cold start の GET 待ち、取消と POST 一回を維持する。
4. **T04／P1**　上限 3 秒を資格確認し load に成功しても、初回 generate の失敗後は REST に 30 秒が残り、4 秒を `202` で受付する。資格確認済み snapshot を成否とは独立して共有 schema と検証に適用する。実 stdio MCP と REST が同じ値とエラーを返し、余分な probe/start を起こさないことを試験する。
5. **T05／P1**　GPU stop が executor 内で待機する間、CPU job が `QUEUED` のままになる。GPU の停止・観測・隔離は GPU lane の進行条件とし、CPU の claim、実行、完了、取消を独立させる。GPU が回収証明前に次のジョブを開始しないことと、GPU 待ち中に CPU 2 枠が利用できることを同じ回帰で確認する。
6. **T06／P2**　固定時計の同一 tick で stage を変える通常進捗 4 件がすべて書き込まれ、成功 fence の marker が 1 件残る。通常進捗の上限を fence 単位で適用し、状態遷移は即時に永続化する。成功を含む全終端の marker 回収と旧 fence の拒否を反復試験する。

## 分担と統合

一つの統合担当を置き、専用のブランチまたは worktree に分けて W1 Core、W2 Storage、W3 Stable Audio、W4 Runtime/進捗、W5 統合 QA を割り当ててください。W1、W2、W3 のテストと担当範囲内の改修は並行開始できます。W4 は Runtime と JobRepository を先に検証し、W5 は最初に横断 fixture を準備してください。`studio/core/dispatch.py` と `studio/core/container.py` の配線は一人が所有し、W2–W4 からの結線は W1 のコミットに続けて統合してください。W2 が Stable Audio 固有の出力箇所に関与する場合は W3 と重複しない差分に分けてください。

公開 API、JSON Schema、job/asset の意味、受入基準、既存の断言を維持してください。内部境界の変更が必須と判明した場合は、`docs/IMPLEMENTATION_PLAN.md` の変更手順に沿って設計差分と影響範囲を保守者に提示してください。旧監査と元のテストに基づく regressions は残し、現行回帰に新しい失敗条件を追加してください。実装のスコープは監査所見に絞ってください。

開発と試験には一時 SQLite、専用の一時ストレージ、loopback の動的ポート、テスト所有の子プロセス、fake GPU/unit、Stable Audio HTTP fixtures を使用してください。既設 Stable Audio、実 GPU/systemd unit、モデル重み、外部 API、無関係なプロセスは運用者工程の対象です。ネットワーク公開、実環境の変更、実データを使った診断はこの修正の範囲外です。

## マージ後のゲート

```sh
UV_OFFLINE=1 uv run --locked --no-sync python contracts/validate.py
UV_OFFLINE=1 uv run --locked --no-sync pytest -q
(cd mcp && UV_OFFLINE=1 uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
UV_OFFLINE=1 CREATION_BROWSER_TESTS=1 uv run --locked --no-sync pytest tests/e2e/test_browser_smoke.py -q
UV_OFFLINE=1 uv run --locked --no-sync pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py
uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit
```

実装側の新規回帰を標準スイートから実行できるようにしてください。既存の Ruff 既定ルール全体は別の結果として記録してください。最後に `docs/REMEDIATION_PROGRESS.md` に所見ごとのテスト名、再現前後、実行コマンド、結果、スキップ、コミット、残件を追記してください。未実施の A16、実 Stable Audio 資格確認、GitHub Actions、製品別 MCP 接続、実 SSH/TLS を明示し、fixture と物理測定の結果を区別してください。
