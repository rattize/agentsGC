# Creation REST API v1

[OpenAPI](../contracts/openapi.yaml) がパス、必須フィールド、認証方式と成功ステータスの正本。要求/応答は strict JSON を基本とし、インポートと配信はバイナリ。UTC RFC 3339、UUID は UUIDv4 の小文字正規表現、slug・バージョンはスキーマ参照。配列ラッパーは items/next_cursor。カーソル終端は null。読取は対象プロジェクトと scope を再検証する。

submitJob は 202、Location は job の相対 URL。model ID と version を明示し、parameters はモデルが返す Draft 2020-12 スキーマでサーバー検証する。許可された既定値を埋めた正規形を固定し、未定義キーと非有限数を拒否する。入力は同一プロジェクトの asset ID。存在しないモデルは 404、設定済みで利用不可は 503。GPU の一時的な待機は受付後に job に表示する。

Idempotency-Key は submitJob/importAsset で必須。ジョブのハッシュは正規化後の要求（モデル schema の既定値を適用し、オブジェクトキーを整列し、配列順を保持し、agent の `interactive` は `normal` に補正したもの）を対象とする。キー順の違い、既定値の省略、権限による priority 補正は同一要求として扱う。インポートは project、正規化した filename、raw bytes の SHA-256 を組にする。同じ主体・操作のキーでは 202/201 と元の識別子を返す（現在の状態を含む）。変更内容は 409 IDEMPOTENCY_CONFLICT。認可、入力サイズ、JSON framing は再送にも適用。元の import が削除済みなら 404 を返し、自動復元や再登録はしない。

エラーは単一 Error オブジェクト（code/message/request_id、任意 details）。フレームワークの 422 は同形に変換する。401 は認証不足、403 は機能 scope 不足、project の範囲外と存在しない対象は 404。取得・一覧の wait reason は公開 enum。GPU の全体状態から active_job_id を返す際は対象への読取権限を確認する。`external_compute_count` は strict/shared 両ポリシーで実測テレメトリを返し、GPU 状態・待機理由の enum とフィールドは変更しない。`runtime.external_compute_policy: shared` では外部 compute の存在だけで `BLOCKED_EXTERNAL` にせず、`strict`（既定）では従来どおり `BLOCKED_EXTERNAL` / `gpu_external` とする。503 は利用できない登録済みモデルまたは設定済み保存領域が満杯、429 は受付制限。再試行ヘッダは秒。

ブラウザーは表示中の非終端ジョブを 1 秒、GPU ステータスを 2 秒間隔でポーリングし、失敗時は 2–15 秒に増やす。MCP は単発リクエスト。Web/SDK は Location または id から状態を取得する。MVP は SDK 生成に使用可能な契約と curl 例を提供し、独立した SDK/CLI パッケージは後続。ファイルダウンロードは Authorization またはブラウザーセッションを同じオリジンへ送る。
