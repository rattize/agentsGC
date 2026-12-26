# A16-D02 native Stable Audio — 実機受入準備計画（未実行・別承認待ち）

本計画はオフラインゲート（`ddf1258` / 試験記録コミット）完了後の実機受入に
向けた準備内容である。実行は別承認を得るまで行わない。既存サービス、
ComfyUI、外部プロジェクト、既存キャッシュ、Docker 設定は変更・停止・起動
しない。

## 1. 前提と現状（読み取り専用確認）

- GPU: RTX 3090、UUID `GPU-7b1ae4af-ad3c-dcc4-fca1-0255b8fc7ce0`、
  24,576 MiB 総量 / 空き 23,345 MiB / 49°C。
- 既存キャッシュ:
  `../stablesound-service/models/stable-audio/models--stabilityai--stable-audio-3-medium/snapshots/d4d3579395a8ac0df4ab13b5b1d7138ce7290f81`
  に必須 6 ファイル（`model_config.json`、`model.safetensors`、t5gemma の
  config/model/tokenizer/tokenizer_config）あり。
- 既存 Stable Sound / ComfyUI: 8320、8321、8188 に listener なし。
  専用 `creation*/stable*` unit なし。**停止中として記録し、起動しない。**
  この状態では既存サービスの GET 正常性確認は行わず、停止中である旨のみ記録。
- 固定サービス source: `../stablesound-service` HEAD
  `90d1df244e613a47acd01950eac78fb506695f72`、作業ツリー clean、OpenAPI
  compact SHA-256
  `4e7dec63c805eaf93ec6d636fc262c6847f7de0772d87973245ad795ec0365db`。
- 依存素材の存在確認（読み取り専用）:
  `../creation-studio-model-lab/deps` と
  `~/ComfyUI/.venv/lib/python3.12/site-packages` は存在。Docker ソケットは
  以前の監査でアクセス拒否、専用依存環境は未確認。

## 2. 固定依存環境の取得方法

固定サービス `services/stable-audio/pyproject.toml` / `uv.lock` の
Python `3.12.16`、FastAPI `0.168.0`、Uvicorn `0.56.0`、torch/torchaudio
`2.7.1`（pytorch-cu126）、flash-attn prebuilt wheel、`stable-audio-3` git rev
`4007b6f2987bcb760626c2b4ae3e3541753984e9` に一致させる。

1. 既存のローカル環境（前回 A16 で利用した複製 site-packages、ホスト
   CPython 3.12 CUDA ランタイム、`../creation-studio-model-lab/deps` 等）から
   **専用の読み取り専用コピー**を作る。既存 ComfyUI venv と既存サービス環境は
   直接使わず変更しない。
2. 専用環境で offline import 検証（torch/cuda、fastapi、uvicorn、flash_attn、
   stable_audio_3）とバージョン・ファイル hash を記録する。Docker ソケットの
   権限変更、公開 bind、既存環境への書込みはしない。
3. 不足コンポーネントがある場合のみ、運用者がローカル uv cache / 既存 wheel /
   locked git rev から別承認のセットアップで専用環境へ導入する。オンライン
   取得を標準工程や標準試験へ持ち込まない。取得不能なら実機受入を中止し、
   不足項目を記録する。

## 3. 専用 unit・token・別ポート・一時ストア

- **専用 service**: 固定 source の未改変ファイル（hash 照合）を、上記専用
  依存環境と一時 `SA3_ROOT` で実行する。前回ドライバーの互換 shim
  （`/health` の `service_max_duration` 追加、`POST /models/load` 追加、
  `artifacts[]`/`sha256` 形状変更）は**一切使用しない**。一時コピーへの
  コード編集も行わない。
- **専用 unit**: 一意名の一時 user unit
  `creation-a16-d02-<nonce>.service` を登録し、Runtime の管理対象をその unit
  のみにする。完了後に停止・無効化・unit ファイル削除まで行う。
- **専用 token**: 32 バイト以上のランダム英数字を生成し、専用 0600 ファイル
  に置く。YAML、ログ、証跡、コミットに平文を含めない。既存サービスの token と
  古い MCP には渡さない。
- **別ポート**: 8320/8321/8188 と重複しない loopback port（例: 一意な
  18xxx）を選び、127.0.0.1 のみ bind。公開 bind はしない。
