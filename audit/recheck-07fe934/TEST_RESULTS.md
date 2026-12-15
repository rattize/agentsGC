# 独立再実行

実行 HEAD 9e7ed6d。Python 3.12、セットアップ済みの依存とブラウザーを使用。データは一時ストアと fixture。外部サービス、公開 bind、実 GPU、モデル重みは使用していない。

| コマンド | 結果 |
|---|---|
| .venv/bin/python contracts/validate.py | OK。 |
| .venv/bin/python -m pytest -q | 915 passed、4 skipped、291.67 秒。skip は opt-in browser。Starlette の非推奨警告 2 件。 |
| .venv/bin/python -m pytest -q tests/integration/test_recheck7_regressions.py tests/integration/test_recheck6_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py | 29 passed、36.74 秒。 |
| (cd mcp && .venv/bin/python -m pytest -q) | 123 passed、5.46 秒。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK、54 passed。チャンクサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、57.97 秒。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK。 |
| git diff --check ca8205e..9e7ed6d | OK。 |
| PYTHONPATH=. .venv/bin/python -u audit/recheck-07fe934/reproduce.py | 反証2件と、実 pread 中の取消の正常回復を確認。 |

```text
native batch: second frame rejected; first frame left outside staging after cleanup
overlapping recovery: second failed job remains in cpu:1 after three ticks
PASS: cancelled download held during pread; handoff followed late reclaim
```

uv build --offline --wheel で作成した wheel を一時ディレクトリに展開し、空の作業ディレクトリで起動した。小さな native フレームをサブディレクトリへ配置でき、予約と一時領域が回収された。X03 のテストを既定の取消猶予で再実行し、SQLite writer を約 10.6 秒保持した。解放後は CANCELLED、素材 0、CPU スロット解放を確認した。A16、実 Stable Audio と資格情報、物理 ENOSPC・電断、製品別 MCP、GitHub Actions、実 SSH/TLS は未実施。
