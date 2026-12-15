# Creation Studio 独立再監査

対象は統合マージ 891c56d と最終 HEAD c74dff1。監査基点 82184b0・実装 210ad7f、前回の監査、元仕様 4656e7c と照合した。最終マージから HEAD までの差分はゲート文書のみ。契約・設定・マイグレーションの修正差分は 0。調査開始時の既存未追跡 audit/recheck-2bac20c/verify.py は保存した。

**報告されたゲートは再現できた。実モデルへの進級は見送る。** native 出力の OS スレッドはストアを引き渡した後も書込み可能で、Core を SIGKILL した場合は旧 worker が再起動後も残った。期限処理とその fallback がともに SQLite の待ち上限に達した場合、競合解消後も claim が残る。追加診断の結果、対応する条件を [所見](FINDINGS.md) に記録した。

前回の直接の反例に対し、取消済み import の追跡、フレームの合算検査、通常の親終了時の子孫回収、GPU slot 回復の再試行、実行期限書込みの offload、診断の資格フラグ、writer 取得後の時計採取を既存回帰で確認した。フレームの容量保証はその出力経路内に限る。同一 UID と setsid の制約は運用上残る。今回のクラッシュ残留は worker が自分でセッションを離れない条件で起きた。[修正別判定](REQUIREMENTS_MATRIX.md) · [実行結果](TEST_RESULTS.md)

| 用途 | 判定 | 根拠 |
|---|---|---|
| 個人の mock 利用 | READY WITH LIMITATIONS | ループバックと一時ストアでの試用。SQLite が競合する長時間の運用には W03/W06/W07 が残る。 |
| 実 Stable Audio 接続 | NOT READY | V06 の REST/実 stdio MCP は通過。永続ジョブの回復と受付の競合、実機 A16 が残る。 |
| 追加のローカルモデル | NOT READY | native worker の回収・終了時の所有権・清掃に W01/W02/W04/W05 が残る。 |
| 自律エージェントの無人運用 | NOT READY | 既存 stdio ゲートは通過。競合後の永続状態の収束に欠陥が残る。 |
| 信頼できるプライベートネットワーク | NOT VERIFIED | 実 SSH/TLS と実環境の運用条件は未確認。 |

優先順は native の W01/W02 と、Core の W03。テストの合否と別に、実 GPU、実資格情報、物理 ENOSPC・電断、GitHub Actions、製品別 MCP に関する運用受入が残る。[修正計画](REMEDIATION_PLAN.md) · [OpenCode 用指示](OPENCODE_FIX_PROMPT.md)
