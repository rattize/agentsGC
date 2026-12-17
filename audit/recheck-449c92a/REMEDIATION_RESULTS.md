# AJ01・QA01 の修正と統合試験

検証対象は `678eb24e406ab03d2a688c6b16d0ad185fe97de7`（`fix/recheck-ddfcf78`）。監査済み実装 `449c92a` と監査資料を基に、公開契約、認可、並行数、受容条件は変更せず、AJ01 の停止順序と QA01 の AD04 回帰を修正・追加確認した。既存の監査資料・旧診断は変更せず、未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` を保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AJ01 直接清掃の停止通知順序 | `_NativeProcess._settle_sync` の abort 分岐で、監視終了設定後に停止用制御パイプを閉じる `_kill_group` と reader 停止を監視走査の終了待ちより先に実行するよう順序を修正した。停止通知後も監視ワーカーの実 I/O 完了と子の reaper 確認を待ってから staging・予約を清算するため、走査バリア中に子が停止・回収されても予約、staging、data-root flock は保持される。実子と監視ワーカーのバリアを使い、直接同期清掃で停止通知・pidfd の readable・子プロセスの終了が走査終了前に成立し、清掃タスクは未完了のままループが進み `StoreLocked` で引き渡しが拒否されること、走査解放後に清掃・追跡 I/O 0・予約 0・staging 0 になることを確認した。非同期 `stop_native_async` の対照でも停止通知と回収が走査終了に先行し、走査中は予約・staging・所有権を保持すること、古い大きな監視結果が無効化され同じ fence 名の新規 worker と handoff が成功することを確認した。 |
| QA01 AD04 回帰の清掃待ち | `test_ad04_native_launch_io_off_loop_keeps_rest_and_other_slot_progress` で、公開済みの `SUCCEEDED` と成果物を確認した後に `core.dispatcher.drain()` と `not core.store_io.has_inflight(fence)` を個別に待つようにした。監視 I/O バリア中と同様の並行 GET（既存 asset content）、別 CPU スロットの完了、および清掃 0 を示す既存の `pending_cleanup` / `has_inflight` アサーションは維持した。AD04 の `[lease]` ケースを単独 5 回反復し、標準 pytest 全件でも通過した。 |

[AJ01 の新規回帰](../../tests/integration/test_recheck19_regressions.py)

## 修正前の再現と修正後の旧診断

監査済み `449c92a` で旧診断を実行し、同期直接清掃だけが監視走査完了まで子へ停止を通知しない旧挙動を観測した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-449c92a/test_diagnostics.py
direct cleanup waited for monitor I/O; after 200 ms, stop pipe still open and child alive
.async stop signalled and reaped child before monitor I/O completed
.REST SUCCEEDED preceded tracked cleanup; fence was clean after dispatcher drain
.
3 passed
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-449c92a/test_diagnostics.py
1 failed, 2 passed, 1 warning in 0.62s
```

- `[direct]` は旧「監視走査中は停止用制御パイプが開いたままで子が生存する」assert が、停止を先に通知して制御パイプを閉じ、子を回収する修正後の状態で失敗した。
- `[async]` の旧挙動診断と QA01 のタイミング診断は、変更していない旧診断の別挙動として通過した（AJ01 の合格条件と QA01 の清掃待ちは新規回帰と更新した AD04 回帰で判定）。

## 追加調査

直接同期清掃の回帰で、停止通知・子の pidfd と `returncode` の確認・走査中の予約/staging/flock 保持・走査解放後の清算・ループ応答・古い走査結果の無効化・同一 fence 再利用を、非同期停止の対照と並べて確認した。既存の AI01/AI02 回帰と AH/AI の古い監視結果回帰も統合 HEAD で通過した。AD04 の清掃待ちは実行タスクの finally と StoreIO cleanup の完了を明示的に待つ内容に限定し、並行 GET・別スロット・容量・トラッキングの既存検証は変更していない。公開契約、設定、マイグレーションの差分はない。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake/mock Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1028 passed、4 skipped、2 warnings、325.25 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17,18,19}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 143 passed、1 warning、93.89 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、AF01–AF02、AG01–AG03、AH01–AH02、AI01–AI02、AJ01、先行回帰、実 stdio、wheel を含む。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck19_regressions.py` を 3 回 | 各回 2 passed、1 warning（0.58、0.59、0.59 秒）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck18_regressions.py` を 3 回 | 各回 4 passed、1 warning（0.49、0.48、0.48 秒）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q 'tests/integration/test_recheck13_regressions.py::test_ad04_native_launch_io_off_loop_keeps_rest_and_other_slot_progress[lease]'` を 5 回 | 各回 1 passed、1 warning（0.20 秒前後）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.21 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed（ビルド 1.36 秒、試験 1.31 秒）。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、1 warning、58.19 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-aj` | OK。`creation_studio-0.1.0-py3-none-any.whl`（215084 bytes）を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 3995d48..HEAD` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-449c92a/test_diagnostics.py` | 1 failed、2 passed、1 warning、0.62 秒。旧 [direct] 挙動を assert する診断のため期待どおり不合格。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。監視遅延は注入した境界バリアであり物理ストレージ速度は測っていない。ソフトウェアゲートの合格は実機受容 A16 の合格を意味しない。
