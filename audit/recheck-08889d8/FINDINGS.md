# 所見

共通診断コマンドは `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py`。監査対象版の挙動を観測する診断。修正後の合格テストは別に記述する。

## AI01 — native 切替後の private input コピーで容量上限を超える（Medium）

- **要件と対象** A10 の容量上限と AH01 の staging 書込み切替。`studio/storage/objects.py:1020–1040, 1843–1936, 2751–2829`、`studio/core/jobs.py:963–974`。
- **再現** 容量 100 B、native の上限 40 B の一時 Core で実際の `spawn_worker` を呼ぶ。native 予約直後、lease 作成前で止める。`private_inputs` で同じ staging に 60 B をコピーし、別の staging へ `write_artifact` で 60 B を書く。
- **観測** コピー後も台帳は予約 40 B のまま。別 staging の書込みを受理した結果、実ファイルの論理サイズ合計 120 B、台帳 100 B、未消化の native 予約 40 B となった。試験終了時に停止、予約、ファイルを清算した。`8458bfa` でも同じ結果。
- **原因** `private_inputs` は fence ロックと世代の更新を行うが、ロック取得後に native 予約を確認しない。native が先に確定していてもコピーを実行し、走査対象外になったファイルに対してコピー用予約を精算する。`write_artifact` 側はこの状態で書込みを拒否する。
- **範囲** 実 Core の Storage API を並行に呼び出した診断。標準 Dispatcher の通常処理は入力コピー完了後にバックエンドを実行する。REST だけからこの競合を起こせることは確認していない。
- **修正と回帰** private input にも native 切替後の書込み禁止または等価な容量境界を適用する。コピー先行、native 先行、同時の第三者予約、停止と handoff を試験する。実ファイルと未消化予約が上限内に収まることを確認する。

## AI02 — 同期清掃は実行中の監視走査を待たず清算する（Low）

- **要件と対象** AH02 の監視 I/O と清算の順序。`studio/storage/objects.py:873–935, 937–961, 2257–2273, 2371–2384`、`studio/core/container.py:121–132`。
- **再現と観測** 一時 Core で実子の開始を確認し、監視走査をバリアで止める。別スレッドから `cleanup_staging` を直接呼ぶと、監視 I/O が追跡されたまま staging がなくなり、予約が 0 になった。実 I/O 中の `release_store` は `StoreLocked` だった。
- **原因** 非同期 `_settle` は監視の終了を待つ。同期 `_stop_native` は `_settle_sync` を直接呼ぶ。通常の Dispatcher は StoreIO で実 I/O を待ってから同期清掃を実行するが、直接呼出しに同じ前提がない。既存の再利用回帰は古い走査結果が新しい worker に作用しないことを検証している。
- **修正と回帰** 同期清掃の呼出し元にも監視 I/O 完了を要求するか、清掃 API の入口を追跡付き経路に揃える。ループ上でスレッドを同期的に待たず、予約が早期に解放されないこと、古い監視結果の無効化、shutdown と引き渡しを確認する。
