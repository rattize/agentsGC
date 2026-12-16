# 要件確認表

変更範囲外の要件は [前回の要件確認表](../recheck-ddfcf78/REQUIREMENTS_MATRIX.md) を参照。今回は AB の修正と、その隣接境界を確認した。

| 要件・所見 | 判定 | 証拠 |
|---|---|---|
| AB01 回収済み lease の清掃中断と後継での再開 | PASS | 実 SIGKILL の複数境界と起動中の再中断、後継で INTERRUPTED、回収未確認時の拒否。 |
| AB02 実 I/O、容量、SQLite の再試行 | PASS | Runtime が通常の状態では再試行、予約解放、SQLite 競合解消後のスロット解放、後続ジョブ完了。 |
| A06 native 起動直前の Core 強制終了 | FAIL | AC01。実 subprocess 作成前でも起動不能。 |
| A04・A06・A08 GPU が利用できないときの CPU 回復 | FAIL | AC02。実 native の清掃後も両 CPU スロットが残り、後続が QUEUED。 |
| A01 契約差分と検証 | PASS | 公開契約の差分なし。validator が通過。 |
| A13 GUI 回帰 | PASS | Web 型検査、ビルド、54 件、Chromium と Firefox × 2 viewport で 4 件。 |
| A14 stdio MCP | PARTIAL | MCP 123 件、実 stdio を含む合同回帰が通過。製品別クライアントは未検証。 |
| A16 実機受入 | NOT VERIFIED | 実 GPU/NVML/systemd と実 Stable Audio は未実施。 |