- **一時ストア**: 専用 `CREATION_DATA_DIR`（SQLite・objects・staging）、専用
  サービス出力/SQLite/inputs をそれぞれ一時ディレクトリに分離し、終了後に
  削除。Studio は一時 managed 設定で `protocol: native`、固定 pin
  （model/repo/revision/implementation_revision）、専用 unit/token/port、
  分離ストアを指定する。
- 上限検証: 未改変サービスの `SA3_MAX_DURATION` を既定 120 のままにするか、
  観測上限の伝播を明確に検証するため明示的な低い値（例 12）を使う場合は
  その値を事前に記録する。Studio 側は公開上限 30・設定
  `service_max_duration: 30` とし、`/models` の実値、REST/MCP の公開上限、
  受付結果を照合する。

## 4. 既存キャッシュの読み取り専用利用

- 既存キャッシュは変更しない。専用一時領域に必要 snapshot の読み取り専用
  ミラーを作る（bind mount の ro、または複製後にディレクトリ 0555・ファイル
  0444、可能なら reflink/hardlink）か、既存パスを読取専用で参照できることを
  運用者が保証する。
- 専用サービスは `HF_HUB_CACHE=<一時読み取り専用キャッシュ>`、
  `HF_HUB_OFFLINE=1`、`SA3_DEFAULT_MODEL=medium` で起動し、事前・事後で
  既存キャッシュの内容・mtime・hash が不変であることを記録する。重み取得は
  行わない。

## 5. 暫定 VRAM 上限の根拠

設定例の `peak_vram_mib: 5120` は実機値として採用しない（前回実測のロード
ピーク割当 8,909.48 MiB を下回る）。

- 前回 A16（RTX 3090、外部 7 コンテキスト、既存同一キャッシュ）の実測:
  model load peak allocated **8,909.48 MiB**、inference peak allocated
  5,115.48–5,117.98 MiB、inference peak reserved 約 **9,382 MiB**。
- 暫定試験値として `peak_vram_mib=10240`、`warm_vram_headroom_mib=1024`
  （入場閾値 11,264 MiB）を使えるのは、前回と同じ条件・同じ GPU・十分な
  空き VRAM（現在 23,345 MiB）を事前確認した試験時のみ。ロード実測より約
  1,330 MiB、reserved 実測より約 858 MiB の余裕を見込むが、**最終の実測
  プロファイル値ではない**。
- 実機受入では実際の model load / inference の peak allocated・reserved、
  NVML の実行前後空き MiB、温度、managed cgroup を新規に計測し、その実測に
  基づいて `peak_vram_mib` を確定する。空きが `peak + headroom` 未満なら
  `execute` 直前再検査で開始しない。物理 OOM は意図的に起こさない。

## 6. 外部 GPU 負荷・共存の扱い

- 実行前に NVML の external compute context 数を読み取り専用で記録する。
- 外部 GPU 負荷がある場合は、外部プロセスを停止・変更せず、strict（既定）
  の拒否と `external_compute_policy: shared` の完全・新鮮な証拠、温度、
  `peak_vram_mib + warm_vram_headroom_mib` 条件での入場・warm 再利用・
  execute 直前再検査・idle 回収を確認する。
- 外部 GPU 負荷がない場合は、その状態を記録し、native の隔離生成・取得・
  上限・再利用・idle 解放・取消・障害復旧のみを実施する。外部負荷との共存は
  実外部負荷が揃った別機会に別途検証し、人工的な外部負荷を実共存の証跡として
  扱わない。

## 7. 実施項目と後片付け

1. 固定 source/OpenAPI fixture/cache/listener/GPU/依存環境の hash・状態を
   実行前後で記録。
2. 未改変専用 unit を起動し、実 REST と実 stdio MCP で native 生成・取得・
   正規化 prompt・解決 seed・ローカル SHA-256 来歴・上限・warm 再利用・
   idle unload・取消・中断/故障復旧・GPU 回収を確認（意図的物理 OOM なし）。
3. 証跡は認証情報・prompt 本文・実ホストパスを除外してサニタイズし、実装と
   別コミットで記録。
4. 後片付け: 専用 unit を停止・inactive/cgroup 空/NVML 管理コンテキスト消滅・
   空き MiB 回復を確認後に unit ファイル削除。一時 token・設定・SQLite・出力・
   ストア・読み取り専用キャッシュミラーを削除し、残存 unit/プロセスなしを
   確認。既存キャッシュ・既存サービス・ComfyUI・外部プロセスは不変であること
   を再確認。
5. 専用環境が不足する場合は不足項目と未検証範囲を記録し、実機受入を実施
   しない。
