# OpenCode への指示 — AC01・AC02

`fix/recheck-ddfcf78` の実装 `f624871` を取り込んだ修正ブランチで作業する。`AGENTS.md`、`docs/ACCEPTANCE_TESTS.md`、`docs/ARCHITECTURE.md`、`audit/recheck-f624871/FINDINGS.md`、`REMEDIATION_PLAN.md` を読む。既存の監査診断と未追跡 `audit/recheck-2bac20c/verify.py` を保全する。

1. Native 起動担当は AC01 を修正する。Core が supervisor 起動前または起動許可前に停止しても、安全に未起動を証明できる状態を設計する。起動済みまたは証跡不明の lease を許可する方向に回収条件を弱めない。起動許可の前後と、旧 lease、AB01 の廃棄状態を含めて実プロセスで検証する。
2. Core 担当は AC02 を修正する。清掃済み CPU/remote スロットを、GPU 縮退と無関係な fence から独立して解放する。対象 fence の停止・清掃が未確認の間、SQLite 競合でコミットできない間は保持する。GPU の停止確認と次 GPU 起動の順序を保つ。
3. 所有範囲を分離して並行作業し、QA は両方の統合後に比較する。旧欠陥を確認する `reproduce.py` は資料として維持し、合格回帰を追加する。GPU 縮退中に両 CPU スロットを回収し、後続ジョブ完了まで確認する。
4. 公開契約、受入条件、既存アサーションを変更してテストを通さない。AB01/AB02、AA01/AA02、先行する回帰、実 stdio、wheel、契約、全 pytest、MCP、Web、ブラウザーの結果を、検証した実装 SHA と実行コマンド付きで記録する。

一時ストアと隔離プロセスを使う。既存サービス、実 GPU、実資格情報、重み、公開バインドはこの修正の試験対象外。
