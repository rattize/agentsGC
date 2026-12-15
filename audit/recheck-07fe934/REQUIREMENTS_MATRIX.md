# 07fe934 修正対象の受入判定

元仕様の全体像は [前回監査の判定表](../recheck-8a3903f/REQUIREMENTS_MATRIX.md) を参照。

| 対象 | 判定 | 証拠 |
|---|---|---|
| X01・A09/A10 | PARTIAL | 単一フレームの親リンクと入替えは拒否。複数フレームの配置失敗で残留 Y01。 |
| X02・A06/A09 | PASS | DELETE、ダウンロード終了からの物理回収、再起動での tombstone、pread 中の取消と実 flock の引き渡しを確認。 |
| X03・A05 | PASS | 停止確認後の終端 SQLite 競合は CANCELLED・スロット解放、真の停止猶予超過は CLEANUP_UNVERIFIED。 |
| V04/W03・A04/A08 | PARTIAL | 既存の SQLite 競合後の再試行は通過。隔離解除中の別ジョブが回復対象から抜ける Y02。 |
| A01 契約 | PASS | validator、差分確認。 |
| A13 GUI | PASS | Chromium と Firefox、各 1280×900 と 480×800。 |
| A16 実機 | NOT VERIFIED | GPU/NVML/systemd、実 Stable Audio・資格情報。物理 ENOSPC・電断、製品別 MCP、GitHub Actions、SSH/TLS も未実施。 |

[試験結果](TEST_RESULTS.md) · [監査所見](FINDINGS.md)
