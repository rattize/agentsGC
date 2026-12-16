# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。実装 `f624871`、文書 HEAD `e19051c`。既存依存、一時ストア、ASGI またはループバック、隔離プロセスを使用。外部サービス、実 GPU、実資格情報、モデル重み、公開 bind は使用していない。

| 実行コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 949 passed、4 skipped、304.85 秒。スキップは opt-in ブラウザー。Starlette 非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.16 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed。Vite チャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.50 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 64 passed、55.87 秒。AB01・AB02 の 8 件、先行回帰、実 stdio、wheel。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 7ac527a..e19051c` | OK。 |

## 追加診断

```console
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py
active lease created; supervisor spawn has not run
successor refused store: CLEANUP_UNVERIFIED after 10.00s
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py cpu
GPU degraded: native cleanup complete, reservation=0 B, retained=['cpu:0']
subsequent CPU job succeeded using the remaining slot
after second cleanup: retained=['cpu:0', 'cpu:1'], following CPU job=QUEUED
```

- AC01 は本来の subprocess 作成関数の入口で Core を SIGKILL し、supervisor を一度も起動しない。一時環境に `git archive ddfcf78` を展開し、同じ診断で起動拒否を再現した（10.01 秒）。
- AC02 は一時 GPU ロックの実 `flock` 競合、実 SQLite・REST・native worker を使用。清掃の EMFILE は例外注入。両失敗ジョブの公開素材 0、清掃後の残留 0 と予約 0 B を確認した。
- wheel の独立再実行は合同ゲートに含まれる標準パッケージ試験。報告にある展開後の追加 native 照合は今回は再実行していない。
- A16 の実 GPU/NVML/systemd、実 Stable Audio と実資格情報、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未検証。
- 既存の監査診断 `audit/recheck-ddfcf78/reproduce.py` は編集していない。既存の未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256 が一致した。
