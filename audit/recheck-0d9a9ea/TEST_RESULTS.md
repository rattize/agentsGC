# 0d9a9ea 独立試験結果

## 環境と対象

- 2026-12-15（JST）、Linux 7.0.0-48-generic x86_64。Python 3.12.16、uv 0.13.9、Node 22.14.0、npm 10.9.2。既存のロック済み開発依存を使用した。
- `main` の `0d9a9ea4140faf1885fcd74358ccbac71a5e9a04` を検証。開始時に main と全 22 worktree は clean。実装先端に対する未マージのローカルブランチは 0。前回監査 `31b52f7` から 14 コミット、37 ファイル、+3985/−117、`audit/` と `contracts/` に実装側差分なし。原基準 `4656e7c` と idle 明確化 `08ef632` を使用。
- `4656e7c..0d9a9ea` は 94 コミット、278 ファイル、+63821/−10。公開契約 `contracts/` は同一。元の基準以降には Core/API/DB/migrations、Adapter/Runtime/ops、Web/MCP、CI/test、監査と関連文書が追加された。前回監査以降の実装差分は Core/Database/Storage/Runtime/Stable Audio のみで、クライアントの実装差分はなかった。MCP の実 stdio 回帰は追加された。
- テストは `tmp_path`/一時ディレクトリの SQLite とストレージ、模擬資格情報、loopback 動的ポート、仮想 GPU と fake unit。Stable Audio は `httpx.MockTransport` の既存 fixture と注入した応答。Playwright の追加診断でブラウザーからの別オリジン要求を拒否した。
- 標準ゲートの実プロセスは監査用の Uvicorn/MCP/fixture worker。強制終了テストの対象は fixture が作った Core。既設サービスの状態、実 GPU、systemd unit、重みには操作を行っていない。

実行前に status、履歴、branch と worktree、累計差分を確認し、仕様、契約、`prompts/codex-audit.md` と実装報告を読んだ。差分の要約は `git diff --shortstat 4656e7c..0d9a9ea`、`git diff --stat 31b52f7..0d9a9ea`、`git diff --name-only 31b52f7..0d9a9ea -- contracts audit`、`git diff --check 31b52f7..0d9a9ea` で再現できる。 [実装側の報告](../../docs/REMEDIATION_PROGRESS.md)

## 実行コマンド

リポジトリルートから実行。Web と MCP のサブディレクトリ指定も含む。

```sh
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python contracts/validate.py
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q
(cd mcp && UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q)
(cd web && npm run typecheck && npm run build && npm test)
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 CREATION_BROWSER_TESTS=1 uv run --locked --no-sync pytest tests/e2e/test_browser_smoke.py -q
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync pytest -q tests/integration/test_recheck2_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py
uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit
uvx --offline ruff check --statistics studio mcp/src mcp/tests tests contracts audit
uvx --offline ruff check audit/recheck-0d9a9ea
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python audit/recheck-0d9a9ea/verify.py
UV_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 uv run --locked --no-sync python audit/recheck-0d9a9ea/capture_web.py
```

| ゲート | 結果 |
|---|---|
| 契約検証 | 成功。OpenAPI refs、JSON Schema、遷移、MCP 対応、型スタブ。 |
| 標準 Python | 758 passed、4 skipped、2 warnings、163.55 秒。skip は opt-in browser の 4 件。Starlette TestClient の httpx と cookie API の廃止予定警告。 |
| MCP | 123 passed、5.33 秒。 |
| Web | typecheck と Vite production build 成功、54 tests passed。Vite の 500 kB チャンク警告あり。 |
| Playwright | 4 passed、1 warning、59.46 秒。Chromium と Firefox の各 1280×900/480×800。 |
| REST・MCP・Web 横断の追加診断 | 2 件の同一 asset ID で metadata、download のサイズと SHA、ブラウザー描画が一致。画像は MCP の agent が送信し Web の operator が閲覧。voxel は Web の operator が送信し MCP の agent が取得。実ページのモデルと backend 一覧、GPU の `Simulated` 表示と手動更新も確認。 |
| S01–S09・実 stdio・wheel 再実行 | 24 passed、33.97 秒。統合 19、実 stdio 3、wheel 2。 |
| Ruff `F821`、追加診断の lint | 成功。 |
| Ruff の既定ルール全体 | exit 1、255 件。B008 102 件、BLE001 53 件、S110 18 件ほか。現行 CI のゲート外。ソースの変更や一括修正は行っていない。 |
| 独立の観測スクリプト | 7 シナリオで 6 所見を再現。exit 0 は診断が完走したことを表し、受入試験の合格を表さない。 |

