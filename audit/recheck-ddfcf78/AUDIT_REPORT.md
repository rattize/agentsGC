# Creation Studio 独立再監査 ddfcf78

対象は実装 `ddfcf78`、報告 HEAD `5a5c7c4`、ブランチ `fix/recheck-acc6de6`。前回の独立監査 `dd8953b` を起点に AA01・AA02 の差分と、native の停止・容量計上・ストア引き渡し・起動時復旧を確認した。公開契約、設定、マイグレーションの変更はない。

AA01 の単発 EMFILE に対する追跡と容量予約の維持、および同一 Core 内での明示的な清掃再試行を確認した。AA02 は ENOSPC と EDQUOT の各 5 箇所を注入した REST 回帰で、FAILED/DISK_FULL、公開素材 0、残留と予約 0 を確認した。

- **AB01 / High** — Core が、回収証跡を削除した直後に停止すると、実ワーカーを回収済みでも後継 Core が起動できない。`acc6de6` にも存在した既存不良。
- **AB02 / High** — 初期清掃が続けて失敗した場合、障害解除後に定期処理が清掃を再試行しない。512 MiB の予約と CPU スロットが残った。同じ Core の明示的な再試行で回収できた。

どちらも既存仕様の変更を要しない実装上の復旧不良。前回監査の Web、MCP、模擬運用の評価を引き継ぎ、この回では回帰試験と関連経路を再確認した。[所見](FINDINGS.md)・[試験結果](TEST_RESULTS.md)

| 利用形態 | 判定 | 根拠 |
|---|---|---|
| 個人利用、mock | READY WITH LIMITATIONS | ローカルの mock、Web、MCP 回帰を確認。native worker を使う構成の障害復旧に AB01・AB02 が残る。 |
| 実 Stable Audio | NOT VERIFIED | HTTP アダプターは `write_artifact` で出力し（`studio/backends/stable_audio/__init__.py:1326`）、今回の `spawn_worker` の不良経路を通らない。承認済み専用 unit と既存キャッシュでの A16 が次の検証段階。実 GPU、実認証、回収の成否は未検証。 |
| 追加ローカル生成モデル | NOT READY | native モデル運用には AB01・AB02 の修正とモデルごとの実機受入が必要。 |
| 自律エージェントによる利用 | READY WITH LIMITATIONS | ローカル mock と実 stdio の範囲。native を含む無人運転および製品別クライアントは未受入。 |
| 信頼済みプライベートネットワークからのアクセス | NOT VERIFIED | 実 SSH/TLS と配備構成は未検証。 |

リリース判断は native worker を含む運用を保留する。[OpenCode 用修正プロンプト](OPENCODE_FIX_PROMPT.md)
