# 監査所見

行番号は実装 HEAD `a6073a2`。再現コマンド、ログ、機器未使用の範囲は [TEST_RESULTS.md](TEST_RESULTS.md)。ソースレビューで特定した所見には、未実行の故障条件を明記した。

## CS-01 — High — 同じストアの二重起動が正常稼働中のジョブを破壊する

- **要件・箇所** — 単一 Core、起動時の所有確認、A06/A07/A09。 `studio/app.py:82–98`、`studio/core/container.py:70–77`、`studio/core/jobs.py:868–921`。
- **再現・実際** — `observe core`。一つ目の隔離 Core でジョブを RUNNING に保持し、同じデータと GPU ロックを指定して二つ目を起動すると、二つ目は API を提供し、一つ目のジョブを INTERRUPTED にし、全スロットの解放とステージング照合も実行する。
- **原因・期待** — Runtime のロック失敗を CPU 継続モードに変換した後、共有ストアへの排他なしで復旧する。データディレクトリの排他を DB 初期化より前に握り、競合する二つ目はストアに触れず起動を拒否する。別ストアで GPU が使えない場合の CPU 継続は維持する。
- **回帰** — 同じストアを二つの子プロセスで開き、ジョブ、スロット、入力、出力、ステージングが維持されることを確認する。起動途中の例外と SIGKILL 後にロックを再取得できることも確認する。

## CS-02 — High — GPU 回収確認が観測不能を成功として扱う

- **要件・箇所** — GPU lifecycle、A07/A08/A16。 `studio/runtime/runtime.py:799–869`、`studio/runtime/nvml.py:155–212`、`studio/runtime/units.py:191–225`。
- **再現・実際** — `observe runtime`。停止後の GPU 観測を失敗させると `finish` は成功を返し、状態は OFFLINE。実 Observer のコードでも compute 照会エラーが空集合になり、温度未知で入場できる。unit の `unknown` / `deactivating` と失敗した ControlGroup 照会も停止・空の証明として扱われ得る。親 cgroup の直下しか列挙しない。
- **原因・期待** — 成功した空観測と未知が同じ値に集約される。起動と回収時は fresh な compute 観測、明示的な inactive と対象 cgroup 全体の空を確認する。不明が期限まで続く場合は CLEANUP_UNVERIFIED / QUARANTINED。run 中に失敗が生じた場合も CPU 利用を維持する。
- **回帰** — NVML 相当の全体欠測、compute/温度のみ欠測、unit コマンド失敗、deactivating、子 cgroup 残存、帰属コンテキスト残存を個別に注入。次回 start が 0 のままになること、許可済み再起動で復旧できることを確認する。

## CS-03 — High — 起動応答喪失でワーカーを見失い次の入場を許す

- **要件・箇所** — 所有した unit の停止、異常時回収、A05/A08/A16。 `studio/runtime/runtime.py:229–249,548–565,742–756`、`studio/runtime/units.py:152–167`。
- **再現・実際** — `observe runtime` の「起動してから例外」fixture は WORKER_CRASH、停止 0 回、unit active、次の admit は許可。close 後も fixture は active。起動の `to_thread` を取り消しても動作中の systemctl 呼び出しが取り消される保証がなく、これはソース指摘。
- **原因・期待** — 起動失敗で Worker 参照を消し、cleanup をスキップする。起動試行を所有済みとして追跡し、start の確定と stop/照合を直列化。回収の確証が得られるまで次の起動を禁止する。
- **回帰** — start 応答喪失、タイムアウト、キャンセル、停止後の遅延 start 完了、サーバー終了を制御できる子プロセスで検証する。

## CS-04 — High — Stable Audio の HTTP 接続先と停止対象 unit が結び付かない

