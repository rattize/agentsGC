# A16-D02 native Stable Audio — オフライン試験記録と実機準備状況

- **日付**: 2026-12-26
- **ブランチ**: `fix/recheck-ddfcf78`
- **起点**: `c8581bc`（承認済み改訂提案）/ 引き継ぎ `6eb3df9`
- **承認**: A16-D02 改訂提案 `c8581bc` を 2026-12-26 に承認済み
  （`audit/recheck-011ac66/A16_D02_SPEC_CHANGE_PROPOSAL.md` に記録）
- **公開 API/契約/DB/GPU ポリシー**: 変更なし

## コミット区分

| 区分 | SHA | 内容 |
|---|---|---|
| 仕様・承認・fixture | `024b0e7` | 提案承認記録、`BACKEND_SPEC`、`ACCEPTANCE_TESTS`、D52、README、設定例、native OpenAPI/応答 fixture |
| 実装（Core 設定） | `aad44df` | `studio/core/config.py` の `protocol` 起動前検証、実アプリ起動拒否の計測回帰 |
| 実装（Backends） | `e9116db` | `studio/backends/stable_audio/__init__.py` の native 選択・probe/load・進捗・収集・来歴、native 回帰 |
| 試験（QA 統合） | `f722b6f` | REST と実 stdio MCP の inspection 来歴回帰 |
| 試験記録 | 本コミット | 本書（オフラインゲート結果・実機準備状況） |

`docs/DECISIONS.md` と `tests/e2e/test_mcp_stdio.py` の EOF 余分空行除去も
本記録コミットに含む（内容変更なし）。

## 実装要件の対応

- `protocol: native | extended` を明示選択。省略時 `extended`。未知値・空値・
  大小文字違い・空白付き・非文字列は `load_settings` が `ConfigError`。
  実アプリ `create_app` の計測回帰で `Container`、adapter build、HTTP client
  生成、HTTP send、`Runtime.start/close`、unit start/stop がすべて 0 件。
  直接構築した `StableAudioAdapter` も client 生成前に失敗する。
- native 固定 pin: サービス revision
  `90d1df244e613a47acd01950eac78fb506695f72`、実装 revision
  `4007b6f2987bcb760626c2b4ae3e3541753984e9`、Medium
  `d4d3579395a8ac0df4ab13b5b1d7138ce7290f81`。
- ローカルの `../stablesound-service` は HEAD 上記 rev で作業ツリーが clean。
  その FastAPI app を推論依存を stub してオフラインで `app.openapi()` 生成した
  compact JSON の SHA-256 は
  `4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db`
  となり、提案書に記録されたライブ取得 `/openapi.json` の SHA-256 と一致。
  コミット済み `ops/stable-audio/openapi.native.fixture.json` はこの文書と
  同一内容（compact JSON ハッシュ一致を回帰テストで検証）。実機 listener は
  実装時点で待ち受けていなかったため、新たなライブ GET は行っていない。
- native は `/health` を上限の出所にせず、認証済み `/models` の一致 entry
  （id/repo/revision/cached/実装 revision/有限上限 `[0.5, 600]`）だけを採用。
  劣化観測は既存の確定済み能力を上書きしない。native の `load()` は
  `/models/load` を送らず readiness/qualification のみ。生成 POST は 1 回、
  不確実応答は再送せず `UPSTREAM_UNKNOWN`、404 等でもフォールバックしない。
- native 進捗は `queued`→`submitted`/0%、`loading`/`sampling`/`saving` を安全化
  stage に写像、`sampling` percent は `completed_steps / 実効 steps`、
  `cancelling` は終端まで継続。中断・失敗・取消のコード写像を維持。
- native 収集は succeeded job の `job_id`・実効 parameters・上流確定 seed
  （乱数含む）を照合し、documented `Artifact` の必須項目型、`artifact_id`、
  model/repo/revision/implementation revision、parameters/seed、要求形式と
  完全一致する重複なし `files[]`、正の宣言 bytes（上限内）と実ダウンロード長を
  検証。固定パス取得、WAV/OGG 独立検証、content-type、サイズ上限、
  all-or-nothing 書き込みを維持。inspection metadata に
  `digest_source: "local_sha256"` と `upstream_sha256_verified: false` を
  REST と実 stdio MCP まで確認。extended は上流 `sha256` 必須照合を維持。
- 取消は POST cancel → GET 終端確認。native は GET 404 も取消証明とせず、
  未確認・期限切れは `CLEANUP_UNVERIFIED`。外部 PID への停止なし。

