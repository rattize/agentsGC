# A16-D02 独立監査

対象 f722b6f、記録 HEAD ce9e594、基点 c8581bc。判定 PARTIAL。実機受入前に下記を修正する。

設定段階の protocol 検証、native の上限取得・遅延ロード、extended の digest 検証、REST と実 stdio MCP の fixture 試験を確認。契約・移行差分なし。固定サービスのソース HEAD は 90d1df244e613a47acd01950eac78fb506695f72。OpenAPI fixture の compact JSON SHA-256 は 4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db。既存未追跡 verify.py の SHA-256 は dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24。

## A16-D03 重要度 Medium

固定サービスの GenerateRequest は inference.py:46–50 で文字列前後の空白を除去する。Studio の studio/backends/stable_audio/__init__.py:1249 と :1595 は元の文字列を送信・照合する。tests/backends/test_stable_audio_native.py:284 の fixture はそのまま返す。公開スキーマは空白付きの入力を許容する。固定サービスの実際の Pydantic クラスを組み込んだオフライン診断で、空白なしは成功、前後に空白ありは生成 POST 1 件の後に ARTIFACT_INVALID。実効入力を正規化して送信・照合・記録を一貫させる。空白のみは生成前に拒否する。

## A16-D04 重要度 High

studio/backends/stable_audio/__init__.py:1917–1947 の両プロトコル共通の _download は client.get で応答全体をメモリに取り込んだ後に上限を確認する。native の事前 metadata 検査だけでは実際の送信量を制限できない。1,024 B の上限で Content-Length なしの 16,384 B を全量消費してから ARTIFACT_INVALID。既存経路にも存在する問題。ストリーミングで宣言長・設定上限を超えた時点で受信を終了する。全件検証後の公開を維持する。

## 再現と独立試験

```bash
.venv/bin/python contracts/validate.py
UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/backends/test_stable_audio*.py tests/core/test_native_protocol_config.py tests/integration/test_native_stable_audio.py tests/integration/test_recheck20_shared_policy.py tests/runtime/test_shared_policy.py tests/e2e/test_mcp_stdio.py
git diff --check c8581bc..HEAD
PYTHONPATH=.:../stablesound-service/services/stable-audio:../creation-studio-model-lab/deps:$HOME/ComfyUI/.venv/lib/python3.12/site-packages HF_HUB_OFFLINE=1 .venv/bin/python -B audit/recheck-f722b6f/verify_native_prompt.py
PYTHONPATH=. .venv/bin/python -B audit/recheck-f722b6f/verify_transfer.py
```

契約・差分検査 OK。重点回帰 292 passed、警告 1 件、22.45 秒。診断は旧欠陥を assert する。全標準・Web・ブラウザー・wheel は実装担当の記録を参照。今回は未再実行。

## 実機

RTX 3090 空き 23,349 MiB、49°C。固定 Medium の必須ファイル 6 件の実体を確認。8320、8321、8188 に listener なし。前回の一時環境は撤去済み。Docker ソケットはアクセス拒否。専用の依存環境は未確認。前回の 10,240 MiB は同一条件を検証した上での暫定試験値。設定例の 5,120 MiB は前回のロード実測 8,909.48 MiB を下回る。実機試験は別途承認が必要。未改変サービスの生成・回収、実際の上限、外部共存は未検証。
