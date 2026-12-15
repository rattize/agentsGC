# 0d9a9ea 仕様・受入判定表

基準は `4656e7c`、idle 条件の明確化は `08ef632`、前回の監査は `31b52f7`。PASS は今回確認したソフトウェア受入範囲、PARTIAL は複合要件の一部に欠落または未確認があるもの、FAIL は必須の不変条件への具体的な反証を示す。NOT IMPLEMENTED は機能の欠落、NOT VERIFIED は検証環境または必要な証拠が不足。元の仕様本文は [docs](../../docs)、全コマンドは [TEST_RESULTS.md](TEST_RESULTS.md)、現行の反証は [FINDINGS.md](FINDINGS.md) を参照。

## 前回 S01–S09 の閉鎖判定

| ID | 前回の再現条件 | 要件全体 | 今回の証拠 |
|---|---|---|---|
| S01 | PASS | PARTIAL | `test_recheck2_regressions.py:151–245` の遅延リスナー、恒久拒否、認証拒否、取消が通過。長い応答の準備窓と部分応答消失は T03。 |
| S02 | PASS | PASS | `test_recheck2_regressions.py:249`。一致する非ループバック binding を API 側で拒否。unit 操作と HTTP 0、音声 503、CPU 継続。 |
| S03 | PASS | PASS | 同 `:289,311,323`。global/binding/observer の不一致を副作用なしで拒否。一致時は起動し生成。 |
| S04 | PASS | PASS | 同 `:380`。PID 交代と停止前の帰属不明で `CLEANUP_UNVERIFIED`、隔離、clean restart で回復。 |
| S05 | PASS | PARTIAL | 同 `:456,546`。rename と並行走査、mixed upload/collect の元のケースで容量内。staging への直接書き込みは T02。 |
| S06 | PASS | PARTIAL | 同 `:575` と `test_mcp_stdio.py`。正常完走後は REST/MCP とも最大 3 秒、4 秒は拒否。生成失敗後の更新は T04。 |
| S07 | PASS | PASS | 同 `:633,659`。単発欠測は副作用 0 で再キューして回復、永続欠測は `RESOURCE_WAIT_EXPIRED`。 |
| S08 | PASS | PASS | 同 `:684,712`。1 秒の claim に長い writer lock をかけ `TIMEOUT`、公開 0。先に永続化した取消が優先。 |
| S09 | PASS | PASS | 同 `:804,820,864`。欠損 PLTE・壊れた deflate を 422/`ARTIFACT_INVALID`、有効 indexed/Adam7 を受付。 |

既存 R01–R10 と CS-01〜CS-21 の回帰を標準スイート内で再実行。最新コードで残る同系統の要件は下表に反映した。元の各再現と参照は [R01–R10](../recheck-2f601bc/REQUIREMENTS_MATRIX.md) と [CS-01〜CS-21](../recheck-58e1d50/REQUIREMENTS_MATRIX.md)。

## A01–A17

