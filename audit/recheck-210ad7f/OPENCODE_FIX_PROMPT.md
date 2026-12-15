# OpenCode 用修正プロンプト

Creation Studio の統合 HEAD 82184b0（実装 210ad7f）を基点に、audit/recheck-210ad7f の V01–V07 を修正してください。AGENTS.md、docs の仕様、受入、作業割当、変更手順と担当 prompts を読んでから、FINDINGS.md、REMEDIATION_PLAN.md、TEST_RESULTS.md を照合してください。

1. Core は V01/V04 を先に直してください。取消済み import の OS スレッドと回収が終わるまでストアを引き渡さず、SQLite が busy の場合は GPU スロット解放を次の tick で再試行してください。同じ範囲で V05 の期限・取消時の DB 待ち、V07 の記録間隔を扱ってください。
2. native ワーカーの V02/V03 は合計容量の事前強制と、所有する子孫全体の回収を両立してください。子孫確認前の予約精算・掃除を防いでください。Core・Backends・Runtime の所有範囲を守り、内部契約の見直しは保守担当の手順で行ってください。V06 は Backends 所有で、資格と診断を同じ観測に結び付けてください。
3. 既存の受入・契約・回帰を弱めず、各再現を期待値で assert する最小回帰へ変換してください。監査用 reproduce.py は現在の欠陥を確認するコードです。統合は一つの commit で契約、標準 pytest、実 loopback、実 stdio・wheel、Web 型検査・ビルド・試験、Chromium/Firefox を通してください。
4. 変更範囲、基点・終点 SHA、実行コマンド、反例と回帰、未検証の運用ゲートを記録してください。重みの取得、外部サービス・既設 Stable Audio への接触、公開 bind を行わず、未追跡の既存ファイルを保全してください。
