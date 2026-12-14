# 仕様・受入トレーサビリティ

基準は `4656e7c`、実装は `a6073a2`。共有契約の差分はゼロ。 `08ef632` が A08/A16 の idle 受入と GPU lifecycle を明確化しているため、その条件も適用した。PASS は取得した証拠の範囲。PARTIAL は複合要件の一部を実証し、欠落を伴う状態。FAIL は要件と矛盾する実装・実行結果。NOT IMPLEMENTED は対象機能の欠落。NOT VERIFIED は検証の前提や直接証拠が不足。試験コマンドとログは [TEST_RESULTS.md](TEST_RESULTS.md)、所見の詳細は [FINDINGS.md](FINDINGS.md)。

## A01–A17

| ID | 判定 | 受入項目と証拠 |
|---|---|---|
| A01 | PARTIAL | `contracts/validate.py` は OpenAPI 3.1、外部 refs、Draft 2020-12、例、遷移表、MCP binding を検証。 `tests/integration/test_contracts.py` は実 mock と契約 fixture の JSON 型とルートを比較。Web 型再生成は一致。LOADING 遷移と生成 Asset の妥当性、MCP submit の必要項目には実装・スキーマ差。エラー/status/header の全 operation 組合せは未検証。CS-06/10/15/19。 |
| A02 | PARTIAL | `test_auth_matrix`、`test_operator_and_agent_share_jobs_and_assets`、`test_session_cookie_origin_and_revocation`、`test_token_rotation_invalidates_existing_sessions` パス。実 stdio の agent 生成を REST/GUI の operator が同じ ID で参照。出荷 YAML の同一オリジン GUI は 403。CS-14/20。 |
| A03 | PASS | `test_double_submit_race_*` と `test_submit_*rules`。同じ同時送信で 1 ジョブ、変更 409、schema 422、actor 偽装拒否、202/Location を実証。hash の仕様解釈は CS-21。 |
| A04 | PASS | `test_gpu_lane_is_exclusive_and_cancellation_is_clean`、`test_cpu_lane_runs_two_jobs_concurrently`、`test_interactive_fairness_after_three_interactive_jobs`、`test_gpu_fences_are_serialised`。単一監査環境、仮想 GPU 1、独立 CPU 2、順序 I1/I2/I3/normal/I4。物理競合は A16、共有ストアの二重起動は CS-01。 |
| A05 | PARTIAL | 同上と `test_cancel_at_the_loading_barrier_with_a_scripted_runtime`、`test_cancel_at_the_post_processing_commit_barrier`、`tests/core/test_dispatch.py`。QUEUED 即取消、推論取消、位置決め後 CAS、成功優先、古い fence の fixture は確認。LOADING の API 状態、期限との競合、停止不明時の終端に欠陥。CS-02/03/05/10/17。 |
| A06 | PARTIAL | 実 Uvicorn を SIGKILL。RUNNING 2件 INTERRUPTED/RESTARTED、QUEUED 再開、SUCCEEDED 保持。全非終端状態の復旧は SQL seed 試験、配置後の crash は故障注入。二重起動とモデル変更時に不正な復旧。回収不能時の誤判定。CS-01/02/09/10。 |
| A07 | PARTIAL | `tests/runtime/test_{admit,observer,lock,status,units}.py`、外部 compute、閾値、欠測、VRAM、thermal hysteresis、host flock の fake fixture を確認。外部 PID に送信しないテストあり。compute だけ欠測・unknown unit が空確認に化け、二重 Core 起動もストア排他なし。CS-01/02/04。 |
| A08 | FAIL | `tests/runtime/test_{execute,idle,recovery,cancel,fences}.py` は通常のウォーム移行、タイマー、例外、OOM、停止不能 fixture を実証。監査では GPU 観測不能で回収成功、部分起動で停止 0、期限超過後の reuse を再現。実プロセス分離の mock なし。CS-02/03/04/05/11/17。 |
| A09 | FAIL | `test_crash_between_placement_and_commit_leaves_no_partial_publication` と `test_cancel_wins_at_the_success_cas`、asset commit suite で CAS・使用中削除 409・欠落監査を確認。壊れた生成出力・誤メタデータの公開、tombstone 容量回収欠落を再現。CS-01/06/08/12/16。 |
| A10 | FAIL | 既存試験で Range 206/416、ファイル名、JSON 非有限、最終要素の symlink/hardlink、範囲外 voxel、oversize と disk-full の注入を確認。実 HTTP がヘッダだけの PNG を受理。未承認 GLB 拡張、FD TOCTOU、bytes の受信中上限に欠陥。CS-06/07/08。 |
| A11 | PARTIAL | 実 PNG/WAV/GLB/voxel を独立検査し、同一 SHA/bytes を REST と MCP で比較。 `test_same_seed_and_prompt_produce_the_same_bytes`、upload/tag/download と preview 親の E2E は通過。入力素材の親リンクと mock 継承が不足。任意動画は別掲。CS-06/16。 |
| A12 | PASS | `test_cursor_tampering_and_scope_mismatch`、`test_rate_limit_retry_after_and_idempotent_replay`、`test_disabled_mock_backend_is_503_not_404`、`test_wait_reason_is_a_public_enum`、`test_tag_replacement_and_validation`。静的 disabled の受入条件を満たす。動的 Stable Audio の ready 精度は別途 CS-13。 |
| A13 | PARTIAL | Chromium/Firefox で 1280×900 と 480×800 の login/form/完了/取消を再試行し過去の成功と狭幅 Firefox 偶発失敗を確認。別の固定 ID フローは二系統で agent 成果物の画像、音声再生、GLB orbit、voxel canvas を確認。同梱設定は login 403。狭幅のキーボード総当たりと表示エラーの網羅なし。CS-14/19。 |
| A14 | PARTIAL | MCP 実子プロセスで initialize 2025-06-18、12 tool、schema/model、submit/進捗/cancel/inspect/export、標準 E2E の error parity と stdout 制約。実 preview サイズ試験の false positive と PNG 波形の欠落を確認。OpenCode/Codex/Claude Code の版は確認、製品別 tool call は前回記録のみ。CS-15/19。 |
| A15 | PARTIAL | `tests/backends/test_stable_audio_http.py` の既存 OpenAPI fixture を再実行。明示 load、queue/poll、progress、cancel、unload、metadata/download、timeout、接続切断、POST 1 回を fixture 上で確認。cache/revision/duration 照合、OGG 音声、API へのエラー伝播、実 unit 対応に残件。CS-04/13/21。 |
| A16 | NOT VERIFIED | 承認された dedicated unit、GPU、既存キャッシュを一切操作せず。目標機器の温度、VRAM、cgroup、短い WAV、ウォーム再利用、取消、強制回収、idle/切替、外部 LLM 同居、既設 GET、実ピークと安全幅は未測定。CS-02/03/04/11 が先行条件。 |
| A17 | PASS | `test_model_free_import_and_offline_pipeline` が空モデル、socket connect 禁止の実アプリ構成で 4 形式を完走し推論 SDK import なしを確認。監査の独立 Uvicorn は loopback のみ、CUDA を非表示にした。OS 全体の network namespace は作成が拒否された。 |

