# 修正作業計画

| 作業 | 優先度・所見 | 担当ファイル | 合格条件 |
|---|---|---|---|
| Native 起動 | P1・AC01 | `studio/storage/objects.py`、`studio/runtime/native_supervisor.py` と担当回帰 | 起動前を証明できる状態で後継 Core が回復。起動後または証跡不明では回収を確認する。実 SIGKILL と後続ジョブ、AB01 の既存回帰で検証。 |
| Core スロット | P1・AC02 | `studio/core/dispatch.py`、必要に応じ `studio/core/jobs.py` と担当回帰 | 縮退中でも清掃を確認した CPU/remote スロットを解放。未確認と DB_BUSY では保持し、回復後に再試行。GPU 隔離条件と競合時の既存回帰を維持。 |
| 統合 QA | P1・AC01/AC02 | `tests/integration/` と統合試験記録 | `f624871` で再現、修正後の期待を回帰で確認。契約、標準 pytest、MCP、Web、ブラウザー、実 stdio・wheel、未定義名チェックを同一 HEAD で実行。 |

起動境界とスロット解放は、既存の清掃境界を維持できる範囲で並行作業できる。QA は統合後に、双方の既存回帰と新しい故障境界を確認する。
