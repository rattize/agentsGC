# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-6234e40/REQUIREMENTS_MATRIX.md) に基づく。

| 要件 | 判定 | 証拠 |
|---|---|---|
| AE01 停止通知済みの native launch の grant 抑止 | PASS | 作成・許可・終了・期限・回収の新規回帰。 |
| AE02 GPU 観測が回復した後の健康な再開 | PASS | 無関係な清掃待ち、未確認 GPU fence と SQLite 競合の回帰。 |
| A05 REST 取消確定後の native 起動抑止 | PARTIAL | AF01。停止通知前の grant と実子開始を観測。公開資産は 0。 |
| A04 native 予約 I/O 中の独立進行 | PARTIAL | AF02。走査中のイベントループ停止。 |
| A01 公開契約 | PASS | validator 通過と差分なし。 |
| A13 GUI | PASS | Web 54 件、実ブラウザー 4 件。 |
| A14 MCP | PARTIAL | 123 件と実 stdio。製品別クライアント未検証。 |
| A16 実機 | NOT VERIFIED | 実サービスと GPU は未使用。 |
