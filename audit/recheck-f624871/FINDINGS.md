# 所見

## AC01 — supervisor の起動前に Core が終了すると後継 Core が起動できない（High）

- **要件** A06 の強制終了後の復旧と A08 のワーカー回収確認。
- **対象** `studio/storage/objects.py:1014–1033`（起動順序）、`:1544–1562`（lease 作成）、`:1655–1680`（起動時の回収確認）、`studio/runtime/native_supervisor.py:80–90`（ワーカーの監督と回収証跡）、`studio/core/container.py:113`（ストア取得時の確認）。
- **原因** `.active` を作成する操作と OS に supervisor の起動を依頼する操作の間に停止可能な区間がある。この区間の lease は、起動済みで回収を確認できない lease と見分けがつかない。
- **再現** `PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py`。一時 Core の `.active` 作成後、実 subprocess を開始する関数の直前で Core を SIGKILL。別プロセスから同じストアを取得する。
- **実測** supervisor は起動していない。後継 Core は 10.00 秒で `CLEANUP_UNVERIFIED`。`ddfcf78` にも再現した。
- **期待** 実ワーカーが起動できなかったことを証明できる状態では後継 Core が清掃を完了する。起動や回収を確認できないワーカーに対する起動拒否は維持する。
- **修正案** ワーカーの起動許可を、後継 Core が識別できる永続状態と結び付ける。起動許可前に Core が消えた場合は supervisor がワーカーを開始できないようにする。証跡欠落、PID 不在、ロックが取れたことだけを起動前の判定に使わない。従来 lease の扱いも定める。
- **必須回帰** lease 作成直後、supervisor 起動直後から許可前まで、起動許可の直後で、実 Core を SIGKILL する。未確認ワーカーの起動拒否、実ワーカーの回収、ジョブ INTERRUPTED、後続ジョブ成功、AB01 の中断可能な清掃を確認する。

## AC02 — GPU Runtime の縮退中は清掃済み CPU のスロットを解放できない（High）

- **要件** A04 の CPU 並行性、A06・A08 の回収、`docs/ARCHITECTURE.md` の GPU 回復不能時にも CPU を継続する要件。
- **対象** `studio/app.py:105–119`（縮退のままサービス開始）、`studio/core/dispatch.py:275–329`（再試行と GPU gate）、`:914–929`（隔離追跡）。
- **原因** 清掃は通常 tick から再試行されるが、CPU スロットの解放も GPU の回復経路だけで行う。起動時に `runtime_degraded` になると、その経路は解放処理の前に戻る。正常起動後も GPU の状態と全 fence の保留状況を確認してから一括解放する構造になっている。
- **再現** `PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py cpu`。fake Runtime の一時 GPU ロックを別 FD で先に取得し、本来の起動処理で `CONFLICT` を起こして縮退経路を通す。REST から実 native worker を使用する CPU ジョブを実行する。lease 削除に EMFILE を注入して終端まで進めた後、注入を解除する。
- **実測** 最終状態は `FAILED/CLEANUP_UNVERIFIED`、素材 0。3 tick 後、native と staging は空、予約は 0 B、`cpu:0` は占有。別の CPU ジョブは残り 1 スロットで成功した。同じ障害をもう一度起こすと両 CPU スロットが占有され、後続 CPU ジョブは 3 tick 後も `QUEUED`。
- **期待** CPU/remote の対象 fence の停止と清掃を確認した後は、そのスロットを GPU の状態に依存せず解放する。停止と清掃の未確認中は保持する。GPU スロットには GPU の回収条件を適用する。
- **修正案** 回収待ちを job・fence・lane と結び付け、対象 fence の確認結果で非 GPU スロットを解放する。SQLite の解放コミットまで追跡し、無関係な fence の保留や GPU 状態から独立させる。
- **必須回帰** GPU の縮退起動中に両 CPU スロットで清掃失敗を起こし、障害解消後に回収して後続 CPU ジョブを完了する。別 fence の清掃保留と SQLite 競合、停止未確認、GPU スロット隔離維持も確認する。
