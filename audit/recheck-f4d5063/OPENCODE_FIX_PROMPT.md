# OpenCode 実行指示 — AD01–AD04

対象実装は `f4d5063`。現行作業ブランチと未追跡ファイルを確認し、既存の変更を保全する。`AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-f4d5063/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f4d5063/test_diagnostics.py` で現行挙動を観測し、修正後の期待を `tests/integration/` の回帰として実装する。既存診断の assert は資料として保存する。
2. AD02 を優先し、GPU slot 解放を対象 GPU fence の回収確認と SQLite コミットに結び付ける。無関係な pending upload と非 GPU fence を待たず、実際の回収未確認では隔離を維持する。
3. AD01 の起動時 upload 残留に追跡付き再試行を追加し、AD03 の完了済み履歴を回収する。正常、連続失敗、SQLite 競合、キャンセル、再送、同時操作を確認する。AD04 は lease の作成・許可を実 I/O 追跡できるループ外処理にし、許可記録と実際の grant の順序を維持する。
4. 並行作業する場合は Dispatcher と StoreIO を分担し、`objects.py` のアップロード・native 変更は一人が調整する。統合後に先行 AA、AB、AC の回帰と AD の追加回帰を実行する。公開契約、受入条件、既存の試験を弱めない。
5. 統合 HEAD で契約、標準 pytest、MCP、Web 型検査・ビルド・試験、ブラウザー、実 stdio・wheel、ruff F821、差分チェックまで完了する。正確な SHA、コマンド、結果、未検証範囲を記録する。再現した関連不良があれば修正と回帰まで進める。

一時ストアと隔離プロセスを使用する。既存 Stable Audio、実 GPU、認証情報、モデル重み、公開待受は別工程。既存の監査資料と未追跡 `audit/recheck-2bac20c/verify.py` を保全する。
