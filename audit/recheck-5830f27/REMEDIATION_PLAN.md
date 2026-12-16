# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AF01 REST 取消と grant の順序 | P2 | `studio/core/dispatch.py`、`studio/api/jobs.py`、`studio/storage/objects.py` の必要箇所 | 実 REST の取消確定を先行させた場合、Dispatcher の処理がまだでも grant と実子が 0。許可が先の回収・AC01 を維持。 |
| AF02 native 容量予約 | P2 | `studio/storage/objects.py` と担当回帰 | 走査中にも GET と別 CPU スロットが進む。並行予約、容量上限、取消と終了後の清算と flock が整合。 |
| 統合 QA | P1 | `tests/integration/` と結果資料 | 旧版で観測、新版で合格。AA–AE、契約、標準 pytest、Web、MCP、ブラウザー、wheel を統合 HEAD で確認。 |

両所見が関わる native 起動境界は、同じ担当が整合を確認する。REST／Dispatcher 側と試験側は重複編集を避けて分担できる。
