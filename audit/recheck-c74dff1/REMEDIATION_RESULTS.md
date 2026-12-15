# c74dff1 の修正・統合試験結果

修正の検証対象は `8a3903f23663e99095a864ccd32a03beda78116c`。修正前の仕様統合は `c74dff1`、作業開始時の HEAD は監査資料を追加した `162776b`。修正は `fix/recheck-c74dff1` ブランチで統合した。公開契約、設定、マイグレーションの差分は 0 件。既存の未追跡 `audit/recheck-2bac20c/verify.py` は保全した。

## 所見と回帰

| 所見 | 修正と確認した条件 |
|---|---|
| W01 | フレーム読み取りの実スレッドを join してから出力を移動または清掃し、予約を精算する。mkdir と fsync を止め、通常終了・取消・shutdown で実 flock と予約が維持され、後継が開いた後は旧出力が残らないことを確認した。 |
| W02 | 専用の Linux child subreaper が、worker の終了または Core の制御 pipe の EOF で子孫を回収する。全子孫を reap した時点で lease を更新し、監督プロセスの flock 解放で後継が終了を確認する。実 Core の SIGKILL、別セッションに移った子孫、同居する別プロセスの生存を確認した。回収証拠がない lease では後継の起動を拒否し、staging と証拠を保持する。 |
| W03 | SQLite の BUSY/LOCKED で終端意図を保持し、同じフェンスの書込みを再試行する。通常の 5 秒の待ち上限を超えて、期限意図、TIMEOUT の終端、先に受理した取消の終端をそれぞれ競合させた。競合解消後に素材 0、`cpu:0` 解放、次の CPU ジョブ成功を確認した。 |
| W04 | ディレクトリを no-follow の descriptor で開いて清掃する。symlink、ディレクトリへの symlink、hardlink、書込み不可のディレクトリを含む staging で、リンク先の mode と内容が保持されることを確認した。 |
| W05 | worker leader の終了と子孫回収は監督プロセスが処理し、Core は stdio を並行して読む。stdout と stderr を継承する子孫がいても、両方の出力、leader の終了コード、子孫回収、予約精算を確認した。 |
| W06 | import ごとに StoreIO のキーを分け、対応する実 I/O の終了後に一時ファイルを回収する。A の I/O を止めた状態で、B の 201 後に B の一時ファイルが消え、同じ容量で C も 201 になることを確認した。 |
| W07 | REST 受付の SQLite 処理を StoreIO で追跡して別スレッドで行う。writer 保持中の並行 GET、解放後の 202 と冪等再送、リクエスト取消後のストア引き渡しと再起動後の再送を確認した。 |

[W01–W07 回帰試験](../../tests/integration/test_recheck6_regressions.py)は正規 ASGI アプリ、実子プロセス、実 SQLite と一時ストアを使用する。旧挙動を再現する [reproduce.py](reproduce.py) は監査資料として保存した。

## 統合ゲート

Linux x86_64、Python 3.12.16、Node v22.14.0。依存はセットアップ済みの環境を使用した。ローカル HTTP はループバックに限定した。外部サービス、公開 bind、実 GPU、モデル重みは使用していない。

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK。OpenAPI、共通スキーマと例、遷移、MCP 対応、Python stub。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | 908 passed、4 skipped、288.49 秒。4 件は opt-in のブラウザー試験として別途実行し、すべて通過。Starlette の非推奨警告 2 件。 |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | 123 passed、5.36 秒。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | 型検査とビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | 4 passed、57.84 秒。Chromium と Firefox の各 1280×900、480×800。 |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/integration/test_recheck6_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py` | 22 passed、30.15 秒。W01–W07 の 13 件、実 stdio と wheel の 9 件。 |
| `uv build --offline --wheel` と展開済み wheel の一時ディレクトリ実行 | OK。wheel 内の監督プロセスを起動し、native フレームの配置、予約精算、清掃を確認した。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit`、`git diff --check c74dff1..HEAD` | OK。 |

A16 の実 GPU/NVML/systemd と実 Stable Audio、物理 ENOSPC・電断、実 SSH/TLS、製品別 MCP クライアント、GitHub Actions は未実施。
