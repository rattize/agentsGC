# 受入試験

A01–A15 と A17 は重み、外部ネットワーク、物理 CUDA を使わない。各試験は独立した一時ストア、fixture token、固定 seed と制御可能な時計を使用する。テストコードは標準再現コマンドに組み込む。A16 は専用の実機受入。

| ID | 操作と合格条件 |
|---|---|
| A01 契約 | OpenAPI 3.1 と外部 refs、JSON Schema 2020-12、状態遷移、MCP operationId を検証。実 API 応答の全種類を fixture で検証し、Job/Asset/Model のフィールドを比較。 |
| A02 共有と認可 | operator と agent が同一プロジェクトの相互の job/asset を REST と MCP・GUI から取得。未認証 401、scope 不足 403、他プロジェクト 404、cookie Origin 拒否、token ローテーションでセッション失効。 |
| A03 受付 | submit 同時再送は 1 レコード、別内容で 409、入力 schema の不一致は 422、actor を偽装できず、初回 202 は Location を返す。 |
| A04 排他と優先 | 仮想 GPU に並列投入し、任意時点の GPU 実行は 1。interactive は active を中断せず、実行可能な normal が連続 interactive 3 件の次に進む。CPU 2 件は独立。 |
| A05 取消 | QUEUED は即 CANCELLED。ロード、推論、配置と成功 CAS の各バリアで取消。取消が先なら素材 0。成功が先なら同じ終端を返す。古い fence の進捗と取消は別ジョブに影響しない。 |
| A06 復旧 | PREPARING/LOADING/RUNNING/POST_PROCESSING/CANCELLING で強制終了、再起動で INTERRUPTED、QUEUED は再開、SUCCEEDED は保持。孤児は非公開・回収、回収不能で GPU 隔離。 |
| A07 物理境界の模擬 | 外部 compute と不足 VRAM、熱、欠測を注入。strict（既定）は外部 compute で `gpu_external`、shared は同じ外部コンテキストをテレメトリとして保持し完全・新鮮な証拠、温度上限、`peak_vram_mib + warm_vram_headroom_mib` の容量が揃う場合だけ入場する。両ポリシーで欠測・stale・不完全証拠・容量/温度/隔離違反は拒否し、CPU は継続。外部 PID に停止を送らない。期限と閾値回復を観測し、二重 Core の GPU 所有を拒否。 |
| A08 Runtime 回復 | 同一 reuse_key のロードは 1 回。後続ジョブなしで idle 期限に停止し、CPU ジョブと状態照会で期限が延びない。期限直前の同一キー再利用と idle 停止の競合を再現し、古いタイマーによる実行中の停止がない。別キーは旧ワーカーの回収確認後に起動。OOM・クラッシュ・停止不能・タイムアウトを注入し、回収前の次回起動は 0。停止不能で隔離、mock が回復した次回起動で復帰。 |
| A09 素材コミット | 一つの asset の書込み、rename 後、DB commit の前後で故障を注入。部分公開 0。成功で metadata/bytes/hash/親を一致させる。使用中 input の削除は 409。 |
| A10 安全な I/O | 不正な名前、非有限値、symlink/hardlink、範囲外 voxel、GLB 外部参照、サイズ超過、disk full を拒否し、他ファイルを更新しない。Range 206/416 のヘッダとバイトを照合。 |
| A11 素材互換 | PNG/WAV/GLB/voxel-json を独立パーサーで確認し、同 seed/prompt が同 SHA を出す。mock 表示、派生の来歴、素材タグ、アップ/ダウンロード往復を確認。動画は任意構成。 |
| A12 API 運用 | 不正 cursor、レート制限 429、待機理由の秘匿、inactive backend、再送で追加枠なし、タグ置換を確認。 |
| A13 GUI | 1280px と狭いビューポートでログイン、フォーム検証、ジョブ完了・取消、operator の agent 生成物プレビュー、GLB orbit と voxel を確認。ブラウザー2系統の結果を記録。 |
| A14 MCP | stdio 初期化、tool list、モデル詳細、submit 即時復帰、poll、cancel、inspect/取り出し、認証エラーと preview サイズ上限。固定版 OpenCode/Codex/Claude Code を実際に利用できた範囲で記録し、未接続クライアントを明示。 |
| A15 音声 HTTP | 非機密 OpenAPI 契約から extended と native の fixture を作成する。extended は `/health` `service_max_duration`、`POST /models/load`、`artifacts[]` 上流 `sha256` 必須を凍結維持し、load/queued/progress/cancel/unload/metadata/download と timeout、接続断、POST 一回を再現する。native は固定 OpenAPI の `/health`/認証 `/models`、`/models/load` 不在、遅延ロードの `loading`/`sampling`/`saving` と `completed_steps` 進捗、`cancelling` 継続、`files[]` の Artifact、必須 pin と有限上限の劣化判定、実効 parameters/解決 seed/model/revision/形式/bytes 照合、ローカル SHA-256 来歴と extended 上流 digest 検証の区別、404 や不確実応答の非フォールバック・非再送、取消未確認を再現する。未知 `protocol` は Core 設定読込みで `ConfigError` となり、実アプリ起動試験で HTTP クライアント生成・HTTP 通信・unit 起動停止・`Runtime.start()` が各 0 件であることを計測する。REST/MCP のモデル上限と inspection 来歴を照合する。 |
| A16 実機 | 運用者が許可した専用 unit と既存キャッシュを一時ストアで利用。計測時に温度・free MiB・該当 cgroup を記録。strict（既定）の外部コンテキスト拒否と、`runtime.external_compute_policy: shared` を明示した実入場を確認する。外部 7 コンテキストを含むデスクトップでも外部プロセスを停止・変更せず、完全・新鮮な証拠、温度上限、`peak_vram_mib + warm_vram_headroom_mib` を満たす短い WAV の入場、`execute` 直前再検査、warm 再利用（load 1 回）、取消、故障からの stop、後続ジョブなしで idle 期限後に unit が inactive、cgroup が空、管理下の CUDA コンテキストが NVML から消えることを確認する。回収前後の空き MiB を記録する。別 reuse_key への切り替えは既存キャッシュを共有する 2 つの管理対象プロファイルでも試験可。旧 unit の回収確認と次のロード開始の順序を記録する。実行直前の外部確保で容量が崩れた場合は開始しない。既存単体サービスの正常性を GET で再確認し、既存 Stable Sound/ComfyUI を停止・変更しない。native 受入は互換 shim なしの未改変サービスで実 REST と実 stdio MCP の生成・取得、上限、再利用、idle 解放、取消、障害復旧、ローカル SHA-256 来歴を確認し、未知 `protocol` 起点前拒否の計測条件を記録する。GPU プロファイルに上限の実測値と安全幅を記録。新規重み取得なし。 |
| A17 モデルなし | CUDA 無し、空のモデルディレクトリ、ネットワーク無効状態で正規 API 起動と mock パイプラインを E2E 完走。Core の import に推論 SDK/PyTorch が入らないことを確認。 |
