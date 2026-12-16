# AD01–AD04 の修正と統合試験

検証対象は `6234e40042bf8c464e0c0a5b6e346182164d1786`（`fix/recheck-ddfcf78`）。監査済み実装 `f4d5063` と監査資料 `4e3d062` を基に、公開契約、認可、並行数、受入条件は変更せず、AD01–AD04 と同一経路の境界を追加調査して回帰を追加した。既存の監査資料と未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` は保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AD02 | 未確認ジョブの fence/lane 対応を GPU からも保持し、GPU の slot 解放を対象 GPU fence の清掃確認と SQLite 解放コミットに結び付けた。GPU 起因の隔離では、無関係な pending upload・CPU/remote fence の清掃保留・別 fence の native 予約を GPU 解放/隔離解除の条件にしない。一方、対象 GPU fence の清掃が未確認な間と SQLite 書き込み競合中は隔離と slot を保持する。GPU 故障と CPU fence 清掃失敗を同時に残した状態で、別 upload と CPU 保留中のまま次 GPU ジョブが成功し、CPU slot は自 fence 回復後に解放されることを確認した。対象 GPU fence 未確認で次 GPU が `QUEUED` のまま隔離維持、SQLite writer 競合中の保持と競合解消後の解放、GPU 隔離の既存回帰を確認した。 |
| AD01 | 起動時の `cleanup_incoming` は unlink に失敗した通常ファイルを失敗一覧に保持し、汎用孤児スキャンから `incoming` を除外して隔離領域へ移さない。`Container.start` は引き継いだパスをパス単位の操作キーと callback で StoreIO の pending cleanup に登録し、通常 tick がワーカーで再試行する。起動で unlink が失敗し続ける間も、隔離されず残留と容量が保持され、公開済み素材取得・pending 中の再送冪等性・同時 upload・他隔離素材の非干渉を確認した。障害解除後の同一 Core で残留・容量が解消し次の upload が成功した。連続失敗と SQLite writer 競合中の清掃再試行も確認した。 |
| AD03 | StoreIO の清掃結果/世代は実際の `cleanup_fence` 待機者がある間だけ保持し、待機終了時に期限付きで破棄する。待機者が同じ操作の清掃結果を共有して二重削除を起こさず、失敗 callback の再試行対象と pending cleanup は成功まで維持されることを確認した。120 件の正常 upload 完了後は pending 0・inflight 0・一時ファイル 0 に加え `_cleanup_generation`、`_last_cleanup_result`、待機者・callback の履歴も 0 になり、同一キーの 2 待機者で callback 1 回、失敗 2 回後の成功で履歴が残らないことを確認した。 |
| AD04 | ObjectStore に Core の StoreIO tracker を接続し、native supervisor の lease 作成・許可記録・エラー清掃をループ外の追跡 I/O として実行する。許可記録の永続化（fsync）完了後に grant バイトを送る順序を維持した。lease の `.active` 作成と `.permitted` fsync をそれぞれ実 I/O 中に止めてもイベントループと別 REST 取得が進み、別 CPU slot のジョブが成功し、launch I/O が追跡されていることを確認した。fsync 中に終了処理を開始しても、実 I/O 完了まで data-root flock を保持し別 Container の取得を `StoreLocked` で拒否することを確認した。許可記録→grant の順序、AC01 の SIGKILL 境界、AB01 回復も維持した。 |

[AD01–AD04 の新規回帰](../../tests/integration/test_recheck13_regressions.py)

## 修正前の再現と対照条件

監査済み `f4d5063`（監査資料 HEAD `4e3d062`）で、修正前に対象診断を実行して現行挙動を確認した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f4d5063/test_diagnostics.py
startup unlink failed; 79 B moved to quarantine; upload 503 until manual cleanup
runtime IDLE, own staging clean; unrelated upload retry held gpu:0 until unlink succeeded
120 successful uploads; zero pending; 120 retained keys in each cleanup map
native launch permission directory fsync delayed a ready callback by 0.351s
4 passed, 1 warning in 2.47s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。修正後の実行は 4 failed で、AD01 は起動後 `pending_cleanup` が残る旧「空」assert、AD02 は `gpu:0` が解放される旧「占有」assert、AD03 は履歴件数 0 の旧「120 件保持」assert、AD04 は旧診断自身が fsync をイベントループスレッドと assert したためワーカースレッド実行で失敗した。

## 追加調査

起動時の upload 回収、GPU と非 GPU fence の回収順序、完了済み清掃履歴の寿命、native lease 作成・許可の実行スレッドと終了時フックを対象実装と新規回帰で確認した。今回の経路で AD01–AD04 以外に関連する製品不具合を追加で再現したものはない。公開契約、設定、マイグレーションの差分は 0 件。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 985 passed、4 skipped、319.52 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件（testclient と session rotation cookie）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s tests/integration/test_recheck13_regressions.py` | 10 passed、2.20 秒。AD01–AD04 と境界回帰。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck12_regressions.py tests/integration/test_recheck13_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 100 passed、79.48 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、先行回帰、実 stdio、wheel を含む。 |
| 新規 AD 回帰 10 件の 3 回再実行 | 各回 10 passed（2.17 秒、2.18 秒、2.24 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.18 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed、1.28 秒。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.05 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-ad` | OK。`creation_studio-0.1.0-py3-none-any.whl` を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check` | OK。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。ソフトウェアゲートの合格は実機受入 A16 の合格を意味しない。
