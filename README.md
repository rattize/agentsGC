# Creation Studio

単一 RTX 3090 上のクリエイティブ制作サービス。ブラウザー、MCP、CLI/SDK は共通の
Creation REST API を介してジョブと素材にアクセスする。ComfyUI・Stable Audio・
FFmpeg/Blender は再利用し、Studio はジョブ、GPU 所有、来歴、アクセス権を一元管理する。

- [設計と再利用候補](docs/ARCHITECTURE.md) ・ [調査根拠](docs/RESEARCH.md) ・ [MVP](docs/MVP_SCOPE.md)
- [OpenAPI](contracts/openapi.yaml) ・ [共有型](contracts/schemas/types.json) ・ [内部インターフェース](contracts/interfaces/README.md)
- [実装計画](docs/IMPLEMENTATION_PLAN.md) ・ [作業割当](docs/TASKS.md) ・ [受入試験](docs/ACCEPTANCE_TESTS.md)
- [進捗](docs/PROGRESS.md) ・ [実装判断](docs/DECISIONS.md) ・ [統合手順](docs/INTEGRATION.md) ・ [引渡し](docs/HANDOFF.md)

## 現在の実装状態（モデルなし段階）

実装済み:

- **Core**: FastAPI、SQLite（WAL・バージョン付きマイグレーション）、Cookie/Bearer
  認証、scope とプロジェクト認可、Idempotency-Key、永続ジョブキュー、
  interactive fairness、取消、再起動回復、素材の原子的配置・Range 配信・検査、
  署名付きカーソル、レート制限。
- **Runtime**: ホスト `flock`、管理 unit の回収と隔離、fake/`nvidia-smi` 観測、
  入場判定（外部 compute・VRAM・温度・欠測）、フェンス、warm 再利用、idle 停止、
  OOM/クラッシュ/タイムアウト/取消の回収。
- **Backends**: 決定的な PNG/WAV/GLB/voxel mock（同一 seed/prompt → 同一 SHA）、
  `simulate=ok|failure|crash|oom|stall`、波形プレビュー、無効化既定の
  Stable Audio HTTP アダプター（`httpx.MockTransport` fixture で検証）。
- **Web**: React/Vite/TypeScript の GUI（ログイン、Generate、Jobs、Assets、
  Models & Backends、GPU、Settings、PNG/WAV/GLB/voxel ビューアー）。
- **MCP**: 公式 Python SDK の stdio サーバー `creation-mcp`（12 ツール）。
- **Tests**: 受入 A01–A15・A17 の追跡表、mock E2E、故障・競合・再起動、
  MCP stdio、CI。

未実施（別工程）:

- **A16 実機**: 実 GPU / NVML / systemd / Stable Audio の受入。手順は
  [GPU](docs/GPU_LIFECYCLE.md)、[受入](docs/ACCEPTANCE_TESTS.md)、
  `ops/runtime/README.md`、`ops/stable-audio/README.md` に記載。実機検証は主張しない。
- 実 Stable Audio 生成（運用者が用意する専用インスタンスが必要。既存サービスは変更しない）。
- A13 のブラウザー実機記録はローカルで Chromium 160 と Firefox 162 により実施済み
  （Playwright は任意導入で、CI には含めない）。
- 物理ファイル GC（tombstone 後の回収）と、契約改訂が必要な
  `interrupted` エラーコード。

## セットアップと標準コマンド

