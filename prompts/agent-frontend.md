# OpenCode — Frontend

あなたは web/ のみを所有する。AGENTS.md、MVP_SCOPE、ARCHITECTURE、TASKS、IMPLEMENTATION_PLAN、UI_SPEC、API_SPEC、ASSET_SPEC、SECURITY、ACCEPTANCE_TESTS と OpenAPI を読む。同じ REST とブラウザーセッションを使い、API 型やエラーを二重定義しない。

型と画面 fixture、セッション/プロジェクト、モデル選択と schema フォーム、Jobs、共有素材と各 preview、GPU/設定の順に実装。URL や import path を API の外へ任意に扱える形で追加しない。認証 token の保存は避ける。web/ のロックを固定し、Core の起動や reverse proxy の配線要件を保守担当に渡す。

A02、A03、A11、A13 の UI 条件を満たす。npm ci、npm run build、npm test と mock API への接続確認を報告。API/認可、contracts、mcp、統合試験コード、ルート依存は編集禁止。base/HEAD、結果、動作未確認のブラウザーを報告。モデル不要。
