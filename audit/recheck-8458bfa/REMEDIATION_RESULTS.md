# AH01–AH02 の修正と統合試験

検証対象は `08889d83f68c7f694dcb69c777f732528a6503e7`（`fix/recheck-ddfcf78`）。監査済み実装 `8458bfa` と監査資料を基に、公開契約、認可、並行数、受容条件は変更せず、AH01–AH02 と同一範囲の境界を追加調査して回帰を追加した。既存の監査資料・旧診断は変更せず、未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` を保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AH01 容量の切替 | 同一 fence の in-process staging 書込みと native 予約切替を per-fence の `staging_write_order` で順序付け、`staging_write_scope` が書込みの開始・終了で fence 世代を更新するようにした。`_open_native` は基準走査前に世代を記録し、基準走査・`usage()`・空き容量確認・容量計算を台帳ロック外で行った後、書込み順序ロックと台帳ロックの短い区間で世代と台帳世代を再検査して予約と除外を原子的に確定する。書込みが基準走査と重なった場合は再走査し、除外開始時点の既存バイト全量（`baseline`）と残りクォータを台帳予約へ移す。切替後の書込みは native 予約を確認して拒否し、上限超過の次操作は `DISK_FULL` になる。`private_inputs` も同じ順序と世代更新に含めた。基準走査後の 40 B 書込みで予約が 100 B（既存 40 + クォータ 60）になり、別 staging の 40 B が `DISK_FULL` で拒否され、停止・清掃後の容量回復で後続書込みが成功することを確認した。進行中書込みの commit を止めた境界で native 切替が待機し、基準走査が 40 B を計上すること、台帳世代変更を挟む並行 `_open_native` 二件が 120 B/80 B に原子配分され第三件が拒否されること、REST 取消・shutdown の清算と flock 保持を確認した。 |
| AH02 実行中の走査 | `_NativeProcess._monitor_loop` の staging 走査を Core の `StoreIO` トラッカー経由（トラッカーなしの単体ストアは executor）でワーカースレッドへ移した。走査結果を適用する直前に、自身の予約オブジェクトと fence 所有・未清算を再検査し、清掃後に遅れて返った古い走査結果が再利用 fence の新しい worker を停止しないようにした。`_settle` は監視タスクをキャンセルして完了を待ち、実行中の監視走査の実 I/O 完了も待ってから破壊的清掃を行うため、完了・取消・期限・shutdown・handoff が走査 I/O を追い越さない。監視走査を止めている間も event loop のコールバック、REST GET 内容取得、別 CPU スロットのジョブが進むこと、REST 取消・モデル期限・shutdown が走査解放後に CANCELLED/FAILED(TIMEOUT)/INTERRUPTED へ収束し、shutdown 中は data-root lock を保持して後継 Core が起動できること、実子の直接書込みを検知して `DISK_FULL` で停止・回収すること、古い走査結果が再利用 fence に影響しないことを確認した。 |

[AH01–AH02 の新規回帰](../../tests/integration/test_recheck17_regressions.py)

## 修正前の再現と修正後の旧診断

監査済み `8458bfa` で旧診断を実行し、監査記録どおり 2 件の旧挙動を観測した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-8458bfa/test_diagnostics.py
100 B cap: reported 100 B, 80 B on disk and 60 B reserved
running native worker's monitor delayed another ready callback by 0.350s
2 passed, 1 warning in 0.79s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-8458bfa/test_diagnostics.py
2 failed, 1 warning in 1.82s
```

- AH01 は旧「台帳予約が 60 B のまま」assert が、既存 40 B を予約へ移した修正後の 100 B で失敗した。
- AH02 は旧「イベントループスレッドの監視走査で設定したコールバック遅延 future」が、監視走査のワーカー移行で設定されず `wait_for` が時間切れになった（新回帰でワーカー実行・応答性・検出を確認）。

## 追加調査

AH01 の境界確認で、同一 fence の進行中書込みが台帳ロックや容量走査を跨いで除外される競合と、基準走査後の書込みで予約へ移す既存バイトが古い基準値のままになる経路を整理し、書込み順序・fence 世代・台帳世代の三つを短い確定区間で検証する方式にした。既存の S05 rename/scan、AF02 の並行予約・上限、AG03 のイベントループ独立を維持した。AH02 の古い結果検査の回帰では、直接 `cleanup_staging` 後に同じ fence 名を再利用すると、検証済み清掃後にも旧停止意図が残って新規 spawn が拒否されるため、`_release_native` と `_release_all_native` の所有状態消去後に停止意図を解除するよう修正し、`_native_stop_intents` の保護条件は維持した。公開契約、設定、マイグレーションの差分はない。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake/mock Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1022 passed、4 skipped、2 warnings、329.46 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 137 passed、1 warning、95.64 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、AF01–AF02、AG01–AG03、AH01–AH02、先行回帰、実 stdio、wheel を含む。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck17_regressions.py` を 3 回 | 各回 11 passed、1 warning（3.92、3.98、3.96 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.13 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed（ビルド 1.41 秒、試験 1.28 秒）。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、1 warning、59.58 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-ah` | OK。`creation_studio-0.1.0-py3-none-any.whl`（214419 bytes）を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 261711f..HEAD` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-8458bfa/test_diagnostics.py` | 2 failed、1 warning、1.82 秒。旧欠陥を assert する診断のため期待どおり不合格。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。AH02 の監視遅延は注入した境界遅延であり物理ストレージ速度は測っていない。ソフトウェアゲートの合格は実機受容 A16 の合格を意味しない。
