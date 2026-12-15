# Creation Studio 独立実装監査

## 結論

コード `2bac20c` は、一時ストアで個人が mock の制作フローを試せる。実ワーカー接続、保存データを伴う常用、自律エージェントの無人運用への進級は見送る。停止後に旧書き手が新所有者のストアを更新できる U01 がリリースを止める。Stable Audio の実環境を有効化する前に U03/U04 を、staging に直接出力するワーカーを追加する前に U02 を閉じる。[所見](FINDINGS.md)

## 対象と履歴

仕様ベースライン `4656e7c`、GPU idle 条件の追記 `08ef632`、前回監査の対象 `0d9a9ea`、修正基点 `bfabccd`、最終実装 `2bac20c`、ゲート記録のみの HEAD `e5e0b10` を照合した。開始時の `main` には 27 個の worktree があり、ローカルに未マージのブランチは表示されなかった。未追跡の `audit/recheck-2bac20c/verify.py` が存在した。既存ファイルはそのまま保存した。

基点からの差分は 302 ファイルで、Core/Runtime/Backends、3 SQL マイグレーション、設定/運用例、MCP、Web、試験/CI、過去の監査記録および依存ロックが追加された。契約の差分は 0。既存仕様に対する主な増分は GPU idle 受入、修正判断、実装手順と操作例。最終コードと文書 HEAD の差分は `docs/REMEDIATION_PROGRESS.md` のみ。実装担当の引渡しとゲート記録は参考にし、実行結果と反証を今回の判定の根拠にした。[原仕様と受入表](REQUIREMENTS_MATRIX.md) · [実装報告](../../docs/REMEDIATION_PROGRESS.md)

## 機能と構造

- **REST・永続化・素材** リクエストと応答、認可、冪等再送、SQLite マイグレーション、job のキュー・実行・進捗・取消、来歴付き素材の公開・取得・検査が統合試験で動作する。PNG/WAV/GLB/voxel-json の実バイトを既存の独立パーサーとブラウザーで確認した。動画は任意で、現行 registry に生成モデルがなく、Web の再生分岐のみを確認した。[REST 統合試験](../../tests/integration/test_api_flow.py) · [試験結果](TEST_RESULTS.md)
- **ランタイムと信頼性** SQLite の slot、GPU のホストロック、fence、固定 UUID と専用 unit の帰属を持つ。模擬環境では外部 compute、VRAM、温度、欠測、OOM、取消、idle、reuse、隔離、SIGKILL の回復を確認した。停止待ち中も CPU レーンは進む。U01 の SQLite と staging、U05 の進捗競合を追加で再現した。標準スイートは SQLite 競合試験 1 件が失敗し、別診断でも writer 待ちの間にイベントループが止まることを確認した（U06）。NVML は外部活動の観測であり、外部プロセスが後から開始することを排他できない。[GPU 仕様](../../docs/GPU_LIFECYCLE.md) · [プロセス回復試験](../../tests/integration/test_process_lifecycle.py)
- **セキュリティ** トークン digest と scope、project 分離、Cookie と Origin、Host、レートと受付上限、危険な媒体・パスの拒否は標準試験に含まれる。unit 操作は運用者設定に束縛され、固定 argv と `shell=False` を使う。公開 API に任意コマンド、任意配置先、外部 URL のインポートはない。現実の残存リスクは停止時の排他 U01 と直接出力が共有ディスクを消費する U02。実運用の SSH/TLS、運用資格情報、物理停止は未確認。[認証試験](../../tests/integration/test_api_flow.py#L80) · [unit 制御](../../studio/runtime/units.py#L218)
- **Web** 1280×900 と 480×800 の Chromium/Firefox で、ログイン、生成、job 進捗と取消、共有素材、画像、音声再生、GLB orbit と voxel を試験した。別に model/backend 診断画面と模擬 GPU の手動更新を操作した。制作物の確認・再利用を行う画面として使える。カタログ登録と設定変更は運用ファイル経由。詳細なアクセシビリティ実機確認、任意動画と実 GPU の表示は追加の検証対象。[Chromium 画像](screenshots/chromium-mock-image-1280x900.png) · [Firefox voxel](screenshots/firefox-mock-voxel-480x800.png)
- **MCP** 実 stdio で初期化、12 tool、能力情報、送信・読取り・取消、認証エラー、素材のエクスポートと inline PNG の上限を再実行。ツールは REST を使い、状態管理を別に実装していない。エージェントの stdio 送信をブラウザーで表示し、同じ素材の ID、メタデータ、バイト数、SHA-256 を照合した。製品別クライアントでの接続は未検証。[実 stdio 試験](../../tests/e2e/test_mcp_stdio.py)
- **拡張性** 固定 factory、運用者設定のモデル/資源プロファイル、共有 schema、Plan/Result と独立した推論環境が追加モデルの接続点を提供する。Stable Audio の fixture は HTTP 統合経路の実例。ComfyUI の固定ワークフロー、TRELLIS.2 の別プロセス、動画・モーション、Blender/FFmpeg の CPU 変換には個別の Adapter、媒体検査、実測と運用者の配置が要る。直接出力に強制可能な予算を設ける際、staging の現在のパス受渡しだけでは足りず、契約設計も検討対象となる。[バックエンド契約](../../docs/BACKEND_SPEC.md) · [Runtime 契約](../../contracts/interfaces/runtime.pyi)

## 試験品質

OpenAPI は実レスポンスの status と必須ヘッダーまで照合し、ブラウザーは対象 ID を追跡して PNG のデコード、音声の再生時刻、GLB の操作、voxel の描画を assert する。実 stdio と実プロセスの試験が、fixture のみを通ってしまうリスクを下げている。voxels は小画面の Firefox キャプチャで暗い表示だった。描画有無の判定と視認性評価には別の証拠が要る。

改善が必要なのは障害バリアの位置と外部 fixture の粒度。既存の T01 は最終的な DB commit の入口や猶予切れを、T03 は実 HTTP の小分けの応答を、T04 は確認済み状態からの失敗 probe を、T06 は別スレッドでの marker 期限切れを覆っていなかった。最小回帰は各所見に記載した。SQLite の競合試験の失敗も別途記録した。[試験結果](TEST_RESULTS.md)

## 最終判定

| 用途 | 判定 | 根拠 |
|---|---|---|
| 個人の mock 利用 | READY WITH LIMITATIONS | loopback と使い捨てストアでの試用。永続データを使う常用は U01 の解消後。動画は任意で未提供。 |
| 実 Stable Audio 接続 | NOT READY | U01/U03/U04 が残り、A16 と実資格情報の検証も未実施。 |
| 追加のローカルモデル | NOT READY | 拡張点は実装済み。U01 と直接出力ワーカーを受け入れる U02、各モデルの物理ゲートが残る。 |
| 自律エージェント利用 | NOT READY | REST と実 stdio で対話的な mock フローは通る。無人運用で依存するストア排他と観測値の正しさに U01/U04 が残る。 |
| 信頼できるプライベートネットワーク経由のアクセス | NOT VERIFIED | ループバックと設定のソフトウェア検証は通過。実 SSH/TLS、他ホストからのアクセスと運用者の構成は未試験。 |

OpenCode はまず U01、並行して U03/U04 を修正する。U05/U06 は Core の回帰に含め、U02 を直接出力ワーカーの導入条件とする。[修正計画](REMEDIATION_PLAN.md) · [OpenCode 用プロンプト](OPENCODE_FIX_PROMPT.md)
