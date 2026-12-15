# c74dff1 修正対象の受入判定

元仕様の他の行は [前回監査の判定表](../recheck-210ad7f/REQUIREMENTS_MATRIX.md) を参照。PASS は記載のソフトウェア試験範囲、PARTIAL は既存反例の修正後に同要件の別条件に反証があることを示す。

| 対象 | 判定 | 証拠 |
|---|---|---|
| 契約・A01 | PASS | 82184b0 から contracts、設定、マイグレーションの差分なし。契約 validator と全体スイートを再実行。 |
| V01・A06/A09 | PARTIAL | 取消済み REST import の旧ケースで第二 Container は StoreLocked。別の native 出力スレッドでは引き渡し後に更新。独立 import の一時ファイル回収にも問題。W01/W06。 |
| V02・A10 | PARTIAL | 64 B に 2×48 B のフレームを出す既存反例は解消。単一フレームで exact-fit も通過。直接書込みの完全隔離は運用制約。staging 清掃の境界に W04。 |
| V03・A06/A08 | PARTIAL | 通常 wait、取消、cleanup の同グループ回収は既存回帰で確認。実 Core SIGKILL と stdout=PIPE の場合に W02/W05。 |
| V04・A04/A08 | PASS | slot 解放に一度の SQLITE_BUSY を入れ、解除後に slot が空き次ジョブが成功する回帰を再実行。 |
| V05・A04/A12 | PARTIAL | 実行期限書込みを待っても loopback GET が継続し、短い競合の解放後に TIMEOUT・素材 0、取消先行が通る。競合が待ち上限を超える場合と同期 REST submit に W03/W07。 |
| V06・A12/A14/A15 | PASS | 並行 probe の診断 20 秒/qualified=False と公開 3 秒を確認。REST と実 stdio MCP が一致。 |
| V07・進捗 | PASS | writer 待ち中の時計取得を除去し、解放後の通常書込みが 1 件である回帰を再実行。 |
| A13・GUI | PASS | Chromium/Firefox の各 1280×900 と 480×800。 |
| A16・物理運用 | NOT VERIFIED | 実 GPU/NVML/systemd、Stable Audio・資格情報、物理 ENOSPC・電断。SSH/TLS、製品別 MCP、GitHub Actions も未検証。 |

[既存回帰マップ](../../tests/integration/RECHECK5_REGRESSIONS.md) · [今回の試験結果](TEST_RESULTS.md)
