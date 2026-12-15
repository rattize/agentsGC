# acc6de6 独立実行結果

実行 HEAD 38450cd。セットアップ済みの Linux 環境で一時ストアと実 native 子プロセスを使用。試験 HTTP は ASGI またはループバック。実サービス、実 GPU、モデル重み、公開 bind は使用していない。

| コマンド | 観測 |
|---|---|
| .venv/bin/python contracts/validate.py | OK。 |
| UV_OFFLINE=1 .venv/bin/python -m pytest -q | 927 passed、4 skipped、291.45 秒。skip は opt-in browser。Starlette の非推奨警告2件。 |
| tests/integration/test_recheck{6,7,8,9}_regressions.py、tests/e2e/test_mcp_stdio.py、tests/core/test_wheel_packaging.py を指定した pytest -q | 41 passed、38.66 秒。 |
| tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health | 別実行で 1 passed、0.43 秒。 |
| (cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q) | 123 passed、5.42 秒。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、58.70 秒。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK。 |
| git diff --check 269ae24..38450cd | OK。 |
| PYTHONPATH=. .venv/bin/python -u audit/recheck-acc6de6/reproduce.py | 反証2件を再現。 |

```text
native output open ENOSPC: REST FAILED/ARTIFACT_INVALID; reservation reclaimed
one transient cleanup EMFILE: retry freed quota but left uncounted native payload
restart reclaimed the completed native lease and residual payload
```

同じ診断を git archive で一時ディレクトリに展開した基点 518ec59 でも実行し、両方の残件が修正前から存在することを確認した。uv build --offline --wheel で作成した wheel を展開し、空の作業ディレクトリから別々の親への2フレーム配置、予約精算と清掃も独立確認した。追加確認では pread 中にダウンロードを取り消してから遅延回収が終わるまで flock が保持され、既定の取消猶予では SQLite writer を約10.6秒保持した後に CANCELLED、素材0、CPUスロット解放に収束した。

実 GPU/NVML/systemd、実 Stable Audio、実資格情報、物理 ENOSPC・電断、製品別 MCP、GitHub Actions、実 SSH/TLS は未実施。
