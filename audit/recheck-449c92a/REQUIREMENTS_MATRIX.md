# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-08889d8/REQUIREMENTS_MATRIX.md) を参照。

| 要件 | 判定 | 証拠 |
|---|---|---|
| AI01 native 予約後の private input 容量 | PASS | 予約が先の場合の拒否と、コピーが先の場合の再走査を確認。 |
| AI02 同期清掃での I/O 完了待ち | PASS | 監視 I/O が終わるまで staging、予約、ストアの所有権を保持。 |
| A05・A08 直接清掃から native の停止を通知 | PARTIAL | AJ01。同期清掃は走査完了まで通知を遅らせる。非同期は先に通知した。 |
| 標準 pytest 安定性 | PARTIAL | QA01。標準実行 1 件失敗、合同実行と単独 5 回で通過。 |
| A01 公開契約 | PASS | validator 合格、差分なし。 |
| A13 GUI | PASS | Web 54 件、実ブラウザー 4 件。 |
| A14 MCP | PARTIAL | 123 件と実 stdio。製品別クライアント未検証。 |
| A16 実機 | NOT VERIFIED | 実サービス・GPU・実資格情報は未使用。 |
