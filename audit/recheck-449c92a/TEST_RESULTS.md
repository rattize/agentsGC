# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。対象実装 `449c92a`、記録 HEAD `bb6a84b`。隔離した一時ストア、実子プロセス、ASGI・ループバックを使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1025 passed、1 failed、4 skipped、325.74 秒。スキップは opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17,18}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 141 passed、88.52 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck18_regressions.py` を 3 回 | 各 4 passed（0.50、0.51、0.49 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.15 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.46 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 74c027c..bb6a84b` | OK。公開契約、設定、マイグレーションに差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q 'tests/integration/test_recheck13_regressions.py::test_ad04_native_launch_io_off_loop_keeps_rest_and_other_slot_progress[lease]'` を 5 回 | 各 1 passed（0.20、0.20、0.21、0.21、0.21 秒）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-449c92a/test_diagnostics.py` | 3 passed、0.62 秒。AJ01 の現行挙動、非同期停止との対照、QA01 のタイミングを観測。 |

```text
direct cleanup waited for monitor I/O; after 200 ms, stop pipe still open and child alive
async stop signalled and reaped child before monitor I/O completed
REST SUCCEEDED preceded tracked cleanup; fence was clean after dispatcher drain
```

監視走査は制御バリアで止め、実子の生存と終了を pidfd で確認した。旧版 `git archive 74c027c` の一時ツリーで `audit/recheck-08889d8/test_diagnostics.py -k ai02` を再実行し、旧版の早期清算を比較した（1 passed、1 deselected、0.46 秒）。

標準 pytest の失敗箇所は上記 AD04 `[lease]` の 594 行目。`SUCCEEDED` と成果物を確認済みの時点で、`assert not core.store_io.has_inflight(fence)` が失敗した。QA01 診断では清掃バリアでこの順序を再現し、終了後の清算を確認した。標準全件の再実行は行っていない。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、重み、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS、物理ストレージ速度と A16 は未検証。旧診断は変更なし。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
