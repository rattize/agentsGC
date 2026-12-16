# 更新した要件判定

変更範囲外の要件は [前回の要件表](../recheck-f624871/REQUIREMENTS_MATRIX.md) に基づく。

| 要件 | 判定 | 根拠 |
|---|---|---|
| AC01 起動前と起動後の Core 強制終了 | PASS | 隔離プロセスの実 SIGKILL、旧 lease と証跡不明の対照条件。 |
| AC02 GPU 縮退中の CPU 回復 | PASS | 実 GPU ロック競合の fixture、fence の独立性、実 SQLite の競合。 |
| AC03 upload の書込み・同期・清掃 | PASS | 並行 GET と tick、切断と handoff、容量精算の回帰。 |
| AC04 同じ Core での upload 再試行 | PASS | 一度、連続、永続失敗からの回復。 |
| AC05 CPU 準備タスクの独立性 | PASS | 一方を止めたまま後続成功。取消、期限、停止を含む。 |
| A08 GPU 隔離からの復帰 | PARTIAL | GPU 自身の停止確認は維持。無関係な upload 保留で解放されない AD02。 |
| A06・A10 再起動時の一時ファイル回収 | PARTIAL | 通常回帰は通過。unlink 障害が起動をまたぐ場合は AD01。 |
| 長期稼働と I/O 待ち時の進行 | PARTIAL | AD03・AD04。 |
| A01 契約差分 | PASS | `contracts/validate.py` 通過、差分なし。 |
| A13 GUI | PASS | Web 54 件と Chromium/Firefox 4 件。 |
| A14 MCP | PARTIAL | 123 件と実 stdio。製品別クライアントは未検証。 |
| A16 実機 | NOT VERIFIED | GPU・実サービス・実資格情報を使用していない。 |
