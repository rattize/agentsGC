# Creation Studio 独立再監査 f624871

`fix/recheck-ddfcf78` の実装 `f624871`、報告 HEAD `e19051c` を基に、AB01・AB02 の修正を再監査した。前回監査は `7ac527a`。公開契約、設定、マイグレーションに差分はない。

- **AB01 は前回の再現条件で解消。** 回収確認後の native lease は原子的に廃棄状態に移り、実 SIGKILL で清掃を繰り返し中断した後も、後継 Core が清掃とジョブの INTERRUPTED 化を完了した。回収未確認の lease は拒否された。
- **AB02 は通常の Runtime 状態で解消。** 清掃失敗は fence ごとに再試行された。実 SQLite が競合している間はスロットを保持し、競合解消後に解放して次のジョブが成功した。
- **AC01・High。** supervisor 起動前の Core 強制終了でも回収証跡のない active lease が残り、後継 Core が起動を拒否する。`ddfcf78` にも再現した。
- **AC02・High。** GPU Runtime が起動時から利用できない場合、CPU native の清掃が終わっても CPU スロットが解放されない。2 件の障害で全 CPU スロットが残り、新しい CPU ジョブが QUEUED のままになった。

AC01 は起動境界の状態管理、AC02 は CPU と GPU の復旧条件を共有する実装の問題。いずれも契約の緩和は不要。今回の監査は前回の Web・認可・MCP の評価を引き継ぎ、変更境界と関連経路を再確認した。[所見](FINDINGS.md)・[試験結果](TEST_RESULTS.md)

| 利用形態 | 判定 | 根拠 |
|---|---|---|
| 個人利用、mock | READY WITH LIMITATIONS | ローカルの標準 mock、Web、MCP の回帰が通過。追加 native worker を使う運用には復旧不良が残る。 |
| 実 Stable Audio | NOT VERIFIED | HTTP アダプターの出力は `write_artifact` を使う。承認済み専用 unit と既存キャッシュでの A16 は別に実施できる。 |
| 追加ローカル生成モデル | NOT READY | native worker を使う運用は AC01・AC02 の修正とモデル別受入が必要。 |
| 自律エージェントによる利用 | READY WITH LIMITATIONS | ローカル mock と実 stdio の範囲。native の無人運転、製品別 MCP クライアントは実運用の受入が残る。 |
| 信頼済みプライベートネットワークからのアクセス | NOT VERIFIED | 実 SSH/TLS と配備構成は未検証。 |

[OpenCode 用修正プロンプト](OPENCODE_FIX_PROMPT.md)
