# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AI01 private input と native の排他 | P2 | `studio/storage/objects.py` と担当回帰 | どちらが先でも、ストアから除外した staging のバイトが未計上にならない。実容量と予約を合わせた上限を確認。 |
| AI02 清掃と監視の順序 | P3 | `studio/storage/objects.py`、必要に応じ StoreIO と担当回帰 | 監視 I/O の間は直接清掃でも予約や staging を先に解放しない。ループ進行、再利用、handoff を維持。 |
| 統合 QA | P1 | `tests/integration/` と結果資料 | 旧版で観測、新版で合格。AA–AH、AI、契約、標準 pytest、MCP、Web、ブラウザー、wheel を確認。 |

両項目の Storage 変更は一人が調整し、QA が起動・停止・再利用の境界を統合後に確認する。
