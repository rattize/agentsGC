# 2bac20c 監査試験結果

## 環境

Linux x86_64、Python 3.12.16、pytest 8.4.2、httpx 0.29.0、Uvicorn 0.56.0、Playwright 1.66.0、Node 22.14.0、npm 10.9.2。事前セットアップ済みの venv、node_modules、Chromium/Firefox を使用。データは一時 SQLite と一時ディレクトリ、サーバーは loopback の自動割当ポート、認証は fixture のみ。外部への接続を遮断する A17 子プロセスの試験を実行した。マシン全体の network namespace 分離はこの環境で `unshare -n` が許可されなかった。

被監査 HEAD は `e5e0b10`、コードは `2bac20c`。`4656e7c..e5e0b10` と `bfabccd..e5e0b10` の両方で `contracts/` は差分なし。既設サービスの起動・停止、モデル取得、外部公開を行っていない。

## 独立再実行

カレントディレクトリはリポジトリルート。標準スイートの再実行では 1 件失敗を記録した。単独で通過したことは、全体実行が通過したことを意味しない。

| コマンド | 観測 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共有型・例、状態遷移、MCP 対応、Python stub。 |
| `.venv/bin/python -m pytest -q` | 830 passed、1 failed、4 skipped、234.04 秒。4 skip は opt-in ブラウザー。先行実行はターン中断で集計取得前に終了。 |
| `.venv/bin/python -m pytest -q tests/core/test_deadlines.py::test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout` | 単独再実行 1 passed、5.47 秒。 |
| `.venv/bin/python -m pytest -q tests/integration/test_recheck3_regressions.py tests/integration/test_process_lifecycle.py::test_graceful_shutdown_hands_off_without_a_stale_writer` | 22 passed、62.88 秒。 |
| `(cd mcp && .venv/bin/python -m pytest -q)` | 123 passed、5.26 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド成功、54 passed。Vite は 500 kB 超チャンクの警告を出した。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | Chromium と Firefox の 1280×900、480×800、4 passed、58.08 秒。 |
| `.venv/bin/python -m pytest -q tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 実 stdio 4、wheel 2、計 6 passed、8.95 秒。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | OK。 |
| `git diff --check bfabccd..e5e0b10` | OK。 |
| `PYTHONPATH=. .venv/bin/python audit/recheck-2bac20c/reproduce.py` | 下記の欠陥を検出して exit 0。欠陥を再現する診断。合格を判定する修正回帰は所見の期待値を用いる。 |

標準スイートで失敗したのは `tests/core/test_deadlines.py::test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout`。失敗位置は成功 CAS ではなく `Dispatcher._schedule_lane → jobs.claim → BEGIN IMMEDIATE`。`sqlite3.OperationalError: database is locked` が出た。レーンの claim と公開の両方が競合し得る試験配置で、単独試験の成功だけでは閉鎖できない。[U06](FINDINGS.md#u06--medium--sqlite-の-writer-待ちが-api-と共用のイベントループを止める)

標準スイートに含まれる実プロセス試験は、認証付きの job 受付、空のモデルディレクトリでの生成、実 `SIGKILL` からの queued/active/success の回復、別プロセスの二重起動拒否、graceful hand-off の既存バリアを実行した。最後のケースは診断用 shutdown seam で lifespan を終了し、最終 SQL `COMMIT` の内部を止める今回の診断とは異なる位置を試す。

## 診断出力

```text
commit after final ownership check: second owner held flock; POST_PROCESSING->SUCCEEDED; {'count': 2}
collection past shutdown grace: second owner held flock; staging files 2->0, directory exists=False
SQLite writer contention: 20 ms event-loop callback ran after 0.431s
native fixture child output: cap=64, usage=101, reserved=0; FAILED/DISK_FULL, assets=0
loopback HTTP body chunks: window=0.12s, elapsed=0.285s, paths=['/health'], result=MODEL_UNAVAILABLE
readiness 35 ms: health GET times [0.0002, 0.0357]
failed catalogue: REST max/default 3/3 -> 20/10, 4s status 422 -> 503
two CPU jobs, fixed tick: same fence accepts two ordinary updates; revision +2
```

作業開始時からあった未追跡の `verify.py` はそのまま保全した。そのスクリプトの一括実行は、5 秒の tick 設定で 4 秒だけ commit を待つ最初の barrier で停止した。今回の同梱診断では submit 後に Dispatcher を wake する。既存の `audit/recheck-0d9a9ea/verify.py` は旧欠陥に対する assert を含むため、現コードの合否判定には使っていない。

## ブラウザーと実 stdio の同一素材照合

前回のキャプチャ手順を現行コードで再実行し、出力先だけ変更した。画像は実 stdio のエージェント主体が送信、Firefox の voxel は Web が送信。operator が同じ job/asset ID を開き、MCP の `get_asset`／`export_asset` と REST の metadata、バイト数、SHA-256 が一致し、実画面に表示された。model/backend 一覧と GPU の手動更新も実ページで確認した。

```sh
PYTHONPATH=. .venv/bin/python - <<'PY'
from pathlib import Path
import runpy
capture = runpy.run_path("audit/recheck-0d9a9ea/capture_web.py")["main"]
capture.__globals__["__file__"] = str(Path("audit/recheck-2bac20c/capture_web.py").resolve())
capture()
PY
```

[Chromium の PNG](screenshots/chromium-mock-image-1280x900.png) · [Firefox の voxel](screenshots/firefox-mock-voxel-480x800.png)

## 未実施

A16 の実 GPU/NVML/systemd、既設 Stable Audio、実資格情報、物理 ENOSPC／電断、バックアップからの実データ復元、GitHub Actions、OpenCode/Codex/Claude Code の製品別接続、実 SSH/TLS。運用先と専用 unit の利用は今回の fixture 監査に含めていない。任意の動画生成は現行の mock registry に存在せず、ブラウザーの動画要素はソース確認のみ。
