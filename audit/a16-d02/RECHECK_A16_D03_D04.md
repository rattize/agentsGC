# A16-D02 追加修正記録（A16-D03 / A16-D04）

- **日付**: 2026-12-26
- **ブランチ**: `fix/recheck-ddfcf78`
- **基点**: `c8581bc`
- **監査対象**: `f722b6f` / 記録 `ce9e594`（`a4cb97f` の独立監査
  `audit/recheck-f722b6f/AUDIT_REPORT.md` で PARTIAL）
- **実機受入**: 別承認まで保留（未実施）
- **保全**: 既存サービス、外部リポジトリ、過去の監査診断
  `audit/recheck-f722b6f/*`、未追跡 `audit/recheck-2bac20c/verify.py`
  （SHA-256 `dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24`）
  は変更していない。

## コミット区分

| 区分 | SHA | 内容 |
|---|---|---|
| 修正実装・回帰 | `ddf1258` | native prompt 正規化、両プロトコル上限付きストリーミング、Core 来歴統一、Backends/QA 回帰、仕様追記 |
| 試験記録 | 本コミット | 本書と `HARDWARE_ACCEPTANCE_PLAN.md` |

## A16-D03 — native prompt 正規化

- 固定サービスの `GenerateRequest` は `str_strip_whitespace=True`（制約は
  除去後）。native の `prompt` を前後空白除去後に送信・terminal job/metadata
  照合・`effective_parameters` 記録へ一貫して使用する。
- 空白のみ（空・空白・タブ・改行・全角空白）は生成 POST 前に
  `INVALID_INPUT`。上流が正規化済み prompt を任意に変更（前後空白付加・
  内部変更・別文言）した場合は `ARTIFACT_INVALID` で拒否。
- `extended` の prompt は既存どおり非正規化のまま維持。
- Core `AssetRepository._publish_assets` は prompt 来歴を実効 parameters から
  優先採用し（無い場合のみ元 request へフォールバック）、native の正規化
  prompt・実効 seed・parameters・Asset prompt を REST と実 stdio MCP で統一。
- QA は固定サービスの正規化を再現する独立 fixture（標準試験に外部プロジェクト
  依存を持ち込まない）で前後空白・空白のみ・実効 seed・上流の不正な文言変更を
  REST と実 stdio MCP の両方で検証。

## A16-D04 — 両プロトコルの上限付きストリーミング

- 共通 `_download` を `client.stream` の有界読み取りへ変更。`max_artifact_bytes`、
  metadata 宣言 `bytes`（native/extended とも）、有効な `Content-Length` を上限
  として受信しながら検査し、上限を超えたチャンクは保持せず応答を閉じる。
- 異常な `Content-Length`（非数値・負値・符号付き・小数・0・カンマ・重複）、
  宣言 bytes/上限/実長と矛盾する長さ、長さ不明の過大応答、Content-Length を
  超える実体、途中切断、途中通信エラーを扱う。
- 圧縮応答（`Content-Encoding`、`Transfer-Encoding` の非 identity/chunked）は
  本文を読まず拒否し、無制限展開を防止。
- 取消・例外・拒否時に応答を閉じる。WAV/OGG 独立検証、全件検証後のみ staging
  書き込み、extended の上流 SHA-256 必須照合、未確定生成 POST の再送禁止を維持。
- 実失敗時に Asset 0 件、staging 0 件、容量予約 `reserved_bytes == 0`、
  `usage() == 0` を REST と MCP 経路で確認。
- 同経路調査: 成果物 bytes の取得は両プロトコルともこの共通経路のみで、
  metadata/job の JSON 取得は bytes ダウンロード経路とは別（今回の契約外）。
  extended の prompt 非正規化と SHA-256 検証、native の 404 非フォールバック、
  不確実 POST 非再送を再確認した。

## 変更ファイル（修正実装 `ddf1258`）

- `studio/backends/stable_audio/__init__.py`
- `studio/core/assets.py`
- `tests/backends/test_stable_audio_native.py`
- `tests/backends/test_stable_audio_streaming.py`（新規）
- `tests/integration/native_audio_support.py`
- `tests/integration/test_native_stable_audio.py`
- `tests/e2e/test_mcp_stdio.py`
- `docs/BACKEND_SPEC.md`、`docs/DECISIONS.md`（D53）、
  `ops/stable-audio/README.md`

公開 API、契約、DB マイグレーション、GPU ポリシーは未変更。

## 実行コマンドと結果

| コマンド | 結果 |
|---|---|
| `.venv/bin/python contracts/validate.py` | OK |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/backends/test_stable_audio*.py tests/core/test_native_protocol_config.py tests/integration/test_native_stable_audio.py tests/integration/test_recheck20_shared_policy.py tests/runtime/test_shared_policy.py tests/e2e/test_mcp_stdio.py` | **327 passed, 1 warning, 26.20s** |
| `UV_OFFLINE=1 .venv/bin/python -m pytest -q` | **1212 passed, 4 skipped, 2 warnings, 342.21s**（skip は browser opt-in 4 件） |
| `(cd mcp && UV_OFFLINE=1 .venv/bin/python -m pytest -q)` | **123 passed in 5.13s** |
| `(cd web && npm run typecheck && npm run build && npm test)` | typecheck/build OK、**13 files / 54 tests passed**、Vite bundle warning のみ |
| `env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py` | **4 passed in 58.42s** |
| `uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit` | All checks passed |
| `uv build --offline --wheel` | `dist/creation_studio-0.1.0-py3-none-any.whl` 生成成功 |
| `git diff --check c8581bc..HEAD` | OK |

### 保全した旧監査診断の再実行

旧診断は旧欠陥を assert するため、最終 assert だけが旧期待値で失敗し、製品
不具合は再現しないことを確認した（ファイルは未変更）。

- `verify_native_prompt.py`: `padded False outcome SUCCEEDED POST count 1
  normalized True`、`padded True outcome SUCCEEDED POST count 1 normalized
  True`（旧 assert は padded を `ARTIFACT_INVALID` 期待）。
- `verify_transfer.py`: `limit=1024 received= 2048 ARTIFACT_INVALID`
  （旧 assert は 16384 読取を期待）。上限到達で受信終了し、全量を読まない。

### スキップ・失敗・残件

- 標準実行の browser 4 件は opt-in のため別実行で 4 passed。最終ゲートに
  想定外の失敗はなし。
- 開発中の MockTransport 応答（事前読み取り済み `Response(content=...)`）で
  `aiter_raw` が `StreamConsumed` になる問題を、圧縮拒否後の `aiter_bytes`
  有界チャンクへ修正し再実行済み。
- 残件は実機受入のみ（別承認）。実機未検証範囲は下記計画のとおり。
- 実機前提の読み取り専用確認: RTX 3090 UUID
  `GPU-7b1ae4af-ad3c-dcc4-fca1-0255b8fc7ce0`、空き 23,345 MiB / 24,576 MiB、
  49°C。8320/8321/8188 に listener なし、専用 unit なし。固定 Medium の
  必須ファイル 6 件（`model_config.json`、`model.safetensors`、t5gemma の
  config/model/tokenizer/tokenizer_config）を既存キャッシュに確認。
  既存サービス/ComfyUI、外部リポジトリ、Docker ソケット、公開 bind は未変更。
