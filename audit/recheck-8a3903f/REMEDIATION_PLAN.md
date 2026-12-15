# OpenCode 修正計画

基点は 3b01b29（実装 8a3903f）。詳細な反例は [監査所見](FINDINGS.md) を参照。

| 優先・所見 | オーナー | 作業と受入 |
|---|---|---|
| P1 X01 | Storage / Core | native 出力を検証した staging 親 FD に配置。途中の symlink と同時入替えを拒否し、領域外の変更を 0 にする。 |
| P1 X02 | Core / REST / Storage | tombstone 後とダウンロード終了時の物理回収をストア所有期間に含める。取消・shutdown・再起動でハンドオフ後の旧 writer 変更 0。 |
| P2 X03 | Core / Runtime | 通常取消の停止確認と SQLite 終端待ちを独立して追跡。writer 解放後に CANCELLED とスロット解放、真の停止不能では隔離を維持する。 |
| QA | Tests | 実 SQLite、一時ディレクトリ、実プロセスで各条件を回帰に追加し、既存ゲートを同じ統合 commit で再実行する。 |

Storage の重複変更は同じパッケージで統合する。公開契約は維持し、内部インターフェースへの変更は保守担当の手順を使う。
