# 変更範囲の要件判定

変更範囲外は [前回の要件表](../recheck-8458bfa/REQUIREMENTS_MATRIX.md) を参照。

| 要件 | 判定 | 証拠 |
|---|---|---|
| AH01 通常 staging 書込みと native 予約の切替 | PASS | `write_artifact` 先行・基準走査後・世代の変化を回帰で確認。 |
| AH02 監視走査のオフロードと追跡付き停止 | PASS | 並行 GET・CPU、取消、期限、shutdown、古い結果の隔離。 |
| A10 native 切替後の private input 容量 | PARTIAL | AI01。Storage 境界の競合で 100 B 上限に対し実ファイル 120 B。 |
| AH02 同期直接清掃での I/O 完了待ち | PARTIAL | AI02。早期清算を確認。StoreIO は handoff を阻止。 |
| A01 公開契約 | PASS | validator 合格、差分なし。 |
| A13 GUI | PASS | Web 54 件、実ブラウザー 4 件。 |
| A14 MCP | PARTIAL | 123 件と実 stdio。製品別クライアント未検証。 |
| A16 実機 | NOT VERIFIED | 実サービス・GPU・実資格情報は未使用。 |
