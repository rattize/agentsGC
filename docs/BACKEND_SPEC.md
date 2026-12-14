# バックエンド契約

公開 Model は [types.json](../contracts/schemas/types.json) の Model/Resource、内部境界は [adapter.pyi](../contracts/interfaces/adapter.pyi) と [runtime.pyi](../contracts/interfaces/runtime.pyi)。管理設定は backend ID、モデル ID/version、adapter factory、schema と UI 用 title/description、デバイス・ピーク・期限・format・ライセンス・ランタイム profile を登録する。同じ ID/version の定義は immutable とし、変更は version を更新。ready の GPU モデルには計測済みピークと固定された資源プロファイルが必須。

Core は startup で Adapter.describe の返す登録 Model と設定を突合し、health から Backend を整形する。describe と health は推論を開始しない。installation、availability、GPU 瞬間入場可否は別々の値。registry は閉じた factory map。モデルの実パラメータに prompt または seed がなければ Asset の対応値は null。runtime reuse_key は backend/profile/model/version と精度、アダプター固有のロード設定 digest の連結から算出し、入力プロンプトと seed を含めない。

Runtime.start はホストロックを得て管理プロファイルを照合。Core が claim 後に admit を呼び、安全な入場までだけ再キュー可能。execute は初回の LOADING（必要時）と RUNNING を emit して load/run を監督する。Core が Progress/fence を照合して状態を更新する。アダプター run 内の emit は RUNNING の進捗に限る。Runtime は競合、例外、タイムアウト、cancel と finish を直列化し、Core は結果の配置と成功判定を所有する。アダプターは DB、公開ストア、他の workspace を直接操作しない。run は渡した staging 内の閉じた通常ファイルの相対パス、メディア型、role、来歴、検査メタデータを返す。cancel は最善努力のシグナルで、finish の回収保証を Runtime が担う。

- **Native Python** は別 venv の管理環境。固定 argv のローカルプロトコルを使う場合は改行区切り JSON の start/progress/result/error と fence、サイズ上限 64 KiB/行を採用し、ログは stderr。バイナリは staging のファイル。最初の実装は mock 用隔離プロセスでこの境界を確認する。
- **HTTP** は運用者設定の固定 base URL と固定認証情報、接続 2 秒・読み取り 5 秒・全体はジョブ期限、リダイレクト無効。ローカル GPU の HTTP は gpu レーンかつ専用停止可能 unit が必須。Studio 直下の GPU に触れないオプトイン外部サービスは remote レーン。取消確認が無い場合は終端エラーを返し、外部処理の停止を保証扱いしない。
- **ComfyUI（後続）** は専用の loopback インスタンスと固定 revision、API 形式の承認済みテンプレートを使用。node ID/input 許可リストの型付き値だけを置換。/object_info で前提確認、/prompt → prompt_id、/ws と /history の相関、/view から成果物取得。頂点数等は必要に応じ別途解析。targeted cancel の対応は固定版の fixture で検証し、未確定の interrupt 時は専用ワーカーの停止で回収する。/free は補助。
- **Command（後続）** は FFmpeg/ffprobe、Blender の固定プロファイルを使用。CPU 実行を既定とし、入力は ID で解決した read-only ファイル。固定テンプレートと数値、列挙引数のみ許可する。

## Stable Audio 3 初回アダプター

読み取り調査は [RESEARCH](RESEARCH.md) を参照。稼働中の既存インスタンス宛て生成を標準設定で無効化する。運用者が同じ実装の専用インスタンスを用意し、異なるポートと専用 token、分離した出力/SQLite、モデルキャッシュの read-only マウントを設定する。既存インスタンスの独立利用は可能。外部で生成中は NVML の入場待ちが働く。専用インスタンスの認証情報へのアクセスを Studio と運用者に限り、古い MCP に Studio 専用 token を渡さない。既存の idle 既定値は 60 秒。専用インスタンスでは Studio の idle 時間より長い値を設定し、load 前の GET /health から上流で実際に常駐しているモデルを確かめる。

| Studio 操作 | 現行 Stable Audio API と変換 |
|---|---|
| 診断 | GET /health と Bearer GET /models。cached と CUDA を検査し、model repo/revision・実装 revision・service_max_duration を突き合わせる。 |
| Submit | Bearer POST /audio/generate、JSON Content-Length 必須で 16 KiB 以下。model=medium、mode=text-to-audio。duration、seed、steps、ogg を許可。上限 30 秒と service_max_duration の小さい方。低い上限はモデル記述に反映する。 |
| Poll | GET /jobs/{job_id}。queued/running の stage と completed_steps を進捗に変換し、terminal は succeeded/failed/cancelled。上流の interrupted は failed として判別する。公開 `ErrorCode` に `interrupted` が無いため、Studio は `UPSTREAM_ERROR` とサニタイズ済みメッセージに写像する（[DECISIONS](DECISIONS.md) D15）。 |
| Cancel | POST /jobs/{job_id}/cancel → GET で終端確認。上流の state と Studio のフェンスは別。期限内に確認できなければ専用 unit を停止する。 |
| Collect | GET /artifacts/{job_id}/metadata と許可形式で /artifacts/{job_id}?format=wav または ogg。メタデータの path/download_url は使わず、自前の固定パスで取得し、サイズと音声ヘッダを検証する。WAV を source、OGG を derived とし、実効 seed と revision を保存する。 |
| Release | POST /models/unload は 409 の可能性があり、現行実装は torch のキャッシュ解放を含む。確実な切替・異常回収には管理対象プロセスの停止と検証を用いる。 |

最初の adapter テストは HTTP fixture。上流 ID は実行中の相関だけに用いる。再起動時は管理 unit ごと停止し、未完了ジョブを再送しない。音声から音声、inpaint、continue は入力ディレクトリとクロスサービスの安全な転送が決まるまで公開しない。署名やライセンス条件を確定するまでは配布用実モデルとして登録しない。

## Mock

標準設定は軽い mock。モデル ID `mock-image`、`mock-audio`、`mock-mesh`、`mock-voxel`、version `1`、別設定で仮想 GPU lane に切替。仮想 GPU の既定ピークは 1024 MiB。schema は MockParameters。固定 seed と prompt の hash から、固定ヘッダの小型 PNG、PCM16 mono WAV、埋め込みバッファのみの三角形 GLB、Voxel JSON を生成する。mock-origin と mock=true が Job/Asset/GUI/MCP へ伝播する。メディア bytes は ID、時刻、外部乱数を除外する。来歴時刻や ID は実行ごとに付与する。

仮想 Clock・仮想 NVML・fixture worker で LOAD/RUN/unload、同時 claim、温度、外部占有、OOM、例外、異常終了、停止を再現。simulate=stall は deadline で停止、crash は worker の異常終了、OOM は GPU_OOM と隔離後回復試験に用いる。試験の外部占有や温度は Runtime のローカル fixture で注入し、公開 API に操作を追加しない。短い動画 mock は任意の FFmpeg fixture。標準セットには含めない。
