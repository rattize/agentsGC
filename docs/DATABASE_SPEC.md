# SQLite スキーマ設計

WAL、foreign_keys=ON（接続ごと）、busy_timeout 5 秒、synchronous=FULL。DB、staging、素材はローカル SSD に配置する。SQL マイグレーションを起動時に単一プロセスで順に適用し、破壊的変更の前に SQLite backup API でバックアップする。スキーマ変更は Core の所有。

| テーブル | 列と制約の要点 |
|---|---|
| projects / principals / project_memberships | slug PK、プロジェクト名、主体 role と scope、(project_id, principal_id) PK。管理ファイルと照合し、参照済みプロジェクトと主体は無効化を用いる。 |
| sessions | hash PK、principal FK、発行と期限。主体無効化を認可時に確認。 |
| jobs | UUID PK、project/principal FK、単調な受付連番 UNIQUE、固定モデル参照と構成 digest・JSON、正規化された request JSON、state、priority、revision、wait_reason、progress JSON、error JSON、fence NULL 可、待機期限・created/updated UTC。INDEX(lane,state,priority,accept_seq)、INDEX(project_id,accept_seq DESC)。 |
| job_inputs | job/asset FK、ordinal、(job_id,ordinal) PK、(job_id,asset_id) UNIQUE。非終端ジョブの参照を削除・GC から保護。 |
| slots / lane_policy | slot_id PK（gpu:0、cpu:0、cpu:1、remote:0）、lane、job_id UNIQUE NULL可、fence UNIQUE NULL可、両方の NULL が一致。lane_policy は lane PK と連続 interactive 回数。 |
| idempotency | (principal_id, operation, key) PK、request_sha256、job_id または asset_id の一方を FK で保持。MVP は対象行とともに保持。 |
| assets | UUID PK、project FK、job nullable FK、ordinal、モデル/リビジョン、形式・MIME・来歴・role・mock・サイズ・SHA-256・ファイル名・パラメータ・prompt・seed、private storage key UNIQUE、tombstone_at、created_at。UNIQUE(job_id,ordinal)、list 用 INDEX(project_id,created_at,id)。 |
| asset_parents / asset_tags / asset_inspections | 親子ペア PK、同一 project、親必須。タグ (asset_id,tag) PK と tag index。検査 (asset_id PK, metadata_json) と派生プレビュー参照および種別。 |

書き込みは短い `BEGIN IMMEDIATE` と CAS。API は状態・キュー枠・参照存在に依存する条件をトランザクション内で再検証。モデル定義は管理ファイルに置き、ジョブに固定スナップショットを記録する。定義更新後に一致する runtime/定義が利用できない queued job は MODEL_UNAVAILABLE に終端。GPU 観測はメモリ上で保持する。来歴のため素材・ジョブの行を保持し、ファイル GC は非公開 tombstone と orphan のみを対象にする。

DB とバイナリのバックアップは Studio を停止して組を取得する。リストは keyset pagination。ジョブは受付連番降順、素材は created_at/id 降順、設定一覧は ID とバージョン昇順。cursor に順序キーと照会条件を含め、HMAC で改ざんを検出し、再検証した権限範囲に適用する。
