# 8a3903f 独立再監査の試験結果

実行 HEAD 3b01b29、Linux x86_64、Python 3.12.16、Node v22.14.0。事前セットアップ済み環境と一時ストアのみ使用。試験用 HTTP は ASGI またはループバック。実サービス、実 GPU、モデル重み、公開 bind への接触なし。

| コマンド | 結果 |
|---|---|
| .venv/bin/python contracts/validate.py | OK。 |
| .venv/bin/python -m pytest -q | 908 passed、4 skipped、285.79 秒。skip は opt-in browser。Starlette の非推奨警告 2 件。 |
| (cd mcp && .venv/bin/python -m pytest -q) | 123 passed、5.27 秒。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、57.35 秒。 |
| .venv/bin/python -m pytest -q tests/integration/test_recheck6_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py | 22 passed、31.95 秒。W01–W07 13、実 stdio と wheel 9。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK。 |
| git diff --check 162776b..3b01b29 | OK。 |
| PYTHONPATH=. .venv/bin/python -u audit/recheck-8a3903f/reproduce.py | exit 0。下記の反証 3 件を再現。 |

```text
framed native output followed a staging directory link; sibling file survives cleanup
cancelled DELETE: old GC unlinked a tombstoned file after successor acquired flock
clean Runtime stop plus SQLite-only delay: cancellation became FAILED/CLEANUP_UNVERIFIED
```

X01 は Core がフレームを読んで実ファイルを配置したことを、X02 は後継 Container の実 flock と物理ファイルで確認した。X03 は停止に成功する模擬 Runtime と実 SQLite を組み合わせ、短縮した猶予で切り分けた後、既定の 10 秒の取消猶予・5 秒の writer 待ちでも再現した。

A16、実 GPU/NVML/systemd、実 Stable Audio・資格情報、物理 ENOSPC/電断、製品別 MCP、GitHub Actions、実 SSH/TLS は未実施。
