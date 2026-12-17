# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AJ01 直接清掃の停止通知順序 | P3 | `studio/storage/objects.py` と担当回帰 | 監視走査中でも子を先に停止。実 I/O の完了と回収確認までは予約・staging・flock を保持。 |
| QA01 AD04 の清掃完了待ち | P2 | `tests/integration/test_recheck13_regressions.py` | 公開結果を確認した後、清掃の明示的完了を待ち、追跡・staging が解放されたという既存条件を検証する。 |
| 統合 QA | P2 | `tests/integration/` と結果資料 | 旧版挙動と修正後の実子対照。AI 回帰と先行回帰および既存ゲートを確認。 |
