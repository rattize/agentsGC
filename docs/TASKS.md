# ファイル所有と作業パッケージ

全員の共通必読は AGENTS.md、MVP_SCOPE、ARCHITECTURE、IMPLEMENTATION_PLAN、ACCEPTANCE_TESTS、自分の prompt。下のパスだけを編集可能。Core 以外は root の依存、lock、entrypoint、設定例の直接変更を禁止。全員が契約と他担当のファイルを変更する場合は変更手順を使用する。

| 担当とブランチ | 追加必読・所有範囲 | 提供 / 消費 / 依存順 | 受入と必須テスト |
|---|---|---|---|
| Core `impl/core` | API、DB、JOB、ASSET、SECURITY。 `studio/{api,core,storage,contracts}/`、`studio/app.py`、`studio/__init__.py`、`migrations/`、`config/`、`tests/core/`、root `pyproject.toml`・`uv.lock`・`.gitignore` | 波0 API fake/設定/型 → migration → 認可/受付 → dispatcher → recovery/storage → 配線。提供 ASGI と REST、消費 Runtime と catalog factory。 | A01–A06、A09–A12、A17。DB/ファイル故障注入、認可、upload、CAS、起動回復。 |
| Runtime `impl/runtime` | GPU、JOB、BACKEND、インターフェース。 `studio/runtime/`、`ops/runtime/`、`tests/runtime/` | factory → fake NVML / clock → ロック/フェンス → managed unit/NVML → stop/reconcile。消費 Adapter map。Core に Runtime を提供。波0 の import 境界から着手。 | A04–A08、A16。2 重起動、冷/温、OOM、外部 PID 無変更、quarantine。 |
| Backends `impl/backends` | BACKEND、ASSET、GPU、RESEARCH、インターフェース。 `studio/backends/`、`tests/backends/`、`ops/stable-audio/` | Adapter map → deterministic mock → fixture worker → Stable Audio HTTP fixture → 実機用設定例。Runtime の契約を消費。既存ローカルリポジトリ変更禁止。 | A07、A08、A11、A15–A16。バイト再現、上流 409/429、取消、破損、POST 応答喪失。 |
| Frontend `impl/frontend` | UI、API、ASSET、SECURITY。 `web/` | API 型と fixture → auth/profile → generation/jobs → assets/previews → models/GPU/settings。Core の同一オリジン REST を消費。 | A02、A03、A11、A13。型チェック、ビルド、UI エラーとキーボード操作。 |
| MCP `impl/mcp` | MCP、API、SECURITY。 `mcp/` | HTTP client/auth → tool mapping → preview/transport → docs/launcher。Core の REST を消費。 | A01、A02、A14。サブプロセス stdio smoke と error parity。 |
| Tests `impl/tests` | 全契約、受入、GPU、JOB、ASSET、SECURITY。 `tests/integration/`、`tests/e2e/`、`.github/workflows/` | contract test → mock E2E → 障害・競合 → browser/MCP → opt-in 実機テスト。公開 API と実運用起動境界を消費。 | A01–A17 の追跡表と再現コマンド。アプリコード、ロック、デプロイ設定を変更禁止。 |

## 波 0 の固定された配線

Core は `studio.contracts.runtime` と `studio.contracts.adapter` に stub と同じ署名を置く。質問が発生しやすい factory の名前と引数は以下で固定する。全て同期 factory、外部 I/O は後の async method で行う。

- `studio.backends.build_adapters(settings: Mapping[str, Mapping[str, object]]) -> Mapping[str, Adapter]`。Core の設定の `backends` を渡す。キーは backend slug、値は type とその固有設定。Backends が mock/backend 固有設定と fixture の宣言を所有。
- `studio.runtime.build_runtime(settings: Mapping[str, object], adapters: Mapping[str, Adapter]) -> Runtime`。Core の設定の `runtime` を渡す。Runtime が GPU mode と UUID、lock path、ユニット名の宣言を所有。Runtime.start/close は ASGI lifespan から呼ぶ。
- `studio.app:app` と `studio.app.create_app(*, data_dir: Path, config_path: Path, profile: str) -> FastAPI`。fake-api はテスト専用で、認可要求・スキーマ準拠 fixture を提供。標準 mock は同じ正規 API と DB を起動。Core が fake-api と mock の標準設定を維持し、各担当の固有設定は所有先の例を参照する。
