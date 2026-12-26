# バックエンド契約

公開 Model は [types.json](../contracts/schemas/types.json) の Model/Resource、内部境界は [adapter.pyi](../contracts/interfaces/adapter.pyi) と [runtime.pyi](../contracts/interfaces/runtime.pyi)。管理設定は backend ID、モデル ID/version、adapter factory、schema と UI 用 title/description、デバイス・ピーク・期限・format・ライセンス・ランタイム profile を登録する。同じ ID/version の定義は immutable とし、変更は version を更新。ready の GPU モデルには計測済みピークと固定された資源プロファイルが必須。

Core は startup で Adapter.describe の返す登録 Model と設定を突合し、health から Backend を整形する。describe と health は推論を開始しない。installation、availability、GPU 瞬間入場可否は別々の値。registry は閉じた factory map。モデルの実パラメータに prompt または seed がなければ Asset の対応値は null。runtime reuse_key は backend/profile/model/version と精度、アダプター固有のロード設定 digest の連結から算出し、入力プロンプトと seed を含めない。

Runtime.start はホストロックを得て管理プロファイルを照合。Core が claim 後に admit を呼び、安全な入場までだけ再キュー可能。execute は初回の LOADING（必要時）と RUNNING を emit して load/run を監督する。Core が Progress/fence を照合して状態を更新する。アダプター run 内の emit は RUNNING の進捗に限る。Runtime は競合、例外、タイムアウト、cancel と finish を直列化し、Core は結果の配置と成功判定を所有する。アダプターは DB、公開ストア、他の workspace を直接操作しない。run は渡した staging 内の閉じた通常ファイルの相対パス、メディア型、role、来歴、検査メタデータを返す。cancel は最善努力のシグナルで、finish の回収保証を Runtime が担う。

- **Native Python** は別 venv の管理環境。固定 argv のローカルプロトコルを使う場合は改行区切り JSON の start/progress/result/error と fence、サイズ上限 64 KiB/行を採用し、ログは stderr。バイナリは staging のファイル。最初の実装は mock 用隔離プロセスでこの境界を確認する。
- **HTTP** は運用者設定の固定 base URL と固定認証情報、接続 2 秒・読み取り 5 秒・全体はジョブ期限、リダイレクト無効。ローカル GPU の HTTP は gpu レーンかつ専用停止可能 unit が必須。Studio 直下の GPU に触れないオプトイン外部サービスは remote レーン。取消確認が無い場合は終端エラーを返し、外部処理の停止を保証扱いしない。
- **ComfyUI（後続）** は専用の loopback インスタンスと固定 revision、API 形式の承認済みテンプレートを使用。node ID/input 許可リストの型付き値だけを置換。/object_info で前提確認、/prompt → prompt_id、/ws と /history の相関、/view から成果物取得。頂点数等は必要に応じ別途解析。targeted cancel の対応は固定版の fixture で検証し、未確定の interrupt 時は専用ワーカーの停止で回収する。/free は補助。
- **Command（後続）** は FFmpeg/ffprobe、Blender の固定プロファイルを使用。CPU 実行を既定とし、入力は ID で解決した read-only ファイル。固定テンプレートと数値、列挙引数のみ許可する。

## Stable Audio 3 初回アダプター

読み取り調査は [RESEARCH](RESEARCH.md) を参照。稼働中の既存インスタンス宛て生成を標準設定で無効化する。運用者が同じ実装の専用インスタンスを用意し、異なるポートと専用 token、分離した出力/SQLite、モデルキャッシュの read-only マウントを設定する。既存インスタンスの独立利用は可能。外部で生成中は NVML の入場待ちが働く。専用インスタンスの認証情報へのアクセスを Studio と運用者に限り、古い MCP に Studio 専用 token を渡さない。既存の idle 既定値は 60 秒。専用インスタンスでは Studio の idle 時間より長い値を設定する。

