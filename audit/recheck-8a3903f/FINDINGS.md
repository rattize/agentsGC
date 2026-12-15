# 8a3903f 独立再監査所見

試験記録 HEAD は 3b01b29。すべて使い捨てのアプリ、SQLite、ファイル、子プロセスで実行した。[診断](reproduce.py) · [試験結果](TEST_RESULTS.md)

## X01 · High · native フレームの配置が staging 外のディレクトリに及ぶ

- **要件** A10。成果物のパスの各成分を検証し、staging 外にファイルを作らない。
- **再現・実測** staging に別の一時ディレクトリを指すディレクトリ symlink をあらかじめ置く。正規の spawn_worker がその名前を親成分に持つフレーム 1 件を返すと、wait が 0、予約が 0 B になり、Core がリンク先へ 1 B のファイルを配置した。staging の清掃後もファイルは残る。ワーカーによる直接ファイル書込みは行っていない。
- **原因** 終了時の配置が絶対パスの mkdir、存在検査、replace を使い、親成分を辿る。W04 の no-follow 清掃は改善されているが、フレームの配置には使われていない。[出力配置](../../studio/storage/objects.py#L650) · [清掃](../../studio/storage/objects.py#L261)
- **対策・回帰** staging のディレクトリ FD を基点に各親を no-follow で開き、検証した親 FD に対して配置する。既存リンクと親の入替えの両ケースで ARTIFACT_INVALID、領域外のファイル・モード変更 0、予約と一時出力の回収を assert する。

## X02 · High · 取消済み DELETE の旧書き手がストア引き渡し後に削除する

- **要件** A06/A09、U01。データルートの引き渡し前に、旧所有者の回収 I/O を終了する。
- **再現・実測** REST から PNG を取り込み、DELETE の tombstone コミット直後で回収スレッドを止める。ASGI リクエストを取消し旧 lifespan を閉じ、次の Container に実 flock を取らせる。旧スレッドを再開すると、後継がロックを保持している状態で旧 Core が物理ファイルを unlink した。第二 Container は復旧処理に入る前で止めた。公開中の素材の削除は観測していない。
- **原因** DELETE は同期ルートのスレッドで tombstone 後に reclaim を実行し、StoreIO の終了追跡から外れている。回収は final DB commit guard の範囲にも入らない。この経路は修正基点から存在する。読み取り FD 終了による遅延回収も同じ物理削除関数に入る。[DELETE](../../studio/api/assets.py#L213) · [tombstone と回収](../../studio/core/assets.py#L630) · [物理削除](../../studio/storage/objects.py#L2108)
- **対策・回帰** オブジェクト回収をストア所有期間に束縛し、DELETE とダウンロードの遅延回収も終了追跡に含める。正常な tombstone からの再起動回復を維持し、取消／shutdown の各バリアで、引き渡し後の旧 I/O 変更 0 を確認する。

## X03 · Medium · 取消終端の DB 待ちをワーカーの停止失敗と誤判定する

- **要件** A05/W03。停止確認済みの取消は、競合解消後に CANCELLED とスロット解放に収束する。
- **再現・実測** 模擬 Runtime が finish を正常に返した後、実 SQLite の別接続が writer lock を保持して finish_cancelled を待たせる。実行側の取消完了タスクと取消監視を並行させると、猶予超過後に結果が FAILED/CLEANUP_UNVERIFIED になり CPU スロットを保持した。期限切れ経路に入らない通常のユーザー取消で測定し、既定の取消猶予 10 秒・SQLite 待ち 5 秒でも再現した。
- **原因** 取消監視の猶予が停止確認と DB 終端待ちの両方にかかる。_expiring の場合だけ DB 待ちを例外扱いし、通常取消の終端待ちはタスク取消と隔離へ進む。[取消の完了書込み](../../studio/core/dispatch.py#L816) · [猶予判定](../../studio/core/dispatch.py#L836)
- **対策・回帰** 停止確認の猶予と、確認済みの終端意図を永続化する再試行を分ける。writer が猶予を超えても停止確認済みなら CANCELLED、素材 0、スロット解放。実際の停止不能は CLEANUP_UNVERIFIED を維持する。
