# 2f601bc 再監査の判定表

前回の監査対象は `58e1d50`、監査記録は `eac5a97`。基準仕様は `4656e7c` と idle の明確化 `08ef632`。下表の「元の条件」は前回の具体的な再現または契約差。「総合」は同じ要件を別の条件で検証した結果。証拠と次の受入は [FINDINGS.md](FINDINGS.md)、[TEST_RESULTS.md](TEST_RESULTS.md)。

## 前回の R01–R10

| ID | 元の条件 | 総合 | 今回の証拠 |
|---|---|---|---|
| R01 コールド起動・公開 schema | PASS | PARTIAL | 実 Core＋Runtime＋HTTP fixture。停止→202→1 start→資格照合→WAV、idle 後の再起動、明示的 health refresh は通過。起動直後の接続遅延 S01、通常フローの公開 schema 更新 S06。 |
| R02 binding 検証 | PASS | PARTIAL | adapter/config の unit・UUID・endpoint を不一致にした3条件で操作・接続0。Runtime の拒否が health に伝わらない S02、全体 UUID と binding 間の不一致 S03。 |
| R03 実行直前の判定 | PASS | PARTIAL | 最新 sample の外部 compute・高温・VRAM 不足で開始0と再キューを確認。欠測も開始0だが単発で FAILED/INTERNAL、S07。 |
| R04 回収帰属 | PASS | PARTIAL | 停止前の帰属が一度も取れない場合は quarantine。過去に取れた帰属が古い場合に回収成功、S04。 |
| R05 SQLite と期限 | PASS | PARTIAL | 1秒＋1.25秒 writer lock は FAILED/TIMEOUT、公開0。5.4秒の lock で FAILED/INTERNAL、公開0、S08。 |
| R06 容量 | PASS | PARTIAL | 元の同時予約、streaming intake、起動回収、KI-5 を確認。正式名への rename と走査の競合で超過、S05。 |
| R07 preview-only | PASS | PASS | FAILED/ARTIFACT_INVALID で asset と公開ファイルが0。source＋preview の Job/Asset/Inspection 適合も確認。 |
| R08 PNG 行検査 | PASS | PARTIAL | 空・短い・余分な行と不正フィルターを拒否。対応した Adam7 も通過。palette欠落201、不正deflate500、S09。 |
| R09 旧 DB の model digest | PASS | PASS | 一致は実行・backfill、不一致は MODEL_UNAVAILABLE で実行0。元々記録のない旧 backend 設定の同一性は D28 に従う運用上の境界。 |
| R10 session と来歴ログ | PASS | PASS | 200/401/403 を実 API matrix で検証。未知の親パスの原文を監査ログへ保存しない回帰も通過。 |

## A01–A17 最終ゲート

| ID | 判定 | 根拠 |
|---|---|---|
| A01 | PASS | 正本検証、route と status/header matrix、R07/R10 の以前の例外を解消。 |
| A02 | PASS | 認可、project 分離、Cookie/Origin、fixture の GUI/実 stdio 共有の標準試験。実リモートは別ゲート。 |
| A03 | PASS | 重複受付と異なる要求の競合、actor、422、202/Location。 |
| A04 | PASS | 仮想 GPU 1枠、CPU 2枠、通常の優先順序を確認。物理境界は A07/A16。 |
| A05 | PARTIAL | 各バリアと publish CAS、取消優先の既存試験。停止の帰属 S04、期限エラー S08。 |
| A06 | PASS | 監査用 Core プロセスの SIGKILL、QUEUED 再開、成功済み保持、旧 model 不一致の非実行。 |
| A07 | FAIL | 外部 compute/熱/メモリによる admit 改善。異なる GPU 観測で開始 S03、帰属欠測 S04、単発欠測 S07。 |
| A08 | PARTIAL | 部分起動・idle・reuse・障害回収の fixture は通過。S01/S04。 |
| A09 | PASS | 前回の preview-only、期限後公開を防止し、DB contention でも素材公開0。S08 は失敗理由の差。 |
| A10 | FAIL | 上限付き upload・通常の容量予約・Range・行検査は通過。競合容量の S05 と媒体検査 S09。 |
| A11 | PASS | 既存の PNG/WAV/GLB/voxel の生成・検査とブラウザー表示。任意動画の生成・正規検証は NOT IMPLEMENTED。 |
| A12 | PARTIAL | cursor、レート、静的 inactive、Retry-After を確認。診断・公開情報の S02/S06。 |
| A13 | PASS | Chromium/Firefox × 1280×900 / 480×800 の4件。 |
| A14 | PARTIAL | real stdio の12 tool、scope、構造化エラー、PNG/上限。製品固有クライアントは未検証。 |
| A15 | PARTIAL | アダプター個別と正常コールドの HTTP fixture は通過。遅い起動 S01、公開 schema S06。 |
| A16 | NOT VERIFIED | RTX 3090、実 NVML/systemd、専用の Stable Audio とキャッシュ、ピーク、外部利用者との同居・回収は未評価。 |
| A17 | PASS | ネットワークを塞ぐモデルなし fixture、正規の子プロセス、推論 import 境界、wheel の実行。 |

実 SSH/TLS、GitHub Actions、各 upstream バージョン・ライセンスは未検証。CS-01〜CS-21 全体の前回評価は [前回の判定表](../recheck-58e1d50/REQUIREMENTS_MATRIX.md) を参照。