| ID | 判定 | 証拠と範囲 |
|---|---|---|
| A01 契約 | PASS | `contracts/validate.py` と `test_contracts.py`、`test_http_error_envelope_matrix`。外部 refs、JSON Schema、Job/Asset/Model、status/header と REST/MCP operation を検証。 |
| A02 共有と認可 | PASS | `test_api_flow.py` の auth/project/cookie/rotation、`test_get_session_scope_matrix`、実 stdio とブラウザの共有アセット E2E。 |
| A03 受付 | PASS | 同時再送 1 行、409、422、actor と 202/Location の API 回帰。 |
| A04 排他と優先 | PARTIAL | 仮想 GPU 1 枠、通常時 CPU 2 枠、interactive 公平性を標準スイートで確認。GPU 停止待ち中の CPU 独立性は T05。 |
| A05 取消 | PASS | QUEUED、loading、running、配置、commit の取消バリア、旧 fence の拒否と成功/取消順序を標準スイートで確認。GPU に影響される CPU の応答性は A04/T05。 |
| A06 復旧 | PARTIAL | `test_sigkill_restart_interrupts_running_resumes_queued_and_preserves_succeeded`、他非終端の保存状態 fixture、旧 model の不実行。graceful hand-off 中の書き込みは T01。 |
| A07 物理境界の模擬 | PARTIAL | S02–S04/S07 の gate、欠測、帰属、quarantine、二重 Core 拒否、外部 compute を止めない制御は fixture で確認。停止待ち時の CPU 継続は T05。 |
| A08 Runtime 回復 | PARTIAL | reuse、idle、切替、OOM、部分起動、停止失敗と quarantine の各 fixture が通過。停止待ち中の他レーン進行と準備期限に T03/T05。実 systemd は A16。 |
| A09 素材コミット | PARTIAL | 正常ファイルの digest/参照、故障と取消の公開 0、S08 の writer lock を確認。所有権解放後の旧 commit は T01。 |
| A10 安全な I/O | FAIL | Range 206/416、名前、FD、媒体、サイズ、disk-full エラー、S05/S09 は対象 fixture で通過。生成中の全体容量上限を T02 で反証。 |
| A11 素材互換 | PASS | 4 形式の生成、決定性/SHA、REST+MCP の取得、GLB/voxel と WAV/OGG のブラウザ確認。任意動画は別行。 |
| A12 API 運用 | PARTIAL | cursor、レート、Retry-After、idempotent replay、待機理由、inactive とタグ回帰が通過。動的 schema の失敗後の受付は T04。 |
| A13 GUI | PASS | Chromium・Firefox の 1280×900 と 480×800、実ページの生成、ファイル表示と同一 job の進捗・取消を確認。 |
| A14 MCP | PARTIAL | `test_mcp_stdio.py` で初期化、12 tool、schema、実送信・取得・取消・エラー、PNG と上限。製品別クライアントは未接続。動的 schema の失敗経路は T04。 |
| A15 音声 HTTP | PARTIAL | `test_stable_audio_http.py`、`test_stable_audio_readiness.py`、S01/S06 統合 fixture。load、POST 一回、poll、cancel、unload、metadata/WAV、失敗経路。準備期限/部分応答と観測値の公開は T03/T04。 |
| A16 実機 | NOT VERIFIED | 許可済み専用 unit・キャッシュ、物理 NVML/温度/VRAM/cgroup、idle/切替、取消/回収、外部 compute と既設サービスの確認は独立した運用ゲート。 |
| A17 モデルなし | PASS | `test_process_level_mock_pipeline_is_offline` の隔離した子プロセス、空のモデルパスと外向き接続ブロック、推論 import 境界、空ディレクトリ wheel。 |

## 仕様本文・共有境界のトレーサビリティ

