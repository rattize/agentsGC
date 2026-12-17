# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。対象実装 `8458bfa`、記録 HEAD `cf06d62`。一時ストア、隔離プロセス、ASGI・ループバックを使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1011 passed、4 skipped、321.45 秒。スキップは opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 126 passed、86.90 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck16_regressions.py` を 3 回 | 各 10 passed（1.31、1.29、1.28 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.14 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.77 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check b2af882..cf06d62` | OK。公開契約、設定、マイグレーションに差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-8458bfa/test_diagnostics.py` | 2 passed、0.79 秒。現行不具合を観測する診断。 |

```text
100 B cap: reported 100 B, 80 B on disk and 60 B reserved
running native worker's monitor delayed another ready callback by 0.350s
```

`git archive 238221c` を一時ディレクトリに展開して同じ診断を実行し、同じ結果を再現した（2 passed、0.98 秒）。AH01 の観測は論理ファイルサイズと未消化の予約の比較。AH02 の遅延は制御注入で、物理ストレージ速度は測っていない。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS、A16 は未検証。前回診断は変更なし。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
