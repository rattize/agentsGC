# A16-D03・D04 独立再監査

対象 ddf1258、試験記録 a508688。A16-D03・D04 は PASS。実機受入は未実施。公開契約と移行に差分なし。旧診断を変更せず実行し、旧挙動を期待する末尾の assert で両方とも exit 1。修正後の観測は以下のとおり。

- 固定サービス 90d1df2 の GenerateRequest を使ったオフライン診断で、空白あり・なしとも SUCCEEDED、POST 1 件、正規化済み。studio/backends/stable_audio/__init__.py:1251 と studio/core/assets.py:751 の実効値処理を確認。REST・stdio MCP の来歴回帰も通過。
- 上限 1,024 B、1,024 B 単位の 16,384 B 応答で受信 2,048 B、ARTIFACT_INVALID。超過を検出したチャンクで終了。studio/backends/stable_audio/__init__.py:1947 のストリーミング処理と両プロトコルの宣言長の引き渡しを確認。テストで応答 close と書込みなしを検証。受信量には通信層のチャンク単位の読み越しがある。

## 独立実行

```bash
.venv/bin/python contracts/validate.py
git diff --check a4cb97f..HEAD
UV_OFFLINE=1 .venv/bin/python -m pytest -q tests/backends/test_stable_audio*.py tests/core/test_native_protocol_config.py tests/integration/test_native_stable_audio.py tests/integration/test_recheck20_shared_policy.py tests/runtime/test_shared_policy.py tests/e2e/test_mcp_stdio.py
PYTHONPATH=.:../stablesound-service/services/stable-audio:../creation-studio-model-lab/deps:$HOME/ComfyUI/.venv/lib/python3.12/site-packages HF_HUB_OFFLINE=1 .venv/bin/python -B audit/recheck-f722b6f/verify_native_prompt.py
PYTHONPATH=. .venv/bin/python -B audit/recheck-f722b6f/verify_transfer.py
```

契約・差分検査 OK。重点 327 passed、警告 1 件、28.13 秒。全標準・Web・ブラウザー・wheel の結果は実装担当の記録。既存未追跡 verify.py は SHA-256 dddff1eb6b0bedcf3fb4b43d8fd0c6b2e822ecf1fb01c8b4f1fd453569884c24。

## 実機受入の条件

RTX 3090 空き 23,346 MiB、49°C。8320/8321/8188 に listener なし。固定サービスの作業ツリー clean。サービスディレクトリで `uv sync --offline --locked --no-install-project --dry-run --python 3.12.16` は 69 件解決、68 件インストール予定、7 件取得予定。ローカルに torch 2.7.1+cu126、flash_attn、stable_audio_3 のキャッシュ候補あり。専用環境の構築可否は未確定。

実機は別承認後に audit/a16-d02/HARDWARE_ACCEPTANCE_PLAN.md に従う。固定ソースと lock を一時領域に複製し、専用環境でオフライン構築と import を検証する。依存不足なら不足名を記録して停止する。キャッシュは読み取り専用 mount または独立コピーとし、元と inode を共有するハードリンクに chmod を行わない。上限伝播は専用サービスの上限を 12 秒に設定して実測する。暫定 10,240 MiB + 1,024 MiB は前回の測定に基づく試験値。既存サービス、外部プロセスに変更を加えない。
