# X01–X03 の修正と統合試験

修正の検証対象は `07fe93434355f34adbfb34e0e99ac7cae5d372dc`。基点は `3b01b29`（実装 `8a3903f`）で、その直後の監査資料コミット `ca8205e` を含む作業ツリーから `fix/recheck-8a3903f` に統合した。既存の未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256 が一致した。

| 所見 | 実装と回帰の確認内容 |
|---|---|
| X01 | Native フレームを no-follow で開いたディレクトリ FD に配置する。既存のディレクトリ symlink と rename 直前の入替えの両方で `ARTIFACT_INVALID`。リンク先のファイル・mode、退避した親の中身、予約・一時出力の回収を確認した。 |
| X02 | HTTP DELETE とダウンロード終了時の回収を StoreIO で追跡する。tombstone または最後の読取り終了後で物理削除を止め、リクエスト取消後も旧 Core が実 flock を保持し、回収後に後継が取得できることを確認した。引き渡し済みの旧読取り FD は回収を実行せず、後継の起動時に tombstone とファイルを照合して回収した。 |
| X03 | ワーカーの実行終了を待つ猶予と、停止確認後の SQLite 終端書込みを分離した。通常取消で実 writer が SQLite の既定待ち上限まで保持されても、解放後に `CANCELLED`、素材 0、CPU スロット解放に収束した。Runtime 実行が実際に猶予を超えたケースでは `FAILED/CLEANUP_UNVERIFIED` とスロット保持を確認した。先行取消と期限が競合する既存回帰も統合ゲートに含めた。 |

[X01–X03 の回帰試験](../../tests/integration/test_recheck7_regressions.py)は一時ディレクトリ、実 SQLite、ASGI、実 native プロセスで実行した。[監査診断](reproduce.py)は旧挙動の再現資料として保存した。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。セットアップ済みの依存と一時ストアを使用し、HTTP の接続先はループバックに限定した。外部サービス、モデル重み、公開 bind、実 GPU への接触は 0 件。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 915 passed、4 skipped、291.48 秒。4 件は opt-in のブラウザー試験として別途実行し、すべて通過。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.20 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.68 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck6_regressions.py tests/integration/test_recheck7_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 29 passed、36.70 秒。W01–W07 の 13 件、X01–X03 の 7 件、実 stdio と wheel の 9 件。 |
| `uv build --offline --wheel`、展開済み wheel から native worker を起動 | OK。サブディレクトリへのフレーム配置、予約精算、一時出力と staging の清掃。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 3b01b29..HEAD` | OK。公開契約、設定、マイグレーションに差分 0 件。 |

追加の ASGI 試験では、ダウンロードの実 `pread` を止めた状態で DELETE とダウンロード取消を行い、read と遅延回収が両方終了してから後継 Core が flock を取得できることを確認した。既定の取消猶予 10 秒でも、停止確認後に実 SQLite writer を 10.6 秒保持し、解放後の `CANCELLED`、素材 0、CPU スロット解放を確認した。

A16 の実 GPU/NVML/systemd と実 Stable Audio、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。
