# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。対象実装 `f4d5063`、記録 HEAD `d610da3`。一時ストアと隔離プロセス、ASGI またはループバックを使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 975 passed、4 skipped、313.88 秒。スキップは下記の opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck12_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 90 passed、75.38 秒。AC01–AC05 と先行回帰、実 stdio、wheel。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.15 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.30 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check e45fb5f..d610da3` | OK。公開契約、設定、マイグレーション差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f4d5063/test_diagnostics.py` | 4 passed、2.52 秒。下記の不具合を観測する診断。 |

```text
startup unlink failed; 79 B moved to quarantine; upload 503 until manual cleanup
runtime IDLE, own staging clean; unrelated upload retry held gpu:0 until unlink succeeded
120 successful uploads; zero pending; 120 retained keys in each cleanup map
native launch permission directory fsync delayed a ready callback by 0.351s
```

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未検証。修正担当が報告した競合 11 件の 3 回再実行は、合同ゲート内の実行とは別の反復試験としては再実行していない。

未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。前回の監査診断に差分はない。
