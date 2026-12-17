# AG01–AG03 の修正と統合試験

検証対象は `8458bfaac638d65d403480981282f67e8443bac0`（`fix/recheck-ddfcf78`）。監査済み実装 `238221c` と監査資料を基に、公開契約、認可、並行数、受容条件は変更せず、AG01–AG03 と同一範囲の境界を追加調査して回帰を追加した。既存の監査資料・旧診断は変更せず、未追跡 `audit/recheck-2bac20c/verify.py` の SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24` を保全した。

| 作業 | 実装と回帰で確認したこと |
|---|---|
| AG01 起動の所有権と取消 | `_StoreStagingGate.spawn` は同一 fence の進行中 launch または実行中 native 予約がある場合、タスクを作る前に重複を `INTERNAL` で拒否する。拒否された試行は停止意図を触らず、`_launch` の終端にある無条件の停止意図消去を撤去した。停止意図は `_native_launches`/`_native_active` が残る間は `clear_native_stop_intent` が保持し、検証済み staging 清掃または終端処理の後だけ解除する。容量予約中・許可同期中の重複拒否で REST 取消の停止意図が残り、grant 0・実子開始 0・最終 CANCELLED/素材 0・予約/lease/staging 0・slot 復帰を確認した。grant 済みで実子開始後の重複拒否では、元の実行・停止・子の reaper・清掃・終端・次ジョブ handoff が維持され、停止意図も終端で解除された。CLEANUP_UNVERIFIED 後に清掃を再試行して復旧する経路でも、保持した停止意図が検証済み清掃後に解除されるよう `Dispatcher._cleanup_fence` で清算し、回帰を追加した。 |
| AG02 取消と grant の範囲 | ストア全体の `native_cancel_order` 依存を廃止し、fence ごとの順序ロック `native_fence_cancel_order` で grant と取消を直列化した。`JobRepository.request_cancel` は読み取り接続で対象 fence を解決してから、RUNNING/CANCELLING のときだけその fence の順序ロックを SQLite writer 待ちより前に取得し、状態更新・COMMIT・停止意図登録まで保持する。QUEUED・終端の取消は fence ロックを取得せず待機するため、別 fence の native grant を止めない。実 SQLite `BEGIN IMMEDIATE` 保持中に QUEUED 取消を待たせても別 fence の `.permitted` から grant・実子開始まで進むこと、同一 fence では取消が SQLite 待ち中も grant を抑止すること、DB_BUSY 後に fence ロックが残らず再試行できること（QUEUED と実行中）を確認した。 |
| AG03 イベントループと台帳の待ち | native の起動制御・停止制御・実行状態を容量台帳ロック `_lock` から分離した専用 `_native_control_lock` で管理し、`_native_stop_requested`・停止意図・grant がファイル走査のロック待ちに同期しないようにした。台帳の容量計算・空き容量確認・`capacity_used` は `_lock` を保持して走査せず、台帳変更ごとに更新する `_ledger_version` を前後で検証し、競合時はワーカー内で再走査する。`_extend`・`_open_native` の予約確定は短いロック下で原子的に保ち、上限超過は従来どおり `DISK_FULL` になる。`usage()` を遅延させた native 起動中に event loop のコールバック、並行 REST GET、別 CPU スロットの mock ジョブ完了が進むことと、台帳ロック待ちの native 予約がイベントループを止めずに REST 取消でき、実 I/O 完了まで予約・所有権を保持して清掃後に予約 0・slot 復帰すること、終了時は実 I/O が終わるまで data-root lock を保持し後継 Core が `INTERRUPTED/RESTARTED` で起動できることを確認した。 |

[AG01–AG03 の新規回帰](../../tests/integration/test_recheck16_regressions.py)

## 修正前の再現と修正後の旧診断

監査済み `238221c` で旧診断を実行し、監査記録どおり 3 件の旧挙動を観測した。旧挙動を assert する診断ファイルは編集せず資料として保持した。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py
same-fence duplicate rejected but erased REST stop; original child started
queued job's cancel waited on SQLite and held the unrelated native grant
second fence's synchronous ledger-lock wait delayed a ready callback 0.351s
3 passed, 1 warning in 1.04s
```

