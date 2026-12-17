# AF01–AF02 の修正と統合試験

検証対象は `238221ccc4a403d7dece22227a198e5c9e20fc76`（`fix/recheck-ddfcf78`）。監査済み実装 `5830f27` と監査資料 `488d71d` を基に、公開契約、認可、並行数、受入条件は変更せず、AF01–AF02 と native 起動・容量予約の境界を追加調査して回帰を追加した。既存の監査資料と未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` は保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AF01 | REST の取消確定（`JobRepository.request_cancel`）と同一 fence の grant 判定を ObjectStore の順序境界で直列化した。取消側は DB トランザクションで `CANCELLING` を確定し、同じ境界内で永続化済みの停止意図を登録してから応答する。grant 側は追跡付きワーカーで同じ境界と停止意図ロックを取り、停止意図が先なら `L` を書かずに false を返す。停止が先なら supervisor は EOF で終了し、実子を起動せず、lease・予約・staging を清掃する。grant が先なら従来どおり実子を開始し、取消時は既存の停止・回収・回収証跡確認を通る。停止意図は検証済み終端・実行タスク終了・native 清掃で破棄し、長期間の保持を防いだ。REST が `CANCELLING` を返した後に Dispatcher の取消処理を保留したまま実 I/O を再開し、grant 0・実子開始 0・隔離ストア残留 0・最終 `CANCELLED`/素材 0 を確認した。grant 先行の対照で実子開始後に取消し、子の終了・素材 0・CANCELLED・残留 0 を確認した。予約走査中の取消、終了、期限切れと AC01 の SIGKILL 回復も維持した。 |
| AF02 | native の容量予約（`_open_native`）を `spawn` の同期呼び出しから起動タスク内の追跡付きワーカーへ移し、予約から lease 作成・許可・grant までの間に停止意図が入った場合、遅れた予約を `_close_native` で清算して supervisor・grant・実子を残さないようにした。対象 staging の `_tree_bytes` 走査は台帳ロックの外でワーカー実行するため、走査を止めている間も同時 REST GET と別 CPU スロットのジョブが完了する。走査後の容量計算と予約追加は従来どおり台帳ロック下で原子的に行い、複数予約の合計が上限に収まり、超過予約は `DISK_FULL` で拒否されることを確認した。予約走査中の取消・終了では実 I/O 完了まで data-root flock を保持し、終了後は予約・native・staging が 0 で後継 Core がジョブを `INTERRUPTED/RESTARTED` にできることを確認した。 |

[AF01–AF02 の新規回帰](../../tests/integration/test_recheck15_regressions.py)

## 修正前の再現と対照条件

監査済み `5830f27`（監査資料 HEAD `488d71d`）で、修正前に対象診断を実行して旧挙動を確認した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-5830f27/test_diagnostics.py
REST cancellation committed first; late grant and real child start while CANCELLING
native reservation's staging scan ran on event loop; callback delayed 0.350s
2 passed, 1 warning in 0.75s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。修正後の実行は 2 failed で、AF01 は旧「grant と実子開始」を待つ assert が grant 0・開始 0 のため時間切れ、AF02 は旧「走査はイベントループスレッド」assert がワーカースレッド実行で失敗した。

## 追加調査

REST 取消確定から Dispatcher の処理開始までの遅延、予約走査から lease 作成・許可・grant までの停止、容量予約の複数同時実行と上限超過、予約走査中の終了と flock 保持を確認した。AF02 の境界確認で、単に走査をワーカー化するだけでは台帳ロック保持中に別レーンの staging 書込み・予約が待つことが分かったため、対象 staging の基準走査を台帳ロック外へ出し、容量計算と予約確定はロック下で原子的に保つよう修正した。公開契約、設定、マイグレーションの差分は 0 件。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1001 passed、4 skipped、319.23 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件（testclient と session rotation cookie）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s tests/integration/test_recheck15_regressions.py` | 6 passed、1.69 秒。AF01–AF02 と境界回帰。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 116 passed、85.49 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、AF01–AF02、先行回帰、実 stdio、wheel を含む。 |
| 新規 AF 回帰 6 件の 3 回再実行 | 各回 6 passed（1.68 秒、1.65 秒、1.63 秒）。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.16 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed、1.31 秒。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、58.05 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-af` | OK。`creation_studio-0.1.0-py3-none-any.whl` を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check` | OK。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。ソフトウェアゲートの合格は実機受入 A16 の合格を意味しない。
