# 修正対象の受入判定

PASS は記載したソフトウェア範囲の合格。PARTIAL は旧ケースの修正を確認したが同じ受入条件に反例があるもの。原仕様全体は [前回の判定表](../recheck-2bac20c/REQUIREMENTS_MATRIX.md) を参照し、影響のある行は今回の表で更新する。

| 対象 | 判定 | 証拠 |
|---|---|---|
| A01・契約 | PASS | 元仕様 4656e7c と修正基点 111d8e3 の双方から contracts の差分 0。validator と標準スイート通過。 |
| U01・A06/A09 | PARTIAL | 最終 COMMIT と収集の追跡、既存プロセス手渡し・SIGKILL 回帰は通過。取消済み import は V01。 |
| U02・A10 | PARTIAL | 101 B 単一出力の 64 B 制限、正常な exact-fit、通常アダプター回帰は通過。spawn_worker を使う複数ファイルと子孫は V02/V03。 |
| U03・A15 | PASS | 実 loopback の body 全体の期限と、期限後の GET 抑止を確認。旧 401/403 と POST の非再試行を含む回帰も通過。 |
| U04・A12/A14/A15 | PARTIAL | 公開最大値 3 秒を REST と実 stdio MCP が維持。内部の診断状態の不一致は V06。 |
| U05・通常進捗 | PARTIAL | 二つの fence で marker 競合を止める回帰は通過。writer 待ちに起因する永続記録の間隔は V07。 |
| U06・A04/A08/A12 | PARTIAL | 通常 tick の負荷中にコールバックが進む回帰と CAS 期限の TIMEOUT は通過。回復スロットと同期的な終端の競合は V04/V05。 |
| KI-6・A15 | PASS | strict xfail を外した実 loopback 試験で load/generate 各 1、poll・素材取得、正常 RIFF/WAVE。 |
| A13・GUI | PASS | Chromium/Firefox の各 1280×900、480×800 を再実行。 |
| A16・実運用 | NOT VERIFIED | GPU/NVML/systemd、実 Stable Audio、資格情報、物理 ENOSPC・電断、GitHub Actions、製品別 MCP、実 SSH/TLS は未実施。 |

[既存回帰マップ](../../tests/integration/RECHECK4_REGRESSIONS.md) · [独立再実行](TEST_RESULTS.md)
