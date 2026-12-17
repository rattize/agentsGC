# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-5830f27/REQUIREMENTS_MATRIX.md) に基づく。

| 要件 | 判定 | 証拠 |
|---|---|---|
| AF01 単一起動で REST 取消と grant を順序付ける | PASS | Dispatcher 遅延で取消先行、grant 先行、予約中の取消。 |
| AF02 staging 走査のオフロード | PASS | 走査中の別 CPU スロットと GET、停止時の flock、並行予約。 |
| A05 重複 native launch 時の取消の維持 | PARTIAL | AG01。重複は拒否されるが、最初の子が取消後に開始。 |
| A04 別 fence の独立進行 | PARTIAL | AG02 の SQLite 待ちによる grant 待機と AG03 のイベントループ停止。 |
| A01 公開契約 | PASS | validator 通過。公開契約の差分なし。 |
| A13 GUI | PASS | Web 54 件と実ブラウザー 4 件。 |
| A14 MCP | PARTIAL | MCP 123 件と実 stdio。製品別クライアントは未検証。 |
| A16 実機 | NOT VERIFIED | GPU・実サービス・資格情報は未使用。 |
