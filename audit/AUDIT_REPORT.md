# Creation Studio 独立実装監査

基準コミット `4656e7c`、監査対象 `a6073a2`。判定日 2026-12-14。

## 結論

Creation Studio は単一サーバー上の制作制御面として機能する。実 Uvicorn、SQLite、MCP stdio、ブラウザーを使い、agent が生成した画像、音声、GLB、ボクセルを operator が同じ ID で扱えることを確認した。契約検証、Python 374 件、MCP 101 件、Web 34 件、型チェックと本番ビルドは通過した。MCP の 101 件には、実際の preview サイズ上限を検証できていない試験が一件ある。

**実モデルと無人運用のリリースは保留。** GPU の回収を証明できない場合や起動成否が不明な場合にも先に進む経路がある。同じストアで二つ目の Core を起動すると元の実行中ジョブが中断される。実行期限を越え、形式が誤った成果物でも成功登録できる。既定手順で直接配信した GUI にはログインできない。 [FINDINGS.md](FINDINGS.md)

## 実装範囲と差分

全 7 worktree の status を読み取り、すべて clean を確認した。 `impl/core` `e2feb2b`、`impl/runtime` `cc7033f`、`impl/backends` `796c2d9`、`impl/frontend` `7a79acd`、`impl/mcp` `05240b0`、`impl/tests` `c641ba0` はすべて main の祖先。基準以降は 22 commits、190 files、40,578 insertions / 8 deletions。未マージのブランチや作業変更は見つからなかった。

差分は実装基盤 `8e4ee8e`、担当ブリーフと決定 `1957abd`/`5f0991c`、担当 6 ブランチ、統合修正 `3d7e053`/`188bd84`/`92e0afc`/`c45a838` と `b2cfc4d`、A13 スモーク `a6073a2`。各担当の変更は概ね TASKS の担当パスに沿う。Tests の履歴には main の取り込みがあり、統合担当の変更は元のコミットの所有範囲で確認した。 `git diff 4656e7c -- contracts` は空。 `08ef632` の A08/A16 と GPU lifecycle は idle の要件と試験を明確化した。

`prompts/codex-audit.md` と `docs/AUDIT_CHECKLIST.md` を適用した。HANDOFF、PROGRESS、DECISIONS、既知問題と受入対応表、MCP 製品別の記録は調査の手掛かりとした。物理 GC が仕様上延期可能とする記録は元の ASSET_SPEC と食い違う。upstream interrupted は本文と shared ErrorCode の矛盾で、UPSTREAM_ERROR は正本に従う暫定処理。idempotency の「原要求」と正規化形の同値性は保守判断を要する。 [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md) · [FINDINGS.md](FINDINGS.md)

## 機能、信頼性、セキュリティ

REST を共有境界にした判断、SQLite のフェンスと CAS、閉じた Adapter factory、同一オリジン Web、stdio MCP の分割は維持できる。監査用 Core を SIGKILL すると、実行中 2 件は INTERRUPTED、待機は再開、成功済みは保持された。別 Core が同じ DB を開いた場合にも復旧処理が走り、定義が変わった待機ジョブがそのまま実行される。

仮想 GPU のスロットとフェンスは単独環境で排他を確認した。物理 GPU は未使用。外部 PID に直接シグナルを送る経路はコードに見当たらず、停止経路は設定された systemd unit に向く。Stable Audio の backend unit と実際の primary unit の関連付けがない。GPU 観測は nvidia-smi 経由のスナップショットで、外部の CUDA 利用を制御する仕組みはない。観測失敗を空と扱う経路、失敗後の起動所有の喪失、idle 期限競合を修正してから A16 に進む。

401/403/404、scope、project、cookie のローテーション、Bearer と cookie の分離、cursor 改ざん拒否は既存試験で確認した。公開のモデル登録・shell・任意 URL import の入口は見当たらなかった。複数の自律エージェントを許可する場合は、入力サイズを読み取り中に制限し、登録前にファイル内容を検証し、ワーカーのワークスペースと素材原本を分離する必要がある。Host/Origin の既定と秘密ファイル・ログも修正対象。 [FINDINGS.md](FINDINGS.md) · [TEST_RESULTS.md](TEST_RESULTS.md)

