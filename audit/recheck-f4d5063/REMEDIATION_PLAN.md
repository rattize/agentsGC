# 修正作業計画

| 作業 | 優先度 | 主な担当ファイル | 合格条件 |
|---|---|---|---|
| AD02 GPU fence の回復 | P1 | `studio/core/dispatch.py` と担当回帰 | 無関係な保留中に回収済み GPU slot を解放し、次ジョブ完了。対象 GPU の未確認と DB_BUSY では保持。 |
| AD01 起動時の upload 回収と AD03 清掃履歴 | P2 | `studio/storage/objects.py`、`studio/core/{jobs,storeio}.py` と担当回帰 | 起動時の unlink が失敗し続けても、解除後は同一 Core で回収。処理済みキーの無制限な保持を解消。 |
| AD04 native launch I/O | P2 | `studio/storage/objects.py` と担当回帰 | 作成・許可の同期 I/O 中も別レーンと GET が進行。実 SIGKILL、許可順序、ロック引き渡しを維持。 |
| 統合 QA | P1 | `tests/integration/` と結果資料 | AD01–AD04 を修正前に観測し、修正後のテストを独立再実行。AA・AB・AC、契約、MCP、GUI、wheel ゲートを維持。 |

Storage の共有ファイルは同時編集を避ける。AD02 は個別 fence の清掃境界を共通にして作業する。QA は全変更の統合後にゲートを実行する。