Studio のアダプターは operator 設定 `protocol` で二つのプロトコルを明示選択する。応答の探索による自動判定・フォールバックは行わない。省略時は `extended` で、既存 fixture 契約の挙動と検証を維持する。明示値が `native` / `extended` の完全一致でない（空・型不正・大小文字違い・空白付き・未知値）場合は Core の設定読込み（`studio/core/config.py`）が `ConfigError` を返し、`Container` 生成や `Runtime.start()`、HTTP クライアント生成、unit 操作より前に停止する。アダプターを直接構築した場合も client 生成前に同様に失敗する。

- **`extended`（既定）**: 既存 fixture 契約を凍結維持する。`/health` の `service_max_duration`、`POST /models/load`、`artifacts[]` と上流宣言 `sha256` の必須照合を維持する。既存設定が黙って上流 digest 検証からローカル hash 来歴へ移らないよう既定は `extended` とする。
- **`native`（明示選択）**: 未改変の固定 Stable Sound サービス（サービス revision `90d1df244e613a47acd01950eac78fb506695f72`、OpenAPI `0.1.0`、`implementation_revision` `4007b6f2987bcb760626c2b4ae3e3541753984e9`）に対応する。Medium の pin は `stabilityai/stable-audio-3-medium` @ `d4d3579395a8ac0df4ab13b5b1d7138ce7290f81`。`model`、`model_repo`、`model_revision`、`implementation_revision` がすべて設定され一致しない限り劣化・未資格とし、`load()` は生成 POST 前に `MODEL_UNAVAILABLE` で閉じる。native の `prompt` は固定サービスの `GenerateRequest`（`str_strip_whitespace=True`、min/max length 1–2000）と同じく前後空白を除去してから送信・照合・実効 parameters・来歴へ記録する。空白のみとなる入力は生成 POST 前に `INVALID_INPUT` とし、上流が正規化済み prompt を任意に変更した場合は `ARTIFACT_INVALID` で拒否する。`extended` の prompt は既存どおりに扱う。

| Studio 操作 | Stable Audio API と変換 |
|---|---|
| 診断 | `GET /health`（200 JSON、許容 `status`、`cuda_available: true`）と Bearer `GET /models`。`native` は一致する model の `id`/`repo`/`revision`/`cached: true`・トップレベル `implementation_revision`・範囲 `[0.5, 600]` の有限な `service_max_duration` を照合する。`extended` は従来どおり `/health` の `service_max_duration` も読む。 |
| Submit | Bearer `POST /audio/generate`、JSON Content-Length 必須で 16 KiB 以下、redirect 無効。model=medium、mode=text-to-audio。duration、seed、steps、ogg を許可。上限は 30 秒、設定 `service_max_duration`、`native` で一致した認証済み `/models` が返す有限上限（資格化時のみ）の最小値。低い上限はモデル記述に反映し REST/MCP の受付と照合する。 |
| Load | `extended` は準備確認後に `POST /models/load` を 1 回送る。`native` は `POST /models/load` を送らず、管理 unit 起動後の認証済み readiness/qualification 確認のみを行う。実際のモデルロードは上流生成ジョブ内で遅延実行される。Studio の `LOADING` は unit 起動と native readiness 確認、`RUNNING` は生成 POST 前から始まる。 |
| Poll | `GET /jobs/{job_id}`。`native` の `queued` は `submitted`/0%、`running` の `loading`/`sampling`/`saving` は安全化した `RUNNING` stage に写像し、`sampling` の percent は `completed_steps / 実効 steps` から算出する（native は `total_steps` を持たない）。`cancelling` は終端まで実行中として扱う。terminal は succeeded/failed/cancelled。上流の `interrupted` は failed として判別する。公開 `ErrorCode` に `interrupted` が無いため、Studio は `UPSTREAM_ERROR` とサニタイズ済みメッセージに写像する（[DECISIONS](DECISIONS.md) D15）。 |
| Cancel | `POST /jobs/{job_id}/cancel` → `GET /jobs/{job_id}` で終端確認。上流の状態と Studio のフェンスは別。期限内に確認できなければ `CLEANUP_UNVERIFIED` とし、Runtime が専用 unit の停止と検証を行う。native の遅延ロードは次の安全点まで中断できない場合があるが、取消証明を作り出さない。 |
| Collect | `GET /artifacts/{job_id}/metadata` と固定パス `/artifacts/{job_id}?format=wav|ogg`。メタデータの `path`/`download_url` は使わない。両プロトコルの成果物ダウンロードは宣言 bytes と設定上限で有界なストリーミング読み取りを行い、Content-Length 異常（非数値・負値・重複・宣言 bytes 不一致・上限超過）、圧縮符号化（Content-Encoding/Transfer-Encoding）、長さ不明の上限超過、途中切断・途中通信エラーを拒否し、異常・取消時に応答を閉じる。上限を超えるバイトを保持・展開しない。`native` は succeeded job の `job_id`/実効 parameters/解決済み seed を照合し、documented `Artifact` の `artifact_id == job_id`、model/repo/revision/implementation_revision、parameters/seed、要求形式と完全一致する重複なしの `files[]`、正の宣言 bytes（サイズ上限内）と実ダウンロード長の一致、必須項目の型を検証する。WAV/OGG を独立検証し全件検証後に staging へ書く。WAV を source、OGG を derived とし、実効 seed と revision を保存する。 |
| Release | `POST /models/unload` は 409 の可能性があり、現行実装は torch のキャッシュ解放を含む。確実な切替・異常回帰には管理対象プロセスの停止と検証を用いる。 |