- **要件・箇所** — 専用ワーカーのみを操作する、複数 profile、A16。 `config/managed.example.yaml:38–56`、`ops/stable-audio/README.md:16–51`、`studio/runtime/runtime.py:166–200,548–559,799–815`、`studio/core/jobs.py:681–705`。
- **再現・実際** — 設定と実行経路を照合。出荷例では backend の `creation-stable-audio.service` と Runtime の `creation-gpu-worker.service` が別で、Runtime は全 plan を単一 primary unit に送り、backend の unit は未使用。複数 unit 設定は起動時の回収対象にしかならない。実 unit は未操作。
- **期待・修正** — backend/profile と所有 unit・GPU UUID・loopback endpoint の固定対応を startup で検証。未解決、重複、shared service の設定は有効化を拒否。必要な設定と権限を運用例に明示する。
- **回帰** — 2 つの偽 unit と専用 HTTP fixture で各 plan の start/stop の宛先、別キー切替、cancel/UNKNOWN 時の回収、無関係 unit の無操作を検証する。

## CS-05 — High — 実行期限が準備と成果物処理を対象にせず、取消と競合する

- **要件・箇所** — JOB_LIFECYCLE の claim 起点の期限、取消優先、A05/A08/A09。 `studio/core/jobs.py:151–157,636–642,747–776`、`studio/core/dispatch.py:148–190,214–269,281–356`。
- **再現・実際** — `observe publication` の 1 秒ジョブは配置後に 1.1 秒待たせても SUCCEEDED。ソース上、取消が既に CANCELLING でも TIMEOUT の failure CAS が上書きできる。同期ファイル処理と同じループでの取消待ちも他レーンを遅延させる。
- **期待・修正** — claim を起点に単調時計の期限を一つ計算し、準備、load/run、検証、commit 前の全段階で共有する。cancel と期限の順序を永続化し、回収不能を優先し、安全確認後にだけスロットを解放する。キャンセル可能な有界 I/O とレーン独立性を保つ。
- **回帰** — 準備、配置、CAS 直前、遅延 stop、取消と期限の前後、CPU と GPU の並行をバリアで検証。期限切れ／取消で公開アセットが 0 になることを確認する。

## CS-06 — High — 成果物の実体と登録データが一致しない

- **要件・箇所** — ASSET_SPEC、A09–A11。 `studio/storage/objects.py:266–313`、`studio/core/media.py:52–91,94–175`、`studio/core/assets.py:336–348,502–565`、`studio/api/assets.py:138–163`。
- **再現・実際** — `observe core` でヘッダのみの PNG を 201 で受理し、登録済みオブジェクトを短いダミーに差し替えると 200 でその bytes を返す。 `observe publication` では PNG を名乗る別の内容が SUCCEEDED、検査結果の bytes は候補値の 999。コード上の WAV は data chunk 完全性を要求せず、OGG は magic で媒体型を決定、GLB は未承認拡張を拒否していない。
- **期待・修正** — 信頼境界で実バイトを検証し、形式、MIME、長さ、SHA、必須 inspection を Core 管理のコピーから確定する。候補のメタデータは非重複の許可項目に限定。破損を検知した取得は安全なエラーと監査記録にする。動画などを追加する場合も検査を先に実装する。
- **回帰** — mock 全形式、切断・不整合・未承認拡張、壊れた登録ファイル、preview-only 出力、偽 MIME/metadata、部分公開 0 と独立デコーダーの肯定ケース。

## CS-07 — High — chunked ボディと同時アップロードのメモリ負荷が受信中に制限されない

- **要件・箇所** — SECURITY/ASSET_SPEC の実読取上限、A10/A12。 `studio/api/errors.py:171–208`、`studio/api/bodies.py:18–28`、`studio/api/assets.py:77–90`、`studio/core/assets.py:146–182`。
- **再現・実際** — ソーストレース。Content-Length がないリクエストは middleware を通過し、JSON・素材ともに `request.body()` が全量をメモリに保持した後に上限を検査する。import のレート制限も検査とハッシュ後。大量通信による負荷実験は実施していない。
- **期待・修正** — 認可後に定量制限をかけながら読み取り、上限を越えるフレームで中止する。アップロードには隔離したファイルへのストリーム、合計予算と同時実行上限を設け、framing 不正・disconnected upload・容量不足でも回収する。
- **回帰** — 64 KiB/256 MiB の代わりに小さい fixture 制限を設定し、複数 ASGI フレームで上限超過時に次のフレームを読まないことと、並行負荷中の認証済み読み取りを検証する。

