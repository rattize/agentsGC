# AI01–AI02 の修正と統合試験

検証対象は `449c92ab33b02fd5a5b5ff575f1eda5de915cefa`（`fix/recheck-ddfcf78`）。監査済み実装 `08889d8` と監査資料を基に、公開契約、認可、並行数、受容条件は変更せず、AI01–AI02 と同一範囲の境界を追加調査して回帰を追加した。既存の監査資料・旧診断は変更せず、未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` を保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AI01 private input と native の排他 | `write_artifact` と同じ `staging_write_scope` の入口で、native 予約確認を共通ヘルパー `_require_staging_write_allowed` に統一し、`private_inputs` もディレクトリ作成・コピー開始前に検査するようにした。native が先に予約を確定していれば `private_inputs` は `INTERNAL` で拒否し、入力ディレクトリや未計上バイトを作らない。コピー先行・進行中コピーの場合は staging 書込み順序ロックと fence 世代の再走査により、native 側がコピー完了を待って除外開始時点の実バイトを基準値に取り込み、既存 60 B + native クォータ 40 B を予約 100 B として計上する。native 先行時は残り容量ちょうどの第三者書込み 60 B を受理し、次の 1 B を `DISK_FULL` で拒否した。進行中コピーで native 切替を待たせた場合も基準値 60 B・予約 100 B となり次書込みを拒否し、コピー中の取消では grant 0・実子開始 0・最終清掃 0・slot/容量の handoff を確認した。いずれもクリーンアップ後の容量回復と後続書込みを確認した。 |
| AI02 清掃と監視の順序 | 監視走査のワーカー実行をスレッド間の状態カウンタと `threading.Event` で管理し、ワーカー自身の `finally` で完了を通知するようにした。`_monitor_closed` により監視ループの新規走査開始を原子的に止め、`_settle_sync` は破壊的清掃の前に監視終了を設定して実行中走査の実 I/O 完了を待つ。非同期 `_settle` も先に監視終了を設定してからタスク取り消し・走査 future 待機を行う。`_monitor_owns_fence` は監視終了済み・未清算・予約オブジェクト一致を再検査するため、遅れて返った古い走査結果は作用しない。同期直接 `cleanup_staging` は実行中監視走査がある間は staging と予約を解放せず、別スレッドの清掃タスク中もイベントループのコールバックと REST/別処理が進み、実 I/O 中の `StoreLocked` による引き渡し拒否を維持した。走査解放後に清掃・子の reaper・追跡 I/O 0・予約 0・staging 0 を確認し、同じ fence 名の新規 worker と容量 handoff が成功することを確認した。既存の stale monitor 回帰も同期清掃の待機・無効化と再利用を検証する形に更新した。 |

[AI01–AI02 の新規回帰](../../tests/integration/test_recheck18_regressions.py)

## 修正前の再現と修正後の旧診断

監査済み `08889d8` で旧診断を実行し、監査記録どおり 2 件の旧挙動を観測した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py
100 B cap: private input copy hidden after native switch; staging contains 120 B
.direct cleanup released staging/reservation during scan; tracked I/O still prevented handoff
.
2 passed, 1 warning in 0.32s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py
2 failed, 1 warning in 2.38s
```

- AI01 は旧「native 予約確定後も private input コピーが成功する」前提の呼出しが、修正後の `StorageError("INTERNAL")` で失敗した。
- AI02 は旧「監視走査中に直接同期清掃が先に完了する」前提の `wait_for(..., 2)` が、走査 I/O 完了を待つ修正後の清掃では時間切れになった（新回帰で待機中の未清算・ループ進行・解放後清掃を確認）。

## 追加調査

AI01 の回帰で、private input コピーが native 切替と重なる場合の基準走査・予約・第三者容量確保を、コピー先行、進行中コピー、native 先行、取消と handoff の各順序で確認した。書込み境界の確認を共通化しても、既存の台帳世代再試行・絶対上限・停止後の清算は維持された。AI02 の回帰で、同期清掃の待機がイベントループ上のスレッド待ちにならず、通常の追跡付き cleanup/shutdown と直接同期清掃の双方で実監視 I/O 完了後にだけ予約・staging を解放することを確認した。既存の `tests/integration/test_recheck17_regressions.py` の古い監視結果回帰は、同期清掃が監視終了と走査完了を待ち、古い結果を無効化して同じ fence を再利用できることを検証するよう更新した。公開契約、設定、マイグレーションの差分はない。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake/mock Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1026 passed、4 skipped、2 warnings、327.39 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17,18}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 141 passed、1 warning、94.99 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、AF01–AF02、AG01–AG03、AH01–AH02、AI01–AI02、先行回帰、実 stdio、wheel を含む。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck18_regressions.py` を 3 回 | 各回 4 passed、1 warning、各 0.50 秒。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.15 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed（ビルド 1.41 秒、試験 1.27 秒）。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、1 warning、57.53 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-ai` | OK。`creation_studio-0.1.0-py3-none-any.whl`（215053 bytes）を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 74c027c..HEAD` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py` | 2 failed、1 warning、2.38 秒。旧欠陥を assert する診断のため期待どおり不合格。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。AI02 の監視遅延は注入した境界遅延であり物理ストレージ速度は測っていない。ソフトウェアゲートの合格は実機受容 A16 の合格を意味しない。
