# 518ec59 独立試験結果

実行 HEAD 5e1ab47、Linux x86_64、Python 3.12.16、Node v22.14.0。試験用 HTTP は ASGI とループバック。一時ストアとセットアップ済み環境を使用。

| コマンド | 結果 |
|---|---|
| .venv/bin/python contracts/validate.py | OK。 |
| UV_OFFLINE=1 .venv/bin/python -m pytest -q | 922 passed、1 failed、4 skipped、285.27 秒。4 件は opt-in browser。 |
| (cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q) | 123 passed、5.39 秒。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、58.06 秒。 |
| tests/integration/test_recheck6_regressions.py、test_recheck7_regressions.py、test_recheck8_regressions.py、tests/e2e/test_mcp_stdio.py、tests/core/test_wheel_packaging.py を指定した pytest -q | 37 passed、37.28 秒。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK。 |
| git diff --check 9e7ed6d..5e1ab47 | OK。 |
| PYTHONPATH=. .venv/bin/python -u audit/recheck-518ec59/reproduce.py | 追加診断2件を再現。 |

```text
destination replacement during commit: concurrent entry was overwritten; wait returned 0
eight valid frames under a common nested parent: ARTIFACT_INVALID at NOFILE=1024
```

標準スイートの失敗は tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health。/health 1 回と FAILED/MODEL_UNAVAILABLE は成立。submit から終端までは 1.066 秒で、テストの 0.3 秒上限だけが失敗した。同じケースの単独再実行は 3 回とも通過。テストコードをメモリ上で計測用に調整し、初回 tick 後に submit する順序を作ると、/health 1 回、load 0.036 秒、submit から終端 0.932 秒だった。計測開始点は load ではなく submit で、最大1秒の通常 tick 待ちが含まれる。この診断でリポジトリの既存試験は編集していない。

展開済み wheel を空の作業ディレクトリから実行し、別々の親への2フレーム配置と回収を確認した。X02 の pread 中の取消・遅延回収・flock 引き渡しも再確認した。X03 は既定の取消猶予で SQLite writer を約10.6秒保持し、解放後の CANCELLED、素材0、CPUスロット解放を確認した。

Z02 は git archive で 07fe934 を一時ディレクトリへ展開した状態でも比較した。展開先を cwd と PYTHONPATH に指定し、同じ診断を --expect-nested-success 付きで実行した。共通親への8フレーム全件が同じ NOFILE 上限で成功した。

uv build --offline --wheel で作成した wheel を展開し、空の作業ディレクトリから別々の親への2フレーム配置、予約精算、staging 回収を確認した。X02 は pread 中にダウンロードを止め、取消後の遅延回収を待って引き渡すことを追加確認した。X03 の再試験では既定の取消猶予を使い、約10.6秒の SQLite writer 保持後に CANCELLED、素材0、CPU スロット解放を確認した。

A16、実 Stable Audio と実資格情報、物理 ENOSPC・電断、製品別 MCP、GitHub Actions、実 SSH/TLS は未検証。
