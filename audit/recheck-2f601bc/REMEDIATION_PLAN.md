# 2f601bc 監査後の修正計画

監査対象 `2f601bc`。技術的根拠と再現は [FINDINGS.md](FINDINGS.md)、[verify.py](verify.py)。仕様基準は `4656e7c` と `08ef632`。元の R01–R10 回帰を維持する。

| パッケージ | 優先度・所見 | 担当・依存 | 完了条件 |
|---|---|---|---|
| G1 管理設定の検証と GPU 所有 | P0、S02–S04/S07 | Runtime は `studio/runtime/`、Core は `studio/app.py` と `studio/core/container.py`。G2 に確定済み binding と寿命を渡す。 | worker/observer/lock の GPU UUID が一致。拒否された設定は stop/start/HTTP 0。停止直前の帰属不足は隔離し、副作用前の観測欠落は再キューと回復で確認する。 |
| G2 HTTP readiness と公開 capability | P0/P1、S01/S06 | Backends は `studio/backends/stable_audio/`、`ops/stable-audio/`。Core が registry/catalog/submit を統合。G1 の所有と入場の形を受領。 | unit が先に active になっても、期限内に HTTP が回復すれば正常生成。永久欠測・取消・資格不一致では単発または無送信で閉じる。load 後の REST/MCP 上限が直ちに一致。 |
| G3 ストア容量・媒体・期限 | P1、S05/S08/S09 | Core の `studio/storage/`、`studio/core/{media,db,dispatch,assets}.py`、`studio/api/assets.py`、対応テスト。 | 予約から publish まで rename や staging を含めたバイト上限を維持。メディア整合性と拒否理由を保証。busy 後に期限を守り、取消順序と公開0を観測。 |
| G4 横断 QA | P1、全件 | `tests/integration/` と `tests/e2e/`。G1–G3 の変更を取り込む。 | [追加診断](TEST_RESULTS.md) を回帰にし、managed 相当の fixture と real SQLite、real stdio で実行。従前の受入と browser 2系統を維持。 |

同時に最大3担当。G1/G2 の前提を所有者同士で合意し、G3 は独立に開始できる。共有ファイルは Core の統合担当が調整する。P0/P1 が通過したら、A16 を運用者が承認した専用 unit・既設キャッシュで別工程として扱う。
