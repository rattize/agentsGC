# 所見

共通診断コマンドは `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-5830f27/test_diagnostics.py`。アサーションは監査対象版の挙動を観測するもの。修正後の合格条件は独立した回帰に書く。

## AF01 — REST 取消確定から Dispatcher の処理開始までに native が起動する（Medium）

- **要件と対象** A05 のロード・推論の取消。`studio/api/jobs.py:91–100`、`studio/core/dispatch.py:190–199`、`studio/storage/objects.py:1019–1069, 1828–1846`。
- **再現** 実 supervisor の起動許可 `fsync` を隔離ストアのスレッドバリアで止める。Dispatcher を次の取消処理より前の tick に留め、REST で取消を確定する。停止処理を保留したまま同期バリアを解除する。
- **観測** REST は HTTP 200、`CANCELLING`。その後 `L` が 1 回送られ、実子が一時ディレクトリに開始マーカーを書いた。開始時の DB は `CANCELLING`。Dispatcher を進めた後は `CANCELLED`、素材、lease、容量予約は 0。
- **原因** REST は取消状態を確定して Dispatcher を起こす。Storage の停止意図は、後の Dispatcher／Runtime による停止伝播で設定される。grant 判定は Storage の停止意図だけを参照するため、その伝播前に起動できる。
- **修正と合格条件** 取消の確定と grant の許可を、同一 fence の順序として調整する。取消が先なら Dispatcher の次 tick を待たずに grant と実子開始を抑止する。grant が先なら既存の停止・回収を通す。実 I/O、未確認の回収、容量予約、flock 引き渡しを維持する。
- **必要な回帰** REST が `CANCELLING` を返した後も Dispatcher の取消処理だけを止め、同期を再開して grant 0・実子開始 0 を確認する。grant が先の対照、終了、期限、AC01 の復旧も確認する。

## AF02 — native の容量予約に伴うファイル走査がイベントループを止める（Medium）

- **要件と対象** A04 の CPU 並行性と I/O 待ち時のサービス応答。`studio/storage/objects.py:991–1011, 1649–1683`。
- **再現と観測** 実 REST mock ジョブで `spawn_worker` を使い、`_open_native` が行う対象 staging の走査だけに 350 ms の遅延を入れた。走査がイベントループと同じスレッドで実行され、実行可能な別コールバックは 350 ms 待った。ジョブは `SUCCEEDED`。物理ディスクの遅延測定ではない。
- **原因** lease の作成と許可同期はオフロードされるが、`spawn` はその前に `_open_native` を同期実行する。`_open_native` は台帳ロック下で staging とストアを走査し、空き容量を確認する。
- **修正と合格条件** 予約のファイル I/O も追跡付きでループ外に出し、取消・終了が予約と非同期起動の間に起きても、結果を確実に追跡・清算する。容量の原子的な予約、他操作の受付、実 I/O 完了前の handoff 防止を維持する。
- **必要な回帰** 容量予約の走査を止めたまま、同時 REST GET と別 CPU スロットが完了する。複数予約、容量超過、予約途中の取消・終了と flock、grant 前の停止を確認する。
