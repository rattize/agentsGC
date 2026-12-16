# AC01–AC05 の修正と統合試験

検証対象は `f4d5063cc21d75139dae2e8ae8507a5446e9d22a`（`fix/recheck-ddfcf78`）。監査済み実装 `f624871` と監査資料 `e45fb5f` を基に、公開契約、認可、並行数、受入条件は変更せず、AC01–AC05 と同じ経路の境界を追加調査して回帰を追加した。既存の未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は作業前後で `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` のまま保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AC01 | lease を一時ディレクトリで構築し、`prepared` 状態と fsync を確定してから原子的に公開する。Core は supervisor 起動後に起動許可状態を原子的に記録し、制御パイプの許可バイトを送る。supervisor は許可前の EOF ではワーカーを起動せず、終了時は `.reaped` を残す。後継 Core は未完了の `.new-*` と許可前の `.prepared` lease を安全に廃棄し、従来の証跡なし lease・証跡ロック保持・状態混在は `CLEANUP_UNVERIFIED` で拒否する。実 SIGKILL を lease 作成から起動許可の前後・実ワーカー起動後に注入し、未起動証明、旧 lease 拒否、回収確認済み廃棄、再起動後の `INTERRUPTED/RESTARTED`、次ジョブ成功、AB01 の中断可能な清掃を確認した。 |
| AC02 | 未確認ジョブを job・対象 fence・lane に関連付け、CPU/remote は対象 fence の停止・清掃確認と SQLite 解放コミットが揃った時点で GPU 状態・他 fence の保留から独立して解放する。GPU スロットは従来の GPU 回復 gate に残す。縮退起動した fake GPU 実ロック競合下で 2 つの CPU スロットに清掃の一時障害を作り、1 つの fence だけ回復させた場合も独立解放を確認した。清掃完了後も実 SQLite writer 競合中はスロットを保持し、解消後に両スロットを解放して次ジョブを成功させた。GPU slot の隔離保持も確認した。 |
| AC03 | upload の一時ファイル作成、フレーム書込み、fsync、終了清掃をすべて StoreIO 管理のワーカーに移し、容量は可視バイトと予約バイトを同じ台帳ロックで移して書込み・同期中も上限を守る。切断時は実行中ワーカーを追跡し、終了後に deferred 清掃を実行して handoff 前にロックを保持する。書込み・fsync・清掃を個別に止めても並行 GET と tick が完了し、書込み→fsync→清掃の順序、容量上限、切断後の旧ワーカー非書込みと次 Core 取得を確認した。 |
| AC04 | `discard_upload` は unlink 失敗を隠さず予約・可視状態を保持し、StoreIO は操作別コールバックと pending cleanup を保持して通常 tick からワーカーで再試行する。1 回・連続 2 回・永続的な unlink 失敗で残留と容量が保持され、障害解消後は同じ Core で残留・予約・スロット容量が解消して次 upload が成功した。失敗中の他操作一時ファイル保護、公開済み素材取得、pending 中の再送冪等性も確認した。 |
| AC05 | claim をスロット単位の準備タスクで進め、build_plan の実 I/O が別 CPU スロットの実行を止めない。準備中の取消・期限・停止・異常終了は古い fence を実行・公開へ進めず、実行開始直前にも永続状態と fence を再確認する。バリアで準備を止めたまま別 CPU スロットが成功する経路、claim/plan バリアでの取消、準備中の期限による実 I/O 待機後の `TIMEOUT`、準備異常終了、取消後の清掃・slot 解放・次ジョブ成功を確認した。GPU 排他・優先順位の既存回帰も維持した。 |

[AC01–AC05 の新規回帰](../../tests/integration/test_recheck12_regressions.py)

## 修正前の再現と対照条件

監査済み `f624871`（資料 HEAD `e45fb5f`）で、修正前に対象診断を実行して旧欠陥を確認した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py
active lease created; supervisor spawn has not run
successor refused store: CLEANUP_UNVERIFIED after 10.01s
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py cpu
GPU degraded: native cleanup complete, reservation=0 B, retained=['cpu:0']
subsequent CPU job succeeded using the remaining slot
after second cleanup: retained=['cpu:0', 'cpu:1'], following CPU job=QUEUED
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f624871/test_additional_diagnostics.py
incoming fsync ran on the event loop; ready callback delayed by 0.350s
upload=201, leftover=79 B, next upload=503 DISK_FULL, manual cleanup then 201
CPU prep held for 0.20s: first=PREPARING, second=QUEUED, cpu:1 free; second succeeded after release
3 passed
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は下記の新規回帰で判定する）。

- `reproduce.py` は起動前 lease が `.prepared` を明示的に持つため旧 `.active` のみの assert で失敗する。
- `reproduce.py cpu` は CPU スロットが解放されるため旧 `occupied == ['cpu:0']` の assert で失敗する。
- `test_additional_diagnostics.py` は 3 件とも旧挙動の assert で失敗する（fsync のイベントループスレッド assert、残留が消えない前提、2 件目が `QUEUED` のままという前提）。

追加回帰の対照条件として、`git archive e45fb5f` の一時ツリーで新規回帰の一部を実行し、`test_ac01_prepared_only_lease_is_discarded_without_evidence` と `test_ac01_incomplete_new_lease_directory_is_removed_safely` が `CLEANUP_UNVERIFIED`、`test_ac04_unlink_failures_are_retried_on_the_same_core[1]` が pending cleanup 0 で失敗することを確認した。

## 追加調査

lease の作成・起動許可・回収確定・廃棄・容量精算、CPU/remote/GPU の混在と SQLite 競合、upload の切断・書込み/同期エラー・unlink 失敗・同時 upload・再送、claim から準備開始・終了・実行開始までの競合を対象実装で確認した。今回の経路で AC01–AC05 以外に独立して再現した製品不具合はない。調査中に見つけた同経路の実装上の重複清掃を避けるため、StoreIO の清掃世代管理と準備取消時の清掃所有権を整理し、それらも新規回帰で確認した。実機・承認が必要な範囲は未検証として末尾に分けた。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake Runtime のみを使用した。実 GPU、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 975 passed、4 skipped、306.16 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件（testclient と session rotation cookie）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s tests/integration/test_recheck12_regressions.py` | 26 passed、23.07 秒。AC01–AC05 と境界回帰。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.41 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed、1.31 秒。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.74 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck12_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 90 passed、82.06 秒。AA01/AA02、AB01/AB02、先行回帰、実 stdio、wheel を含む。 |
| 変更した競合回帰の 3 回再実行（`test_recheck12_regressions.py` の AC02/AC03/AC04/AC05 競合 11 件） | 各回 11 passed（17.49 秒、17.39 秒、17.44 秒）。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels` | OK。`creation_studio-0.1.0-py3-none-any.whl` を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check` | OK。公開契約、設定、マイグレーションの差分は 0 件。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。ソフトウェアゲートの合格は実機受入 A16 の合格を意味しない。
