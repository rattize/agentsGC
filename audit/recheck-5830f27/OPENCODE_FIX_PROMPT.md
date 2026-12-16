# OpenCode 実行指示 — AF01・AF02

現行ブランチを確認し、`5830f27` を含む HEAD で `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-5830f27/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の変更、監査診断、未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-5830f27/test_diagnostics.py` で現行挙動を確認し、修正後の期待を回帰に追加する。
2. AF01 を修正する。REST が確定した取消と、同じ fence の grant の順序を一貫させる。Dispatcher 向けの通知遅延中でも、取消が grant より早ければ実子を起動しない。grant 済みの回収と未確認時の所有権保持を維持する。
3. AF02 を修正する。容量予約で行う filesystem I/O を追跡付きでオフロードする。予約開始から launch までの間に停止しても、遅れた予約や grant を残さず清算する。容量上限、実 I/O 待機と flock を維持する。
4. 両方を統合し、前回までの AA–AE、現行の AF、契約、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium/Firefox、実 stdio・wheel、ruff F821、差分を確認し、検証対象 SHA と正確なコマンドを記録する。検証で再現した関連不良も同じ範囲で修正・回帰まで進める。

公開契約と既存試験を弱めない。一時ストアと隔離プロセスを使用し、既存 Stable Audio、実 GPU、実資格情報、モデル重み、公開待受は別工程にする。
