# Z01–Z03 の修正と統合試験

検証対象は `acc6de644eec016fe5cdff5066f03f0d015469ba`。基点 `5e1ab47` と監査資料コミット `269ae24` を含む `fix/recheck-518ec59` に統合した。既存の未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256 が一致した。

| 所見 | 実装と回帰で確認したこと |
|---|---|
| Z01 | Linux の `renameat2(RENAME_NOREPLACE)` で、宛先の空き確認と配置を一つの操作にした。2 件目の配置直前に作った同名ファイルの inode・内容・権限が保たれ、先行フレームと native 一時出力が回収された。X01 と Y01 の障害注入をこの操作に接続し、従来の期待値を検証した。 |
| Z02 | no-follow の巡回で途中の FD を閉じ、共通する親の FD を再利用する。バッチ確定まで宛先の FD と出力 inode を保持し、各親の経路を再検証する。独立プロセスの `NOFILE=1024` で、140 階層の共通親と別々の親への 8 件の配置が成功した。実際の `EMFILE` は `INTERNAL` に分類し、先行フレームと予約を回収した。 |
| Z03 | readiness の時間条件を `adapter.load` に適用した。ロード前に 0.32 秒待つ条件を設け、ロード時間の 0.03 秒以上 0.3 秒未満、`/health` 1 回、`FAILED/MODEL_UNAVAILABLE` の既存の期待値を確認した。 |

[Z01・Z02 の回帰試験](../../tests/integration/test_recheck9_regressions.py) · [Z03 の readiness 試験](../../tests/integration/test_recheck4_regressions.py) · [旧挙動の監査診断](reproduce.py)

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。事前セットアップ済み環境と一時ストアを使用し、HTTP は ASGI またはループバックで実行した。実サービス、公開 bind、モデル重み、実 GPU への接触は 0 件。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 927 passed、4 skipped、285.66 秒。4 件は opt-in のブラウザー試験として別途実行し、すべて通過。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.38 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.15 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 42 passed、40.20 秒。W01–W07 13 件、X01–X03 7 件、Y01–Y02 8 件、Z01–Z03 5 件、実 stdio と wheel 9 件。 |
| `uv build --offline --wheel` と展開済み wheel の一時ディレクトリ実行 | OK。別々の親への native フレーム 2 件の配置、予約精算、清掃を確認。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 5e1ab47..HEAD` | OK。公開契約、設定、マイグレーションの差分は 0 件。 |

X02 の `pread` 中の取消と遅延回収後の flock 引き渡しを追加確認した。X03 は既定の取消猶予で SQLite writer を 10.6 秒保持し、解放後の `CANCELLED`、素材 0、CPU スロット解放を確認した。

A16 の実 GPU/NVML/systemd と実 Stable Audio、物理 ENOSPC・電断、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS は未実施。
