# 2bac20c 独立監査所見

被監査コードは `2bac20c`。各診断は使い捨てのストアを使う。再現コマンドと観測は [試験結果](TEST_RESULTS.md)、診断コードは [reproduce.py](reproduce.py) を参照。

## U01 · High · ストア所有権を引き渡した後に旧 Core が書き込む

- **要件** A06、A09、単一 Core のストア排他。次の所有者は旧 Core の変更が終わったストアを受け取る。
- **再現と観測** REST で mock-image を投入し、旧 Core の最後の所有権検査を通った SQL `COMMIT` の入口でスレッドを止める。旧 ASGI lifespan を終了し、別 Container に同じルートの実 `flock` を取得させる。旧スレッドを再開すると `POST_PROCESSING → SUCCEEDED` となり、素材 2 件が公開された。別ケースでは収集を終了猶予 0.1 秒より長く止める。別 Container がロックを取得した後、旧 Core がファイル 2 件を含む staging を削除した。両ケースは同一プロセス内の独立した Container を使い、次の所有者は起動時回復に入る直前で止めた。
- **原因** DB の検査と `COMMIT` が直列化されていない。公開を行う executor スレッドは待機対象外。収集の待機がタイムアウトしても ASGI はロックを解放し、完了コールバックは後から無条件に staging を削除する。[DB トランザクション](../../studio/core/db.py#L200) · [終了待機](../../studio/core/dispatch.py#L190) · [遅延 cleanup](../../studio/core/dispatch.py#L102) · [ロック解放](../../studio/app.py#L128) · [staging 削除](../../studio/storage/objects.py#L660)
- **修正と回帰** 新規書込みの受付を閉じ、OS スレッドによる commit・rollback・書込み・削除が終わるまでロックを保持する。猶予切れで終了を要求する場合も、書き手の停止が確認できるまでは同じルートを引き渡さない。最終検査後の commit と猶予を超えた収集の両バリアで、次の Core の取得と SQLite・ファイルの変更を照合する。別 Uvicorn プロセスでの graceful hand-off と SIGKILL 復旧も再実行する。

## U02 · Medium · 子ワーカーからの直接書込みは staging の容量上限を越える

- **要件** A10、staging を含む設定済みストア上限。ヘルパー経由だけを守る現行方針は D40 に明記済み。
- **再現と観測** 実効上限 64 B の一時ストアで、現在の Adapter 契約どおり staging のパスを受け取るローカル fixture 子プロセスに 101 B の PNG を書かせる。収集前は使用量 101 B、予約 0 B。収集後は `FAILED/DISK_FULL`、公開 0 件。通常の mock と Stable Audio は共有ヘルパーを使い、旧 T02 の 100 B 回帰は通る。物理 ENOSPC は未注入。
- **原因** 容量制御はプロセス内の `write_artifact` 経由。パスを直接渡す現行境界には子プロセスの書込みを強制停止できる仕組みがない。[書込み境界](../../studio/backends/paths.py#L44) · [予算登録](../../studio/storage/objects.py#L353) · [収集](../../studio/storage/objects.py#L912) · [D40](../../docs/DECISIONS.md#L329)
- **修正と回帰** ワーカー導入前に、事前予約付きの出力経路か、事前予約と一体で強制できるファイルシステム予算を使う。内部インターフェース変更が必要なら保守担当の契約手順に従う。別プロセスの過剰出力と upload／private input／配置コピーを並行させ、書込み中も上限内、取消・終了・再起動後に残留がないことを確認する。

## U03 · Medium · Stable Audio の準備窓が HTTP 全体と再試行を制限しない

- **要件** A15、D31/D41 の単一単調時計期限。401/403 の即時判定と POST 非再送も維持する。
- **再現と観測** 120 ms の窓で、ループバック HTTP サーバーがヘッダーを即返し、ボディを約 35 ms ごとに送る。準備失敗まで 287 ms、`/health` 1 回、`/models`・load・generate は 0。別ケースでは 35 ms の窓に対して接続拒否を返し続けると、約 35.6 ms に 2 回目の `/health` が送られた。旧 T03 の 401/403 と遅延成功後の POST 抑止は通る。
- **原因** 個別 HTTP タイムアウトではボディを含む総経過を制限できず、再試行 sleep 明けに GET 発行前の期限再確認がない。[GET](../../studio/backends/stable_audio/__init__.py#L582) · [再試行](../../studio/backends/stable_audio/__init__.py#L844)
- **修正と回帰** 正の窓をリクエスト開始とボディ読取りを含む処理全体に適用し、再試行および load の直前に期限を確認する。一定間隔でバイトを流す実ループバック fixture と、接続拒否の sleep が期限まで達するケースで、期限後のリクエスト 0、load/generate 0 を検証する。ゼロ窓、明示認証拒否、取消と正常 POST の既存回帰を残す。

## U04 · Medium · 資格確認に失敗した probe が確認済みの音声上限を上書きする

- **要件** A12、A15、D42。公開スキーマに採用する観測値は、その観測と同じ資格確認を通る。
- **再現と観測** 認証付き health/catalogue 成功で 3 秒を確認。次の `GET /v1/backends` では health が 20 秒、catalogue が 503。以後 REST の最大値と既定値は 3/3 秒から 20/10 秒、Adapter は `qualified=True`。4 秒の送信は 422 から 503 に変化した。この fixture では生成受付・起動は行われなかった。初回 load 成功・generate 失敗後に 3 秒を公開する既存ケースは実 stdio MCP でも通る。
- **原因** `/health` のパースで公開用の値が先に更新される一方、以前の資格フラグは維持される。Core の診断 API がその値をレジストリに取り込む。[副作用付きパース](../../studio/backends/stable_audio/__init__.py#L613) · [資格確認](../../studio/backends/stable_audio/__init__.py#L800) · [レジストリ更新](../../studio/core/container.py#L132)
- **修正と回帰** probe ごとの観測をローカル値として扱い、完全な probe または同じ観測に対応する load の成功時に、値と資格を一緒に公開する。3 秒確認 → 20 秒の health と失敗した catalogue → 正常な再確認という順序で、REST と実 stdio MCP が確認済みの上限だけを公開することを検証する。診断先行とロード並行も試す。

## U06 · Medium · SQLite の writer 待ちが API と共用のイベントループを止める

- **要件** A04/A12、非同期制御面と独立レーン。SQLite の書込み競合中も状態照会や待機を伴わない処理を進める。
- **再現と観測** 別の SQLite 接続が一時ストアの `BEGIN IMMEDIATE` を約 400 ms 保持した状態で、実 Dispatcher の tick と 20 ms の asyncio コールバックを起動した。コールバックは 431 ms 後に実行された。標準スイートでは別の競合試験 `test_writer_lock_held_past_the_busy_timeout_is_still_a_timeout` が claim の `database is locked` で失敗し、単独再実行は通過した。標準試験の失敗とコールバック遅延は別経路で観測した。
- **原因** tick 冒頭の待機期限処理がイベントループ上で同期的に writer lock を取る。空のキューでも write transaction を開く。この経路は修正基点にも存在する。標準試験の方は同じ DB を取り合う別レーンの claim で例外が出て、主対象の公開期限を検証する前に test helper の tick が終了した。[tick の待機期限処理](../../studio/core/dispatch.py#L245) · [期限切れのトランザクション](../../studio/core/jobs.py#L1030) · [試験の writer barrier](../../tests/core/test_deadlines.py#L292)
- **修正と回帰** 期限切れなどの DB 待ちをイベントループから分離し、競合時にも短いトランザクションと期限内の再試行で tick を継続できるようにする。DB 更新の実スレッドは U01 の終了追跡に含める。他のレーンの claim が競合するケースと公開 CAS の期限を検証するケースを用意し、書込みロック中に loopback の読取りが進むことと `TIMEOUT` の終端、公開 0 を確認する。

## U05 · Low · 別ジョブの進捗処理が新しい marker を消し、1 Hz を破る

- **要件** [永続ジョブ仕様](../../docs/JOB_LIFECYCLE.md#L26) の通常進捗最大 1 Hz と D44。
- **再現と観測** CPU 2 枠で二つの fence を使い時計を固定する。B が A の古い marker を削除対象に選んだ直後に停止。A が新しい通常進捗を記録した後に B を再開すると、新しい marker が消える。同じ tick で A の次の通常進捗も通り、同一 fence の revision が 2 増えた。直列の stage 変更と通常成功後の marker 清算は既存試験で通る。
- **原因** 古い marker の列挙と削除が分離し、SQLite の writer lock を取る前に別 executor スレッドから実行される。[期限切れ marker の削除](../../studio/core/jobs.py#L683) · [通常進捗](../../studio/core/jobs.py#L1051) · [executor 経由の emit](../../studio/core/dispatch.py#L709)
- **修正と回帰** marker の期限切れ、判定、更新、終端掃除を一貫した順序で直列化する。二つの fence と固定時計のバリア試験で A は 1 件だけ、revision は +1。状態遷移の即時反映と終端時の消去を維持する。
