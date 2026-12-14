# 実行記録

対象実装 `a6073a242aa8ac5e9a65506026eb05196814b1a6`、基準 `4656e7c`。Linux `7.0.0-48-generic`、Python 3.12.16、uv 0.13.9、Node 22.14.0、npm 10.9.2、Ruff 0.17.5、Playwright 1.66.0。既に導入済みのロック済み依存とブラウザーを用いた。DB・トークンファイル・保存先は一時ディレクトリに作成。独立 Uvicorn は OS が割り当てた 127.0.0.1 のポートのみで待ち受け、子プロセス設定は `CUDA_VISIBLE_DEVICES=""`。停止したのは監査が起動した子のみ。既存 Stable Audio の接続・変更、重み取得、外部公開は実施していない。

## コマンドと結果

コマンドはリポジトリルートから実行。 `UV_OFFLINE=1` は依存取得を止める。A17 では別途 Python socket の接続を封じた。 `unshare -Urn true` はホスト権限設定で失敗したため、監査全体を OS の network namespace で遮断する検証は未実施。

| コマンド | 結果 |
|---|---|
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python contracts/validate.py` | 成功。OpenAPI、shared schema/examples、transitions、MCP mapping、stub 構文。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q` | **374 passed, 1 skipped, 2 warnings**。skip は opt-in browser。Core、Runtime、Backends、Integration、実 stdio E2E を含む。47.31 秒。警告は Starlette TestClient の httpx と per-request cookie の非推奨。 |
| `CREATION_BROWSER_TESTS=1 CREATION_WEB_BASE=<audit.observe.server が一時的に割り当てた loopback origin> .venv/bin/python -m pytest tests/e2e/test_browser_smoke.py -q` | **1 failed**。23.01 秒。pytest は監査の loopback server を親側で維持した状態で起動。 `test_browser_smoke.py:101` が `Preview of audio.waveform.png` の可視性を 15 秒待って失敗した。 |
| `(cd mcp && UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q)` | **101 passed**。実 bytes 上限の一試験は下記の false positive。 |
| `(cd web && npm run typecheck && npm run build && npm test)` | TypeScript と Vite build 成功。**10 ファイル、34 passed**。500 kB 超の Three.js チャンクの警告あり。 |
| `tmp_dir=$(mktemp -d); (cd web && node_modules/.bin/openapi-typescript ../contracts/openapi.yaml -o "$tmp_dir/generated.ts" && cmp -s "$tmp_dir/generated.ts" src/api/generated.ts)` | 生成型は完全一致、終了コード 0。先行試行の `npm run codegen -- --output …` は出力引数の二重指定で失敗し、直接コマンドでやり直した。 |
| `UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q tests/backends/test_stable_audio_http.py tests/integration/test_api_flow.py::test_model_free_import_and_offline_pipeline tests/e2e/test_mcp_stdio.py` | **36 passed, 1 warning**。既存 Stable Audio HTTP fixture、A17、実 MCP stdio の再実行。 |
| `uvx --offline ruff check --statistics studio mcp/src mcp/tests tests contracts` | 終了コード 1、**223 指摘**。101件は FastAPI の dependency default に対する B008、blind except 45件、F821 が1件。Web 専用 lint script と Python 静的型検査の公式コマンドは設定されていない。 |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | 終了コード 1、 `mcp/tests/test_tools.py:423` の未定義 `PNG_MAGIC`。 |
| `(cd mcp && UV_OFFLINE=1 uv run --locked --no-sync pytest -q tests/test_tools.py::test_inspect_asset_enforces_the_cap_on_the_actual_body --showlocals --log-cli-level ERROR)` | 1 passed と同時に `tool inspect_asset failed with NameError`。実 bytes の上限を検証できていない。 |
| `uv --offline build --wheel --out-dir "$(mktemp -d)"` と `unzip -Z1` | ビルド成功。wheel 一覧に migrations と shared schemas が含まれない。一時ディレクトリに wheel を展開し、展開先を PYTHONPATH に指定して checkout 外で `python -c 'import studio.app'` を実行すると `FileNotFoundError job-transitions.json`、終了コード 1。CS-18。 |
| `systemd-analyze verify ops/runtime/creation-gpu-worker.service` | 終了コード 1。例の worker executable が未配置。静的検査のみ。 |
| `uvx --offline ruff check audit && uvx --offline ruff format --check audit` | 成功。 |

## 独立診断

`audit/observe.py` は production コードに変更を加えず、既存の fixture ヘルパーと一時ファイルを使う。故障が観測された場合も結果を記録して完了する診断であり、終了コードは修正後の受入判定に使わない。

