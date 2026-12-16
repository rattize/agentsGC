# AE01–AE02 の修正と統合試験

検証対象は `5830f27c12f6c44d117912c99aec51f8ddfbda5d`（`fix/recheck-ddfcf78`）。監査済み実装 `6234e40` と監査資料 `9aae441` を基に、公開契約、認可、並行数、受入条件は変更せず、AE01–AE02 と停止・GPU 回復の境界を追加調査して回帰を追加した。既存の監査資料と未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` は保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AE01 | ObjectStore に fence 単位の native 停止意図を追加し、`stop_native_async` / `_stop_native` が起動中 launch に同期で通知するようにした。`_launch` は lease 作成前後、supervisor 作成後、許可状態の永続化同期完了後の grant 書き込み直前に停止意図を確認し、停止が先なら grant バイトを送らず、制御パイプを閉じて supervisor を EOF 終了・回収し、lease と予約を清掃する。停止意図は清掃完了と新しい起動準備で破棄する。許可済みプロセスの停止は既存の `.reaped` 回収確認と予約保持を通る。停止後清掃が未確認の場合は `CLEANUP_UNVERIFIED` として予約・所有権を保持し、後続 retry で回収する。起動中取消の清掃失敗で元のタスク例外が未取得にならないようキャンセル伝播も整理した。実 supervisor と子プロセスのマーカーで、lease 作成中・許可同期中の取消／期限切れ／終了について grant 0・子の開始 0・`CANCELLED`/`FAILED TIMEOUT`/再起動後 `INTERRUPTED`・成果物 0・予約/lease 0 を確認した。終了中は data-root flock を実 I/O 完了まで保持し別 Container を `StoreLocked` で拒否した。許可済み停止は grant 1・子の終了・素材 0 で CANCELLED、停止後清掃失敗は `FAILED/CLEANUP_UNVERIFIED` のまま予約・隔離を保持し、解除後の retry と次ジョブ成功を確認した。AC01 の SIGKILL 境界と AD04 の launch 追跡も維持した。 |
| AE02 | `runtime.status()` の一時例外と `QUARANTINED` 観測で GPU gate を閉じた場合も GPU scope を記録し、次の健康な `IDLE`/`RESIDENT_IDLE` 観測では GPU 対象の未確認ジョブと未確認遷移だけを pending として判断するようにした。対象 GPU fence の清掃確認と SQLite `release_slot` コミットは引き続き必須で、未確認の GPU fence では隔離と slot を保持し、SQLite 競合では解放を再試行する。一方で無関係な upload、CPU/remote fence の清掃保留は GPU 回復を待たせない。状態照会を 1 回失敗させて無関係 upload を保留したまま、次の健康な観測で次 GPU ジョブが成功することを確認した。対象 GPU fence の清掃失敗中は健康な `IDLE` 観測でも隔離・空き slot のまま次ジョブが `QUEUED`、清掃成功後も SQLite writer 競合中は保持し、競合解消後に解放して次ジョブが `SUCCEEDED` になることを確認した。AD02 を含む既存 GPU 回帰も維持した。 |

[AE01–AE02 の新規回帰](../../tests/integration/test_recheck14_regressions.py)

## 修正前の再現と対照条件

監査済み `6234e40`（監査資料 HEAD `9aae441`）で、修正前に対象診断を実行して旧挙動を確認した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-6234e40/test_diagnostics.py
REST CANCELLING and native stop observed before fsync release; grant sent afterwards
one failed status read; three healthy IDLE observations; empty gpu:0 unused until upload cleanup
2 passed, 1 warning in 0.32s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。修正後の実行は 2 failed で、AE01 は旧「停止観測後に grant が 1 回送られる」assert が grant 0 で失敗し、AE02 は旧「健康な観測後も GPU ジョブが QUEUED のまま」assert がジョブ完了と Runtime 状態遷移により失敗した。

## 追加調査

停止意図確定から supervisor 回収、対象子プロセス開始、lease・予約・staging 清掃、ジョブ終端、所有権引き渡しまでの境界と、GPU 状態照会失敗からの回復、対象 GPU fence の回収確認、SQLite 解放コミット、無関係な upload/CPU fence の非干渉を確認した。停止中清掃失敗時の未取得タスク例外と launch_failed 清掃失敗のエラー種別も同経路で修正し、新規回帰に含めた。公開契約、設定、マイグレーションの差分は 0 件。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 995 passed、4 skipped、322.80 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件（testclient と session rotation cookie）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s tests/integration/test_recheck14_regressions.py` | 10 passed、5.40 秒。AE01–AE02 と境界回帰。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 110 passed、85.00 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、先行回帰、実 stdio、wheel を含む。 |
| 新規 AE 回帰 10 件の 3 回再実行 | 各回 10 passed（5.44 秒、5.43 秒、5.48 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.24 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed、1.29 秒。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.77 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-ae` | OK。`creation_studio-0.1.0-py3-none-any.whl` を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check` | OK。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。ソフトウェアゲートの合格は実機受入 A16 の合格を意味しない。
