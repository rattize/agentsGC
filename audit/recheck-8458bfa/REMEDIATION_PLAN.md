# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AH01 容量の切替 | P2 | `studio/storage/objects.py` と担当回帰 | 基準走査と同一 staging 書込みが競合しても全バイトを計上。過剰予約を拒否し、停止・終了後に精算する。 |
| AH02 実行中の走査 | P2 | `studio/storage/objects.py`、必要に応じ `studio/core/storeio.py` と担当回帰 | 走査中も GET と別 CPU が進み、監視の検出と handoff を維持。 |
| 統合 QA | P1 | `tests/integration/` と結果資料 | 新旧の対照と AA–AG・AH、契約、MCP、GUI、wheel を統合 HEAD で確認。 |

両項目の Storage 変更と起動・停止の順序は同じ担当が調整する。統合 QA は容量と停止の競合を担当する。
