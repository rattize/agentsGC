# 永続ジョブ

状態遷移は [job-transitions.json](../contracts/interfaces/job-transitions.json) を正とする。状態と説明を公開し、異なる実行フェーズを一つの進捗率に換算しない。進捗が不明な段階は percent を null とする。

| 状態 | 永続化する条件 |
|---|---|
| QUEUED | 入力・権限・キュー上限を検証し、一意の受付キーとモデル設定を固定。GPU の入場待ちは wait_reason を更新。 |
| PREPARING | レーンを取得し、フェンス UUID と期限を保存。ステージングと入力を準備して入場再確認。副作用のない入場失敗だけ QUEUED に戻し、当初の待機期限を継承する。 |
| LOADING / RUNNING | コールドロード開始 / 推論を起動できる時点。ウォーム時は LOADING 省略。モデルの遅延ロードが上流推論内部にある場合は RUNNING の stage で報告。 |
| POST_PROCESSING | Adapter が成果物を返し、Core が検証・ハッシュ・ファイル配置を実施。レーンは終端まで保持。 |
| SUCCEEDED | 実行後のリソース処理が完了し、素材・親子関係・検査情報を同一 DB トランザクションで追加。 |
| CANCELLING / CANCELLED | 実行中は取消の意図を永続化し、フェンス付きで停止。待機中は即時 CANCELLED。成果物を公開できない状態にしてワーカー停止と分離を確認した後に CANCELLED。 |
| FAILED | 実行・タイムアウト・OOM・アーティファクト異常。回収不能時は CLEANUP_UNVERIFIED と GPU 隔離。 |
| INTERRUPTED | 再起動で見つかった非終端の実行中フェンス。UI に原因を表示し、再送による二重実行を避ける。 |

## 順序と時間

レーン別に GPU 1、CPU 2、remote 1。レーンごとに FIFO（受付連番）を保つ。operator が明示した interactive は normal より優先し、normal の実行可能な候補がいる場合は interactive 3 件の後に最古の normal 1 件を選ぶ。各レーンの直近連続回数は DB に保存。実行中ジョブの優先度変更や割込みは行わない。MVP は各レーンの先頭順位の GPU 仕事が入場できない間、同じレーンの後続を待機させる。CPU/remote は独立して進む。1 秒の tick または wake で候補選定。GPU 入場待ちは受付から 30 分で RESOURCE_WAIT_EXPIRED（実行開始後は適用外）。待機期限の判定はディスパッチ前に行う。

PREPARING のコミットからモデル定義の timeout_seconds で計測。ロード、推論、成果物処理を含める。期限超過は取消経路で実行停止後に FAILED/TIMEOUT。ユーザー取消が期限より先に永続化されれば CANCELLED を優先し、停止確認失敗は CLEANUP_UNVERIFIED。終了猶予は Runtime 側で別管理する。時間差は単調時計、再起動後の待機期限は永続 UTC 時刻を使う。

## 競合、再実行、再起動

- 受付キーは principal・operation・key が一意。同じ内容は元の job/asset ID を返す。内容違いは 409。受付キーと新規レコードを同時コミットする。再送は新規受理枠を消費しない。
- claim トランザクションで expected state と空き slot を照合し、job+slot+fairness を更新する。クラッシュ前の遅延応答は job/fence/revision の条件で拒否する。DB トランザクション中の推論・ネット I/O を避ける。
- 進捗はフェンスに紐づけ、同じ区間の巻き戻りを捨てる。状態変化は即時、通常進捗は最大 1 Hz で記録する。`revision` は永続更新ごとに増加。
- 取消と成功は DB の CAS で決着させる。取消が先なら成果物を公開しない。終端後の取消・重複取消は現在の Job を返す。発行者本人またはプロジェクト内 operator が取消可。
- 自動再実行は行わない。入場待ちは推論を一度も依頼していない場合だけ。ユーザーが意図して再実行する際は新規キーで submit。上流への POST 応答が失われた場合は UNKNOWN として回収し、自動再送しない。読み取り GET は期限内にバックオフで再試行可。
- 起動時はホストロック取得、管理ワーカーの停止/検証、未完了ステージングの照合、実行中を INTERRUPTED/RESTARTED に更新、スロット解放の順。既に成功コミットされたジョブはそのまま。GPU 回収未確認なら隔離状態で GPU claim を拒否する。QUEUED の入力ピンは再起動を跨ぐ。
- 成功コミットまたは失敗終端とスロット解放は同じ write transaction。Runtime が安全状態を返すか隔離ゲートを閉じるまでは終端コミットを行わない。派生物の配置後に CAS が失敗した場合は未登録ファイルを回収する。成功用の暫定ウォーム維持後に取消が先行していた場合、同じフェンスで finish(keep_warm=False) に切り替え、回収を確認してから終端とスロット解放をコミットする。
