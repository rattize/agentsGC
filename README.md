# Creation Studio — 設計ベースライン

単一 RTX 3090 上のクリエイティブ制作サービスを設計する。ブラウザー、MCP、CLI/SDK は共通の Creation REST API を介してジョブと素材にアクセスする。アプリの実装は次の工程。

- [設計と再利用候補](docs/ARCHITECTURE.md) ・ [調査根拠](docs/RESEARCH.md) ・ [MVP](docs/MVP_SCOPE.md)
- [OpenAPI](contracts/openapi.yaml) ・ [共有型](contracts/schemas/types.json) ・ [内部インターフェース](contracts/interfaces/README.md)
- [実装計画](docs/IMPLEMENTATION_PLAN.md) ・ [作業割当](docs/TASKS.md) ・ [受入試験](docs/ACCEPTANCE_TESTS.md) ・ [実装プロンプト](prompts/) ・ [Codex 監査プロンプト](prompts/codex-audit.md)

## 仕様の静的検証

Python 3.12 以上。軽量の検証ツールのみを一時 venv に導入して実行する。

```sh
uv venv /tmp/creation-studio-spec
uv pip install --python /tmp/creation-studio-spec/bin/python \
  openapi-spec-validator==0.7.2 PyYAML==6.0.3 jsonschema==4.26.0
/tmp/creation-studio-spec/bin/python contracts/validate.py
```

実施済みの確認は OpenAPI 3.1 と参照解決、JSON Schema と例、状態グラフ、MCP 対応表、Python 3.12 用 stub 構文、既設 Stable Audio の公開 GET。アプリの E2E と実機試験は [受入試験](docs/ACCEPTANCE_TESTS.md) で定義する。