## CS-08 — High — Adapter staging の FD 境界と入力の読み取り専用分離がない

- **要件・箇所** — ASSET_SPEC のディレクトリ FD と非共有コピー、BACKEND_SPEC、A10。 `studio/storage/objects.py:175–239`、`studio/core/jobs.py:665–680`、`studio/api/assets.py:45–56,138–163`。
- **再現・実際** — ソーストレース。 `lstat/resolve` と後続の絶対・相対パス open が分かれ、`O_NOFOLLOW` は最後の要素だけ。読み込み時の inode/属性再検証もなく、別ユーザーのワーカー用の read-only 入力を作らず object のパスを渡す。競合を使った悪用手順の実行なし。
- **期待・修正** — 安定した dirfd と各階層の symlink 排除、open 済み FD への fstat、private copy、上限付き検査を一貫して使う。管理プロセスには原本の書き込み権限を付与しない。配信は認可時に取得した安定した FD に固定する。
- **回帰** — 無害な一時ディレクトリ内で、入れ替えが起こったときに成果物を拒否し、他ファイルにアクセスせず、同時削除とストリームが両立することを確認する。

## CS-09 — High — キュー再開時に固定モデル定義を照合しない

- **要件・箇所** — DATABASE_SPEC の model snapshot、A03/A06。 `studio/core/jobs.py:204–214,246–278,587–642,665–711`、`studio/core/registry.py:131–152`。
- **再現・実際** — `observe changed-queue`。QUEUED を残して監査用 Core を強制終了し、同一モデル ID/version の timeout 定義を変更して再起動すると、対象が SUCCEEDED になる。plan は保存済み公開 JSON と現在の backend config を混用する。
- **期待・修正** — 起動時または claim 時に、有効な Adapter と実行に影響する設定の fingerprint を固定スナップショットと照合。不一致なら実行前に MODEL_UNAVAILABLE。受付済みの再送は以前の同一 ID を返す。
- **回帰** — 有効設定、無効化、削除、同一版変更、backend 設定差、無関係な設定変更、既存 DB の移行でそれぞれ期待の終端と推論呼び出し回数を断言する。

## CS-10 — Medium — コールドロードが公開状態 LOADING に永続化されない

- **要件・箇所** — JOB_LIFECYCLE、A05/A06。 `studio/runtime/runtime.py:574–585`、`studio/core/jobs.py:809–865`、`tests/integration/test_api_flow.py:499–511,592–606`。
- **再現・実際** — `observe publication` の LOADING emit を止めて REST を読むと PREPARING のまま。状態更新が RUNNING だけを扱う。既存ロード取消試験は fixture 側バリアを、復旧試験は SQL で植えた状態を確認する。
- **期待・修正** — フェンスを照合して PREPARING → LOADING → RUNNING を永続化し、ウォーム時は LOADING を省略する。CANCELLING に入った後の状況更新を抑え、進捗記録の寿命と最大頻度を管理する。
- **回帰** — REST/MCP からロード中の状態と revision を取得し、冷 warm、ロード中取消、古い fence、再起動を観測する。

## CS-11 — Medium — idle 期限と admission の判断が別処理になっている

