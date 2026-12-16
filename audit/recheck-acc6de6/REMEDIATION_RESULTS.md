# AA01・AA02 の修正と試験結果

検証対象は `ddfcf787cae6fe62e8a1f5d90398945edaaf170a`。基点 `38450cd` と監査資料コミット `dd8953b` を含む `fix/recheck-acc6de6` に統合した。既存の未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256 が一致した。

| 所見 | 実装と回帰で確認したこと |
|---|---|
| AA01 | Native 出力ディレクトリを削除できるまで追跡と容量予約を保持する。停止確認と配置結果を保持して、清掃だけを再試行できる。独立プロセスで清掃時だけ実 FD を枯渇させ、プロトコル拒否、回収マーカーの部分削除、配置成功後、起動失敗後の四つの条件を検証した。同じ Core で出力領域と予約を回収し、配置済みの正常なフレームは再配置せずに確定した。 |
| AA02 | Native 一時領域の準備、フレーム用の mkdir・open、書込み、配置に `ENOSPC` と `EDQUOT` を注入した。正規 REST ジョブで全 10 条件が `FAILED/DISK_FULL`、公開成果物 0、残留ファイル 0、予約 0 に収束した。 |

[AA01・AA02 の回帰試験](../../tests/integration/test_recheck10_regressions.py) · [旧挙動の監査診断](reproduce.py)

## 通常試験

Python 3.12.16、Node v22.14.0、セットアップ済みの Linux x86_64 環境で一時ストアと実 native 子プロセスを使用した。HTTP は ASGI またはループバックで実行した。実サービス、実 GPU、公開 bind、モデル重みへの接触は 0 件。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 941 passed、4 skipped、299.28 秒。4 件は opt-in のブラウザー試験として別途実行し、すべて通過。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.18 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.64 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 56 passed、43.33 秒。原子的な衝突拒否、バッチのロールバック、FD 上限、readiness、実 stdio、wheel、AA01・AA02 の 14 件を含む。 |
| `uv build --offline --wheel` と展開済み wheel の一時ディレクトリ実行 | OK。別々の親への native フレーム 2 件の配置、予約精算、清掃を確認。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 38450cd..HEAD` | OK。公開契約、設定、マイグレーションの差分は 0 件。 |

追加確認では、`pread` 中のダウンロード取消から遅延回収まで flock を保持し、既定の取消猶予を超えて SQLite writer を 10.6 秒保持したケースも解放後に `CANCELLED`、素材 0、CPU スロット解放に収束した。

## 実機受入 A16

実 GPU/NVML/systemd と実 Stable Audio を使う A16 は未実施。物理ディスクの ENOSPC、電断、実資格情報、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS も未実施。
