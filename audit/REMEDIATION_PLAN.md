# OpenCode 修正計画

`4656e7c` の契約を参照し、`08ef632` の idle 要件を含め、監査対象 `a6073a2` を修正の出発点にする。Git 上では現在の main から作業を始め、監査コミットを履歴に保持する。所有範囲は `docs/TASKS.md` に従う。受入の条件と診断コマンドは [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md)、[TEST_RESULTS.md](TEST_RESULTS.md)。

| 優先度 | ゲート |
|---|---|
| P0 | データを壊す二重起動、回収不能なワーカー、誤った unit の停止を閉じる。実 GPU 有効化の前提。 |
| P1 | 期限・来歴・資源制限、既定 GUI とアクセス制御、Stable Audio 受付の正確さを直す。 |
| P2 | MCP の記述、配布と回帰試験を整備する。仕様裁定は実装に先行させる。 |

## W1 — Core の所有・受付・永続ジョブ

- **優先度・所見** — P0/P1、CS-01/05/09/10、CS-11 と CS-13 の Core 側。
- **所有** — `studio/app.py`、`studio/core/{container,dispatch,jobs,registry,db}.py`、必要な migration、`tests/core/` の対応テスト。W2 が受け取る Runtime の呼出順と、W3 が受け取る成果物 commit 条件を先に合意する。
- **依存** — W2 の停止・暖機結果。W3 のファイル処理が launch や cleanup の期限を無効にしない設計。署名を変える必要があれば、既存契約の変更手順を先に通す。
- **修正** — ストア root の lifetime lock、失敗起動の rollback、再起動前の所有確定。snapshot fingerprint の照合、有効な model 判定、LOADING の永続化と fence 調停。claim の期限を最終 CAS に届ける。期限・取消の時系列、失敗・回収不能のコード、slot release を一つの意味にする。CPU/remote の独立進行を維持する。
- **受入・回帰** — 同一 root の Core 2 子で後発拒否しデータ保持、別 root では CPU 継続。SIGKILL 後の全非終端、変更 model の非実行、旧 DB の migration、同じ再送、ロードと commit の barrier、期限と取消の両順序、launch/cleanup 未確認時の新規 GPU 0。

## W2 — Runtime の所有証明と隔離ワーカー

- **優先度・所見** — P0/P1、CS-02/03/04/11/17。
- **所有** — `studio/runtime/`、`ops/runtime/`、`tests/runtime/`。設定例・app の変更は Core と協働し Core の担当コミットに含める。
- **依存** — W1 と lifecycle の順序およびエラーを合意。W4 と backend/profile、固定 unit、loopback endpoint の対応を合意。公開 API にプロセス操作を追加しない。
- **修正** — start 試行から stop 完了まで所有状態を保つ。observer/compute/cgroup の不明を空と分け、fresh な GPU 観測と unit/cgroup の確認に期限を設ける。停止先を検証済み単位に限定し、同一キー再利用・期限・切替を同じ境界で調停する。CPU/remote と GPU が互いの待ち時間に巻き込まれないよう同期 OS 呼び出しを扱う。実モデルに依存しない隔離 mock worker で異常終了の経路を通す。
- **受入・回帰** — 状態不明、観測欠測、部分起動、遅延完了、過熱、別 unit 切替、OOM、idle が競合する各 fixture で回収確認前の start は 0。外部 PID および対象外 unit に停止を送らない。子プロセスの異常終了、正常 shutdown、restart を追加。A16 は独立した運用実測として残す。

## W3 — 素材・本文と保存境界

- **優先度・所見** — P1、CS-06/07/08/12/16。CS-20 の DB/objects/秘密ファイル権限は W1 と分担する。
- **所有** — `studio/api/{assets,bodies,errors}.py`、`studio/core/{assets,media}.py`、`studio/storage/` と対象 `tests/core/`。job input 参照・deadline の `jobs.py` は W1 が担当。
- **依存** — W1 の claim/cancel/commit、W2 のワーカーアクセス権、W4 の OGG/source metadata。
- **修正** — 受信中に本文と容量を制限し、成功 CAS まで private FD/原本から分離したコピーを使う。形式/MIME/サイズ/hash/検査値を検証してから登録。mock 来歴を伝播し、削除後も親子関係を保存する。欠落・破損時の取得と Range を同じ安定した FD から扱い、物理回収と容量再利用を実装する。
- **受入・回帰** — 低上限 ASGI frame、同時 upload、queue 圧、メディア完全性、許可しない GLB 拡張、inode 入替、rename/commit fault、末端の削除、Range と delete、disk full 回復、来歴と preview の非公開化。実アセット bytes と API SHA が一致。

