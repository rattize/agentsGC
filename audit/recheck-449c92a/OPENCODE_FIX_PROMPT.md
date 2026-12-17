# OpenCode 実行指示 — AJ01

`449c92a` を含む作業ブランチで `AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`audit/recheck-449c92a/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の変更、旧診断と未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-449c92a/test_diagnostics.py` で同期と非同期の順序差を確認する。旧挙動の診断を保全し、修正後の期待を別の回帰に書く。
2. 同期の直接清掃でも abort の停止通知を監視走査の終了待ちより先にする。子の回収確認と実監視 I/O の完了前に予約、staging、flock を解放しない。古い監視結果が別 worker に作用しないことを確認する。
3. 回帰は実子と監視ワーカーのバリアを使い、停止通知と回収の順序、走査中の保持、走査解放後の清算、非同期の対照、fence 再利用を確認する。AI 回帰と先行ゲートを統合 HEAD で実行し、SHA、正確なコマンド、結果、未検証範囲を記録する。
4. QA01 の AD04 回帰は、公開済み `SUCCEEDED` と追跡清掃完了を個別に待つようにする。並行 GET と別スロットの検査、および追跡が片付いたという既存アサーションを保つ。単独反復と標準 pytest で確認する。

公開契約と既存試験を維持する。一時ストアと隔離プロセスを使い、実 GPU、既存 Stable Audio、実資格情報、重み、公開待受は別工程にする。
