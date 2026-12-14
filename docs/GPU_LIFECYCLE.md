# GPU の所有権と障害処理

Studio は固定 GPU UUID 向けホストロック（`flock`、サービスユーザー用のホスト上の固定パス）を起動時に取得し、Core が生存する間保持する。全プロファイルで同一ロックを使う。DB に GPU slot を一つ持ち、claim の書き込みトランザクションで job/fence と関連づける。ロックの遮断対象は Studio の別インスタンス。外部 LLM・デスクトップ・単体 ComfyUI は NVML で観測する。管理対象は運用者が登録した専用 systemd ユニットの cgroup で識別し、PID 再利用を避けるため PID 単体を kill の根拠にしない。

| GPU 状態 | 入場と遷移 |
|---|---|
| OFFLINE | 起動・観測欠落・ドライバ異常。NVML が健全になれば再観測して IDLE。CPU は継続。 |
| IDLE | 自分の CUDA ワーカーなし。条件を満たし claim を得たら RESERVED。 |
| RESERVED | 一つのフェンス。ロード・実行・成果物処理・終了確認を行う。成功時は RESIDENT_IDLE または IDLE。取消/故障/切替は DRAINING。 |
| RESIDENT_IDLE | フェンス解放済み。同一 reuse_key の次ジョブだけ同じワーカーを使える。別モデル、外部 compute の出現、サーマル閾値、60 秒 idle で DRAINING。順序の入替は行わない。 |
| DRAINING | 専用ユニットの停止と NVML 確認。次の GPU 起動は禁止。確認すれば IDLE またはブロック状態、失敗すれば QUARANTINED。 |
| BLOCKED_EXTERNAL | カウント可能な外部 compute が一つでもあれば既定で新規 GPU 入場を待つ。グラフィックスメモリも空き容量に反映。余裕不足は gpu_memory を理由にする。 |
| BLOCKED_THERMAL | 初期 80°C で入場停止・75°C 以下の連続 2 サンプルで解除。実機の監視方針に合わせて設定。実行中に越えた場合は記録して、終端後にアンロードを行う。 |
| QUARANTINED | cgroup 残存、GPU の回収確認不能など。自動起動を禁止。運用者が対象ユニットと GPU を調査した上で Studio を再起動し、起動時再照合を通過させる。 |

NVML は 2 秒間隔で総/空き MiB、温度、compute PID と必要なら graphics PID を読み取る。3 回連続失敗または最新サンプルから 6 秒超は OFFLINE（回収中なら隔離）。入場直前に再サンプル。新規ロードは空き >= 資源プロファイルのピーク + 1024 MiB。ウォーム再利用は観測した自分の常駐 VRAM をピークから引いた差分（下限 0）+ 1024 MiB が空いていること。常駐量の帰属が不明ならピーク全量を要求する。未知の GPU プロファイルは unqualified。外部プロセスが開始直後に割り込めるため、NVML の判定はスナップショット。実行中の外部活動は記録し、外部プロセスにはシグナルを送らない。

取消はアダプターの協調停止に最大 10 秒、その後は運用者が事前に許可した専用ユニットの stop、TERM から KILL への設定上の上限 15 秒。stop 後は最大 10 秒、ユニット inactive・cgroup の空・帰属した compute コンテキスト消失を確認する。停止前後の VRAM を記録し、回収確認に加えて次の入場条件を再計算する。他プロセスによる使用量変動があり、単純な全体メモリ差分だけでは帰属を確定できない。OOM、ワーカークラッシュ、タイムアウト、上流 ID 不明はウォーム維持不可。各障害を記録して専用ユニットを停止する。`torch.cuda.empty_cache()` はキャッシュの処理として扱い、CUDA プロセスの回収確認には使わない。

専用ユニットは immutable な名前とコマンドの許可リスト、`KillMode=control-group`、`Restart=no`、可視 GPU 制限、別ループバックポートを持つ。Core に root または Docker ソケットのアクセスを付与しない。既存コンテナを使う場合は運用者が限定された unit/launcher を配備し、ホスト上の実 cgroup を識別・検証できることを要求する。起動時には既知の全 managed unit を回収し、未検証 GPU を隔離。Core 以外の主体が管理下ランタイムへ送信できない構成を GPU 接続の有効化条件とする。

`Runtime.cancel(fence)` は同一フェンスについて冪等で、取消の意図が execute より先に届いても開始を阻止する。finish は同じフェンスで直列化し、ワーカー再利用または停止を確定する。keep_warm=False は同じフェンスの暫定的な keep_warm=True を上書きできる。Runtime は次の admit までウォーム維持の元フェンスを保持する。Core は前のスロットの終端コミットが済むまで、同じレーンの次の admit を呼ばない。全部回収できない場合は QUARANTINED に更新して RuntimeFault(CLEANUP_UNVERIFIED) を返す。新フェンスへの古い取消は無効。CPU 変換用プロセスも専用プロセスツリー、CPU デバイスのみ、並列度とメモリ/時間制限を使用する。
