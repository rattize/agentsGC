# 2bac20c 仕様・受入判定表

基準は `4656e7c`、idle の追加条件は `08ef632`。公開 API、共有型、状態遷移、MCP 対応、内部スタブは両コミットと現行で同一。表の行は [原仕様](../../docs/MVP_SCOPE.md) の必須項目を [A01–A17](../../docs/ACCEPTANCE_TESTS.md) と横断仕様に対応させる。PASS は記載の検証範囲、PARTIAL は複合要件の一部に欠落や反証があるもの、FAIL は必須の不変条件の反証、NOT IMPLEMENTED は機能の欠落、NOT VERIFIED は証拠不足。試験コマンドは [TEST_RESULTS.md](TEST_RESULTS.md)、反証は [FINDINGS.md](FINDINGS.md) を参照。

## T01–T06 閉鎖判定

| ID | 判定 | 今回の独立再監査 |
|---|---|---|
| T01 | FAIL | 既存の公開前バリアを通過。最終所有権検査後の commit と猶予切れの I/O では旧 Core が更新。U01。 |
| T02 | PARTIAL | 通常 Adapter は 100 B のテストで事前拒否。別プロセスの直接 staging 出力で一時超過。U02。 |
| T03 | PARTIAL | 401/403 の後は catalogue/POST 0。実 HTTP の全体期限と、期限後の再試行が残る。U03。 |
| T04 | PARTIAL | 初回 generate 失敗後の REST/MCP 上限 3 秒と 4 秒拒否を確認。失敗した再 probe が公開値を更新。U04。 |
| T05 | PASS | GPU の stop/隔離を伴う fixture で CPU 2 枠と取消が進み、回収確認前の次回 GPU 起動は 0。 |
| T06 | PARTIAL | 直列の stage 変更と marker 清算は改善。別 fence の並行処理で同一 tick に通常更新 2 回。U05。 |

[既存 CS/R/S の追跡](../recheck-0d9a9ea/REQUIREMENTS_MATRIX.md) と [修正の回帰一覧](../../tests/integration/RECHECK3_REGRESSIONS.md) も参照。

## A01–A17

| ID | 判定 | 証拠と範囲 |
|---|---|---|
| A01 契約 | PASS | `contracts/validate.py` と `test_contracts.py`、`test_http_error_envelope_matrix`。外部 refs、JSON Schema、Job/Asset/Model、status/header と REST/MCP operation を検証。 |
| A02 共有と認可 | PASS | `test_api_flow.py` の auth/project/cookie/rotation、`test_get_session_scope_matrix`、実 stdio とブラウザの共有アセット E2E。 |
| A03 受付 | PASS | 同時再送 1 行、409、422、actor と 202/Location の API 回帰。 |
| A04 排他と優先 | PASS | GPU 同時実行 1、CPU 2 枠、interactive 公平性。旧 T05 の stop 保持中に CPU 2 件が成功し、CPU 取消が確定。GPU の次回起動は stop 確認後。A04/T05 統合回帰。 |
| A05 取消 | PASS | QUEUED、loading、running、配置、commit の取消バリア、旧 fence の拒否と成功/取消順序を標準スイートで確認。GPU に影響される CPU の応答性は A04/T05。 |
| A06 復旧 | FAIL | SIGKILL と非終端の回復 fixture は通過。graceful shutdown 後に旧 Core が新所有者の間で commit・staging 削除を実行。U01。 |
| A07 物理境界の模擬 | PASS | 専用 unit の帰属、外部 compute、空き VRAM、熱、欠測、ホストロック、隔離の fixture と二重 Core 実プロセス試験。停止・隔離中の CPU 継続を T05 回帰で確認。物理測定は A16。 |
| A08 Runtime 回復 | PARTIAL | 同一キー reuse、idle、切替、OOM、停止失敗と隔離の fixture は通過。Stable Audio の準備期限は U03、停止時のストアは U01。 |
| A09 素材コミット | FAIL | 正常 digest/参照、通常の cancel CAS、fault 時の公開 0 を試験。所有権解放後の SQLite 公開は U01。 |
| A10 安全な I/O | PARTIAL | Range 206/416、名前、FD、媒体、サイズ、disk-full と通常 Adapter の 100 B 回帰は通過。直接出力ワーカーの write 時点の予算は U02。 |
| A11 素材互換 | PASS | 4 形式の生成、決定性/SHA、REST+MCP の取得、GLB/voxel と WAV/OGG のブラウザ確認。任意動画は別行。 |
| A12 API 運用 | PARTIAL | cursor、rate、Retry-After、再送、タグ、inactive は標準試験。失敗した再 probe の値が公開 schema に反映される U04。SQLite の writer 待ちで照会も遅延する U06。 |
| A13 GUI | PASS | Chromium・Firefox の 1280×900 と 480×800、実ページの生成、ファイル表示と同一 job の進捗・取消を確認。 |
| A14 MCP | PARTIAL | 実 stdio 4 件と MCP 123 件。12 tool、init/schema/submit/poll/cancel/認可/素材取得/512 KiB。製品別クライアントは未接続。能力の入力元に U04。 |
| A15 音声 HTTP | PARTIAL | load・poll・cancel・unload・metadata・WAV・POST 非再送・401/403、遅延成功からの POST 抑止は fixture で確認。HTTP 全体の期限と確認済み能力は U03/U04。 |
| A16 実機 | NOT VERIFIED | 許可済み専用 unit・キャッシュ、物理 NVML/温度/VRAM/cgroup、idle/切替、取消/回収、外部 compute と既設サービスの確認は独立した運用ゲート。 |
| A17 モデルなし | PASS | `test_process_level_mock_pipeline_is_offline` の隔離した子プロセス、空のモデルパスと外向き接続ブロック、推論 import 境界、空ディレクトリ wheel。 |

