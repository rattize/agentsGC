# OpenCode 向け修正計画

`0d9a9ea` を被監査実装とし、本ディレクトリを追加した監査コミット以降で作業する。P0 は永続運用へのリリースを止める。P1 は実モデル・共有運用の前に修正し、P2 は明記された仕様との残差を解消する。修正は [FINDINGS.md](FINDINGS.md) の観測値を再現するテストから進める。

## W1 Core の終了とストア所有

- **所見・優先度**　T01、P0。
- **所有**　`studio/app.py`、`studio/core/container.py` の lifecycle、`studio/core/dispatch.py` の終了と Core I/O、`studio/core/assets.py` と `studio/core/db.py` の公開境界。対象別の `tests/core/` と `tests/integration/test_process_lifecycle.py`。
- **依存**　先行可能。W2 の staging 後始末・W3 の catalog hook・W4 の lane について必要な接点を先に決める。Core の `dispatch.py`/`container.py` に関する 3 パッケージの配線を担当する。
- **修正**　実行中の Core のデータ更新を追跡する。drain と store lock 解放の順序を明示し、収集と公開、claim、入力準備、片付けの一体性を維持する。`to_thread` を待つ Task の取消と、実 I/O の完了を区別する。期限と取消の DB 順序を維持する。
- **受入と回帰**　バリアで止めた公開・収集・準備と graceful shutdown の競合。次の Core の取得後の旧 writer 更新は 0。旧 writer の I/O が継続する間は staging/input を回収しない。別プロセスで SQLite 行、公開 object、temp、予約、slot の整合を判定する。SIGKILL 復旧、A05/A09、S08 を再実行する。

## W2 生成 staging の容量境界

- **所見・優先度**　T02、P0。
- **所有**　`studio/storage/objects.py` と storage 内部、`studio/backends/paths.py` の共通出力境界、`tests/core/test_storage_capacity.py` と storage 専用 fixture。各 Adapter 固有の差分は担当者同士で事前に割り当てる。
- **依存**　設計と Storage テストを並行開始。claim/cleanup の Core 配線は W1、Stable Audio 側に変更が必要なら W3 が一つの差分として統合する。
- **修正**　書き込み前に予算を確保し、許可された staging 容量を出力作成時に強制する。複数レーンと upload、配置コピーのピークを同じ会計に載せ、失敗・取消・再起動で回収する。ファイル形式や OS ワーカーによらず、採用した境界で予算を守れる範囲を明記する。
- **受入と回帰**　100 B の実 mock ケースで作成途中も設定上限を越えず、必要なら `DISK_FULL`、公開 0。容量ぎりぎりの成功、並行 upload/生成、private input、異常な worker が出力を増やす場合、取消/異常終了に対し、物理ファイルと予約のピークを検証する。S05 の rename 競合と既存 R06 を維持する。

## W3 Stable Audio の準備と能力の公開

- **所見・優先度**　T03/T04、P1。
- **所有**　`studio/backends/stable_audio/` と `tests/backends/` の関連回帰、Model の REST/MCP 共有試験。Core の catalog 結線は W1 と合意した差分を渡す。
- **依存**　Adapter と HTTP fixture を並行修正可能。W1 の Core lifecycle 変更と同じ箇所に変更を加える場合は、W1 のマージ後に担当差分を一度だけ適用する。
- **修正**　単一準備期限で GET と判断、取消を制御し、認証拒否を直ちに確定して部分応答を失わない。起動中の接続拒否の再試行と POST 非再送を維持する。資格確認済みの capacity が job の生成結果と独立して共有 registry に届くようにする。
- **受入と回帰**　準備窓に収まらない probe、401/403 の部分応答、read timeout と取消で load/generate 0。正常 cold/warm 経路で正規 WAV と所定の POST 数。初回生成エラー後も REST/MCP 詳細で最大 3 秒となり、4 秒を 422 相当で拒否する。追加の HTTP/unit 操作なしで観測値を公開し、S01/S06 と既存 invalid binding 検証を維持する。

## W4 CPU の独立性と進捗

- **所見・優先度**　T05 は P1、T06 は P2。
- **所有**　`studio/runtime/runtime.py` の lane と `studio/core/jobs.py` の進捗、対応する `tests/runtime/` と `tests/core/test_dispatch.py`。`dispatch.py` の配線は W1 の変更と統合した担当者が行う。
- **依存**　Runtime と JobRepository の回帰は並行で作成可能。Core が共有 tick を分ける変更を W1 マージ後に合わせ、W3 の capability 更新と順序を確認する。
- **修正**　GPU stop/status/cleanup を待っている間も CPU の claim/execute/finish/cancel を進める。GPU の 1 枠、排他、専用 unit 帰属と quarantine を維持する。通常進捗の頻度は fence 単位、真正な状態遷移は即時とし、すべての終端で marker を清算する。
- **受入と回帰**　stop fixture と観測 fixture をそれぞれ保持したまま独立した CPU 2 件が完了し、CPU cancel も確定。GPU 停止証明前の次回 GPU 起動は 0。固定時計の stage 更新で 1 Hz を超えず、通常成功と例外終端の反復で旧 marker が残らないこと。

## W5 統合 QA と最終ゲート

- **所見・優先度**　T01–T06、P1。W1/W2 の不変条件をリリース条件に含める。
- **所有**　新しい横断回帰、実プロセス・stdio とブラウザーの最終実行結果、修正進捗文書。`audit/` は監査時点の記録を維持し、修正結果は既存の進捗ファイルに追記する。既存 tests を担当が変更する場合は競合を事前調整する。
- **依存**　fixture の設計は W1–W4 と並行できる。最終実行はマージ後の同一 HEAD で行う。
- **受入と回帰**　契約 validator、標準 Python、MCP、Web typecheck/build/tests、Chromium+Firefox × 2 viewport、実 stdio、空ディレクトリ wheel、`ruff --select F821`、新しい全所見の回帰。各コマンド、終了コード、スキップと残る運用ゲートを記録する。A16、実 Stable Audio 資格確認、リモート運用は別工程。