Python 3.12 と [uv](https://docs.astral.sh/uv/) を使用する。標準テストは
CUDA・モデル重み・外部ネットワーク・既存サービスを使わない。

```sh
uv sync --locked --extra test

# Core / Runtime / Backends / 統合試験
uv run pytest tests/core tests/runtime tests/backends tests/integration

# 全試験（MCP stdio E2E を含む。ブラウザー試験は opt-in）
uv run pytest
```

### サーバー起動

```sh
CREATION_DATA_DIR=var CREATION_CONFIG=config/studio.yaml CREATION_PROFILE=mock \
  uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
```

- `CREATION_PROFILE=mock`: 実制御面 + 決定的 mock バックエンド + 仮想 GPU。
- `CREATION_PROFILE=fake-api`: クライアント開発用の契約準拠 fixture API（DB/推論なし）。
- `CREATION_PROFILE=managed`: 運用者設定。[config/managed.example.yaml](config/managed.example.yaml)。

開発用の固定トークンは [config/tokens.example](config/tokens.example) にあり、
設定ファイルには SHA-256 digest だけを置く。digest は平文を argv に残さず
stdin から生成する:

```sh
printf '%s' "$CREATION_TOKEN" | python -m studio.core.config digest
```

### GUI

```sh
cd web && npm ci && npm run build && npm test
```

`web/dist` が存在すれば Core が同一オリジンで配信する（`/v1` は常に API が優先）。
開発時は `npm run dev`（Vite の `/v1` プロキシ、ポート 5173）を使う。

### MCP

```sh
cd mcp && uv sync --locked && uv run pytest
```

`creation-mcp` は `CREATION_API_BASE` と `CREATION_TOKEN_FILE`（トークンを書いた
0600 ファイルのパス）だけを受け取る。クライアント設定例は
[mcp/clients/](mcp/clients/) にある。

### curl での操作例

```sh
API=http://127.0.0.1:8765
TOKEN=fixture-operator-token-0000000000000001

# セッション cookie（ブラウザー相当。Origin は設定の許可リストと一致させる）
curl -s -c /tmp/studio.cookies -X POST "$API/v1/session" \
  -H 'content-type: application/json' -H "Origin: $API" \
  -d "{\"token\":\"$TOKEN\"}"

# Bearer でモデル一覧と GPU 状態
curl -s "$API/v1/models" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/gpu" -H "Authorization: Bearer $TOKEN"

# 生成を受理し、完了までポーリング
JOB=$(curl -s -X POST "$API/v1/jobs" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -H 'Idempotency-Key: curl-example-0001' \
  -d '{"project_id":"demo","model":{"id":"mock-image","version":"1"},"parameters":{"prompt":"sunrise","seed":12}}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -s "$API/v1/jobs/$JOB" -H "Authorization: Bearer $TOKEN"

# 成果物のメタデータとバイト（Range 可）
ASSET=$(curl -s "$API/v1/jobs/$JOB" -H "Authorization: Bearer $TOKEN" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["artifact_ids"][0])')
curl -s "$API/v1/assets/$ASSET" -H "Authorization: Bearer $TOKEN"
curl -s "$API/v1/assets/$ASSET/content" -H "Authorization: Bearer $TOKEN" -o /tmp/asset.png
curl -s -H "Range: bytes=0-15" "$API/v1/assets/$ASSET/content" \
  -H "Authorization: Bearer $TOKEN" -o /tmp/asset.part
```

`Authorization` と cookie は併用しない。cookie を使う変更系は完全一致の
`Origin` が必要で、Bearer は Origin 不要。

## 仕様の静的検証

```sh
uv venv /tmp/creation-studio-spec
uv pip install --python /tmp/creation-studio-spec/bin/python \
  openapi-spec-validator==0.7.2 PyYAML==6.0.3 jsonschema==4.26.0
/tmp/creation-studio-spec/bin/python contracts/validate.py
```

## リポジトリ構成

```
studio/          Core（api, core, storage, contracts）と Runtime / Backends の境界
migrations/      バージョン付き SQL マイグレーション
config/          開発・運用の設定例
contracts/       公開 API と内部境界の正本（変更手順あり）
web/             React/Vite GUI（独立した npm ロック）
mcp/             stdio MCP サーバー（独立した uv ロック）
tests/           core / runtime / backends / integration / e2e
ops/             systemd unit と Stable Audio の運用例
docs/            仕様、進捗、判断、統合・引渡し記録
```

## ライセンスとクレジット

Creation Studio 本体は [Apache License 2.0](LICENSE) で提供します。
フォークや改変版を公開・配布する場合は、ライセンスのコピーと該当する著作権表示を
残し、変更したファイルには変更を明記してください。[NOTICE](NOTICE) のクレジットは
配布物の NOTICE、ソース、付属文書など、ライセンス第4条で認められた場所に掲載してください。
外部の依存ライブラリやモデルにはそれぞれの利用条件が適用されます。
