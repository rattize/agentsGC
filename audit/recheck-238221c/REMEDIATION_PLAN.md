# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AG01 起動の所有権と取消 | P1 | `studio/storage/objects.py` と担当回帰 | 重複拒否後も元の停止意図を維持。取消が先なら grant と子は 0。許可済みの回収は維持。 |
| AG02 取消と grant の範囲 | P2 | `studio/core/jobs.py`、`studio/storage/objects.py` と担当回帰 | 別 fence の SQLite 待ちと grant が独立する。同一 fence の順序を保証する。 |
| AG03 イベントループと台帳の待ち | P2 | `studio/storage/objects.py`、必要に応じ `studio/core/storeio.py` と担当回帰 | ワーカーが容量走査で待機中も他ループ処理が進む。原子的な容量上限を維持する。 |
| 統合 QA | P1 | `tests/integration/` と記録 | 旧条件で観測、新版で合格。AA–AF と既存ゲートを同じ HEAD で確認。 |

各修正が共有する起動状態、ロックの順序、停止時の清算は統合担当が通して確認する。同じ Storage ファイルは重複編集しない。
