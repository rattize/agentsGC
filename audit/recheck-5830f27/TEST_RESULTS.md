# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。実装 `5830f27`、記録 HEAD `f12bc5d`。隔離した一時ストア、ASGI・ループバック、シミュレーション用 Runtime を使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 995 passed、4 skipped、319.19 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 110 passed、80.01 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck14_regressions.py` を 3 回 | 各 10 passed（5.49、5.44、5.43 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.14 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.54 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 9aae441..f12bc5d` | OK。公開契約、設定、マイグレーション差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-5830f27/test_diagnostics.py` | 2 passed、1.77 秒。監査対象版の不具合を観測する診断。 |

```text
REST cancellation committed first; late grant and real child start while CANCELLING
native reservation's staging scan ran on event loop; callback delayed 0.350s
```

`git archive 6234e40` を展開した一時ツリーに同じ診断をコピーし、同じ観測を再現した（2 passed、1.99 秒）。AF01 は実 supervisor・実子と REST・SQLite を使用。予約走査の 350 ms は制御した遅延。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。旧診断に差分はない。
