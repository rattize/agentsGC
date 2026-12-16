# OpenCode 実行指示 — AE01・AE02

実装 `6234e40` を含む作業ブランチで `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-6234e40/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の変更、監査診断、未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-6234e40/test_diagnostics.py` で旧挙動を再確認する。新しい合格回帰は `tests/integration/` に追加する。
2. AE02 を優先する。GPU 照会が回復したとき、実際の GPU 回収証跡と GPU fence の清掃・SQLite 解放で判断する。無関係な upload や別レーンの清掃に GPU を待たせない。真の回収未確認と SQLite 競合では排他を維持する。
3. AE01 を修正する。停止意図を grant 判定に反映し、起動許可記録の同期を完了する前に取消、期限切れ、終了が確定した場合に grant 0、対象の子の開始 0 を実プロセスで検証する。許可済みの停止では既存の回収証跡を保つ。
4. 分担可能なら Dispatcher / native の作業を並行し、統合担当が停止から SQLite 解放までの境界を確認する。確認した範囲の不良は再現、修正、回帰まで続ける。公開契約や既存試験を弱めない。
5. AA–AD、AE 回帰、契約、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium/Firefox、実 stdio・wheel、ruff F821、差分検証を統合 HEAD で実行する。対象 SHA、正確なコマンド、合否、保留範囲を記録する。

一時ストアと隔離プロセスを使う。実 GPU、実資格情報、既存 Stable Audio、重み、公開待受は別工程。
