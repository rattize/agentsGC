# c74dff1 独立再監査所見

再現は一時ストアだけを使用する。[再現コード](reproduce.py) · [試験結果](TEST_RESULTS.md)

## W01 · High · native 出力スレッドがストア引き渡し後に書き込む

- **要件** A06/A09、U01/V01。回収・予約解放・所有権の引き渡しは、実際の書き手の終了後。
- **実測** 正規のフレーム 1 件を受け取り、Core が出力用ディレクトリを作る直前で出力スレッドを停止。読取り猶予を試験用に 50 ms にして失効させると、wait は INTERNAL を返し予約は 0 B。旧 lifespan の終了後に別 Container が実 flock を取得。その状態で旧スレッドを再開すると、回収済みの .native 配下にディレクトリが再生成された。
- **原因** フレームを読む OS スレッドは裸の asyncio.to_thread。タイムアウトで await 元をキャンセルしても OS スレッドは継続するが、StoreIO は追跡せず、精算と引き渡しが進む。[出力スレッド](../../studio/storage/objects.py#L592) · [出力終了](../../studio/storage/objects.py#L633) · [精算](../../studio/storage/objects.py#L730)
- **対策と回帰** 実スレッドと後片付けを、同じ所有権で完了まで追跡する。読み取りや fsync の停止を注入し、通常終了・取消・shutdown で第二 Core が取得できる時点と引き渡し後の書込み 0 を確認する。

## W02 · High · Core を SIGKILL して再起動しても native ワーカーが残る

- **要件** A06/A08/V03。次の Core は旧ワーカーの回収を確認してから領域を開放する。
- **実測** 子プロセス内の実 ASGI アプリに REST でジョブを送り、通常の spawn_worker で同じセッションに留まる fixture を開始。Core だけを SIGKILL し、同じデータルートで新 Core を起動した。ジョブは INTERRUPTED に回復したが、旧 worker は生存していた。fixture には終了合図を送り回収した。別 UID や setsid は使っていない。
- **原因** 停止対象は ObjectStore のメモリ上で管理される。再起動したインスタンスには旧 worker の記録がなく、領域清掃が先に進む。[メモリ上の管理](../../studio/storage/objects.py#L1039) · [停止と清掃](../../studio/storage/objects.py#L1493) · [起動回復](../../studio/core/jobs.py#L1162)
- **対策と回帰** Core の寿命をまたいで所有を証明し回収できる境界を使う。実 Core の SIGKILL からの再起動で、旧グループが消えるか回収不能として隔離され、同居する別プロセスには作用しないことを確認する。

## W03 · High · SQLite の競合解消後も期限切れジョブがスロットを保持する

- **要件** A04/A05/A06、U06/V05。終端書込みの一時失敗後に状態とスロットを収束させる。
- **実測** PREPARING の claim を失効させ、別 SQLite 接続に writer lock を持たせる。期限処理と INTERNAL の最終 fallback がともに SQLITE_BUSY。短い故障注入で切り分けた後、既定 5 秒の SQLite 待ち時間でも再現した。ロックの解放後 3 回 tick しても PREPARING のまま cpu:0 を保持した。
- **原因** _execute の例外処理は terminal fail を 1 回だけ試し、そこでも例外が出ると実行タスク登録を破棄する。通常 tick は残った claim の終端を再試行する経路を持たない。[fallback とタスク除去](../../studio/core/dispatch.py#L441) · [期限処理](../../studio/core/dispatch.py#L696)
- **対策と回帰** 終端意図・資源回収・スロット解放を再試行可能にする。writer 保持が SQLite の待ち上限を超えた後も、解放時に TIMEOUT または先行 CANCELLED、素材 0、次の CPU ジョブの開始に収束することを確認する。

## W04 · Medium · staging の symlink 清掃が領域外の権限を変える

- **要件** A10。symlink を辿って他ファイルに変更を加えない。
- **実測** staging に別の一時ファイルへの symlink を置き、cleanup_staging を実行。リンク先の権限が 0644 から 0600 に変わった。試験対象は一時ディレクトリ内に作成したファイル。
- **原因** 再帰清掃で各ファイルを chmod し、follow_symlinks=False が未対応または失敗すると、通常の chmod にフォールバックする。[削除と chmod](../../studio/storage/objects.py#L343)
- **対策と回帰** symlink はリンク自体を外し、chmod が必要なディレクトリ操作は no-follow のまま実装する。symlink と hardlink について、リンク先の mode と内容が変わらないことを確認する。

## W05 · Medium · 継承された stdout で communicate がグループ回収へ進めない

- **要件** A08/V03。leader の正常終了後も、子孫と出力を確実に回収する。
- **実測** stdout=PIPE で native worker を起動し、同じグループに stdout を保持する子を残す。leader は exit 0 だが communicate は待機を続け、予約も保持した。診断の最後でタスクを取消し、fixture を回収した。
- **原因** wrapper が内部の communicate の完了を待った後にだけグループを回収する。子孫が pipe を保持する限り、内部の読取りが EOF に到達しない。[communicate](../../studio/storage/objects.py#L793) · [グループ回収](../../studio/storage/objects.py#L676)
- **対策と回帰** leader 終了の検出と stdout/stderr の EOF 待ちを分離する。同じグループの子孫が各 pipe を継承した場合にも、通常終了で回収と予約精算まで到達することを確認する。

## W06 · Medium · 別 import の完了済み一時ファイルが容量を占有する

- **要件** A09/A10/V01。同時 import の一時ファイルは、その import の実 I/O が終了次第回収する。
- **実測** 同じサイズの PNG を使い、実効容量を 4 ファイル分とする。A の import スレッドを止めて B を正常公開すると 201。B の一時ファイルは残り、次に送った C は 503 DISK_FULL になった。B を回収できれば、A の一時ファイル、B の公開ファイル、C の一時ファイルと配置コピーが同じ容量に収まる。
- **原因** import 全体で同じキーを共有し、さらに保留 cleanups の flush が全 I/O の終了を待つ。完了したリクエストの回収が無関係な I/O に連動する。[import 登録](../../studio/api/assets.py#L161) · [完了処理](../../studio/core/storeio.py#L85)
- **対策と回帰** 同一操作だけを一時ファイルの回収条件にする。止めた A を保護したまま、B の 201 後に B の一時ファイルが消え、C を受け付けることを確認する。

## W07 · Medium · REST のジョブ送信が SQLite 待ちでイベントループを止める

- **要件** A04/A12/V05。writer の競合時も無関係な非同期処理が進む。
- **実測** 実 SQLite writer の約 400 ms 保持中に正規 POST /v1/jobs を送信。40 ms 後を指定したタイマーは約 440 ms 後に実行された。送信自体は 202。V05 の _expire 経路の既存試験は通る。
- **原因** 既存の async ルートが同期的に jobs.submit を呼ぶ。この経路は V05 の Dispatcher 変更前から存在する。[REST 送信](../../studio/api/jobs.py#L47)
- **対策と回帰** 競合し得る受付書込みも、終了追跡付きでイベントループから分離する。writer 保持中の並行 GET の応答、解放後の 202 と冪等再送、停止時のストア引き渡しを検証する。
