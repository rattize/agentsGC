# 8a3903f 修正対象の受入判定

ここでの PASS は確認したソフトウェア範囲を指す。元仕様全体は [前回の判定表](../recheck-c74dff1/REQUIREMENTS_MATRIX.md) を参照。

| 項目 | 判定 | 証拠 |
|---|---|---|
| A01 契約 | PASS | 基点から差分 0。validator と標準試験。 |
| W01/A06/A09 | PARTIAL | mkdir・fsync を保持した native 読取りと停止回帰は通過。DELETE の回収が所有期間を越える X02。 |
| W02/A06/A08 | PASS | 実 Core SIGKILL、別セッションに移った子孫、無関係な子の保持、証拠のない lease での起動拒否を再実行。実ハードウェアの回収は A16。 |
| W03/A05 | PARTIAL | 期限意図と終端書込みの SQLITE_BUSY 再試行は通過。通常取消の競合で X03。 |
| W04/A10 | PARTIAL | 清掃時の symlink/hardlink の mode と内容の保持は通過。native フレームの配置が親リンクを辿る X01。 |
| W05/A08 | PASS | stdout/stderr を継承する子孫を回収し、出力・終了コード・予約精算を確認。 |
| W06/A09 | PASS | A の import を保持中に B のファイルを回収し、C を受付できる回帰が通過。 |
| W07/A12 | PASS | writer 保持中の GET、受付 202、再送、取消後の手渡しを確認。 |
| A13 GUI | PASS | Chromium/Firefox × 1280×900/480×800。 |
| A16 運用 | NOT VERIFIED | 実 GPU/NVML/systemd、実 Stable Audio・資格情報。物理 ENOSPC/電断、製品別 MCP、GitHub Actions、実 SSH/TLS も未検証。 |

[実行結果](TEST_RESULTS.md) · [修正対象](FINDINGS.md)
