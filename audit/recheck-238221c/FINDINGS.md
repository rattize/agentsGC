# 所見

共通診断コマンドは `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py`。旧挙動を観測するアサーションなので、修正後の合格条件は別の回帰で確認する。

## AG01 — 重複起動の拒否が最初の worker の取消を消去する（High）

- **対象・要件** `studio/storage/objects.py:991–1049, 1080–1093, 1137–1145`。A05 の起動・推論境界の取消と `spawn_worker` の一 fence 一ワーカー制約。
- **再現** REST ジョブの許可同期を止め、REST で同じジョブを取り消す。Dispatcher の停止処理はまだ走らせず、その staging を使って二度目の `spawn_worker` を試行する。二度目の試行が失敗したら、最初の許可同期を再開する。
- **観測** 二度目は `INTERNAL` で拒否されるが、fence の停止意図が消える。最初の起動が `L` を送信し、実子が開始マーカーを書く。その時点の DB は `CANCELLING`。停止処理後は `CANCELLED`、素材、予約、lease は 0。
- **原因** `spawn` は予約取得前に `_native_launches[fence]` を上書きできる。拒否された試行の `finally` は、当該試行が所有しているかを確認せず同じ fence の停止意図を消去する。
- **修正と回帰** 同一 fence の進行中 launch を置き換えず、重複を最初に拒否する。試行が所有する状態だけを終端で回収し、確定済みの停止は権限を持つ終端処理まで保持する。最初の子が未起動の場合と既に開始した場合、許可同期中と容量予約中で、重複の拒否・grant・子開始・清掃・handoff を確認する。

## AG02 — 別ジョブの SQLite 待ちが native grant を止める（Medium）

- **対象・要件** `studio/core/jobs.py:748–784`、`studio/storage/objects.py:1266–1271, 1839–1851`。A04 の独立進行と A05 の取消・grant 順序。
- **再現と観測** 実 SQLite の `BEGIN IMMEDIATE` を保持。別の QUEUED ジョブを REST で取り消すと、トランザクション開始を待つ間もストア全体の `_native_grant_lock` を保持する。別 fence の `.permitted` が作成され、grant に入ったことを確認してから、200 ms 待っても grant は完了せず子は開始しなかった。writer 解放後は両方が完了した。
- **原因** 順序ロックを fence 間で共有し、SQLite writer を取得する前から保持する。native 起動と無関係な QUEUED ジョブの取消にも適用する。
- **修正と回帰** 同一 fence の順序は直列化したまま、別 fence の起動を SQLite 待ちから分離する。QUEUED・終端の取消で無関係な grant が止まらないこと、同一 fence で取消と grant の両順序、DB_BUSY 後の再試行を確認する。

## AG03 — 容量台帳のロック待ちがイベントループを止める（Medium）

- **対象・要件** `studio/storage/objects.py:1046–1052, 1669–1702, 1834–1836`。A04 の独立進行と AF02 の予約 I/O。
- **再現と観測** 1 本目の native 起動がワーカースレッドで `_lock` を保持して `usage()` を走査する境界を止める。2 本目の `spawn_worker` は `_native_stop_requested` から同じ `_lock` をイベントループ上で待つ。350 ms 後にバリアを解除すると、実行可能な別コールバックは 351 ms 遅れた。2 本とも正常終了。物理ストレージの速度は測っていない。
- **修正と回帰** 起動・停止の制御ループがファイル走査を保持するロックで同期停止しないようにする。予約の上限と原子性を保ち、`usage()` を止めている間も別 REST GET と非競合 CPU 処理が進むことを確認する。容量予約を待つ処理は非同期に待たせ、取消・shutdown と所有権の維持を確認する。