```bash
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -u -m audit.observe workflow audit/screenshots
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -m audit.observe restart
for mode in core runtime audio changed-queue; do
  UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -u -m audit.observe "$mode" || exit
done
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 .venv/bin/python -u -m audit.observe publication
```

### 正規エンドツーエンド

MCP の real child で initialize `2025-06-18`、12 ツール、モデル・フォームスキーマの一致、受付と進捗取得を確認。stall ジョブの RUNNING、stage encode / 55%、取消終端を観測。短い通常ジョブでは QUEUED と SUCCEEDED の間の全状態を live polling で捕捉できないため、ロード状態は barrier で検証した。

agent が MCP 経由で生成し、operator の REST と cookie 認証 GUI が同じ ID にアクセスした。MCP が返した SHA-256 と実ファイルの SHA-256 が一致。PNG の CRC と IDAT 解凍、WAV の PCM16 mono と非ゼロサンプル、GLB の JSON/BIN chunk、Voxel schema と座標・色範囲を検査した。

| 形式 | REST と MCP の結果 | 実ブラウザー |
|---|---|---|
| PNG | image/png、149 bytes、inline preview あり | 両方で decode、[画面](screenshots/chromium-image.png) |
| WAV | audio/wav、8,044 bytes。PNG 波形の URL あり、inline 添付なし | 両方で再生時刻の進行、[画面](screenshots/chromium-audio.png) |
| GLB | model/gltf-binary、556 bytes | 両方で model-viewer の読み込みと drag 後の orbit 変化、[画面](screenshots/chromium-mesh.png) |
| voxel JSON | application/vnd.creation-studio.voxel+json、467 bytes | 両方で WebGL canvas 表示、[画面](screenshots/chromium-voxel.png) |
| MP4/WebM | 正規モデル一覧・import に実装なし | 再生コンポーネントはコード確認のみ |

Chromium 160.0.8195.19 と Firefox 162.0。既存スモークのフローは一回は 1280×900 と 480×800 の全組合せで通過。後続試行では Firefox 480×800 で共有一覧の別素材を選択し、preview 可視性の待機で失敗。pytest の opt-in 起動でも同じ可視性の待機で 1 件失敗した。固定 ID の独立プレビューは両ブラウザーで成功した。Models & Backends、GPU、Settings の遷移を確認。GUI の動作確認は一時ポートに合わせた Host/Origin 設定を使い、出荷設定は core 診断で別途検査した。一部では software WebGL を使用した。初回の GLB 診断は chunk の 4 byte タグを誤比較して停止し、正しいタグに直して再実行。先行ブラウザー試行の 3D は不確定で、最終試行ではスクロール表示して読み込みと orbit を確認した。

### 故障・競合ログ

```text
SIGKILL audit child: 2 RUNNING -> INTERRUPTED/RESTARTED, QUEUED resumed, SUCCEEDED preserved
header-only PNG import: 201
corrupt registered object: 200, bytes 18
tombstone response: 204, file remains True
same-store 2nd Core: served projects, live job became INTERRUPTED
tombstoned file remains after restart: True
shipped mock config: direct same-origin browser login=403, unlisted Host=200
cleanup with observer unavailable: returned success; state OFFLINE
unit start failure after activation: WORKER_CRASH, active=True, stop_calls=0, next admission=None
fixture unit still active after close: True
admit after elapsed idle deadline before next tick: starts=1, stops=0
Stable Audio fixture with no cached model rows and duration=3: health=ok, availability=ready, advertised max=30
queued job started with changed model definition: SUCCEEDED
LOADING emitted while mocked load is held: REST state=PREPARING
mislabeled adapter bytes after 1.1s commit barrier on 1s job: SUCCEEDED
inspection bytes from untrusted adapter metadata: 999
```

- 重複・競合 submit、欠落オブジェクト、入力使用中の削除、cancel と success CAS、disk full、配置後 crash、他プロジェクト・scope・token rotation は既存 fixture を再実行した。OS で強制終了したのは上記の監査用 Core。worker crash/OOM/温度/外部 GPU は fake/例外注入で検証した。
- 製品 CLI は `opencode --version` 2.5.1、`codex --version` 0.177.3、`claude --version` 2.1.345。tool call は stdio protocol client と既存 SDK テストで実施。製品別の接続は未再実行。 `mcp/clients/README.md` の引継ぎには OpenCode/Claude Code の接続と Codex tool call が記録されている。
- GitHub Actions、本番 TLS/SSH/private ネットワーク、実 Stable Audio、既存サービスへの GET、A16 の全実測、モデルライセンス確定、別 OS は未検証。A16 の専用 unit、既存 cache と測定項目は [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md) を参照。
