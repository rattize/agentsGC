# OpenCode 用指示

Creation Studio の c74dff1 を基点に、audit/recheck-c74dff1 の W01–W07 を修正してください。AGENTS.md、仕様・受入・作業割当・変更手順、担当 prompts と FINDINGS.md、REMEDIATION_PLAN.md、TEST_RESULTS.md を読んでください。

1. Native 担当は W01/W02 を優先してください。実 I/O スレッドと所有する子孫の終了が確認できるまで予約、staging、ストアの所有権を解放しないでください。Core の SIGKILL 後も所有を証明できる仕組みを使って回収または隔離してください。W04 ではリンク先を変更せずに清掃し、W05 では pipe の EOF と leader 終了が互いを待たないようにしてください。
2. Core 担当は W03 を優先し、SQLite 競合後も job 終端と slot 解放が再試行できるようにしてください。W06 は import ごとに一時ファイルを回収し、W07 ではジョブ受付の待機をイベントループから外してください。StoreIO の所有範囲に関わる変更は統合順を調整してください。
3. 既存契約・受入・回帰を弱めず、所見に記載した期待値で最小回帰を作成してください。診断 reproduce.py は旧欠陥の再現用です。統合 HEAD で契約、標準 pytest、MCP、Web、2 エンジンのブラウザー、実 stdio・wheel の結果を記録してください。通常の試験では外部サービス・実 GPU・モデル重み・公開 bind を使わず、既存の未追跡ファイルを保全してください。
