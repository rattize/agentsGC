# A16-D02 native Stable Audio — 実機受入記録（2026-12-27）

- **判定**: PASS
- **ブランチ**: `fix/recheck-ddfcf78`
- **実装**: `ddf1258`（A16-D03/D04 修正）
- **事前計画**: `audit/a16-d02/HARDWARE_ACCEPTANCE_PLAN.md`（`a508688`）
- **証跡**:
  - ドライバー `audit/a16-d02/verify_native_hardware.py`
  - サニタイズ済み生証跡 `audit/a16-d02/hardware_acceptance_2026-12-27.json`
- **証跡コミット**: 本コミット（実装・試験記録とは別コミット）

## 固定ソースと依存環境

- 固定サービス source: `../stablesound-service` HEAD
  `90d1df244e613a47acd01950eac78fb506695f72`、作業ツリー clean。
  一時サービスコピーの `api.py`・`jobs.py`・`inference.py`・`pyproject.toml`・
  `uv.lock` は元ファイルと SHA-256 一致（`api.py`
  `c306d24e…`、`jobs.py` `4daaba5f…`、`inference.py` `79bce98c…`）。
  **互換 shim は使用していない。**
- 承認済み 7 件の wheel のみオンライン取得し、`uv.lock` の URL・バージョン・
  サイズ・SHA-256 を全件照合した（取得後はオフライン）。
  - `nvidia-cublas-cu12==12.6.4.1` `sha256:08ed2686…`
  - `nvidia-cudnn-cu12==9.5.1.17` `sha256:30ac3869…`
  - `nvidia-cufft-cu12==11.3.0.4` `sha256:ccba62eb…`
  - `nvidia-cusolver-cu12==11.7.1.2` `sha256:e9e49843…`
  - `nvidia-cusparse-cu12==12.5.4.2` `sha256:7556d9ec…`
  - `nvidia-cusparselt-cu12==0.6.3` `sha256:e5c8a26c…`
  - `nvidia-nccl-cu12==2.26.2` `sha256:694cf387…`
- 専用一時環境を完全オフラインで構築。固定 `uv.lock` の 68 パッケージと
  インストール済みバージョンが完全一致（不足・余剰なし）。
- import 検証: Python 3.12.16、torch/torchaudio `2.7.1+cu126`、
  FastAPI `0.168.0`、Uvicorn `0.56.0`、CUDA 利用可（RTX 3090）、
  `UPSTREAM_REVISION`
  `4007b6f2987bcb760626c2b4ae3e3541753984e9`、OpenAPI compact JSON SHA-256
  `4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db` 一致。
- 100% オフラインで受入を実行（実行中に追加パッケージ取得なし）。

## 専用環境・保全

- 一意な一時 user unit `creation-a16-d02-4aa6cddb2f.service`、専用 token
  （0600、証跡非記載）、別 loopback port、一時 `SA3_ROOT`／Studio data/config
  を使用。`SA3_MAX_DURATION=12`、`SA3_IDLE_SECONDS=300`。
- モデルキャッシュは既存 cache の必要 6 ファイルを**内容コピー**した
  読み取り専用ミラー（0555/0444）を使用。inode は全て元と別で、ハードリンク
  は不使用。ミラー内容 hash は元と一致し、元キャッシュの inode/mode/mtime/
  size/hash はミラー作成前後で不変。
- 既存 Stable Sound / ComfyUI は停止中のまま。8320/8321/8188 の listener は
  開始前・後とも false。起動・停止・変更はしていない。
- 外部 GPU プロセス: 開始前から sunshine（PID 6118、341 MiB）の 1 コンテキスト
  が存在。終了後も同プロセスを保持し、停止・変更・シグナルは送っていない。
- 受入後、専用 unit は inactive・cgroup 空・unit ファイル削除・専用 port
  listener なしを確認。一時 token/config/SQLite/出力/ストア/キャッシュミラー/
  専用依存環境/wheel は削除済み。未追跡 `audit/recheck-2bac20c/verify.py` は
  保全（SHA-256 `dddff1eb…`）。

## 実機結果（サニタイズ済み）

- **GPU**: RTX 3090、総量 24,576 MiB。開始前 23,384 MiB 空き / 34°C、終了後
  23,383 MiB 空き / 35°C。外部コンテキスト 1 件を開始前後で保持。