## 実行コマンドと結果

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK（OpenAPI/schemas/transitions/MCP/stubs） |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | **1177 passed, 4 skipped, 2 warnings, 340.01s**（skip は browser opt-in 4 件） |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | **123 passed in 5.15s** |
| `(cd web && npm run typecheck && npm run build && npm test)` | typecheck/build OK、**13 files / 54 tests passed**、Vite chunk-size warning のみ |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | **4 passed in 60.64s** |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | All checks passed |
| `uv build --offline --wheel` | `dist/creation_studio-0.1.0-py3-none-any.whl` 生成成功 |
| `git diff --check c8581bc..HEAD` | OK |
| 対象回帰: native + 既存 Stable Audio + shared policy 一式 | **274 passed in 8.60s** |

比較基準（`2446b71` 監査時: 標準 1040 passed、MCP 123、Web 54）に対し、
既存回帰は維持し新規 native/設定/統合回帰を追加。実 stdio MCP E2E は標準
pytest に含まれ、native の実 stdio MCP 回帰 1 件も通過。

### 失敗・修正・スキップ

- 新規 native テスト作成時に fixture の JSON エンコード（NaN 注入）、
  変異適用位置、重複 kwarg のテスト不備を修正後、全件通過。
- 補助コマンド実行中にカレントディレクトリが `mcp` へ移ったため、Web/ruff/
  wheel/diff チェックをリポジトリルートから再実行し、最終結果を上表に記録。
- EOF の余分空行 2 件を除去（本記録コミット）。
- 標準実行の browser 4 skip は opt-in のため別実行で 4 passed。
- 実 GPU/実サービスを必要とする試験は標準ゲートに含めず未実行。

## 実機受入（A16 native）の準備状況 — 未実施

読み取り専用確認のみ実施し、サービス・unit・外部プロセス・設定の変更、
生成要求、起動/停止は一切行っていない。

| 項目 | 確認結果 |
|---|---|
| GPU | `nvidia-smi`: NVIDIA GeForce RTX 3090、UUID `GPU-7b1ae4af-ad3c-dcc4-fca1-0255b8fc7ce0`、24576 MiB 総量 / 23436 MiB 空き / 49°C |
| 既存モデルキャッシュ | `../stablesound-service/models/stable-audio/models--stabilityai--stable-audio-3-medium/snapshots/d4d3579395a8ac0df4ab13b5b1d7138ce7290f81/model_config.json` が存在（読み取り専用利用可能な内容、未変更） |
| 既存 Stable Sound/ComfyUI | 実装時点で 8321/8188 の待ち受けなし、該当 systemd unit なし。変更・停止・起動・生成は未実施（既存サービスの GET 正常性再確認は listener 不在のため未取得） |
| 専用 loopback サービス | **不足**: 別ポートの未改変 Stable Sound 専用インスタンスが未起動・未用意 |
| 専用 token | **不足**: `/etc/creation-studio` 等の専用 token ファイル（0600）が未用意 |
| 専用 systemd unit | **不足**: `creation-stable-audio.service` 等の専用管理 unit が未登録（user/system とも確認できず） |
| 分離ストア/SQLite/出力 | **不足**: 専用の一時出力・SQLite・Studio データディレクトリ・managed 設定/profile が未用意 |
| 実測プロファイル | **不足**: 専用インスタンスの実測 `peak_vram_mib` と `availability: ready` 設定が未確定 |

不足項目があるため、実機受入は実施していない。別途承認後に、未改変の専用
サービス、専用 unit、専用 token、ループバック別ポート、分離 SQLite/出力/
ストア、既存キャッシュ読み取り専用利用、互換 shim なし、で実施する必要がある。

### 未検証範囲

実 CUDA 推論と実モデルロード、未改変実サービスの REST/実 stdio MCP 生成・
取得、実サービス上限と受付結果、warm 再利用、idle unload、実取消、障害
復旧、外部 7 コンテキスト下の shared 入場、管理 cgroup/NVML、GPU 回収、
物理 OOM（意図的発生はしない）。

## 保全確認

- 未追跡 `audit/recheck-2bac20c/verify.py` は作業前後で SHA-256
  `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`
  と一致。

## 再現手順

```bash
.venv/bin/python contracts/validate.py
UV_OFFLINE=1 .venv/bin/python -m pytest -q
(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 \
  .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py
uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit
uv build --offline --wheel
git diff --check c8581bc..HEAD
.venv/bin/python -m pytest -q \
  tests/backends/test_stable_audio_native.py \
  tests/core/test_native_protocol_config.py \
  tests/integration/test_native_stable_audio.py
```
