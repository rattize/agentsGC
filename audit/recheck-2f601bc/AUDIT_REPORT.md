# Creation Studio 独立再監査 2f601bc

対象 `2f601bc`、比較点 `eac5a97`、仕様基準 `4656e7c` と `08ef632`。変更は26コミット・46ファイル。全18 worktree を確認し、作業差分と未統合のブランチはなかった。OpenAPI・共有 schema・遷移と前回の監査記録に変更なし。

前回の具体的な再現条件 R01–R10 は、現行の回帰試験で修正を確認した。全体 Python 689件、MCP 123件、Web 54件、ブラウザー4件、契約検証、型チェック、本番ビルドと wheel からの生成が通過。前回 503 で止まっていた Stable Audio は、起動直後に HTTP が応答する現在の fixture なら、停止状態から起動して WAV を公開できる。古い DB のモデル照合、preview-only の拒否、getSession の scope も確認した。 [判定表](REQUIREMENTS_MATRIX.md) · [試験結果](TEST_RESULTS.md)

**実モデルの有効化は保留。** entrypoint の開始と HTTP readiness の間に遅延を入れると初回ジョブが失敗した。非ループバック設定を Runtime が拒否しても、Core から認証付き診断が送られる。観測用 UUID と backend の UUID が違っても起動でき、ワーカーの PID が変わった後の cgroup 照会失敗では古い帰属を使って回収成功と判定した。これらは運用境界の不具合で、実機を操作せず再現できた。 [S01–S04](FINDINGS.md)

**素材・期限にも残件。** 容量 ledger は元の同時予約を改善したが、temp の rename と容量走査が競合すると上限を超える。SQLite の期限後の成功公開は再発しなかった一方、busy timeout まで lock が残ると TIMEOUT が INTERNAL になる。PNG の行検査とは別に、必須 palette 欠落を受理し、不正圧縮が500になる。 [S05–S09](FINDINGS.md)

| 利用形態 | 判定 |
|---|---|
| mock での個人利用 | **READY WITH LIMITATIONS** — loopback の単一 Core で監督下の試作。厳密な容量保証や外部由来素材を含む運用は S05/S09 が残る。 |
| 実 Stable Audio 統合 | **NOT READY** — readiness、診断先の拒否、GPU UUID と停止帰属を修正。実機 A16 は **NOT VERIFIED**。 |
| 追加のローカル生成モデル | **NOT READY** — 同じ GPU 所有・回収境界を共有しており、確定前に別モデルへ拡張すると問題を引き継ぐ。 |
| 自律 AI エージェント利用 | **NOT READY** — 模擬フローと MCP は動作。安全な容量保証、受付時の実効 schema、再試行可能なエラーの区別が必要。 |
| 信頼済みプライベートネットワークからの利用 | **NOT READY** — 本番 SSH/TLS の検証がなく、宛先と資源境界も残る。 |

次の修正は、**一か所で binding を確定し、許可済み unit と対象 GPU の所有を検証し、HTTP の readiness と回収を同じ統合試験で通す**ことを優先する。容量の reservation と rename、媒体検証、期限エラーは別の Core パッケージで進める。 [修正計画](REMEDIATION_PLAN.md) · [OpenCode 用プロンプト](OPENCODE_FIX_PROMPT.md)