## 仕様本文の追加要件

同じ要件が受入表と重なる場合にも、個別の実装境界を以下に記録した。

| ID | 必須要件 | 判定・具体的証拠 |
|---|---|---|
| ARCH-01 | 単一 Core/FastAPI/Python 3.12、React/Vite、SQLite と共有 REST | PASS — 実 Uvicorn、Web 同一オリジン配信、MCP REST、Python/Node のロックと build。 |
| ARCH-02 | 単一ストア所有、別アドレス空間と管理 cgroup、未確認時も CPU 継続 | PARTIAL — host flock/SQL lane は存在し CPU fixture 継続。二重ストアオーナーと OS mock 分離が欠陥。CS-01/04/17。 |
| ARCH-03 | 推論 SDK・外部 API・CUDA 非依存の標準経路、自動モデル取得なし | PASS — A17、`test_import_boundary.py`、閉じた `build_adapters`。 |
| API-01 | ID/UTC/strict 入力、Content-Type、認可付き pagination、エラー形式 | PARTIAL — shared JSON 12 種類、キー別 cursor と error parity が通る。body 実読取制限、後続 schema の runtime 出力を覆い切らない。CS-06/07/19。 |
| API-02 | 202/Location、503/404、429/Retry-After、replay 保持、待機秘匿 | PASS — A03/A12 と `test_http_error_envelope_matrix`、`studio/api/gpu.py` の active ID project フィルタ。動的 upstream 診断は CS-13。 |
| API-03 | REST/GUI/MCP 共通処理、HTTP ヘッダでのダウンロード | PASS — 実 stdio/同一アセット照合、Range 試験、MCP 相対 content URL。 |
| API-04 | SDK に使える契約と curl、独立 SDK/CLI を要しない | PARTIAL — OpenAPI 検証と Web 型一致。配布 README 群には curl の workflow 例がない。CS-21。 |
| DB-01 | WAL、FK、busy timeout、FULL、連続 SQL、破壊的変更前バックアップ | PASS — `studio/core/db.py:53–68,106–137`、`tests/core/test_db.py` と既存 DB を跨ぐセッション移行。配布 wheel は CS-18。 |
| DB-02 | projects/principals、membership、sessions/hash、joint idempotency、スロットと FK | PASS — `migrations/0001_init.sql`、`0002_session_credential.sql`、実再起動・並行再送・scope 試験。 |
| DB-03 | 同一 ID/version の不変性と queued snapshot、短い CAS、バックアップ運用 | PARTIAL — DB スナップショット・CAS は存在。再起動後の不一致を許す。停止時の DB＋バイナリ実バックアップ復元は未検証。CS-01/09。 |
| JOB-01 | 永続ステート全遷移、進捗 fence、最大 1 Hz、同じ区間の逆行拒否 | PARTIAL — `test_dispatch.py`、実 stall progress 55%、古い fence は拒否。LOADING が永続化せず、stage 変更で頻度制限が迂回され、`_progress_marks` の掃除なし。CS-10。 |
| JOB-02 | FIFO／interactive、公平性、待機期限、CPU/remote 独立 | PARTIAL — 基本 A04、`tests/core/test_dispatch.py` の期限、virtual 故障ケースは通過。一つの tick の GPU/admission・cancel に別レーンが足止めされ、remote は実アダプターなし。CS-05。 |
| JOB-03 | claim 起点 timeout、cancel/成功・終端/slot 一体、再送なし | PARTIAL — CAS と idempotency は通過。成果物段階の期限漏れと cleanup 後の状態順序は FAIL。CS-02/03/05/09。 |
| GPU-01 | 固定 UUID、host lock、DB slot、Studio 専用 unit のみ stop | PARTIAL — flock/slot と固定 argv は確認。UUID と unit の一意な対応や cgroup 全体の検証不足。主な停止経路は unit ベースで、raw PID kill の経路を確認せず。CS-01/02/04。 |
| GPU-02 | fresh sample、温度/VRAM、外部 compute、自分に帰属する resident miB | PARTIAL — `FakeGpuObserver` と `NvidiaSmiObserver`。free VRAM の差分を resident と見なし、同時外部変動の帰属は証明できない。compute/温度欠測の誤許可あり。CS-02/11。 |
| GPU-03 | live systemd 厳密回収、停止猶予、idle、OOM/reuse/cancel/再入場 | FAIL — virtual 一部パス。観測不能と部分起動の回収、idle 期限は fixture で反証。実機作動は NOT VERIFIED。CS-02/03/04/11/17。 |
| BACK-01 | 固定 factory、モデル能力/schema/resources/availability、Core のモデル独立 | PARTIAL — `studio/backends/__init__.py`、同じモデルドキュメントを MCP/REST/GUI で実証。backend と model config の付け合わせ、runtime の profile 対応に欠陥。CS-04/09/13。 |
| BACK-02 | Adapter/Runtime 契約、フェンスと staging、native mock 子プロセス | PARTIAL — Python 型・メソッドは存在、mock result を標準構成で使用。実子プロセスの mock、入力の readonly 分離、本番レーンの安全な終端が不足。CS-08/17。 |
| BACK-03 | Stable Audio の disabled 既定、上流固定 URL、POST 一回、raw URL 不使用 | PASS — `test_stable_audio_disabled.py` と A15 の該当 HTTP fixture。既設を操作せず。 |
| BACK-04 | Stable Audio の cache/CUDA/revision 合致、有効 duration と seed/revision、専用 instance | PARTIAL — fixture で WAV と seed/revision を確認。cache/上限、専用 unit 対応と本番 OGG の検証不足。CS-04/13。 |
| BACK-05 | mock seed/prompt 再現、origin、正常・failure/crash/OOM/stall、PNG/WAV/GLB/voxel | PARTIAL — バイトの再現と全形式成功。障害は Core 内で模擬、実 process は CS-17。 |
| ASSET-01 | UUID/非公開パス、同ファイルシステム、copy/fsync/atomic placement、一体コミット | PARTIAL — test storage/CAS、実 HTTP GET。安定した FD と generated content の検査不足。CS-06/08/12。 |
| ASSET-02 | 容量 50 GiB/空き 2 GiB、8個/512 MiB、アップロード 256 MiB、staging 管理 | PARTIAL — `config/studio.yaml`、`studio/storage/objects.py:137–155,266–290`、quota/disk-full fixture。staging/隔離の全体監視と受信中上限が不足。CS-07/12。 |
| ASSET-03 | tombstone、使用中 409、派生維持、FD 完了後物理回収、再試行、204 | FAIL — 前半は A09。物理回収は未実装と記録され、削除後も同じ object が残る。CS-12。 |
| ASSET-04 | 形式検査、MIME/Length/Range/attachment/nosniff、禁止拡張、Voxel 範囲 | PARTIAL — PNG/WAV/GLB/voxel の良品、Range と voxel の境界は確認。壊れた媒体と generated metadata は CS-06。 |
| ASSET-05 | source/derived/preview/tag、inspection、入力と mock の系譜、同一 project | PARTIAL — preview/タグ/同一 project、固定 ID の読み取りを確認。既存素材の親リンク、mock 継承、削除済み preview が不足。CS-12/16。 |
| SEC-01 | 無作為 token と SHA 比較、個別 scope、project、Bearer no fallback | PASS — `studio/core/config.py:75–89`、`studio/api/deps.py:49–85`、認可マトリクスと MCP parity。token の生成と個別配布は運用事項。 |
| SEC-02 | operator cookie 12h、HttpOnly/SameSite/path/Secure、Origin、rotation、no-store | PARTIAL — cookie、rotation、標準 Origin 拒否、no-store はテストで確認。managed の空 Origin と既定 direct login 不一致。CS-14。 |
| SEC-03 | loopback/Host/CORS、SSH 転送、公開なし、remote は TLS と厳密 origin | PARTIAL — loopback と CORS 無効の構成を確認。Host 無指定の既定と任意 bind が残る。SSH/TLS/private 接続は未設定・未試験。CS-14。 |
| SEC-04 | 受付・本文・資源上限、任意 command/path/URL の受付禁止 | PARTIAL — 64/16 キュー、rate、固定 argv、公開登録 API なし。受信と処理資源を制限する境界に欠陥。CS-07/08。 |
| SEC-05 | 秘密の格納・許可された error/ログ、運用者のみ登録 | PARTIAL — 暗号上の比較と sanitized MCP/upstream fixture は確認。ローカルファイル作成/argv/例外ログは CS-20。 |
| UI-01 | Dashboard/Generate/Jobs と動的 schema、検証、取消、進捗、再送 | PARTIAL — 実ブラウザーと Vitest を確認。直起動のログイン・LOADING、ブラウザースモークの再現性に欠陥。全未知 schema とフォーカス操作は未網羅。CS-10/14/19。 |
| UI-02 | Assets の browse/tag/import/export/delete/reuse、来歴、4形式の viewer | PARTIAL — 4形式の実 preview/再生/orbit、共有アセット、UI unit と REST mutation を確認。物理 GC と完全な来歴なし。CS-12/16。 |
| UI-03 | model/backend 設置・健全性、GPU 診断、設定・logout、ポーリング | PARTIAL — 画面遷移、Vitest、`web/src/api/polling.ts` と画面実装で確認。診断値と GPU 状態の正確性は CS-02/13。 |
| MCP-01 | stdio SDK、固定 tool/REST binding、構造化成功/失敗、auth、安全な URL | PASS — 実プロトコル、認証パリティ、相対 link、`mcp/src/creation_mcp/client.py:76–107,130–155`。 |
| MCP-02 | 使える tool schema、first allowed PNG、512 KiB、製品別受入 | PARTIAL — 実 initialize/submit/cancel/inspect、既存版の記録。waveform と実 byte テストに欠陥、製品別再接続未検証。CS-15/19。 |

## 任意・後続・運用ゲート

| 対象 | 判定 | 境界 |
|---|---|---|
| 任意動画 mock / MP4・WebM | NOT IMPLEMENTED | Web の `AssetViewer.tsx:92–107` と fake API に形式表示あり。正規 import の媒体 allowlist、動画の mock model、ffprobe 検査がない。動画生成・再生 E2E の対象外。 |
| TRELLIS.2、ComfyUI、画像/動画/モーションの実モデル、Blender/FFmpeg | NOT IMPLEMENTED | 後続。Adapter/Runtime 契約は拡張点。モデル登録・分離・検証の前提は [AUDIT_REPORT.md](AUDIT_REPORT.md) 参照。 |
| Remote MCP、プロジェクト管理 GUI、削除復元 GUI | NOT IMPLEMENTED | MVP の後続。Web Models は診断・運用者向け案内。 |
| 配布・依存・モデルのライセンス認定、実ピーク、KV/外部 LLM 同居 | NOT VERIFIED | `docs/RESEARCH.md` に既存の来歴と条件メモ。Studio の runtime/license 配布の最終認定、Stable Audio revision 一致と GPU 実測は別ゲート。 |
