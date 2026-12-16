# Creation Studio 独立再監査 6234e40

実装 `6234e40`、記録 HEAD `8996951`、ブランチ `fix/recheck-ddfcf78`。前回監査 `4e3d062` の AD01–AD04 を合同回帰で再実行した。起動時 upload 再試行、GPU ジョブの回収、完了済み清掃履歴の破棄、native lease 同期のループ外実行は、前回の再現条件で確認できた。公開契約、設定、マイグレーションに差分はない。

- **AE02・High** — 状態照会の一時エラーで GPU gate が閉じると、照会が正常化して GPU スロットが空いていても、無関係な upload 清掃待ちで GPU の受付が再開しない。対象 GPU ジョブの回復として扱われる場合は AD02 で改善した。状態照会エラーからの復帰には別の分岐が残る。
- **AE01・Medium** — native 起動許可の同期中に REST で取消を受け、停止処理に入った後も、同期が戻ると supervisor に起動許可バイトが送られる。再現は許可送信を確認し、最終状態は CANCELLED、成果物は 0。

今回の確認は変更範囲と隣接する復旧条件を対象とした。既存の認可、Web、MCP 試験を回帰として再実行した。両所見は公開契約の変更を必要としない。[所見](FINDINGS.md)・[試験結果](TEST_RESULTS.md)

| 利用形態 | 判定 | 根拠 |
|---|---|---|
| 個人利用、mock | READY WITH LIMITATIONS | 標準 mock とローカル Web・MCP が通過。追加 native worker や GPU 異常復帰に制約。 |
| 実 Stable Audio | NOT VERIFIED | 承認済み専用 unit、既存キャッシュ、隔離ストアでの A16 は独立した受入工程。日常運用の前に AE02 を修正する。 |
| 追加ローカル生成モデル | NOT READY | native 起動時の取消、GPU 受付の回復、モデル別実機受入が残る。 |
| 自律エージェントによる利用 | READY WITH LIMITATIONS | ローカル mock と実 stdio の範囲。製品別 MCP、実モデル運用は未受入。 |
| 信頼済みプライベートネットワークからのアクセス | NOT VERIFIED | 実 SSH/TLS と配備構成は未検証。 |

[OpenCode 修正プロンプト](OPENCODE_FIX_PROMPT.md)
