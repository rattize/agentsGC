# OpenCode 実行指示 — AI01・AI02

実装 `08889d8` と監査資料を含むブランチで `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-08889d8/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の変更、旧診断と未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py` で旧挙動を確認する。修正後の期待を別の統合回帰にする。
2. AI01 を修正する。private input のコピーと native 予約を同じ書込み境界で判断し、native が先に確定した場合の未計上書込みを防止する。逆の順序、第三者の容量確保、取消・handoff とともに絶対上限を確認する。
3. AI02 を修正する。通常経路と同期直接清掃の監視 I/O 完了の条件を揃える。未完了時の早期清算、ループ停止、古い監視の作用を防ぎ、従来の引き渡し保護を維持する。
4. AA–AH、AI、契約、標準 pytest、MCP、Web 型検査・ビルド・試験、Chromium/Firefox、実 stdio・wheel、ruff F821、差分を同じ統合 HEAD で確認する。実装 SHA、正確な試験コマンド、結果、未検証範囲を記録する。

公開契約と既存試験を維持する。一時ストアと隔離プロセスを使用し、実 GPU、既存 Stable Audio、実資格情報、モデル重み、公開待受は別工程にする。
