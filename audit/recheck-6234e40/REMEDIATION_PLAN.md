# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AE02 GPU 観測からの復帰 | P1 | `studio/core/dispatch.py` と担当回帰 | 一時照会エラー後に正常観測し、無関係な upload 保留中に次の GPU ジョブ成功。実 GPU fence の未確認と SQLite 競合は隔離を維持。 |
| AE01 grant 前の取消 | P2 | `studio/storage/objects.py`、必要に応じ `studio/runtime/native_supervisor.py` と担当回帰 | 取消・期限・終了の意図が早ければ grant と子起動 0。許可済みプロセス回収、容量精算、安全な handoff、AC01 の復旧を維持。 |
| 統合 QA | P1 | `tests/integration/` と結果記録 | 旧版で挙動を観測し、新版で合格回帰を確認。AA–AD、契約、標準 pytest、MCP、GUI、wheel ゲートを統合 HEAD で実行。 |

Dispatcher と native の修正は分担できる。統合後は起動、停止、対象の清掃、SQLite 解放をまたぐ境界を回帰で確認する。
