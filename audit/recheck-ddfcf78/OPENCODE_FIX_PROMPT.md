# OpenCode への指示 — AB01・AB02

`fix/recheck-acc6de6` の実装 `ddfcf78` を基点に別の修正ブランチを作る。`AGENTS.md`、`docs/ACCEPTANCE_TESTS.md` の A06/A08/A10、`audit/recheck-ddfcf78/FINDINGS.md` と `REMEDIATION_PLAN.md` を読む。既存の未追跡 `audit/recheck-2bac20c/verify.py` を保存する。

1. Storage 担当は AB01 を修正し、ワーカー回収が確認済みであることを、Core 終了と再帰削除をまたいで安全に確認できるようにする。証跡欠落だけで回収済みと見なさない。起動時清掃と再中断も試験する。
2. Core 担当は AB02 を修正し、清掃失敗を fence 単位で追跡して通常 tick から再試行する。実際の清掃前に容量予約とスロットを解放しない。停止不能と SQLite の一時競合を区別して試験する。
3. 既存境界で分離できるなら二担当を並行させる。QA は統合後に実プロセス、実 SQLite、一時ストアで A06・A08 を確認する。旧欠陥を観測する `reproduce.py` は資料として維持し、新しい合格回帰には修正後の期待を記述する。
4. 公開契約、受入条件、既存アサーションを弱めない。AA01・AA02 と原子的配置、FD 上限、容量精算、ロック引き渡しの回帰を維持する。実 stdio、wheel、契約、標準 pytest、MCP、Web、opt-in ブラウザー、未定義名チェックを実行し、SHA と正確な結果を記録する。

一時ストアと隔離プロセスを使う。実 GPU、既存サービス、モデル重み、公開 bind はこのタスクの対象外。
