# 独立試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。検証対象 `ddfcf78`、文書 HEAD `5a5c7c4`。既存依存を使用し、一時ストア、ASGI、ループバック、実 stdio で実行した。外部サービス、実 GPU、実資格情報、モデル重み、公開 bind は使用していない。

| コマンド | 独立再実行結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、状態遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q --junitxml=/tmp/creation-ddfcf78-pytest.xml` | 941 passed、4 skipped、295.67 秒。4 件は opt-in ブラウザーで下記のとおり別実行。Starlette の非推奨警告 2 件。最初の標準 pytest は SIGTERM による終了コード 143 で中断し、全件を再実行した。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.22 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.69 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 56 passed、46.46 秒。AA01 4 件、AA02 10 件、既存回帰、実 stdio、wheel。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` および `git diff --check dd8953b..5a5c7c4` | OK。 |

## 追加診断

```console
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-ddfcf78/reproduce.py
native worker reaped, marker removed, lease directory still exists
fresh Core refused store: CLEANUP_UNVERIFIED after 10.00s
$ PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-ddfcf78/reproduce.py retry
job settlement failed code=INTERNAL
3 failed cleanup attempts; no retry across 3 ticks; reservation=536870912 B; occupied=['cpu:0']
explicit cleanup released the reservation and let the next tick free the slot
```

- AB01 は実 subprocess と実再帰削除で、最終 rmdir 直前に隔離した Core を SIGKILL した。`git archive acc6de6` を展開した一時ツリーで同じ AB01 診断を実行し、`CLEANUP_UNVERIFIED`（10.01 秒）を再現した。
- AB02 は実 REST、SQLite、native subprocess を使い、清掃の EMFILE を限定的に注入した。REST 終端は `FAILED/CLEANUP_UNVERIFIED`、公開素材は 0。ログの `INTERNAL` は実行タスクの最後の清掃失敗。同じ Core で明示的に清掃すると容量予約が消え、次の tick でスロットも解放された。
- AA02 は errno 注入の検証。物理 ENOSPC・電断復旧は未検証。
- A16 の実 GPU/NVML/systemd、実 Stable Audio と資格情報、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。
- 既存の未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`。
