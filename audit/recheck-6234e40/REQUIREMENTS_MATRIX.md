# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-f4d5063/REQUIREMENTS_MATRIX.md) を参照。

| 要件 | 判定 | 証拠 |
|---|---|---|
| AD01 起動時の upload 一時ファイル回収 | PASS | 起動後に隔離せず同一 Core で unlink を再試行する回帰。 |
| AD02 GPU ジョブ隔離からの回復 | PASS | 対象 GPU fence、SQLite 解放、無関係な保留を分けた回帰。 |
| AD03 完了済み清掃結果の寿命 | PASS | 120 操作後の追跡消去と同一キーの複数待機者。 |
| AD04 native lease I/O のオフロード | PASS | lease 作成・許可同期中の並行進行、flock と grant 順序。 |
| A05 native grant 前の取消 | PARTIAL | AE01。停止処理開始後に grant が送られる。素材は 0。 |
| A04・A08 GPU 照会異常からの受付回復 | PARTIAL | AE02。照会が正常化しても無関係な upload の障害で受付再開できない。 |
| A01 公開契約 | PASS | validator と差分チェックが通過。 |
| A13 GUI | PASS | Web 54 件と Chromium/Firefox 4 件。 |
| A14 MCP | PARTIAL | MCP 123 件と実 stdio。製品別クライアント未検証。 |
| A16 実機 | NOT VERIFIED | GPU、実サービス、実資格情報は未使用。 |
