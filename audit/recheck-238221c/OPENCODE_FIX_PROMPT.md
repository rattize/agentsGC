# OpenCode 実行指示 — AG01–AG03

`238221c` を含む作業ブランチで `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-238221c/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の変更、旧診断、未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py` で旧挙動を確認し、修正後の合格回帰を別に追加する。
2. AG01 を最優先で修正する。進行中の同一 fence launch を置き換えず、失敗した重複試行から元の停止意図を失わせない。実 REST の取消を先行させた場合の grant と子の開始が 0 であること、許可済みの停止と復旧を検証する。
3. AG02 を修正する。同一 fence の取消確定と grant の順序を保ち、別ジョブの SQLite 待ちで native grant を止めない。AG03 を修正し、容量台帳の I/O がイベントループ上のロック待ちに波及しないことを検証する。容量上限を弱めず、終了前は実 I/O と清掃を待つ。
4. 統合担当は AA–AF、AG、契約、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium/Firefox、実 stdio・wheel、ruff F821、差分を統合 HEAD で確認し、SHA、コマンド、結果、未検証範囲を記録する。追加で再現した同範囲の不良も修正と回帰まで進める。

公開契約と既存試験を弱めない。一時ストアと隔離プロセスを使用し、実 GPU、既存 Stable Audio、実資格情報、重み、公開待受は別工程にする。
