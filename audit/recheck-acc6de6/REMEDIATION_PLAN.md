# OpenCode 修正計画

基点は 38450cd、実装 acc6de6。[監査所見](FINDINGS.md)

| 所見 | 担当 | 受入 |
|---|---|---|
| AA01・P2 | Storage / Core | native 出力の清掃が成功するまで追跡と計上を保つ。実 FD を清掃の瞬間だけ枯渇させ、枯渇後の停止または清掃再試行で一時ファイルと予約が収束し、未計上の残留がないこと。 |
| AA02・P3 | Storage / Core | mkdir/open/write と配置の容量エラーの分類を揃え、注入した ENOSPC/EDQUOT が REST FAILED/DISK_FULL、公開0、残留0に収束すること。 |
