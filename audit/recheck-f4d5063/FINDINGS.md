# 所見

共通再現コマンドは `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f4d5063/test_diagnostics.py`。アサーションは現行版の不具合の観測用。合格回帰は修正後の期待で別途追加する。

## AD02 — 無関係な upload 障害で回収済み GPU スロットが解放されない（High）

- **対象・要件** `studio/core/dispatch.py:318–365, 1178–1208`。A04・A08 のリソース管理と回収。
- **再現・実測** 正規 REST upload で一時ファイルの unlink を失敗させる。最初の fake GPU ジョブに `CLEANUP_UNVERIFIED` を注入した後、Runtime が `IDLE`、対象 staging と native 予約が空であることを確認する。その後 3 tick で `gpu:0` は占有されたまま、次のジョブは `QUEUED`。未処理は upload キー 1 件だけ。unlink 障害を解除すると次の GPU ジョブが `SUCCEEDED`。
- **原因** `_refresh_gpu_gate` が StoreIO 全体の `pending_cleanup` と全 native 予約を参照し、回収対象 GPU fence の清掃と区別していない。AC04 により upload の失敗がこの集合に残るようになった。
- **期待・修正・回帰** GPU Runtime と対象 GPU fence の回収確認で解放を判断する。upload・CPU・remote の無関係な清掃が保留でも確認済み GPU slot を解放し、DB 解放がコミットされたら次 GPU ジョブを起動する。本当に未確認の GPU fence、SQLite writer 競合、並行故障時の隔離を維持する。

## AD01 — 起動で削除に失敗した一時 upload が容量を取り続ける（Medium）

- **対象・要件** `studio/storage/objects.py:1320–1346, 1406–1413, 2527–2571`、`studio/core/jobs.py:1214–1235`。A06・A10 の孤児回収と容量計上。
- **再現・実測** 79 B の PNG を容量上限を絞ったストアに保存。公開後の unlink に `EIO` を注入し、後継 Core の起動時まで継続させる。起動では削除に失敗し、同期の孤児スキャンが 79 B を `quarantine` に移動した。削除障害を解除して 3 tick 後も容量に残り、upload は `503 DISK_FULL`。公開済み素材は取得可であり、隔離された一時ファイルを手動で削除すると upload が 201 になった。
- **原因** 起動時の `cleanup_incoming` が失敗を無視し、残った既知の upload 一時ファイルが通常の孤児隔離に合流する。後継 Core の StoreIO に再試行が登録されない。
- **期待・修正・回帰** 起動時に識別できる古い upload 一時ファイルを追跡付き再試行に引き継ぎ、汎用孤児スキャンから除外するか、一時 upload に限った廃棄状態を使う。削除確認まで実使用量を維持し、同じ Core での回復、公開済み素材の保全、新しい upload と他の隔離素材への非干渉を確認する。

## AD03 — 終了済みの清掃履歴が無制限に増える（Medium）

- **対象・要件** `studio/core/storeio.py:61–73, 211–238, 261–280`。長期稼働時のリソース回収。
- **実測** REST で 120 件の正常 upload を完了。未処理 0、進行中 0、一時ファイル 0に対し、`_cleanup_generation` と `_last_cleanup_result` はそれぞれ 120 個の一意なキーを保持。プロセスのメモリ総量と OOM は未計測。
- **原因** 清掃終了時に結果と世代をキーごとに格納し、待機中の呼び出しがなくなっても消さない。upload 操作には UUID が付く。
- **期待・修正・回帰** 清掃結果の参照を実在する待機者と再試行の寿命に合わせる。多数の完了操作後に履歴が増え続けず、同じキーの待機がある間は同じ清掃結果を受け取り、二重削除を起こさないことを確認する。

## AD04 — native 起動許可の fsync がイベントループを停止する（Medium）

- **対象・要件** `studio/storage/objects.py:1019–1043, 1623–1686`。A04 の実行独立性と AC03 の応答性の境界。
- **実測** 実 native supervisor を起動する mock ジョブで `.permitted` を含むディレクトリの `fsync` に 350 ms 遅延を注入。`fsync` がイベントループと同じスレッドで動き、実行可能なコールバックが 351 ms 遅れた。ジョブはその後 `SUCCEEDED`。
- **原因** `_launch` が lease 作成と許可状態の同期ファイル I/O を直接呼ぶ。
- **期待・修正・回帰** lease の作成、同期、許可記録を実 I/O が終わるまで追跡した上でイベントループ外に出す。許可の永続化→許可バイトの順序と AC01 の SIGKILL 回復を維持する。同期処理中も並行 REST・CPU スロットが進み、終了時に flock を早期解放しないことを確認する。
