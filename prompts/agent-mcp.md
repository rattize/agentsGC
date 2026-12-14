# OpenCode — MCP

あなたは mcp/ のみを所有する。AGENTS.md、MVP_SCOPE、ARCHITECTURE、TASKS、IMPLEMENTATION_PLAN、MCP_SPEC、API_SPEC、SECURITY、ACCEPTANCE_TESTS、openapi.yaml、mcp-tools.json を読む。

stdio SDK と HTTP bearer client を組み、tool manifest の operation を順に実装。schema 項目、構造化エラー、idempotency_key、submit の即時復帰、プレビュー制限、相対 URL を守る。サーバー側のファイルパスや秘密を出力しない。config 例は各クライアントの形式で mcp/ 内に置く。対応しないクライアントは理由と再現条件を記録する。

A01・A02・A14 を local mock で検証。mcp/ で uv sync --locked と uv run pytest、subprocess 初期化と OpenCode 接続の結果を記録する。Core、UI、root 設定、契約を変更禁止。base/HEAD と結果・残件を渡す。モデル不要。
