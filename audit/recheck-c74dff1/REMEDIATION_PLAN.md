# OpenCode 修正計画

基点 c74dff1。優先順位と再現の詳細は [監査所見](FINDINGS.md) を参照。

| パッケージ | 優先と所見 | 所有範囲 | 受入 |
|---|---|---|---|
| Native 出力と終了 | P1 W01/W02、P2 W04/W05 | Core が studio/storage と StoreIO の接続、Backends が studio/backends、Runtime が所有プロセスの回収境界 | OS スレッドが終了するまで精算・引き渡し禁止。SIGKILL 後も旧プロセスを帰属確認して回収、または隔離。通常の pipe 継承でグループ終了まで到達。清掃でリンク先の mode/bytes が変わらない。 |
| Core の SQLite と独立 I/O | P1 W03、P2 W06/W07 | studio/core、studio/api、tests/core | SQLITE_BUSY 解消後に終端とスロット解放へ収束。import ごとの一時領域の寿命を保ち、SQLite 受付待ちで他の応答を止めない。 |
| QA | W01–W07 | tests/integration、tests/e2e、所有担当の単体試験と連携 | 実子プロセス、実 SQLite、loopback、実 stdio で最小回帰を確認し、同一統合 HEAD で全ゲートを再実行。 |

StoreIO に重なる変更は所有者間で順序付ける。公開・内部契約の変更が必要なら保守担当の変更手順を先に通す。A16 はコードゲート後に許可済みの実機環境で実施する。
