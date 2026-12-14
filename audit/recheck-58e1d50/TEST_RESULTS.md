# 再監査の実行結果

対象 `58e1d50`。Linux、Python 3.12.16、uv 0.13.9、Node 22.14.0、npm 10.9.2、Playwright 1.66.0、Ruff 0.17.5。依存と browser は既設のものを使用。実サーバーの試験は一時 root と loopback、追加診断は一時 DB、fake unit、MockTransport を使用。容量・データベースの診断は少量データと対象テストプロセスの範囲。production の設定・コード・データを変更していない。

| 実行コマンド | 結果 |
|---|---|
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python contracts/validate.py` | OK。OpenAPI、共有 schema、遷移、MCP mapping、stub。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q` | **583 passed、4 skipped、2 warnings**、69.48秒。skip は全部 browser opt-in。実プロセス二重起動、SIGKILL 再開、wheel の生成・展開・job、offline pipeline、Stable Audio の HTTP fixture、MCP stdio E2E、OpenAPI matrix を含む。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 CREATION_BROWSER_TESTS=1 uv run --locked --no-sync pytest tests/e2e/test_browser_smoke.py -q` | **4 passed、1 warning**、59.90秒。Chromium/Firefox × 1280×900 と 480×800。画像、WAV/OGG、GLB orbit、voxel、ジョブ進捗と取消。 |
| `(cd mcp && UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q)` | **123 passed**、5.21秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | TypeScript と Vite build 成功。**13ファイル、54 passed**。大きな JS チャンクのビルド警告あり。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | 成功。 |
| `uvx --offline ruff check --statistics studio mcp/src mcp/tests tests contracts` | 非ゼロ、**237指摘**。前回記録の223件から増加。B008は101件で同数、blind except は45→49件。ad hoc lint で CI の実行項目外。 |
| `git diff --check ad61598..58e1d50` | `docs/agents/remediation-w2-runtime.md:26` の行末空白1件。 |
| `git diff --quiet ad61598..58e1d50 -- contracts audit` | 0。修正コミット間で shared 契約と過去の監査資料に差分なし。 |
| `uvx --offline ruff check audit/recheck-58e1d50/verify.py` | 成功。 |

## 独立診断

```bash
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. \
  .venv/bin/python -u audit/recheck-58e1d50/verify.py
```

診断は観測を出力して終了する。既知欠陥が存在する場合にも正常終了するため、修正後の acceptance test は期待値を別途 assert する。

```text
managed lifecycle fixture: unit active=False catalog=unhealthy submit=503 starts=0
after fixture health recovery: backend=ok catalog=unhealthy submit=503 public max=30.0 adapter max/default=3.0/10
rejected binding: degraded=True fake stop calls=1
post-admission fixture low VRAM and new compute: worker starts=1
unknown pre-stop cgroup with surviving compute: finish returned success; state=BLOCKED_EXTERNAL
1s job, SQLite write lock held 1.25s after publication starts: SUCCEEDED, asset_count=1
two concurrent writes after checking the same quota: 2 saved, usage=158, limit=157
valid bytes with preview-only adapter output: SUCCEEDED, artifact_ids=[], Job contract valid=False
1x1 RGB PNG with an empty image stream: import=201
```

実 Core の HTTP テストでは新規一時 SQLite、browser は現行の loopback ASGI、追加 GPU 関連診断は全て fake。only fixture の区間においても、FakeAdapter 単体の契約と、Core・Runtime・Stable Audio HTTP を組み合わせた結果を区別した。製品 CLI への接続、GitHub Actions 実行、TLS/SSH 構成、実 GPU、systemd の実プロセス、既存サービス、A16、任意動画の実運用は今回未実施。
