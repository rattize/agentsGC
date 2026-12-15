# 0d9a9ea 独立監査所見

所見は、実アプリを使う追加診断と該当コードを突き合わせた結果。再現の入口は [verify.py](verify.py)、コマンドと観測値は [TEST_RESULTS.md](TEST_RESULTS.md)。行番号は被監査コミット `0d9a9ea` に対応する。

## T01 — High — 停止した Core が所有権解放後も SQLite に成果物を公開する

- **要件・箇所**　単一 Core のストア所有、停止・再起動時の回復、素材公開の一貫性。A06/A09、[dispatch.py の終了処理](../../studio/core/dispatch.py#L78)、[staging の後始末](../../studio/core/dispatch.py#L283)、[収集と公開](../../studio/core/dispatch.py#L365)、[ASGI の終了処理](../../studio/app.py#L128)、[ロック解放](../../studio/core/container.py#L364)、[成功 CAS](../../studio/core/assets.py#L692)。
- **再現と観測**　mock-image を REST で送信し、正常に収集した成果物の `publish_success` を別スレッドで停止させる。元の ASGI lifespan を閉じ、同じ一時データを使う別 Container に実際のストアロックを取得させてから、元の公開スレッドを解放する。別 Container がロックを保持した状態で、元のスレッドが `POST_PROCESSING` を `SUCCEEDED` に更新し、asset 2 件を SQLite にコミットした。同一プロセス内の独立した二つの Container で計測し、二つ目はロック取得の直後、復旧処理に入る前に止めた。通常の実プロセス SIGKILL 復旧は既存試験で通過した。
- **原因**　Dispatcher は外側の Task を取り消して await する。実行中の `asyncio.to_thread` は OS スレッド内で継続し、終了処理はその完了を追跡せずロックを解放する。公開トランザクションは claim 期限と fence/state を検査する。次の所有者が旧 fence を清算するまでの間は、その CAS が通る。
- **期待と修正**　ストアの更新を行う収集・公開・claim・入力準備を所有期間内に収める。終了時は新規投入を止め、進行中の I/O を完了または中断確認まで追跡する。staging の消去をアクセス元の終了と順序付け、所有権を保持したまま DB とファイルを確定または回収する。契約上の期限と取消順序を維持する。
- **必要な回帰**　収集直後、公開トランザクション直前、claim/input 準備中の各バリアで graceful shutdown を開始する。旧 writer が完結するまで次の所有者が取得不能、または確実に無効化された旧 writer に後続変更がないことを、SQLite とファイルの両方で確認する。別 Uvicorn プロセスの終了競合でも検証し、既存 SIGKILL・取消・期限・クラッシュ回収を維持する。

## T02 — High — 生成ファイルは staging に書かれた時点でストア容量を超える

- **要件・箇所**　staging を含む永続ストア上限、空き容量および disk-full の扱い。A10、[staging 作成](../../studio/storage/objects.py#L246)、[使用量集計](../../studio/storage/objects.py#L315)、[成果物配置時の予約](../../studio/storage/objects.py#L712)、[mock 出力](../../studio/backends/mock/__init__.py#L333)、[Stable Audio 出力](../../studio/backends/stable_audio/__init__.py#L1035)。
- **再現と観測**　ストア上限 100 B、空き容量の予備 1 B、通常の CPU mock-image を REST で受付する。生成完了後の実収集呼び出しの直前に `usage()` が 255 B、`reserved_bytes` が 0 B だった。配置で `FAILED/DISK_FULL` となり、公開 asset は 0。通常生成だけで設定上限を一時的に 155 B 超過した。実デバイスの ENOSPC は注入していない。
- **原因**　staging のディレクトリは割り当てられるが、生成バイトの予約を保持しない。既存 Adapter は直接 staging に書き込み、予約されるのは収集・コピーの段階。S05 の rename 競合対策はその配置段階で有効。
- **期待と修正**　通常 Adapter と管理ワーカーは、出力を書き込む前に実効的な予算を取得する。Core が管理する書き込み境界またはワーカーに強制可能な staging 上限を用い、upload、private input、出力、配置コピーの一時共存を予算化する。成功、失敗、取消、再起動で予約を清算する。内部 Adapter 契約に変更が必要な場合は保守者手順で提案する。
- **必要な回帰**　小容量で通常 mock が安全に `DISK_FULL` に収束し、実行中の各バリアを含めて物理使用量と未使用予約の合計が上限内になること。並行の upload・生成、容量ちょうど、途中取消・停止、過剰出力する fixture worker でも同じ不変条件と破片の回収を確認する。

## T03 — Medium — Stable Audio の準備期限と認証拒否の終了条件が守られない

- **要件・箇所**　A15 と S01 の managed cold start 準備窓、認証失敗の早期終了、POST の非再送。[HTTP probe](../../studio/backends/stable_audio/__init__.py#L542)、[準備窓と再試行](../../studio/backends/stable_audio/__init__.py#L659)、[ロード前の判定](../../studio/backends/stable_audio/__init__.py#L748)。
- **再現と観測**　接続と応答を制御する HTTP fixture で、準備窓 50 ms に対して正常な `/health` を 150 ms 遅らせた。最初の probe から約 155 ms 後に `POST /models/load` が送られ、生成 POST 1 回で `SUCCEEDED` になった。別ケースで `/health` が 401、続けた `/models` が切断を返すと、`/health` と `/models` を各 5 回呼び出してから `MODEL_UNAVAILABLE` になった。この場合の load/generate はともに 0。
- **原因**　準備期限は再試行の sleep 前にだけ照合され、個々の GET と成功判定に適用されない。二つの GET を同じ例外ハンドラーで覆うため、二つ目の例外が最初の HTTP status を消す。status が両方空の場合に接続拒否とみなしている。
- **期待と修正**　正の準備窓を個々の GET と load の直前にも適用する。`/health` の明示的な認証拒否や利用不可の回答を保持し、不要な `/models` を送らない。再試行の可否は例外の種別で判定し、起動待ちとして許可された接続拒否に限る。claim の全体期限、取消、認証付きリクエスト、POST 非再送を維持する。残時間ゼロで許す操作を明記する。
- **必要な回帰**　遅い `/health` と遅い `/models`、準備窓をまたぐ成功応答、401/403 の直後に接続を落とす fixture、read timeout、準備中の取消。失効または拒否後に load/generate が 0、リスナーが間に合う場合は各 POST が 1 で WAV が有効と確認する。

## T04 — Medium — 音声の能力上限が確認されても初回生成が失敗すると公開されない

- **要件・箇所**　A12/A15、S06 の観測済み capability と REST/MCP の一致。[実行後の公開分岐](../../studio/core/dispatch.py#L302)、[ローカル snapshot 更新](../../studio/core/container.py#L135)、[観測上限の保存](../../studio/backends/stable_audio/__init__.py#L569)。
- **再現と観測**　HTTP fixture で CUDA・キャッシュ・revision を照合し、上限 3 秒の応答とロード成功を返す。1 秒の初回生成だけ上流エラーにする。Adapter の上限は 3 秒、終端は `FAILED/UPSTREAM_ERROR`。診断 GET を挟まず REST のモデル詳細を読むと最大 30 秒で、同じモデルに 4 秒を指定した submit は `202`。正常に初回生成が完了する場合の 3 秒公開・MCP 一致・4 秒拒否は既存回帰で通過した。失敗ケースの応答値は REST で直接計測した。
- **原因**　Adapter は probe 時点で上限を保存する。Core の公開 hook は `Runtime.execute()` が Result を返した経路にだけあり、ジョブ失敗経路はその前で return する。
- **期待と修正**　有効な資格確認で得た能力を、以降の生成の成否とは独立して次回の schema 読み取りと受付に反映する。ローカル snapshot からの更新を再利用し、資格未確認の値や不正な binding を ready にせず、カタログ更新のための HTTP・unit 操作を増やさない。
- **必要な回帰**　初回ロード成功後の generate 失敗とエラー確定後に、`GET /v1/models` の該当詳細と実 stdio の `get_model` が 3 秒を返し、4 秒指定を REST/MCP が同じエラーで拒否する。3 秒以内の次回生成、queued snapshot、POST 回数も確認する。

## T05 — Medium — GPU 取消の停止待ちが独立 CPU レーンを止める

- **要件・箇所**　A04/A07 の CPU 2 枠の独立性、GPU の隔離中に利用できる CPU 制御面。[Dispatcher の共通 tick](../../studio/core/dispatch.py#L117)、[GPU gate の照会](../../studio/core/dispatch.py#L142)、[取消の待機](../../studio/core/dispatch.py#L611)、[Runtime の GPU 状態ロック](../../studio/runtime/runtime.py#L670)、[停止と finish](../../studio/runtime/runtime.py#L1203)。
- **再現と観測**　fixture unit を使う仮想 GPU の stall job を REST で取り消し、executor 内の unit stop をバリアで止める。CPU mock-audio の受付は `202` で GET も応答するが、停止を保持した 1.25 秒の間は `QUEUED` のまま。バリア解放後に `SUCCEEDED`。通常の Dispatcher 間隔は 1 秒。実 unit や GPU の停止は行っていない。
- **原因**　単一 tick が取消処理と GPU 状態照会を await してから全レーンを回す。Runtime は GPU 停止検証中に GPU lock を保持し、CPU fence の `finish()` にもその lock が及ぶ。
- **期待と修正**　停止照合や遅い GPU 観測の間も、空いている CPU 枠の claim、実行、完了、取消を進める。レーンごとに待機を閉じ、GPU の専用 unit の帰属、排他、回収前の次回起動禁止を維持する。
- **必要な回帰**　managed 相当 fixture の stop または照会を保持したまま CPU 2 件を開始・完走させる。CPU の取消も解放前に確定し、GPU は stop 確認前に次の run を開始しない。隔離を伴う停止失敗でも繰り返す。

## T06 — Low — stage 変更で進捗上限を迂回し、成功した fence の履歴が残る

- **要件・箇所**　[ジョブ仕様](../../docs/JOB_LIFECYCLE.md#L26) の通常進捗最大 1 Hz、fence の有限な寿命。[同一 stage の抑制](../../studio/core/jobs.py#L1042)、[通常の終端処理](../../studio/core/jobs.py#L633)、[成功と slot 解放の SQL](../../studio/core/assets.py#L719)。元の監査 CS-10 で指摘した進捗制限の残件。
- **再現と観測**　fixture Runtime を RUNNING で保持し、実 `JobRepository` に同じ時計 tick、同じ fence、異なる stage の通常イベント 4 件を渡す。4 件すべてが記録され、永続 revision が 4 増加した。通常の成功公開後も進捗履歴が 1 エントリ残った。時刻を固定した内部境界での計測。
- **原因**　比較する marker が現在と同じ stage の場合だけ 1 秒制限が働く。成功経路の更新は `AssetRepository` で直接行われ、`JobRepository` の一般終端時の marker 消去が呼ばれない。
- **期待と修正**　通常イベントの書き込みを fence 単位で制限し、永続の状態遷移は即時とする。成功を含むすべての終端で marker を清算する。頻度制限と区間内の逆行防止はそれぞれ保持する。
- **必要な回帰**　固定時計で stage が違っても 1 秒内の通常イベントは最大 1 件、LOADING/RUNNING 等の状態遷移は即時。成功・失敗・取消・再キューを反復して古い fence のイベントを拒否し、終了済み marker が蓄積しないことを確認する。
