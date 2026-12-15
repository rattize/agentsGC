# 2f601bc 再監査の実行記録

Linux 7.0.0-48-generic、Python 3.12.16、uv 0.13.9、Node 22.14.0、npm 10.9.2、Playwright 1.66.0。既設の固定依存とブラウザーを使用。標準試験は model-free。ブラウザーは fixture が起動した loopback、追加診断は in-process の API、temporary SQLite、fake unit と HTTP MockTransport。GPU、systemd、既設 Stable Audio、外部サービスは実行・操作していない。

| 実行したコマンド | 結果 |
|---|---|
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python contracts/validate.py` | OK。OpenAPI、共有 schema、遷移、MCP mapping、stub。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q` | **689 passed、4 skipped、2 warnings**、117.29秒。skip は opt-in ブラウザー4件。実子プロセス復旧、wheel 作成・展開後の migration/生成/stdin digest、実 MCP stdio を含む。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 CREATION_BROWSER_TESTS=1 uv run --locked --no-sync pytest tests/e2e/test_browser_smoke.py -q` | **4 passed、1 warning**、59.39秒。Chromium/Firefox、1280×900 と480×800。 |
| `(cd mcp && UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q)` | **123 passed**、5.18秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型・build 成功、**13ファイル、54 passed**。JS chunk サイズの警告。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q tests/integration/test_recheck_regressions.py tests/core/test_storage_capacity.py tests/core/test_wheel_packaging.py` | **41 passed、1 warning**、35.48秒。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | clean。 |
| `uvx --offline ruff check --statistics studio mcp/src mcp/tests tests contracts` | 非ゼロ、249指摘。前回の237件から増加。独立の lint 計測で CI 項目外。 |
| `git diff --check eac5a97..2f601bc` / `git diff --quiet eac5a97..2f601bc -- audit contracts` | 空白エラーなし。従前の監査記録と共有契約の差分なし。 |
| `uvx --offline ruff check audit/recheck-2f601bc/verify.py` | clean。 |

警告は Starlette TestClient の httpx と per-request cookie の非推奨。製品固有の MCP 接続、GitHub Actions、実 GPU/A16、実 Stable Audio の資格確認、実 SSH/TLS/private ネットワークは未検証。

## 追加診断の再現

```bash
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. \
  .venv/bin/python -u audit/recheck-2f601bc/verify.py
```

```text
cold listener initially unavailable: state=FAILED code=UPSTREAM_ERROR starts=1 first-probe refusals=1 generate calls=0
duration after first successful generation: REST before/after=30.0/30.0, adapter=3.0, duration 4 accepted as SUCCEEDED, upstream duration=3.0, REST after backend GET=3.0
non-loopback binding rejected by runtime: degraded=True health calls=2, authenticated=True, catalog=ready
device mismatch: observer=GPU-observed-fixture, binding=GPU-bound-fixture, starts=1
earlier attribution then failed pre-stop read: finish succeeded, state=BLOCKED_EXTERNAL
one missing sample just after admission: FAILED/INTERNAL, worker starts=0, load/run=0/0
1s job with 5.4s writer contention: FAILED/INTERNAL, public assets=0
quota scan across rename: 2 saved, usage=158, cap=157, reserved=0
PNG with missing palette / invalid deflate: 201/500
```

診断は観測を報告するため、終了コード0は欠陥の解消を意味しない。初期版の診断では mock 専用の submit helper を音声に流用したため中断した。通常の REST body を組み立てて再実行した。容量診断の初回は rename が予備走査に掛かり、正式な予約走査で上限が守られた。最終版は予備確認と正式予約の走査を区別して、問題の順序を同期した。

KI-5 は `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -` から `tests.core.test_storage_capacity.test_collect_and_upload_share_the_reservation(Path(directory))` を独立した `TemporaryDirectory` 20個で直接実行し、20/20。これとは別の rename 競合は上記で再現した。
