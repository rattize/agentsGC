# Y01–Y02 の修正と統合試験

検証対象は `518ec599dd766775a3ba01ea8bfc11af770f95f9`。基点 `9e7ed6d`（実装 `07fe934`）と監査資料コミット `3bf73bd` を含む `fix/recheck-07fe934` に統合した。既存の未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256 が一致した。

| 所見 | 実装と回帰で確認したこと |
|---|---|
| Y01 | 全フレームの配置と最終検証まで、配置先ディレクトリの FD と各フレームの inode を保持する。2 件目での親入替え、配置途中の I/O エラー、既存名との衝突、および別の親に 2 件目を配置する間の先行親の入替えで、先行出力も回収した。同名の別 inode と既存ファイルの内容・権限を保持し、予約と一時出力を精算した。 |
| Y02 | Runtime の回収確認開始時に処理対象を確定し、スロットの解放がコミットされたジョブだけを追跡から外す。回収確認、スロット解放、回復監査ログの各バリアで追加されたジョブは追跡に残り、次の回収確認と実 SQLite の競合解消後にスロットが解放された。 |

[新規回帰試験](../../tests/integration/test_recheck8_regressions.py)は一時ストア、実 native プロセス、実 SQLite を使用した。[旧挙動の監査診断](reproduce.py)は再現資料として保存した。

## 統合ゲート

事前セットアップ済みの Linux x86_64、Python 3.12.16、Node v22.14.0 を使用した。試験用 HTTP は ASGI またはループバックで実行し、外部サービス、公開 bind、モデル重み、実 GPU への接触は 0 件。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 923 passed、4 skipped、287.72 秒。4 件は opt-in のブラウザー試験として別途実行し、すべて通過。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.35 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査とビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、57.46 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck6_regressions.py tests/integration/test_recheck7_regressions.py tests/integration/test_recheck8_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 37 passed、37.43 秒。W01–W07 13 件、X01–X03 7 件、Y01–Y02 8 件、実 stdio と wheel 9 件。 |
| `uv build --offline --wheel` と展開済み wheel の一時ディレクトリ実行 | OK。別々の親への native フレーム 2 件の配置、予約精算、清掃を確認。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 9e7ed6d..HEAD` | OK。公開契約、設定、マイグレーションの差分は 0 件。 |

X02 の追加試験では、`pread` を止めてダウンロードを取消し、遅延回収後の flock 引き渡しを確認した。X03 は既定の取消猶予 10 秒で SQLite writer を 10.6 秒保持し、解放後の `CANCELLED`、素材 0、CPU スロット解放を確認した。

A16 の実 GPU/NVML/systemd と実 Stable Audio、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。