## フロントエンドと MCP

GUI は Dashboard、生成、Jobs、Assets、Models & Backends、GPU、Settings が動作する。画像のデコード、音声の再生、GLB のマウス orbit、voxel canvas を Chromium と Firefox で確認。運用者のモデル設定を編集する UI は MVP 外。同梱設定と README のポートが揃わず、既定ではログイン 403。狭幅で既存スモークが過去の別素材を選ぶ揺れがあり、固定 ID のプレビュー検証では通過した。ログイン導線、状態の信頼性、素材検査・来歴を優先して修正する。 [TEST_RESULTS.md](TEST_RESULTS.md)

MCP は同じ REST を呼び、実 stdio で discovery、モデル取得、送信、進捗、取消、inspect/export、認可とエラーを確認した。ツール説明の非同期受付・再送方針は適切。submit のモデル指定条件が公開 schema に表現されず、音声波形 PNG が inline 添付から除外される。OpenCode、Codex、Claude Code の製品別ツール実行は監査では再試験していない。 [FINDINGS.md](FINDINGS.md) · [TEST_RESULTS.md](TEST_RESULTS.md)

## モデル統合の評価

| 統合先 | 拡張経路と先に必要なこと |
|---|---|
| Stable Audio 3 | HTTP Adapter と既存 fixture で POST 1 回、poll、取消、WAV を確認。専用 unit/endpoint の対応、cache・revision・duration の突合、所有と回収、実機 A16 が必要。別 unit、token、保存先と既存 cache の read-only マウントが前提。 |
| TRELLIS.2 | GLB は API・UI で利用可能。隔離 venv と固定版の native/HTTP Adapter、glTF 拡張・mesh/texture の制限、VRAM の実測が必要。scheduler にモデル分岐を追加する必要はない。 |
| ComfyUI／画像 | 固定 workflow と型付き入力 allowlist の HTTP Adapter。承認済みノード、prompt_id と成果物の対応、専用 unit への取消または回収が必要。PNG export と schema form は利用可能。 |
| 動画・モーション | modality と汎用 schema を利用可能。動画の import/validation/生成は未実装。モーションは形式・骨格・時間単位の合意と検査・preview を先行する。 |
| Blender/FFmpeg | CPU 変換レーンと asset ID の親リンクが利用可能。専用 CPU プロセス、固定 argv、readonly inputs、制限された temp と実行時間・メモリ・ネットワークを先に実装する。 |

基準調査の upstream revision とライセンスは文書記録として確認した。専用インスタンスの実バージョン、各ウェイト、カスタムノード、モデルや同梱物の配布条件は再検証していない。 [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md)

## 最終判定

| 対象 | 判定 | 条件・阻害要因 |
|---|---|---|
| mock での個人利用 | **READY WITH LIMITATIONS** | 単一 Core、loopback、一時ストア、ポートに合う Origin、手動監督下の試作に限定。既定ログイン、破損受理、容量回収、二重起動を修正するまで、永続素材の保管や継続運用は保留。 |
| 実 Stable Audio 統合 | **NOT READY** | unit 対応、回収、上流の schema と診断がリリースを阻む。実機 A16 は **NOT VERIFIED**。 |
| 追加のローカル生成モデル | **NOT READY** | 隔離ワーカー、モデル定義の不変性、複数 unit のライフサイクル、成果物検査が必要。 |
| 自律 AI エージェント利用 | **NOT READY** | 無人運用には入出力の制限、永続キューの再起動整合、期限と停止、MCP 検査の正確性が必要。 |
| 信頼済みプライベートネットワークでのリモート利用 | **NOT READY** | 既定 Host/Origin、実読取上限、ローカルファイル権限の修正と、SSH または TLS/proxy の構成試験が必要。 |

P0 の Core 所有、Runtime の回収・起動・unit 対応を最優先にする。入出力の境界、同梱 Web 起動手順、ジョブの期限と設定固定を並行して進め、P0/P1 の回帰試験を通した統合版を運用者の許可条件を満たす A16 に進める。 [REMEDIATION_PLAN.md](REMEDIATION_PLAN.md) · [OPENCODE_FIX_PROMPT.md](OPENCODE_FIX_PROMPT.md)
