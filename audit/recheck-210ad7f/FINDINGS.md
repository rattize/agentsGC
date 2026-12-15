# 独立再監査所見

対象コード 210ad7f、統合 HEAD 82184b0。[再現コード](reproduce.py) · [試験結果](TEST_RESULTS.md)

## V01 · High · 取消済みアップロードが引き渡し後に書き込む

- **要件** A06/A09。所有権引き渡しは実際のストア書込み・回収の終了後。
- **再現・実測** REST から正規の PNG をアップロード。所有権検査後、オブジェクトのディレクトリ作成直前で OS スレッドを止める。リクエストを取り消し、旧 lifespan を終了。独立した第二 Container に実 flock を取らせて旧スレッドを再開した。最終配置は StoreOwnershipLost になったが、第二 Container がロック保持中に objects 配下のディレクトリが 1 件増えた。
- **原因** import の asyncio.to_thread は Dispatcher の終了追跡の対象外で、await の取消後にも継続する。配置前の I/O は DB の commit guard の範囲外。[HTTP import](../../studio/api/assets.py#L150) · [コピー](../../studio/storage/objects.py#L1155) · [lifespan](../../studio/app.py#L128)
- **対策・回帰** import の実スレッドと一時ファイルの回収をストア共通の終了追跡に含める。取消後、終了待ち中の第二 Core は取得拒否、引き渡し後の SQLite・ファイル変更は 0 とする。

## V02 · High · spawn_worker でも複数ファイルで設定容量を超える

- **要件** A10/U02。書込み中の出力合計もストア容量以内。
- **再現・実測** 実効上限 64 B で spawn_worker を使い、子が 48 B のファイルを 2 個書く。子の stat 合計は 96 B、同時期の台帳は 64 B。その後は DISK_FULL となり staging が回収された。
- **原因** RLIMIT_FSIZE は個々のファイルに適用される。合計は周期走査で確認するため、停止より先に超過が成立する。台帳は稼働中の staging を除外して予約額だけ計上し、既存のピーク試験もその台帳を読む。[リミット](../../studio/storage/objects.py#L235) · [監視](../../studio/storage/objects.py#L307) · [容量集計](../../studio/storage/objects.py#L693) · [既存試験](../../tests/backends/test_native_worker_budget.py#L81)
- **対策・回帰** 予約付きストリーミング出力、または合計容量の強制機構を採用する。単体では収まる複数出力、並行 upload、正確に収まる出力で台帳と独立した実使用量も照合する。

## V03 · High · 親ワーカー終了後も子孫が staging を変更する

- **要件** A06/A08/A10。所有プロセス全体の終了確認後に出力領域と予約を解放する。
- **再現・実測** spawn_worker で起動した親が同じグループに子を残して正常終了する。wait は 0、予約 0 B、staging 回収済み。その後、子が staging を再作成して 48 B を書いた。診断の子は自ら終了する。
- **原因** 親の returncode だけで監視とグループへの停止処理が打ち切られる。[状態監視と精算](../../studio/storage/objects.py#L307) · [グループ停止](../../studio/storage/objects.py#L955) · [staging 回収](../../studio/storage/objects.py#L1063)
- **対策・回帰** leader の終了に依存しない所有単位で子孫を確認・回収し、その確認前の精算と削除を防ぐ。正常な親の早期終了、取消・Core 停止、無関係なプロセスへの影響 0 を確認する。

## V04 · High · SQLite の一度の競合で GPU スロット回復が再試行されない

- **要件** A04/A08/U06。競合解消後、回収済み GPU の保留スロットを明け渡す。
- **再現・実測** 回収未確認で GPU スロットを保持した FAILED ジョブと次の QUEUED ジョブを作る。Runtime は模擬 IDLE。実 SQLite の別接続で最初のスロット解放を SQLITE_BUSY にする。ロック解放後、3 回 tick してもスロットは解放されず後続は QUEUED。隔離フラグだけ解除済み。
- **原因** 永続的なスロット解放前に隔離フラグを落とす。解放に失敗すると保留リストだけ残り、次の tick が回復分岐に入れない。[GPU 回復](../../studio/core/dispatch.py#L370) · [スロット解放](../../studio/core/jobs.py#L716)
- **対策・回帰** 回復処理を永続書込み成功まで再試行可能にする。実 SQLite の一時競合を解放すると保留スロットが空き、次の GPU ジョブが改めて入場できることを確認する。

## V05 · Medium · 実行期限の DB 待ちでイベントループが止まる

- **要件** A04/A12/U06。writer 待ち中も非同期制御面の処理が進む。
- **再現・実測** SQLite writer を約 400 ms 保持して Dispatcher の実行期限処理を呼ぶ。20 ms 後を指定したコールバックは 437 ms 後に動き、ジョブはその後 FAILED/TIMEOUT。通常 tick の応答性回帰は通る。
- **原因** begin_timeout と終端書込みが同期処理。取消経路にも同期書込みが残る。[期限処理](../../studio/core/dispatch.py#L784) · [取消処理](../../studio/core/dispatch.py#L899)
- **対策・回帰** 待機し得る DB 処理を V01 と共通の終了追跡に含め、イベントループから分離する。writer 待ち中のタイマーと loopback GET、解放後の TIMEOUT・素材 0、先に永続化した取消の優先を確認する。

## V06 · Low · 成功した load が別の劣化 probe を qualified と表示する

- **要件** U04/D48。診断の状態・上限・資格フラグは同じ観測を指す。
- **再現・実測** 3 秒を観測した load の POST を保留し、20 秒を報告する診断の catalogue を 503 にする。load 成功後も公開値は正しい 3 秒。内部の last_health は、別の劣化診断の 20 秒に qualified=True を付けた。
- **原因と対策** load 自身の snapshot で能力を公開する一方、資格フラグは別の probe が更新し得る self._last_health へ書き込む。値を取得した同じ snapshot の資格を更新する。POST 保留中に診断が先に終わる回帰を追加する。[load 成功処理](../../studio/backends/stable_audio/__init__.py#L1027)

## V07 · Low · writer 待ち直後に通常進捗が続けて永続化される

- **要件** 永続ジョブ仕様の通常進捗記録は最大 1 Hz。
- **再現・実測** 固定時計と実 SQLite を使う。通常進捗 A の時計採取後、他の writer が保持した状態で時計を 2 秒進める。解放して A の直後に B を送ると、通常進捗が 2 回、測定では約 1 ms で記録された。先の監査で見つけた別 fence による marker 消去は再現しない。
- **原因と対策** writer を待つ前の時計が永続書込みの間隔の基準になる。永続記録に近い時点で時刻を採取し、writer 待ち後も同一 fence の通常更新を抑制する。状態遷移の即時性と marker の直列化を維持する。[時刻採取](../../studio/core/jobs.py#L1064) · [頻度判定](../../studio/core/jobs.py#L1137)
