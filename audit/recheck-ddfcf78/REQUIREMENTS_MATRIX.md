# 要件確認表

前回 [acc6de6 再監査](../recheck-acc6de6/REQUIREMENTS_MATRIX.md) の要件表を引き継ぐ。今回は AA の修正と隣接する復旧境界を直接確認した。

| 要件・所見 | 判定 | 証拠 |
|---|---|---|
| AA01 単発 FD 枯渇後の追跡・予約・明示的再試行 | PASS | 実 EMFILE を使う 4 ケース。部分削除、配置済み、起動失敗を含む。 |
| AA02 A10 native ENOSPC/EDQUOT の分類と清掃 | PASS | 5 境界 × 2 errno の REST 回帰で FAILED/DISK_FULL、公開素材・残留・予約 0。 |
| A06 回収済み native lease の削除中に停止した場合の起動 | FAIL | AB01。実プロセスの SIGKILL 後、後継 Core が `CLEANUP_UNVERIFIED`。 |
| A08 transient 清掃失敗後の隔離回復 | FAIL | AB02。EMFILE 解除後も通常 tick で予約と CPU スロットが回収されない。 |
| A01 契約の差分と検証 | PASS | 契約変更 0。`contracts/validate.py` が通過。 |
| A13 GUI 回帰 | PASS | Chromium と Firefox × 2 viewport で 4 件。Web 型検査、ビルド、54 件も通過。 |
| A14 実 stdio MCP | PARTIAL | MCP 123 件と実 stdio 回帰が通過。製品別クライアントは未検証。 |
| A16 実機受入 | NOT VERIFIED | 実 Stable Audio、GPU/NVML/systemd と実資格情報は今回の試験対象外。 |

再現方法と計測値は [試験結果](TEST_RESULTS.md) を参照。