- **要件・箇所** — GPU_LIFECYCLE、A08。 `studio/runtime/runtime.py:423–459,524–542,742–782,874–902`、`studio/core/dispatch.py:231–259`。
- **再現・実際** — `observe runtime`。ウォーム成功後 61 秒進め、次の監視 tick の前に同じ key を admit/execute すると、start 1、stop 0 で再利用。期限は成功 DB commit より前に始まる。別 key は古いワーカーの保持分で先にメモリ判定され、切替が idle 待ちになる経路がある。
- **期待・修正** — 成功確定と運用上の予約・世代・期限を整合させる。期限超過後は次回 admission と回収を同じ GPU 所有境界で直列化し、停止後に fresh 観測で入場を再計算する。
- **回帰** — tick 前の期限越え、期限前の予約が先行、異なる key と低い空き VRAM、遅い commit、冷却中と外部 compute の出現を検証する。

## CS-12 — Medium — 素材の削除で容量が復旧せず、失敗時のファイルが残る

- **要件・箇所** — ASSET_SPEC の tombstone GC と A09。 `studio/core/assets.py:358–392,427–455`、`studio/storage/objects.py:137–155,228–263,327–348`、`studio/core/jobs.py:914–921`。
- **再現・実際** — `observe core`。DELETE は 204、ファイルは再起動しても残る。容量走査には tombstone を含む。orphan は quarantine に移るが回収期限がなく、rename 後の fsync 失敗時に配置先が残り得る。保存済み preview リストには削除された ID が残る。
- **期待・修正** — 認可済み FD のストリームを保ちつつ非公開ファイルを回収し、失敗を再起動で再試行。ファイル回収後も DB の来歴を残す。quarantine の容量、保持期限と上限を定義する。
- **回帰** — 削除と Range の競合、削除再送、preview、rename 直後の障害、再起動、削除により容量が復旧するケースを検証する。

## CS-13 — Medium — Stable Audio の準備状態・上限・エラーが利用者に正確に伝わらない

- **要件・箇所** — BACKEND_SPEC、A12/A15。 `studio/backends/stable_audio/__init__.py:206–214,225–274,319–429,495–505,900–914,966–972`、`studio/core/dispatch.py:25–38,288–304`。
- **再現・実際** — `observe audio`。models が空、上流の duration 上限 3 でも health=ok、availability=ready、公開上限 30。fixture から upstream 429 等を返すと Adapter の MODEL_UNAVAILABLE/INVALID_INPUT は Core の whitelist に含まれず INTERNAL になるコード経路もある。OGG fixture は 27-byte ヘッダで音声の妥当性を確認しない。
- **期待・修正** — 実運用に先立って CUDA、cache、repo と固定 revision、設定上限と観測上限、認証付 loopback を照合。GUI/MCP/REST で実用 schema を共有し、許可されたエラーコードを保持する。実際にデコード可能な OGG fixture を用意する。
- **回帰** — 空 models、revision 不一致、未キャッシュ、ショート上限、利用不可、認証不良、上流応答喪失、valid WAV/OGG を API 経由で検証する。POST 回数は引き続き 1。

## CS-14 — High — 同梱の Web 起動例がログインできず、アクセス制御設定も既定で不足する

- **要件・箇所** — SECURITY、UI_SPEC、A02/A13。 `config/studio.yaml:36–43`、`README.md:46–66`、`web/vite.config.ts:8–16`、`studio/app.py:109–136`、`studio/api/deps.py:36–46`、`studio/core/config.py:250–266`。
- **再現・実際** — `observe core`。同梱 YAML を変更せず、隔離 loopback の正しい同一オリジンからログインすると 403、未登録 Host は 200。同梱 Origin は 5173 のみ。文書の Core は 8765、Vite の proxy は 8766。managed でも Origin の空リストを受理する。
- **期待・修正** — 文書・API・Vite のポートをそろえ、本番 build の同一オリジンと開発 proxy の両方を通す。managed の Cookie 書込みは設定不備時に閉じ、Host を既定で制限。既知の fixture credentials が遠隔環境で有効にならないようにする。
- **回帰** — README の手順からのブラウザーログイン、cookies の Origin と Host 拒否、HTTPS Secure Cookie、SSH forward の loopback 条件、Bearer の継続を確認。

