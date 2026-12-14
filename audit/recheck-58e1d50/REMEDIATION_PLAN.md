# 再監査後の修正計画

`58e1d50` を対象実装とし、再監査以降の main を起点にする。前回の修正を維持し、以下の未解決境界に集中する。受入の期待値は [FINDINGS.md](FINDINGS.md) と [verify.py](verify.py) を参照。

| パッケージ | 優先度・所見 | 所有と依存 | 修正・回帰受入 |
|---|---|---|---|
| F1 Core/Stable Audio の接続と診断 | P0、R01–R02 | Core は `studio/app.py`、`studio/core/{container,registry,jobs}.py`、`studio/api/catalog.py` と設定。Backends は `studio/backends/stable_audio/` と運用例。F2 と unit state と入場・load の順序を合意。 | 不一致時は管理操作と対象 health 接続が0。正常な冷状態は安全に受付。fixture による REST 202→unit start→health/load→WAV の順序、idle 後の再起動、復旧、公開上限と既定値を同じ Core で検証。 |
| F2 Runtime 入場と回収 | P0、R02–R04 | `studio/runtime/`、`tests/runtime/`。アプリの wiring は F1 を担当する Core が変更。 | 最新 sample を start/reuse の直前に評価。停止前の cgroup 帰属が不明で残存 context を識別できない場合は隔離。各条件を単独で注入し、start/load/run 0 または quarantine。 |
| F3 永続キューと公開トランザクション | P1、R05/R07/R09 | `studio/core/{jobs,dispatch,assets,db}.py`、`tests/core/`。F4 と publish/容量 API とファイル破棄の入口を先に合意。 | actual writer contention 下で期限と取消を守る。preview-only の候補は終端前に拒否。旧 DB の変更済み model は実行しない。FAILED/TIMEOUT、FAILED/ARTIFACT_INVALID、FAILED/MODEL_UNAVAILABLE と asset 0 を検証。 |
| F4 容量と媒体 | P1、R06/R08、CS-20 残件 | `studio/storage/`、`studio/core/media.py`、`studio/api/assets.py`、対象の core tests。 `studio/core/assets.py` の共同変更は F3 と調整。 | 共通容量予約と回収、対応 PNG のスキャンラインを検査。実想定の読み取り量を低い上限で検証。未知 parent path を記録する場合はパスを保持しない。受入で容量超過・不完全画像を拒否し、既存 integrity と GC を保持。 |
| F5 QA と契約の裁定 | P2、R10 と横断回帰 | `tests/integration/`、`tests/e2e/`、既存 CI。R10 の変更は保守担当が先に契約手順で裁定。 | 現在の 583/123/54 と browser の4条件を維持し、追加の診断条件を始めから失敗する回帰に組み込む。R10 の宣言と実際を揃える。 |

最大3担当で並列に進める。F1 と F2 の interface と設定スキーマを先に合意し、並行できる F3 のテストを進める。F4 の入出力変更が F3 と同じ Core ファイルに入る場合は所有者が一緒に統合する。P0/P1 の model-free acceptance を満たした版だけを A16 の別工程の対象とする。