- **strict（既定）**: 実 NVML で状態 `BLOCKED_EXTERNAL`、`admit` は
  `gpu_external`、`execute` 再検査も `wait_reason=gpu_external`、unit
  start/stop 0、adapter load/run 0。
- **shared（明示、暫定 `peak_vram_mib=10240` + headroom 1024 = 閾値 11264 MiB）**:
  - 初期状態 `IDLE`、外部コンテキスト 1、unit inactive。
  - **REST cold 生成**: `SUCCEEDED`、1 成果物、17.08 秒、1.0 秒 stereo
    44.1 kHz PCM16 WAV（176,444 bytes、SHA-256 `630f1248…`）。
    prompt 正規化・実効 seed 309003・ローカル SHA-256 来歴
    (`digest_source=local_sha256`, `upstream_sha256_verified=false`) を確認。
    service metrics: model load 10.352 s / peak allocated 8,909.48 MiB、
    inference 1.119 s / peak allocated 5,115.43 MiB / reserved 9,382.0 MiB。
    unit active、cgroup 22 PID、NVML 管理コンテキスト 1。
  - **上限 12 秒**: 実サービス `/models` の `service_max_duration=12`。
    REST `/v1/models/stable-audio/1` と実 stdio MCP `get_model` の双方で
    `duration.maximum=12.0`、`default=10.0`。超過 13 秒は REST が
    `422 INVALID_INPUT`、MCP `submit_job` が `INVALID_INPUT` で拒否し、
    サービス側ジョブ数は増加せず生成 POST なし。
  - **実 stdio MCP warm 生成**: `SUCCEEDED`、1 成果物、同一 worker PID
    (`91219`)、`model_load_seconds=0.0`、inference 0.589 s / peak allocated
    5,117.93 MiB / reserved 9,382.0 MiB。prompt 正規化・seed 309004・
    ローカル SHA-256 来歴を REST/MCP inspection 双方で確認。
  - **idle unload**: 7.24 秒で unit inactive、cgroup 空、管理 NVML
    コンテキスト消滅、空き MiB 23,384 回復、外部コンテキスト保持。
  - **取消**: service sampling 中に REST 取消、0.85 秒で `CANCELLED`、
    成果物 0、unit inactive / cgroup 空 / 管理コンテキスト消滅 / 空き回復。
  - **障害復旧**: 一時専用 unit を sampling 中に SIGKILL、Studio job は
    `FAILED` (`UPSTREAM_ERROR`)、成果物 0、unit inactive / cgroup 空 /
    管理コンテキスト消滅、隔離なし。続く cold job は `SUCCEEDED`（16.35 秒、
    新 PID `92438`、成果物 1）で回復を確認。
- **VRAM 上限の扱い**: 今回の実測は model load peak 8,909.48 MiB、inference
  peak allocated 5,117.93 MiB、reserved 9,382 MiB。暫定 10,240 MiB +
  headroom 1,024 MiB はこの条件で余裕を確認した試験値であり、設定例の
  5,120 MiB はロード実測を下回るため実機値として採用しない。最終プロファイル
  値は運用者が実測に基づいて確定する。
- **未検証・残件**: 物理 OOM（意図的発生は禁止）、既存 Stable Sound /
  ComfyUI が停止中のため同サービスの正常性確認、外部負荷条件を変えた追加の
  共存試験。専用サービス・unit・token 等の運用環境への永続設定は本受入の
  範囲外。

## 再現手順（概要）

1. 固定サービスの `uv.lock` から 7 件の URL/バージョン/SHA-256 を抽出し、
   承認済み wheel のみ取得・照合。
2. 一時サービスコピーで `UV_OFFLINE=1 uv sync --offline --locked
   --no-install-project --python 3.12.16`（承認済み 7 件を除外）後、その
   7 wheel をオフラインで専用 venv にインストールし、68 パッケージ一致と
   import/CUDA/OpenAPI hash を検証。
3. リポジトリルートで:

```bash
UV_OFFLINE=1 HF_HUB_OFFLINE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. \
  .venv/bin/python -B audit/a16-d02/verify_native_hardware.py \
  --root <専用一時領域> \
  --python <専用venv>/bin/python \
  --cache-source ../stablesound-service/models/stable-audio \
  --output audit/a16-d02/hardware_acceptance_2026-12-27.json
```
