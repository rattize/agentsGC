# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。対象実装 `08889d8`、記録 HEAD `37026f6`。一時ストア、隔離プロセス、ASGI・ループバックを使用した。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1022 passed、4 skipped、327.23 秒。スキップは opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16,17}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 137 passed、86.96 秒。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck17_regressions.py` を 3 回 | 各 11 passed（3.91、3.94、3.91 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.14 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.77 秒。Chromium・Firefox × 1280×900・480×800。 |
| `uv build --offline --wheel --out-dir <一時ディレクトリ>` | OK。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 261711f..37026f6` | OK。公開契約、設定、マイグレーションに差分なし。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-08889d8/test_diagnostics.py` | 2 passed、0.33 秒。監査対象版の挙動を観測する診断。 |

```text
100 B cap: private input copy hidden after native switch; staging contains 120 B
direct cleanup released staging/reservation during scan; tracked I/O still prevented handoff
```

`git archive 8458bfa` を一時ディレクトリに展開し、同じ診断に `-k ai01` を付けて実行して旧版でも容量超過を確認した（1 passed、1 deselected、0.42 秒）。AI01 は実ファイルの論理サイズの計測。AI02 は実子と監視バリアを使用した。通常の Dispatcher 経由の clean/shutdown は回帰で通過している。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、重み、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS、物理ストレージ速度と A16 は未検証。前回診断は変更なし。未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