修正後も同じ旧診断は資料として残し、旧欠陥を assert するため期待どおり不合格になる（合格条件は新規回帰で判定する）。

```console
$ UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py
3 failed, 1 warning in 2.75s
```

- AG01 は旧「重複拒否後に停止意図が消える」assert が、停止意図を保持する修正後の状態で失敗した。
- AG02 は旧「グローバル順序ロックを取得した」ことを待つ診断のイベントが、per-fence 化で `native_cancel_order` を呼ばなくなったため時間切れになった（新回帰で別 fence の grant 独立・同一 fence の順序・DB_BUSY 再試行を確認）。
- AG03 は旧「0.30 秒以上のコールバック遅延」assert が、実測 0.00023 秒の遅延に対して失敗した。

## 追加調査

AG02 の回帰で、同一 fence の取消が SQLite writer 待ちの間はその fence の grant を抑止しつつ、QUEUED/終端の取消は fence ロックを取得しない必要があることを確認し、読み取り接続で fence を解決してから per-fence ロックを取る順序にした。AG01 の追加確認で、清掃未確認のまま隔離されたジョブが後から清掃成功しても停止意図が残る経路を再現し、検証済み清掃完了時に所有状態を確認して解除する回帰を追加した。AG03 の追加確認で、容量計算を `_extend` と `_open_native` の外へ出してもロックを走査中に保持すると別レーンの staging 書込みがロック待ちになるため、台帳バージョン検証付きの楽観的走査にし、容量上限・同時予約の原子性・既存 S05 の rename/scan 回帰を維持した。公開契約、設定、マイグレーションの変更はない。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。一時ストア、隔離プロセス、ASGI/ループバック、標準の fake/mock Runtime のみを使用した。実 GPU/NVML/systemd、実 Stable Audio、実資格情報、モデル重み、外部サービス、公衆向け待受への接触はない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 1011 passed、4 skipped、2 warnings、330.81 秒。スキップは opt-in ブラウザー 4 件。Starlette 非推奨警告 2 件（testclient と session rotation cookie）。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck4_regressions.py::test_real_loopback_persistent_refusal_sends_one_health tests/integration/test_recheck{6,7,8,9,10}_regressions.py tests/integration/test_recheck11_{core,storage}.py tests/integration/test_recheck{12,13,14,15,16}_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 126 passed、1 warning、87.79 秒。AA01/AA02、AB01/AB02、AC01–AC05、AD01–AD04、AE01–AE02、AF01–AF02、AG01–AG03、先行回帰、実 stdio、wheel を含む。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck16_regressions.py` を 3 回 | 各回 10 passed、1 warning、各 1.30 秒。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.14 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査・本番ビルド OK、54 passed（1.29 秒）。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、1 warning、61.09 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `uv build --offline --wheel --out-dir /tmp/opencode/wheels-ag` | OK。`creation_studio-0.1.0-py3-none-any.whl`（212766 bytes）を生成。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check 238221c..HEAD` | OK。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-238221c/test_diagnostics.py` | 3 failed、1 warning、2.75 秒。旧欠陥を assert する診断のため期待どおり不合格。 |

## 未検証範囲

A16 の実 GPU/NVML/systemd と実 Stable Audio、実資格情報、モデル重み、物理ディスクの ENOSPC・電断、製品別 MCP クライアント（OpenCode/Codex/Claude Code）、GitHub Actions、実 SSH/TLS は未実施。AG03 の遅延は注入した境界遅延であり物理ストレージ速度は測っていない。ソフトウェアゲートの合格は実機受容 A16 の合格を意味しない。