**Digest の区別**: `extended` は上流宣言 `sha256` を必須とし実バイトの hash と一致しなければ `ARTIFACT_INVALID` とする（既存回帰を維持）。`native` は上流 digest を持たないため、宣言 bytes と独立メディア検証の後に実ダウンロード bytes からローカル SHA-256 を算出・記録し、inspection metadata に `digest_source: "local_sha256"` と `upstream_sha256_verified: false` を明示する。上流 digest 検証を主張しない。上流の完全性証拠が必要なら別の承認済み互換サービス revision で扱う。

`service_max_duration` は設定上のローカル上限・フォールバックとして残る。native の観測上限は一致した認証済み `GET /models` の項目だけから読み、`/health` を上限の出所にしない。劣化した観測は以前に資格化した上限を置き換えず、`load()` 試行は開始時に未資格化し、完全に `ok` の確認でのみ観測値を公開する。

最初の adapter テストは HTTP fixture。native の非機密 OpenAPI と応答 fixture は `ops/stable-audio/openapi.native.fixture.json` と `native.responses.fixture.json` に置く。上流 ID は実行中の相関だけに用いる。再起動時は管理 unit ごと停止し、未完了ジョブを再送しない。生成 POST の応答が不確かな場合は再送せず一回の POST 後に `UPSTREAM_UNKNOWN` とし、404 等でプロトコルを切り替えたり `/models/load` を試したりしない。音声から音声、inpaint、continue は入力ディレクトリとクロスサービスの安全な転送が決まるまで公開しない。署名やライセンス条件を確定するまでは配布用実モデルとして登録しない。

## Mock

標準設定は軽い mock。モデル ID `mock-image`、`mock-audio`、`mock-mesh`、`mock-voxel`、version `1`、別設定で仮想 GPU lane に切替。仮想 GPU の既定ピークは 1024 MiB。schema は MockParameters。固定 seed と prompt の hash から、固定ヘッダの小型 PNG、PCM16 mono WAV、埋め込みバッファのみの三角形 GLB、Voxel JSON を生成する。mock-origin と mock=true が Job/Asset/GUI/MCP へ伝播する。メディア bytes は ID、時刻、外部乱数を除外する。来歴時刻や ID は実行ごとに付与する。

仮想 Clock・仮想 NVML・fixture worker で LOAD/RUN/unload、同時 claim、温度、外部占有、OOM、例外、異常終了、停止を再現。simulate=stall は deadline で停止、crash は worker の異常終了、OOM は GPU_OOM と隔離後回復試験に用いる。試験の外部占有や温度は Runtime のローカル fixture で注入し、公開 API に操作を追加しない。短い動画 mock は任意の FFmpeg fixture。標準セットには含めない。
