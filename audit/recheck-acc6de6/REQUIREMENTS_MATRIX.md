# acc6de6 修正対象の受入判定

元仕様全体は [前回の判定表](../recheck-518ec59/REQUIREMENTS_MATRIX.md) を参照。

| 対象 | 判定 | 証拠 |
|---|---|---|
| Z01・A10 | PASS | 原子的な宛先衝突拒否、事後の inode・内容・権限の保持と先行出力の回収。 |
| Z02・A09/A10 | PARTIAL | 深い共通親・別親への8件が NOFILE=1024 で通り、配置中の EMFILE から正常に回収。[所見](FINDINGS.md) AA01 は清掃中の実 FD 枯渇、AA02 はフレーム作成時の容量エラー。 |
| Z03・A15 | PASS | load 時間を計測し、キュー待ちを含む場合も /health 1回と FAILED/MODEL_UNAVAILABLE。 |
| W01–W07、X01–X03、Y01–Y02 | PASS（既存回帰） | 実 stdio・wheel を含む合同ゲート。 |
| A16 実運用 | NOT VERIFIED | 実 GPU/NVML/systemd、実 Stable Audio と資格情報。物理 ENOSPC・電断、製品別 MCP、GitHub Actions、実 SSH/TLS も未実施。 |

[試験結果](TEST_RESULTS.md)
