# 所見

共通診断コマンドは `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-6234e40/test_diagnostics.py`。アサーションは現行版の挙動を再現するためのもの。修正後の合格回帰は別に追加する。

## AE02 — GPU 状態照会の復帰を無関係な upload 清掃が妨げる（High）

- **対象・要件** `studio/core/dispatch.py:321–381, 391–403`。A04・A08 の排他と回復確認後の再開。
- **再現** fake GPU の正規 REST ジョブと upload を使う。対象と無関係な upload の unlink に継続的な `EIO` を注入する。`runtime.status()` は最初の 1 回だけ例外を返し、以後は実 Runtime の fake GPU 状態を取得する。
- **実測** その後の 3 回は健康な `IDLE`。隔離対象ジョブ 0、native 予約 0、`gpu:0` は空き。それでも後続 REST ジョブは `QUEUED` のまま。upload の unlink 障害を解除すると GPU ジョブが `SUCCEEDED`。
- **原因** 照会例外は `_gpu_quarantined` を立てるが GPU ジョブの scope は作らない。正常化した照会の後も `_recovery_pending` が全操作の清掃待ち、全 native 予約を参照する。AD02 の回帰は GPU ジョブが隔離された分岐を検証している。
- **期待・修正** 保留理由が GPU 観測の一時不明なら、次の正常な観測と実際の GPU 回収状態でゲートを解く。GPU を所有していた fence の停止・清掃・SQLite 解放は引き続き個別に確認する。無関係な upload、CPU、remote の失敗を復帰条件に含めない。
- **必須回帰** GPU ジョブの隔離なしで `status` を一度失敗させ、無関係な upload を保留したまま GPU の次ジョブを完了させる。未確認の GPU 回収、DB_BUSY、並行の新たな GPU 隔離では排他を保持する。

## AE01 — native の起動許可同期中の取消後に grant を送る（Medium）

- **対象・要件** `studio/storage/objects.py:1009–1057, 1786–1792`、`studio/runtime/native_supervisor.py:68–76`。A05 のロード・推論境界における取消。
- **再現** 実 supervisor を持つジョブで `.permitted` ディレクトリの `fsync` をスレッドバリアで止める。REST で取消し `CANCELLING` を確認。native の停止処理が呼ばれたことを待ち、grant がまだ送られていないことを確認してからバリアを解除する。
- **実測** バリア解除後に supervisor への `L` が 1 回書かれた。最終状態は `CANCELLED`、成果物 0、予約・lease 0。子のユーザーコードが実行されたかはこの診断では測っていない。
- **原因** `spawn` は launch task を shield する。取消ハンドラーが呼ぶ `stop_native_async` は同じ launch の完了を先に待つ。一方、`_launch` は許可同期が終わると取消状態を照合せずに grant を送る。
- **期待・修正** grant 未送信の launch には停止意図を通知し、永続 I/O を待ってから grant を抑止し supervisor を回収する。grant 済みのワーカーは既存の回収を通す。未確認の回収を成功扱いせず、所有権を保持する。
- **必須回帰** 作成中と許可同期中それぞれで取消、期限切れ、Core 終了を確認。停止意図が先なら grant 0、隔離した実子の開始 0、正しい終端と残留 0。許可が先なら終了確認まで予約と flock を保持する。AC01 の SIGKILL 復旧も維持する。
