# Creation Studio — 0d9a9ea 独立再監査

対象は `main` の `0d9a9ea4140faf1885fcd74358ccbac71a5e9a04`。前回の S01–S09 は、当時の再現条件に対応する 19 件の統合回帰ですべて通過した。今回の独立診断では、**旧 Core がストア所有権の解放後に SQLite へ素材を公開する**事象と、**通常の mock が生成中にストア容量上限を超える**事象を再現した。通常の mock 作業は完走する。永続データを扱う運用のリリースは保留とする。

## 実装と信頼性

標準 Python 758 件、MCP 123 件、Web 54 件、ブラウザー 4 構成が通過。契約と同梱 wheel も検証済み。実 Uvicorn の二重起動拒否、SIGKILL 後の `INTERRUPTED/RESTARTED`・待機ジョブの再開・成功データ保持を確認した。S02–S04/S07 は模擬環境で、副作用なしの拒否、GPU の一致、停止前の帰属確認、欠測後の再キューを確認した。 [TEST_RESULTS.md](TEST_RESULTS.md)

Core の SQLite、CAS、Data root の flock、Adapter/Runtime 境界は実際の処理に使われている。T01 では `to_thread` の公開処理の寿命が所有ロックより長く、次の所有者が flock を持った状態で旧スレッドから素材が 2 件追加された。T02 では上限 100 B に対して、通常の mock-image が収集前に 255 B を staging へ書いた。失敗時の公開 asset は 0 だった。T05 では GPU の取消処理を模擬 unit の停止待ちで保持すると、CPU job の受付と GET ができても CPU worker が起動しなかった。通常進捗を 1 Hz に制限する要件も stage 変更時に破られ、成功済み fence の marker が残る。修正と回帰要件は [FINDINGS.md](FINDINGS.md) に記録した。

## REST、Web、MCP

OpenAPI/JSON Schema、実 route の status/header、公開のジョブ状態、同時の idempotent submit、Cookie/Origin、スコープとタグ更新の既存試験が通過した。Chromium/Firefox の二つの幅でジョブ完了と取消、PNG decode、音声再生、GLB の orbit 操作、voxel の描画を実ブラウザーで確認した。追加診断では agent の実 stdio MCP が生成した PNG を operator が同じ素材 ID で Web 表示し、MCP と REST のメタデータ、export URL から取得した実バイトの SHA を照合した。狭幅の voxel でも同じ照合をした。 [画像](screenshots/chromium-mock-image-1280x900.png) · [voxel](screenshots/firefox-mock-voxel-480x800.png)

Web は模擬ワークフローの生成、進捗、取消、素材整理に使える。実ページのカタログは設定ファイル由来で参照専用。mock backend の表示と GPU 画面の `Simulated` 表示および手動更新を確認した。動画生成と実媒体検証は MVP の任意範囲。MCP は REST を経由し、同じ認可とキューを使う。実 stdio の 12 tool、入力スキーマ、構造化エラー、音声の PNG waveform、512 KiB 境界まで確認した。OpenCode/Codex/Claude Code の製品単位の挙動は未検証。

## セキュリティと運用

認証、project/scope 分離、token ローテーション、MCP token file、HTTP body/レート/キュー制限、固定 unit と上流宛先は、既存試験と差分を照合した。非 loopback の managed binding に対して unit 操作と HTTP がどちらも 0 となる修正を確認した。通常の許可済み利用者による生成でも staging が容量上限を超えるため、共有ストレージを守る制御に欠落がある。外部 PID を停止しない設計と fixture を確認した。NVML による観測が Studio 外の GPU 利用を強制的に排除する仕組みはなく、実 cgroup への帰属・後始末は A16 の検証範囲とする。

## モデル統合と設計

正常な cold start では、fixture unit 起動後の認証付き `/health` と `/models`、cache/CUDA/revision 照合、load と generate が各一度、WAV 公開まで通過した。T03 は準備窓を越えた HTTP 成功を採用し、部分的な認証拒否もやり直す実装上の欠陥。T04 は資格確認で得た最大 3 秒が、初回生成失敗後には REST で最大 30 秒として残る実装上の欠陥。4 秒は `202` で受付された。既存サービス、実 unit、実キャッシュは触れていない。

TRELLIS.2、ComfyUI、画像・動画・モーション生成、Blender と FFmpeg は、設定、固定 Adapter factory、共有能力スキーマ、Plan/Result と staging を使う追加実装の候補。依存の別環境化とモデル固有設定の外出しは設計と整合する。新しい Adapter を公開 API から任意登録する設計は採っていない。追加には factory への組み込み、専用 Runtime/worker の選択、必要な形式の検証が要る。現在のスケジューラーに個別モデルの推論 SDK を入れる必要はない。worker が staging へ直接出力する現行境界と強制できる容量上限の接続は、仕様の上限要件に対するアーキテクチャ上の空白であり T02 の修正対象。今回の他の所見は既存境界の実装または配線で説明できる。契約緩和が必要な所見は確認していない。

## リリース判定

| 用途 | 判定 | 条件・根拠 |
|---|---|---|
| 個人で mock を使う | READY WITH LIMITATIONS | loopback の単独利用、消えてもよい一時ストア、少量の試行に限る。通常の生成・閲覧を確認。永続利用は T01/T02 の修正後。 |
| 実 Stable Audio 統合 | NOT READY | T01–T05 がデータの確定、容量、準備、受付、CPU 継続に影響する。運用者による実 GPU/NVML/systemd と専用サービスの A16 資格確認も未実施。 |
| 他のローカル生成モデル統合 | NOT READY | Adapter 開発は着手可能。運用受入には T01/T02/T05 と、候補ごとの実ワーカー停止・出力上限・媒体検証が要る。 |
| 自律 AI agent の利用 | NOT READY | 実 MCP の操作と認可は通過。無人の並行投入に対する T01/T02、T04 の受付不整合、製品別接続が残る。 |
| 信頼済みプライベートネットワークからの利用 | NOT READY | ローカルのソフトウェア認可は確認。共有負荷に対する T01/T02 と、実 SSH/TLS/Host/Origin の構成受入が残る。 |

最優先は終了時の writer と flock の寿命を揃え、staging 書き込み前に容量を強制すること。続いて Stable Audio の準備窓・能力公開、GPU 取消時の CPU 独立性、進捗の回帰を追加する。A01–A17 と個別要件の結果は [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md)、OpenCode の実行指示は [OPENCODE_FIX_PROMPT.md](OPENCODE_FIX_PROMPT.md)。