## CS-15 — Medium — MCP の PNG 波形・入力スキーマと preview 上限試験に穴がある

- **要件・箇所** — MCP_SPEC、A01/A14。 `mcp/src/creation_mcp/tools.py:131–165,596–638,646–674`、`mcp/tests/test_tools.py:408–432`。
- **再現・実際** — `observe workflow`。image preview は inline 添付され、`kind=waveform` の PNG は添付されない。kind を image に固定しているため。submit の公開 schema は model と aliases のいずれも必須にしていない。実バイト上限テストは PNG_MAGIC の NameError を INTERNAL に変換されても添付 0 の assertion だけで通過する。
- **期待・修正** — PNG を MIME とサイズで選定し、条件付き必須と排他を入力スキーマにも表現する。MCP の失敗結果と成功・添付なしはテストで区別し、削除・利用不可の preview は仕様に沿って扱う。
- **回帰** — 波形 PNG、上限ちょうど／上限超過、metadata 誤申告、inline false、モデル指定なし／混在、実 stdio による REST error parity を検証。

## CS-16 — Medium — 来歴の親アセット・mock 継承が出力に揃わない

- **要件・箇所** — ASSET_SPEC と A09/A11。 `studio/core/assets.py:491–578`、`studio/core/jobs.py:357–369,672–680`、`tests/integration/test_api_flow.py:649–665`。
- **再現・実際** — ソーストレース。既存試験は Job.input_asset_ids を確認するが、公開 Asset.parent_asset_ids は同一結果内の parent_paths からだけ生成。入力として使った既存素材への親リンクと実モデル出力への mock 入力フラグ継承がない。未知の parent_paths を黙って捨てる。
- **期待・修正** — 公開時に同一プロジェクトの実入力との関係を固定し、出力内の親リンクと mock の来歴を維持する。入力を使用した意味や型の詳細が必要なら契約変更手順を使う。
- **回帰** — 生成と派生、複数親、mock 入力、拒否された他プロジェクト入力、親削除後の来歴、存在しない parent_paths を検証。

## CS-17 — Medium — GPU/CPU ワーカーの分離・ライフサイクルの実証不足

- **要件・箇所** — BACKEND_SPEC の隔離 mock worker と固定プロトコル、A07/A08/A16/A17。 `studio/backends/mock/__init__.py:288–327`、`studio/runtime/runtime.py:480–505,631–684`、`ops/runtime/creation-gpu-worker.service:31–34`。
- **再現・実際** — 実装と unit を照合。通常 mock の crash/OOM は同じ Core 内の例外。A08 の投入は CPU/GPU 同居の fixture で、OS 子プロセスの異常終了を扱う実装例がない。unit の `creation_worker` は収録されていない。CPU/remote の task が取消を無視しても有限待ちの後に追跡から外れる経路がある。
- **期待・修正** — 小さな隔離ワーカーで fence 付きフレーミング、異常終了、タイムアウト、cgroup/プロセスツリー回収を実証する。CPU/remote の非協調処理には確認済み停止と未確認終了を区別する。
- **回帰** — PID を限定した試験用子プロセスで退出、停止拒否、親終了、孤児、CPU 並列、別の子や外部 PID の無操作を検証する。

## CS-18 — Medium — 配布 wheel の実行に必要な資産が梱包されない

- **要件・箇所** — 起動・マイグレーションの運用性。 `pyproject.toml:27–31`、`studio/core/jobs.py:50–55`、`studio/core/schema.py:13–20`、`studio/core/db.py:15,90–105`。
- **再現・実際** — `uv --offline build --wheel` は成功。wheel に含まれるのは `studio/` とパッケージメタデータで、`contracts/` と `migrations/` を供給しない。checkout 外に展開した wheel の `import studio.app` は `FileNotFoundError job-transitions.json`、終了コード 1。開発用 editable 環境では動作する。
- **期待・修正** — リポジトリ外の正規インストールにも runtime assets を含め、一つの契約原本から配布内容を生成する。契約の手編集コピーを増やさない。
- **回帰** — 空の作業ディレクトリ・新規一時ストアで wheel エントリーポイントの起動、DB migrations、1 ジョブの完走をオフラインで検証。

