# OpenCode 実行指示 — AH01・AH02

現行ブランチを確認し、`8458bfa` を含む HEAD で `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-8458bfa/FINDINGS.md`、`REMEDIATION_PLAN.md` を読む。既存の変更、監査診断、未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-8458bfa/test_diagnostics.py` で現行挙動を確認する。修正後の期待は既存診断と別の回帰に書く。
2. AH01 を修正する。同じ staging の既存・進行中の書込みと native 予約の切替を調整し、除外する全バイトを容量台帳に移す。上限超過の拒否、原子的な並行予約、取消、清算、flock を確認する。
3. AH02 を修正する。監視走査を追跡付きでループ外に出し、並行 GET と別 CPU の進行を確認する。実行中の直接書込み検知、取消、期限、shutdown、古い走査結果の fence 検査を維持する。
4. 両方を統合し、AA–AG、AH、契約、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium/Firefox、実 stdio・wheel、ruff F821、差分を統合 HEAD で確認する。SHA、コマンド、結果と未検証範囲を記録する。同じ範囲で再現した不良は回帰追加まで進める。

公開契約と既存試験を弱めない。一時ストアと隔離プロセスを使用する。実 GPU、既存 Stable Audio、実資格情報、重み、公開待受は別工程。