| ID | 判定 | 要件と現行証拠 |
|---|---|---|
| ARCH-01 | PASS | FastAPI・Python 3.12・SQLite と React/Vite、同一の REST と DB。実 Uvicorn、Web build、スタンドアロン wheel。 |
| ARCH-02 | PARTIAL | `StoreLock` と OS 子ワーカー、専用 unit の割当は回帰で確認。終了時の所有権と CPU 独立性は T01/T05。 |
| ARCH-03 | PASS | Core の推論環境分離、重み自動取得を行わない model-free 経路。`test_import_boundary.py`、A17。 |
| API-01 | PASS | strict input・UTC/ID・Content-Type、認可付き cursor と共通 error envelope。`test_contracts.py` と API matrix。 |
| API-02 | PASS | 202/Location、再送、503/404、429 と Retry-After、待機状態の認可。A03/A12 の固定ケース。 |
| API-03 | PASS | GUI/REST/MCP で同じ素材 ID と bytes、MCP の相対 link、Range。`test_mcp_stdio.py`、`test_api_flow.py`。 |
| API-04 | PASS | OpenAPI の refs と Web 型、[README の curl 操作例](../../README.md#L96)。 |
| DB-01 | PASS | WAL/FK/FULL、移行と backup のソフトウェア検証、`test_db.py` と wheel。writer wait は S08 の実 SQLite でも確認。 |
| DB-02 | PASS | project・principal・session・idempotency・slot の migration、キー/参照/ローテーションの標準試験。 |
| DB-03 | PARTIAL | version/snapshot/fence、R09 の legacy digest を検証。終了時の所有は T01。運用データの DB＋素材のバックアップ復旧は未演習。 |
| JOB-01 | PARTIAL | LOADING と stale fence、同じ stage の逆行・頻度制限は `test_dispatch.py` で通過。stage を変えた頻度条件と成功後の整備は T06。 |
| JOB-02 | PARTIAL | FIFO/interactive/期限と通常 CPU 2 枠は A04、GPU 停止時の CPU は T05。任意 remote 実行 backend は未実装。 |
| JOB-03 | PARTIAL | claim 期限、再送、取消と成功 CAS、S08 は通過。停止と所有権 hand-off の順序は T01。 |
| GPU-01 | PASS | 固定 UUID と binding、host flock/DB slot、専用 unit 停止。S02/S03 と `test_runtime` 系 fixture、二重起動の実子プロセス試験。物理側は A16。 |
| GPU-02 | PARTIAL | 温度・VRAM・外部 compute・欠測/hysteresis の fixture、S04/S07。resident 見積もりの実測や外部アプリとの排他は未検証。 |
| GPU-03 | NOT VERIFIED | 専用 systemd と NVML の回収を物理環境で計測する A16。ソフトウェアの idle/stop/quarantine は A08 に記録。 |
| BACK-01 | PARTIAL | 固定 factory、共有能力/schema と予約 snapshot、GPU binding は回帰で確認。観測値と schema の公開順序は T04。 |
| BACK-02 | PARTIAL | Adapter/Runtime 境界、fence と実 subprocess fixture、readonly 入力を確認。出力 staging 予算と他レーン独立は T02/T05。 |
| BACK-03 | PASS | Stable Audio の disabled 既定・固定 loopback・資格検査・不明応答後の POST 非再送を A15/S02 で確認。 |
| BACK-04 | PARTIAL | cache/CUDA/revision と WAV/OGG バイトの fixture。準備/上限 T03/T04 と実資格確認 A16。 |
| BACK-05 | PASS | 決定的な 4 mock 形式、origin、simulate failure/stall/crash/OOM、実 fixture worker。生成時の全体容量は ASSET-02。 |
| ASSET-01 | PARTIAL | UUID/FD/copy/fsync/atomic placement と成功 DB CAS を A09 で確認。旧所有者が新所有者の間に更新可能、T01。 |
| ASSET-02 | FAIL | 構成値・upload 上限・予約・収集上限は標準試験で確認。生成 staging が設定上限を越える T02。 |
| ASSET-03 | PASS | tombstone と 204、使用中 409、派生維持、ダウンロード FD 終了後と再起動時の物理回収。storage/asset の標準試験。 |
| ASSET-04 | PASS | MIME/Length/Range/attachment/nosniff、4 形式と不正 PNG、GLB/voxel の検査を API/storage tests で確認。 |
| ASSET-05 | PASS | source/derived/preview と親、tag、inspect、入力系譜・mock 継承と project 分離。R07/R10 と asset E2E。 |
| SEC-01 | PASS | token hash と個別 scope、project、Bearer と cookie の境界。auth/session/MCP 実試験。 |
| SEC-02 | PASS | `test_session_cookie_origin_and_revocation`、ローテーション・logout、同一オリジンの実ブラウザと Cookie 設定の標準試験。 |
| SEC-03 | PARTIAL | loopback 既定と固定 worker/Host/Origin ポリシーを構成・試験で確認。実 SSH/TLS、他ホストへの LAN 展開は未検証。 |
| SEC-04 | PARTIAL | rate/queue、受信 body、固定 registry/unit とファイルパス境界を確認。生成の資源制限は T02。 |
| SEC-05 | PASS | token mode/owner とログ、operator の配置専用登録、raw path を来歴ログに残さない S02/R10 のソフトウェア試験。実ホストの秘密管理はこの判定の範囲外。 |
| UI-01 | PASS | Dashboard、Generate と Jobs、動的フォーム、LOADING、進捗と取消、Web 54 件と実ブラウザ。実 capability 値の正しさは UI-03。 |
| UI-02 | PASS | 共通 assets の browse/tag/import/export/delete/reuse UI と REST、4 mock viewer、WAV/OGG。任意動画は別行。 |
| UI-03 | PARTIAL | backend/model 一覧と模擬 GPU 表示・手動更新は実ページ、設定とポーリングは Web スイート・source review。失敗後の stale schema は T04、GPU 表示の実測は A16。 |
| MCP-01 | PASS | SDK stdio、共有 REST operation、構造化エラー/auth と相対 URL。実子プロセス 3 件と MCP 123 件。 |
| MCP-02 | PARTIAL | 12 tool の schema、first allowed PNG、waveform、512 KiB 境界を実 stdio で確認。製品別 OpenCode/Codex/Claude Code は未接続。 |

## 任意・運用者ゲート

| 対象 | 判定 | 根拠 |
|---|---|---|
| 動画の end-to-end 生成と対応形式の実媒体検証 | NOT IMPLEMENTED | MVP では任意。今回の mock registry と生成試験は PNG/WAV/GLB/voxel。Web の video 表示分岐だけで対応扱いにはしない。 |
| TRELLIS.2、ComfyUI、画像・動画・モーション生成、Blender/FFmpeg | NOT IMPLEMENTED | MVP 後続の実 Adapter。固定 `build_adapters` とモデル設定、共有 Plan/Result が拡張点。実依存、資格、現行 upstream API 互換は未検証。 |
| Remote MCP、project 管理 UI、素材の復元 UI | NOT IMPLEMENTED | MVP 後続。現行 MCP transport は stdio、削除は論理削除＋回収。 |
| 製品別クライアント、GitHub Actions 実行、運用・配布ライセンス | NOT VERIFIED | ローカルで実 stdio と CI 同等の該当コマンドを実行。実接続先・配布対象・運用実績はゲート外。 |
