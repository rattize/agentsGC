# 210ad7f 独立再監査の試験結果

実行 HEAD は 82184b0。Linux x86_64 のローカル環境で、セットアップ済み Python 3.12・Node・ブラウザーを使用。データストアは一時ディレクトリ、HTTP は ASGITransport または loopback、認証は fixture。実サービス、実 GPU、モデル重み、公開 bind は使っていない。

| コマンド | 結果 |
|---|---|
| .venv/bin/python contracts/validate.py | OK |
| .venv/bin/python -m pytest -q | 864 passed、4 skipped、236.74 秒。4 件は opt-in browser。 |
| (cd mcp && .venv/bin/python -m pytest -q) | 123 passed。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK。54 passed。Vite のサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、58.51 秒。Chromium/Firefox × 1280×900/480×800。 |
| .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py | 19 passed、19.73 秒。U01–U06 の統合 11、実 stdio 6、wheel 2。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK |
| git diff --check 111d8e3..82184b0 | OK |
| PYTHONPATH=. .venv/bin/python audit/recheck-210ad7f/reproduce.py | 以下の残件を再現。exit 0 は監査観測の再現を示す。 |

## 追加診断の観測

```text
cancelled upload: old thread created an object directory after hand-off
spawn_worker aggregate: cap=64, filesystem=96, ledger=64
spawn_worker descendant: 48 B after wait(), reservation release and staging cleanup
SQLite busy at GPU recovery: runtime IDLE, slot still occupied after 3 retries
terminal timeout write: 20 ms callback delayed to 0.437s
concurrent degraded diagnostic: published bound=3, diagnostic bound=20, qualified=True
progress after writer wait: 2 ordinary writes after release in 0.001s
```

作業開始時から存在した未追跡の audit/recheck-2bac20c/verify.py は保存した。前回の診断は旧欠陥を肯定する設計のため、この再監査の合否には使っていない。U01 の import 診断では別 Container の実 flock を使い、次の起動時回復に入る前に変更を測定した。V04 は NVML や systemd なしの模擬 IDLE と実 SQLite writer で測定。V07 は時計を進める順序を固定し、DB 確定の間隔は別の実時計で測定した。

未実施の運用ゲートは A16 の物理 GPU/NVML/systemd、実 Stable Audio と資格情報、物理 ENOSPC・電断、GitHub Actions、製品別 MCP、実 SSH/TLS。