## W4 — Stable Audio 適合と配布・運用設定

- **優先度・所見** — P0 の unit 対応と P1 の診断、P2 の配布。CS-04/13/18/21。
- **所有** — Backends は `studio/backends/`、`ops/stable-audio/`、`tests/backends/`。Core 連携は `config/managed.example.yaml`、root packaging と `studio/core/{schema,db}.py` の必要な梱包変更。これら Core 側は W1 の統合担当がコミットする。
- **依存** — W2 の unit identity/回収、W3 の検査、保守担当の仕様裁定。W2 未完でも HTTP fixture と設定検査を独立に進められる。
- **修正** — HTTP 接続先と dedicated unit の固定組、CUDA/cache/repo/revision/duration の照合、ready/schema と公開失敗を一致させる。POST 応答喪失時の再送を禁止し、許可コードで伝える。WAV/OGG のポリシーと有効な fixture を整備。配布 wheel に migrations/schema を梱包し、文書、curl 例と上流 interrupted の記載を実際の契約に合わせる。
- **受入・回帰** — 不正な managed 設定を起動時拒否、空または別モデルの upstream を検出、低い上限が GUI/MCP/REST で共通、409/429 と unknown を保持、HTTP fixture の valid media、POST 1 回。wheel を checkout 外で起動し fresh DB と mock ジョブを確認。実機は別工程。

## W5 — 同梱運用 UX と stdio MCP

- **優先度・所見** — P1/P2、CS-14/15/20。GUI と MCP はファイルが分かれ、W1/W3 の API 設定とインターフェースを使用。
- **所有** — Frontend は `web/`、MCP は `mcp/`。Core 側の `studio/api/{deps,session}.py`、`studio/core/config.py`、`config/studio.yaml` と root README は W1 の統合担当。秘密を含む Core ログは当該モジュールの担当が変更する。
- **依存** — README の一つの正規 port と Origin/Host の仕様を Core と合意。A14 の上限で W3 の正規メディア検査と両立する fixture を使う。
- **修正** — 入り口を既定手順で実際に使える状態にし、空 Origin、信頼外 Host、fixture 認証情報の遠隔利用を拒否する。MCP input schema に条件を記述し、波形 PNG と cap を正しく扱い、エラーが成功扱いされる assertion を修正。秘密取得をファイル／stdin に限定し、エラーから機密値を除く。
- **受入・回帰** — 直接配信と Vite proxy のログイン、HTTPS Cookie/Host/Origin、安全な SSH 条件、auth scope、stdout、波形、実バイト上限、structured errors。監査資料の curl 例追加は運用ドキュメントにのみ反映する。

## W6 — 統合 QA とリリース判定

- **優先度・所見** — P2 と最終ゲート、CS-19/21 と全 P0/P1 の横断回帰。
- **所有** — `tests/integration/`、`tests/e2e/`、`.github/workflows/`。機能担当の単体試験は各担当が追加する。契約変更が必要なら保守担当の契約ブランチを使用。
- **依存** — W1–W5 の統合。先行して診断を失敗する回帰に落とし込める。
- **修正** — fixture のモジュール例外も失敗にする。ブラウザー両系統と 2 viewport を別結果で出力し ID と実デコードを確認。stdio E2E、子プロセス／永続状態の回帰、OpenAPI の operation/status/header 比較をリリースゲートに含める。
- **受入・回帰** — 契約、Python 全 suite、MCP 全 suite、Web lint 設定があれば lint、型・テスト・本番 build、A13 の明示的期限、開発用と配布用の起動。lint の F821 を解消し、無関係な全ファイル整形は行わない。別段階で A16 を許可済み機器・dedicated unit と既存 cache だけで実施する。

最大 3 担当を同時進行し、初回は Core の W1、Runtime の W2、Backends の W4 fixture 部分を進める。Core の W3 は W1 の横断インターフェース確定後に開始する。MCP/Frontend/QA はそれぞれ別担当パスで進め、同一ファイルの並列変更を避ける。最終統合前に [OPENCODE_FIX_PROMPT.md](OPENCODE_FIX_PROMPT.md) のゲートを満たす。