wheel テストはローカルでビルドした wheel をソースツリー外に展開し、空の作業ディレクトリから migration、mock job、同梱契約 digest を実行。標準プロセス試験は同一 root の二重起動拒否、実プロセスの SIGKILL 復旧、REST の `LOADING`、オフラインの 4 mock 形式を検証する。S08 回帰は SQLite writer を実際に保持する。S09 は CRC が有効で中身が壊れた PNG の import と生成を別々に検証する。

実 stdio は JSON-RPC 初期化、12 tool と object schema、job の送信・ポーリング・取消、認証と REST error parity、waveform PNG、512 KiB の境界を確認した。ブラウザーは同一 job ID の REST と画面を照合し、PNG decode、WAV と import OGG の再生、GLB の orbit 変化、voxel canvas の描画、進捗表示と取消後の素材 0 を確認した。画面証跡は [画像の素材詳細](screenshots/chromium-mock-image-1280x900.png) と [狭幅の voxel 表示](screenshots/firefox-mock-voxel-480x800.png)。

## 追加診断の抜粋

```text
readiness window=0.05s and first successful response delayed by 0.15s: SUCCEEDED, first probe to load=0.151s, generate=1
health=401 then model catalogue disconnect: health=5, models=5, load/generate=0/0, code=MODEL_UNAVAILABLE
qualified load then HTTP generation failure: REST max=30.0, adapter max=3.0, 4s submit=202
ordinary mock output before collection: cap=100, usage=255, reserved=0, final=FAILED/DISK_FULL, public assets=0
write after original lifespan and lock release: new owner acquired lock, POST_PROCESSING->SUCCEEDED, old thread committed 2 assets
CPU submission while owned GPU stop is held: QUEUED; after release=SUCCEEDED
progress in one clock tick: accepted=4/4, revision increased by 4; final=SUCCEEDED, retained marks=1
```

quota の診断は最初の設定で予備容量を 0 B として構成検証に拒否された。スキーマの下限 1 B に修正して全診断を再実行し、上記を採取した。GPU 画面の追加試験も、バッジの文字表記に合わせて selector を `Simulated` に修正して再実行した。T01 の追加試験では同一プロセス内で二つの ASGI Container と実 store lock を使い、二つ目はリカバリー前で止めた。T05 の unit 停止は executor 内の fixture バリアで保持した。T06 は制御した時計と実 DB を使用した。旧診断は旧欠陥への assert を持つため、最新実装での合否は今回の測定と新旧の pytest 回帰から判定した。 [旧診断](../recheck-2f601bc/verify.py)

## 未検証

| 項目 | 理由と残る証拠 |
|---|---|
| A16 実 GPU、NVML、systemd、Stable Audio 本体 | 運用者の立会い・専用 unit・既存キャッシュを必要とする別ゲート。CUDA context 消滅、温度、ピーク VRAM、外部 compute、既設の健全性は測定していない。 |
| 上流の実バージョン、他モデル、動画生成 | 許可範囲の HTTP fixture とソフトウェア境界のみ。TRELLIS.2、ComfyUI、動画/モーション、Blender/FFmpeg 実行環境とモデルは後続。 |
| GitHub Actions、実クライアント、ネットワーク運用 | ローカルコマンドと素の実 stdio まで。OpenCode/Codex/Claude Code、実 SSH/TLS、プライベート LAN からの接続は未試験。 |
| 運用復旧試験 | DB と実素材をまとめたバックアップ復元、物理 ENOSPC、電断、実ユーザーデータでの復旧は対象外。SQLite と一時ストアの障害注入は実施。 |
