# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-238221c/REQUIREMENTS_MATRIX.md) を参照。

| 要件 | 判定 | 根拠 |
|---|---|---|
| AG01 同一 fence の重複拒否と取消保持 | PASS | grant 前後の重複、清掃再試行の回帰。 |
| AG02 別 fence の SQLite 待ちから grant を分離 | PASS | QUEUED 取消と別 fence、同一 fence の順序、DB_BUSY 回帰。 |
| AG03 容量走査中の native 制御の独立性 | PASS | `usage()` 停止中の GET・別 CPU、取消と flock。 |
| A10 同一 staging の書込みと native 移行 | PARTIAL | AH01。実バイトと予約の合計を過小計上。 |
| A04 実行中の native 監視と独立進行 | PARTIAL | AH02。監視走査中のイベントループ停止。 |
| A01 公開契約 | PASS | validator 通過と公開契約差分なし。 |
| A13 GUI | PASS | Web 54 件、実ブラウザー 4 件。 |
| A14 MCP | PARTIAL | 123 件と実 stdio。製品別クライアント未検証。 |
| A16 実機 | NOT VERIFIED | 実サービス、GPU、実資格情報は未使用。 |
