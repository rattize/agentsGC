# MCP インターフェース

Python MCP SDK の stdio を用い、CLI は `creation-mcp`。stdout はプロトコルのみ。トークンファイルと `CREATION_API_BASE` を設定する。API の base は運用者が設定する HTTPS または loopback HTTP、リダイレクト無効。主要対象は OpenCode、Codex、Claude Code の stdio。対象の固定バージョンで起動・tool call・エラー変換を受入試験として確認する。 [OpenCode MCP 設定](https://opencode.ai/docs/mcp-servers/) ・ [公式 Python SDK](https://github.com/modelcontextprotocol/python-sdk)

ツール一覧と operationId は [mcp-tools.json](../contracts/interfaces/mcp-tools.json) が正。共通 `list_models(modality?)` と `get_model(model_id,version)` で capability/installation/schema/resource を得る。モダリティ別の生成ツールは置かない。型・必要項目・既定値は OpenAPI の path、query、body を反映する。

- submit_job は JobSubmit の model/project_id/parameters 等と `idempotency_key`（必須）を受け、API で生成を受理して Job（id を含む）を返す。待機とポーリングをクライアント自身が制御する。
- Job/Asset 等の成功応答を structuredContent に入れる。tool の失敗は MCP `isError` と API `Error` の構造化データ。通信失敗は sanitized UPSTREAM_ERROR。submit の通信不確定時は同じキーを使用できる。
- export_asset は asset_id を取得し、同じ認証で read を確認後、相対の download URL と media_type/bytes/sha256 を返す。ファイルを書き込む場合は REST クライアントがダウンロードする。任意のローカル書込み、アップロード元 path 指定、URL インポートは提供しない。取り込みは API または Web のファイル選択。
- inspect_asset はメタデータと相対 preview URL。オプション `inline_image: boolean=false` が true の場合、同一 API の preview asset が確認できる最初の PNG 1 枚（上限 512 KiB）のみ ImageContent に添付する。自動取得は内部の固定パスに限定。大きいバイナリは URL を返す。代表画像、波形、動画タイルや多視点画像から評価できる範囲はホストの対応モダリティに依存する。
