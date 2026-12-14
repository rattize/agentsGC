# 再監査の判定表

`58e1d50` を前回監査 `ad61598` と、仕様 `4656e7c` と idle 明確化 `08ef632` に照合した。PASS は下記の監査範囲での確認。PARTIAL は元の再現条件が解消しても近接条件に問題、または一部未検証。FAIL は重要な仕様違反を観測。未実装と未検証を別記。詳しくは [FINDINGS.md](FINDINGS.md)、[TEST_RESULTS.md](TEST_RESULTS.md)。

## 前回の CS-01〜CS-21

| ID | 判定 | 再検証の証拠 |
|---|---|---|
| CS-01 | PASS | `test_process_lifecycle.py` の実サーバー二重起動、同じ root の後発拒否、ジョブと object の維持がパス。 |
| CS-02 | PARTIAL | `test_evidence.py` は NVML 全欠測・compute 欠測を閉じた。停止前の cgroup 帰属欠測 R04 と、再入場 R03 が残る。 |
| CS-03 | PASS | `test_partial_start.py` の失敗後 stop、遅延起動、shutdown、回収不能時隔離がパス。fake unit と制御子プロセスの範囲。 |
| CS-04 | FAIL | `test_binding.py` の2ユニット切替はパス。稼働入口の専用 unit/HTTP のコールドデッドロック R01、不一致時の stop R02。 |
| CS-05 | PARTIAL | `test_deadlines.py` の段階別 barrier・取消順序はパス。実 SQLite lock 待ち後の成功公開 R05。 |
| CS-06 | PARTIAL | `test_media_validation.py` のヘッダのみ PNG、置換後の破損オブジェクト、生成 MIME/metadata がパス。R07/R08 で受理漏れ。 |
| CS-07 | PARTIAL | `test_body_limits.py` で ASGI フレーム上のサイズ制限、upload semaphore、disconnect の処理。総バイト予約は R06。 |
| CS-08 | PARTIAL | dirfd と `O_NOFOLLOW`、pin 済み配信 FD、0400 の入力 private copy を確認。実専用ユーザーからのアクセス制御／同一 UID のワーカーから原本を隔離する運用は未検証。 |
| CS-09 | PARTIAL | `test_snapshot.py` と API 統合で新規受理済みの設定・model 変更を拒否。旧 DB の fingerprint 未作成行に R09。 |
| CS-10 | PASS | 実プロセスで LOADING が REST に見え、再起動で INTERRUPTED。ロード取消と Web の不確定表示にも回帰あり。 |
| CS-11 | PARTIAL | `test_idle.py` で期限越えと key 変更の回収、post-commit confirmation がパス。最新値の admission と回収帰属の R03/R04。 |
| CS-12 | PASS | `test_storage_reclamation.py` と `test_audit_regressions.py` で物理削除、FD を閉じるまでの保留、起動時再試行、quarantine 上限を確認。並列容量の R06 は別途。 |
| CS-13 | FAIL | adapter fixture の cache/CUDA/revision、実 WAV/OGG、POST 一回はパス。Core の公開 availability/schema と実用 cold-start の R01。 |
| CS-14 | PARTIAL | 同梱 8765 Origin、Host 拒否、managed 空リスト拒否、Vite 設定がパス。実 SSH/TLS/private 配信と fixture credential の配布制限は未検証。 |
| CS-15 | PASS | 実 stdio と `mcp/tests/test_tools.py` で oneOf、waveform PNG、512 KiB ちょうどと超過、isError の確認。F821 は解消。 |
| CS-16 | PASS | `test_provenance.py` で入力親、mock 継承、同一 project、削除後の来歴。adapter graph の異常系は R07、ログは CS-20。 |
| CS-17 | PARTIAL | `test_fixture_worker.py` で子プロセスの退出、停止、無関係 PID、追跡を確認。fixture launcher は test scope。実 worker cgroup・ローカルモデルの運用は未検証。 |
| CS-18 | PASS | `test_wheel_packaging.py` が実際に wheel を生成・展開して checkout 外で migrate、mock job、stdin digest を実行。 |
| CS-19 | PARTIAL | Chromium/Firefox × 2 viewport、実子プロセス・実 stdio・matrix はローカルでパス。KI-4/R10 は既知例外で、R01–R08 の複合境界が従来のゲートから漏れる。GitHub 実行は未検証。 |
| CS-20 | PARTIAL | `test_permissions_logging.py` と MCP token mode/owner 検査がパス。 `studio/core/assets.py:792–805` は adapter の未知 `parent_path` を DB 監査ログへそのまま書く。実環境の漏洩は未観測。 |
| CS-21 | PASS | 正規化要求の同値性、interrupted の UPSTREAM_ERROR、GC、curl の判断を本文と変更に反映。shared 契約の差分なし。KI-4 の認可意味論は別の裁定。 |

## A01–A17

| ID | 判定 | 根拠 |
|---|---|---|
| A01 | PARTIAL | 正本検証・OpenAPI status/header matrix は通過。Job schema を破る結果 R07 と明示された例外 R10。 |
| A02 | PASS | REST/GUI/stdios の共有、社内 fixture の権限範囲、ローテーション、同梱ログインの統合テスト。実リモートは別ゲート。 |
| A03 | PASS | 実再送、競合、actor、422、202/Location を標準 suite が確認。 |
| A04 | PASS | 単一 Core の仮想 GPU の排他、独立 CPU 2、公平性に関する既存試験がパス。物理安全性は A07/A16。 |
| A05 | PARTIAL | 実公開 LOADING、RUNNING 取消、CAS 競合はパス。期限と書込待ち R05、回収の帰属 R04 が残る。 |
| A06 | PARTIAL | 実 SIGKILL の INTERRUPTED/RESTARTED、QUEUED 再開、SUCCEEDED 保持はパス。旧 DB の不一致は R09。 |
| A07 | FAIL | 欠測と温度・外部 compute の個別 fixture は改善。起動前に最新の状態を適用しない R03、検証に失敗した binding に stop を送る R02。 |
| A08 | PARTIAL | 部分起動、idle と reuse、fixture worker crash と OOM、停止期限の試験はパス。R03/R04 が回収と再入場に残る。 |
| A09 | FAIL | CAS と GC は改善。R05 と R07 で期限後・契約不適合の公開を再現。 |
| A10 | FAIL | ASGI 上限・ディスク・FD・Range を強化。R06 の並行容量超過と R08 の空画像受理。 |
| A11 | PASS | 4種類の mock、再現バイト、タグと来歴、WAV/OGG のブラウザー読み込み。任意動画は NOT IMPLEMENTED。 |
| A12 | PARTIAL | 静的 disabled、rate/cursor、503 Retry-After は確認。R01 の診断と公開 capability が不一致。 |
| A13 | PASS | Chromium/Firefox の4条件がすべてパス。固定 job/asset ID、画像の decode、WAV/OGG、GLB orbit、voxel の実描画、取消。 |
| A14 | PARTIAL | real stdio、12 tools、構造化エラー、cap の試験はパス。製品固有の OpenCode/Codex/Claude Code 接続は今回未検証。 |
| A15 | PARTIAL | adapter HTTP fixture はパス。Runtime/registry/受付を結合すると R01 で停止。 |
| A16 | NOT VERIFIED | 実 GPU、NVML/systemd、専用 Stable Audio、実 VRAM、熱、外部プロセス同居、実 idle/cgroup 回収を未測定。 |
| A17 | PASS | network 遮断 fixture の正規経路と子プロセス版の model-free tests、Core の推論 import 境界がパス。 |
