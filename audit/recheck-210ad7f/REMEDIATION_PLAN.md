# OpenCode 修正計画

基点は 82184b0。実装は 210ad7f。機能境界・契約・既存回帰を前提とし、修正担当は所有ファイルだけを編集する。

| パッケージ | 優先・所見 | 所有範囲 | 受入 |
|---|---|---|---|
| Core I/O と回復 | P1 V01/V04、P2 V05、P3 V07 | studio/api/assets.py、studio/app.py、studio/core、tests/core | 取消済み import を回収まで追跡し、手渡し後の旧 writer 更新 0。GPU 回復で SQLITE_BUSY の後もスロットを解放できる。期限処理で loopback 読取りを止めない。writer 待ち後も通常進捗 1 Hz。 |
| Native ワーカー境界 | P1 V02/V03 | Core が studio/storage、Backends が studio/backends、Runtime が必要な場合に studio/runtime | 合算出力を強制制限。子孫の終了確認後に領域と予約を解放する。Core と重なる領域は先行パッケージの統合後。境界変更は保守担当が判断。 |
| Backends | P3 V06 | studio/backends/stable_audio、tests/backends | 成功した load は同じ probe にのみ資格を付与し、失敗診断には資格を付けない。REST/MCP の検証済み上限を維持。 |
| QA | V01–V07 | tests/integration、tests/e2e | 各担当の取り込み後に実 SQLite、実子プロセス、loopback、実 stdio で再現条件をゲート化。同一ツリーで既存の標準ゲートを通す。 |

再現の開始条件と最小回帰は [所見](FINDINGS.md) を参照。A16 はコード修正後に運用者が許可した専用環境で実施する。
