# Creation Studio 独立再監査 5830f27

実装 `5830f27`、報告 HEAD `f12bc5d` を、前回の監査コミット `9aae441` と比較した。AE01 は停止意図が Storage に通知されてから grant を抑止するケース、AE02 は GPU 照会が戻ってから対象 GPU の復旧条件で再開するケースで修正を確認した。公開契約、設定、マイグレーションの差分はない。

追加で、native 起動経路に 2 件を再現した。いずれも前回の実装 `6234e40` でも発生する。

- **AF01・Medium** — REST が取消を確定してから Dispatcher が処理するまでに、grant と実子の開始が起きる。ジョブは最終的に CANCELLED、素材 0。
- **AF02・Medium** — lease 同期に先立つ容量予約で、ステージングのファイル走査がまだイベントループ上で走る。350 ms の遅延注入で他の処理も同時間待った。

両所見はアダプター内の `spawn_worker` 経路にある。Stable Audio HTTP アダプターの限定 A16 は、承認済みの専用 unit と既存キャッシュ、隔離ストアで進められる。この監査では実機受入を実行していない。[所見](FINDINGS.md)・[試験結果](TEST_RESULTS.md)

| 利用形態 | 判定 | 根拠 |
|---|---|---|
| 個人利用、mock | READY WITH LIMITATIONS | 標準 mock と Web・MCP が通過。追加 native worker の応答性・取消に制約。 |
| 実 Stable Audio | NOT VERIFIED | 実機 A16 と実サービスに未接続。限定受入に進める。 |
| 追加ローカル生成モデル | NOT READY | native 起動の取消と容量走査を修正し、モデル別に実機受入する。 |
| 自律エージェントによる利用 | READY WITH LIMITATIONS | ローカル mock と実 stdio の範囲。製品別 MCP と実モデルは未受入。 |
| 信頼済みプライベートネットワークからのアクセス | NOT VERIFIED | 実 SSH/TLS と配備構成は未検証。 |

[OpenCode 修正プロンプト](OPENCODE_FIX_PROMPT.md)
