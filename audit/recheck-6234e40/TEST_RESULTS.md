# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。実装 `6234e40`、記録 HEAD `8996951`。隔離した一時ストア、ASGI・ループバック、シミュレーション用 Runtime を使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 985 passed、4 skipped、320.68 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 100 passed、76.50 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck13_regressions.py` を 3 回 | 各 10 passed（2.18、2.28、2.26 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.16 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.16 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 4e3d062..8996951` | OK。公開契約、設定、マイグレーション差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-6234e40/test_diagnostics.py` | 2 passed、0.33 秒。現行版の不具合を観測する診断。 |

```text
REST CANCELLING and native stop observed before fsync release; grant sent afterwards
one failed status read; three healthy IDLE observations; empty gpu:0 unused until upload cleanup
```

AE01 はスレッドバリアと実 supervisor で grant 送信を測定。AE02 の status 例外と upload unlink エラーは制御した注入で、fake Runtime の健康状態、実 SQLite スロット、REST ジョブを確認した。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。前回の監査診断に変更はない。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
