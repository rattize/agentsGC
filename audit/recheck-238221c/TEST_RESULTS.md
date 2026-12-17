# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。対象実装 `238221c`、記録 HEAD `ccda70f`。一時ストアと隔離プロセス、ASGI・ループバックを使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1001 passed、4 skipped、321.31 秒。スキップは opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 116 passed、85.65 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck15_regressions.py` を 3 回 | 各 6 passed（1.68、1.64、1.64 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.14 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.40 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 488d71d..ccda70f` | OK。公開契約、設定、マイグレーション差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py` | 3 passed、1.04 秒。現行版の不具合を観測する診断。 |

```text
same-fence duplicate rejected but erased REST stop; original child started
queued job's cancel waited on SQLite and held the unrelated native grant
second fence's synchronous ledger-lock wait delayed a ready callback 0.351s
```

AG01・AG02 は実プロセス、REST と実 SQLite を用いた。AG03 の走査遅延は注入。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS、A16 は未実施。

旧診断は未変更。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
