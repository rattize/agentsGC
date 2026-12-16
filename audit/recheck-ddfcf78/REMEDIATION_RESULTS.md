# AB01・AB02 の修正と統合試験

検証対象は `f624871ee9f69a59fc89c158cd7a612d297de68c`。`ddfcf78` から別ブランチ `fix/recheck-ddfcf78` を作成し、既存の試験記録と監査資料を含む `7ac527a` まで取り込んだ。Storage と Core は既存の fence 清掃境界を使って並行作業した。既存の未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 は作業前後で一致した。

| 所見 | 実装と回帰で確認したこと |
|---|---|
| AB01 | 回収証跡を確認した lease を、ストアロックの保持中に同じ親ディレクトリ内で廃棄状態へ原子的に改名する。親を fsync してから再帰削除し、起動時も同じ経路を使う。回収確認直後、改名後、最終 rmdir 前で実 Core を SIGKILL して再開した。後継 Core が native 清掃中、さらに別の Core が staging 清掃中に終了しても、最終起動で清掃を完了し、ジョブが `INTERRUPTED/RESTARTED`、素材 0、CPU スロット解放に収束した。通常の lease の証跡欠落または証跡のロック保持時は起動を拒否した。 |
| AB02 | 失敗した清掃を fence ごとに保持し、通常 tick が StoreIO 管理の処理として再試行する。初期清掃が 3 回以上失敗し、再試行中の実 I/O を止めても、並行 GET と tick が進み、清掃試行の重複はなかった。停止証跡を確認できない間は予約とスロットを保持し、回収完了後の実 SQLite writer 競合ではスロットの解放を再試行した。失敗ジョブは `FAILED/CLEANUP_UNVERIFIED`、素材 0 のまま、次のジョブが成功した。 |

[AB01 の実プロセス回帰](../../tests/integration/test_recheck11_storage.py) · [AB02 の実 SQLite 回帰](../../tests/integration/test_recheck11_core.py)

旧版は `git archive ddfcf78` の使い捨てツリーで [監査診断](reproduce.py) をそのまま実行した。AB01 は部分削除後の起動拒否 `CLEANUP_UNVERIFIED`（10.01 秒）、AB02 は清掃失敗 3 回後に通常 tick 3 回で再試行 0、予約 536870912 B と `cpu:0` の保持を再現した。

## 通常試験

Linux x86_64、Python 3.12.16、Node v22.14.0。セットアップ済み依存、一時ストア、隔離プロセスを使用した。HTTP は ASGI またはループバックで実行し、実 GPU、既存サービス、モデル重み、公開 bind への接触は 0 件。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 949 passed、4 skipped、308.78 秒。4 件は opt-in ブラウザー。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.40 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、59.30 秒。標準 pytest の opt-in 4 件を Chromium と Firefox の各 1280×900、480×800 で実行。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 64 passed、55.91 秒。AB01・AB02 の 8 件、AA01・AA02、原子的配置、FD 上限、容量精算、ロック引き渡し、readiness、実 stdio、wheel。 |
| `uv build --offline --wheel` と展開済み wheel の一時ディレクトリ実行 | OK。別々の親への native フレーム 2 件の配置、予約精算、清掃を確認。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check ddfcf78..HEAD` | OK。公開契約、設定、マイグレーションの差分は 0 件。 |

## 実機受入 A16

実 GPU/NVML/systemd と実 Stable Audio を使う A16 は未実施。物理ディスクの ENOSPC、電断、実資格情報、製品別 MCP クライアント、GitHub Actions、実 SSH/TLS も未実施。