## CS-19 — Medium — 受入試験が機能と障害の証拠を取り違える

- **要件・箇所** — A01/A05/A06/A13/A14/A16/A17。 `tests/e2e/test_browser_smoke.py:55–145`、`.github/workflows/ci.yml:36–49`、`tests/integration/test_contracts.py`、`tests/integration/test_api_flow.py:592–606`。
- **再現・実際** — ブラウザー試験はどちらか一方の launch failure を黙って通し、最新カードと任意の最初の preview 要素を検査する。複数試行のうち、Firefox 狭幅で別の音声波形画像を選び、visibility が timeout した回があった。ロードの永続化や停止失敗を試験が捕捉していない。CI は実 stdio E2E とブラウザー E2E を省略。
- **期待・修正** — 両ブラウザー結果と skip 理由を独立に報告。新規 job/asset ID を固定し、画像 decode、音声 playback、GLB orbit と voxel を確認。REST 応答の header/status/スキーマと A01 各 operation の否定経路を表で比較する。
- **回帰** — 二つの browser/viewport、隔離子プロセスの SIGKILL、永続状態、リアル stdio を CI または明示的な必須リリースジョブに組み込む。Playwright の循環で過去データに依存しないことを確認。

## CS-20 — Medium — 運用時のログと秘密ファイルの権限の保証が不足する

- **要件・箇所** — SECURITY、AGENTS.md。 `studio/app.py:82–98`、`studio/core/container.py:92–101`、`studio/core/db.py:40–56`、`studio/core/dispatch.py:98–99,201–209`、`studio/core/config.py:410–419`、`mcp/src/creation_mcp/client.py:110–124`。
- **再現・実際** — ソースレビュー。既定 umask 対策なしに親ディレクトリ・SQLite と backup を作る構成で、cursor secret は作成後 chmod。例外 traceback をログする経路と、digest を平文 argv で渡す文書化されたコマンドがある。MCP の token file はモードを検査しない。実 token は使用せず、漏えいの発生は未検証。
- **期待・修正** — private umask/モードで DB と secret を原子的に作成し、専用ユーザーの所有権を確認する。サニタイズ済みエラーを記録し、平文は stdin または保護したファイルから受け、MCP 側でも token ファイル境界を検証する。
- **回帰** — permissive umask、誤った file mode、偽 upstream error を fixture に使い、パス・入力・秘密が stdout/stderr と公開レスポンスに出ないことを確認する。

## CS-21 — Informational — 仕様本文と契約、実装判断に裁定が必要

- **要件・箇所** — `docs/BACKEND_SPEC.md` の upstream interrupted、`contracts/schemas/types.json:32–59`、`docs/DECISIONS.md` D14–D16、`docs/ASSET_SPEC.md`、`README.md` と `docs/PROGRESS.md:192–196`、`docs/API_SPEC.md` の idempotency 原要求。
- **再現・実際** — 文書比較。interrupted は正本の enum に存在せず、Adapter が UPSTREAM_ERROR にマップするのは妥当。一方、運用ノートには小文字コードの記載が残る。物理 GC を延期した決定は ASSET_SPEC と不一致。ジョブの request hash について本文の「原要求」と、既定値・権限補正後を hash する実装の同値性が曖昧。API_SPEC の curl ワークフロー例が配布 README 群にない。
- **期待・修正** — 上流中断のコードと idempotency 同値性は保守担当が契約変更手順で裁定し、文書とテストを合わせる。GC は既存の必須要件として修正するか、正式な変更手順で扱う。
- **回帰** — 上流中断の正本照合、キー順の違い、既定値省略、interactive の補正、実値の変更、無効化後の同一リプレイで合意した結果を確定する。