## 仕様本文・共有境界のトレーサビリティ

| ID | 判定 | 要件と現行証拠 |
|---|---|---|
| ARCH-01 | PASS | FastAPI・Python 3.12・SQLite と React/Vite、同一の REST と DB。実 Uvicorn、Web build、スタンドアロン wheel。 |
| ARCH-02 | FAIL | Studio 間の排他と管理 unit の帰属、CPU/GPU 独立は fixture で確認。ストアのライフサイクル排他に U01。 |
| ARCH-03 | PASS | Core の推論環境分離、重み自動取得を行わない model-free 経路。`test_import_boundary.py`、A17。 |
| API-01 | PASS | strict input・UTC/ID・Content-Type、認可付き cursor と共通 error envelope。`test_contracts.py` と API matrix。 |
| API-02 | PASS | 202/Location、再送、503/404、429 と Retry-After、待機状態の認可。A03/A12 の固定ケース。 |
| API-03 | PASS | GUI/REST/MCP で同じ素材 ID と bytes、MCP の相対 link、Range。`test_mcp_stdio.py`、`test_api_flow.py`。 |
| API-04 | PASS | OpenAPI の refs と Web 型、[README の curl 操作例](../../README.md#L96)。 |
| DB-01 | PARTIAL | WAL/FK/FULL、移行と backup のソフトウェア検証、`test_db.py` と wheel。標準スイートの S08 系試験は claim 競合で失敗し、単独再試験は通過。イベントループの writer 待ちを独立再現。U06。 |
| DB-02 | PASS | project・principal・session・idempotency・slot の migration、キー/参照/ローテーションの標準試験。 |
| DB-03 | PARTIAL | version/snapshot/fence、legacy digest、実 SQLite の writer contention と SIGKILL を確認。graceful では U01。DB とファイルの実運用バックアップ復旧は未演習。 |
| JOB-01 | FAIL | 通常の stage 変更に対する 1 Hz、即時遷移、成功後の marker 消去は通過。並行する別 fence が新しい marker を消す U05。 |
| JOB-02 | PASS | FIFO・interactive・待機期限・CPU 2 枠と GPU 停止待ち中の CPU 独立を統合回帰で確認。製品の remote backend は未実装、remote lane の境界は Runtime fixture。 |
| JOB-03 | PARTIAL | 期限、再送、CAS と古い fence の拒否は通過。停止後の所有権 U01。 |
| GPU-01 | PASS | 固定 UUID と binding、host flock/DB slot、専用 unit 停止。S02/S03 と `test_runtime` 系 fixture、二重起動の実子プロセス試験。物理側は A16。 |
| GPU-02 | PARTIAL | 温度・VRAM・外部 compute・欠測/hysteresis の fixture、S04/S07。resident 見積もりの実測や外部アプリとの排他は未検証。 |
| GPU-03 | NOT VERIFIED | 専用 systemd と NVML の回収を物理環境で計測する A16。ソフトウェアの idle/stop/quarantine は A08 に記録。 |
| BACK-01 | PARTIAL | 固定 factory と共有 schema、snapshot、GPU binding の試験。未確認の値が schema に反映 U04。 |
| BACK-02 | PARTIAL | Adapter/Runtime 境界、固定 argv の管理 unit、実 subprocess fixture、readonly 入力と他レーン独立を確認。直接 worker 予算 U02。 |
| BACK-03 | PASS | Stable Audio の disabled 既定・固定 loopback・資格検査・不明応答後の POST 非再送を A15/S02 で確認。 |
| BACK-04 | PARTIAL | cache/CUDA/revision、WAV/OGG の fixture。準備/資格 U03/U04 と実環境 A16。 |
| BACK-05 | PASS | 決定的な 4 mock 形式、origin、simulate failure/stall/crash/OOM、実 fixture worker。生成時の全体容量は ASSET-02。 |
| ASSET-01 | FAIL | FD/copy/fsync/配置、正常な DB CAS は A09。旧所有者の更新を U01 で反証。 |
| ASSET-02 | PARTIAL | upload・private input・write_artifact・配置コピーの予約は回帰で通過。子プロセスの直接 staging 出力は U02。 |
| ASSET-03 | PASS | tombstone と 204、使用中 409、派生維持、ダウンロード FD 終了後と再起動時の物理回収。storage/asset の標準試験。 |
| ASSET-04 | PASS | MIME/Length/Range/attachment/nosniff、4 形式と不正 PNG、GLB/voxel の検査を API/storage tests で確認。 |
| ASSET-05 | PASS | source/derived/preview と親、tag、inspect、入力系譜・mock 継承と project 分離。R07/R10 と asset E2E。 |
| SEC-01 | PASS | token hash と個別 scope、project、Bearer と cookie の境界。auth/session/MCP 実試験。 |
| SEC-02 | PASS | `test_session_cookie_origin_and_revocation`、ローテーション・logout、同一オリジンの実ブラウザと Cookie 設定の標準試験。 |
| SEC-03 | PARTIAL | loopback 既定と固定 worker/Host/Origin ポリシーを構成・試験で確認。実 SSH/TLS、他ホストへの LAN 展開は未検証。 |
| SEC-04 | PARTIAL | rate/queue、受信 body、固定 registry/unit、パスと media 検査の試験。直接書込みの資源上限は U02。 |
| SEC-05 | PASS | token mode/owner とログ、operator の配置専用登録、raw path を来歴ログに残さない S02/R10 のソフトウェア試験。実ホストの秘密管理はこの判定の範囲外。 |
| UI-01 | PASS | Dashboard、Generate と Jobs、動的フォーム、LOADING、進捗と取消、Web 54 件と実ブラウザ。実 capability 値の正しさは UI-03。 |
| UI-02 | PASS | 共通 assets の browse/tag/import/export/delete/reuse UI と REST、4 mock viewer、WAV/OGG。任意動画は別行。 |
| UI-03 | PARTIAL | ブラウザーで backend/model 一覧、模擬 GPU と手動更新を確認。ポーリングと設定は Web スイート。音声の失敗 probe が schema を変える U04。実 GPU 表示は A16。 |
| MCP-01 | PASS | SDK stdio、共有 REST operation、構造化エラー/認証と相対 URL。実 stdio 4 件と MCP 123 件。 |
| MCP-02 | PARTIAL | 12 tool の schema、first allowed PNG、waveform、512 KiB 境界を実 stdio で確認。製品別 OpenCode/Codex/Claude Code は未接続。 |

## 任意・運用者ゲート

| 対象 | 判定 | 根拠 |
|---|---|---|
| 動画の end-to-end 生成と対応形式の実媒体検証 | NOT IMPLEMENTED | MVP では任意。今回の mock registry と生成試験は PNG/WAV/GLB/voxel。Web の video 表示分岐だけで対応扱いにはしない。 |
| TRELLIS.2、ComfyUI、画像・動画・モーション生成、Blender/FFmpeg | NOT IMPLEMENTED | MVP 後続の実 Adapter。固定 `build_adapters` とモデル設定、共有 Plan/Result が拡張点。実依存、資格、現行 upstream API 互換は未検証。 |
| Remote MCP、project 管理 UI、素材の復元 UI | NOT IMPLEMENTED | MVP 後続。現行 MCP transport は stdio、削除は論理削除＋回収。 |
| 製品別クライアント、GitHub Actions 実行、運用・配布ライセンス | NOT VERIFIED | ローカルで実 stdio と CI 同等の該当コマンドを実行。実接続先・配布対象・運用実績はゲート外。 |
