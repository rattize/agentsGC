# 2f601bc 独立監査所見

S01–S09 は今回の証拠。以前の再現条件をどこまで修正できたかは [REQUIREMENTS_MATRIX.md](REQUIREMENTS_MATRIX.md)。全診断は一時ストア、模擬 unit、MockTransport の範囲。 [TEST_RESULTS.md](TEST_RESULTS.md)

## S01 — High — unit が開始しても最初の HTTP 接続失敗でコールドジョブが終端する

- **要件・箇所** — R01/A15、`studio/runtime/units.py:227–230`、`studio/runtime/runtime.py:893–926`、`studio/backends/stable_audio/__init__.py:521–541,667–687`、`ops/runtime/creation-gpu-worker.service:35–39`。
- **再現・観測** — 接続済みなら正常な既存オーディオ fixture に対し、unit が active になった後の最初の health 接続だけ失敗させた。REST は 202。worker start 1回、ジョブは FAILED/UPSTREAM_ERROR、generation POST 0。通常の fixture は unit が active になると同時に HTTP が利用可能になるため通過する。
- **原因** — `systemctl start` の成功と HTTP readiness を結ぶ待機がない。サンプルの `Type=simple` は HTTP 応答を確認する構成ではない。
- **修正・回帰** — 専用 unit の状態と期限を拘束した readiness を確立する。短い遅延、永続停止、資格不一致、ロード中取消を試験し、正常な遅延では start 1回、generation POST 1回。永続停止と資格不一致では generation POST 0 と所有ワーカーの回収。生成 POST の応答喪失時の再送禁止も維持する。

## S02 — High — Runtime が拒否した非ループバック宛てにも認証付き診断が走る

- **要件・箇所** — R02、SECURITY、`studio/app.py:92–111`、`studio/core/container.py:110–132,196–246`、`studio/runtime/config.py:198–215`、`studio/backends/stable_audio/__init__.py:308–316,521–541`。
- **再現・観測** — 管理設定と adapter 宣言が同じ非ループバックの fixture エンドポイントを使う場合。Runtime は拒否し Core は degraded。起動時の health/models の2要求は MockTransport に到達し、両方に認証ヘッダが設定され、モデルは ready と表示された。実ネットワークへの送信は発生していない。
- **原因** — Core の事前検査は主に値の一致を判定し、Runtime だけが loopback 制約を判定する。Runtime.start の失敗は `invalid_backends` に反映されず、その直後に Core が health を診断する。
- **修正・回帰** — backend の可否を決める設定検証を、HTTP クライアントによる送信と unit の操作に先行させる。同じ検証結果で公開 availability、submit、health と start/stop を制御。設定上の一致だけでは足りないケースを統合試験にし、リクエスト・管理操作ともに0を断言する。

## S03 — High — ワーカーと異なる GPU の観測で入場を許す

- **要件・箇所** — R02/R03/A07、`studio/runtime/config.py:274–303,330–346`、`studio/runtime/runtime.py:184–214,648–670,864–894`。
- **再現・観測** — 実 Runtime の NVML observer 作成箇所を偽 observer に差し替え、Runtime の全体 UUID と GPU binding の UUID を別にした。全体側の空き VRAM を使って admit が成功し、別 UUID を設定した backend の偽 unit を1回起動した。systemd コマンドや物理 GPU は使っていない。
- **原因** — observer は全体設定の UUID を取得し、binding 側の UUID は入場や停止確認の observer 選択に使われない。
- **修正・回帰** — 単一 GPU の仕様に従って全体 UUID と GPU binding の一致を始動前に必須にする。物理の lock、sample、start、回収が同じ UUID を指すことを確認し、不一致は stop/start 0。将来複数 GPU を認める場合は device ごとの所有・観測を契約化する。

## S04 — High — 停止前の照会失敗で過去の PID 一覧を完全な証拠に使う

- **要件・箇所** — R04/A07/A08、`studio/runtime/runtime.py:504–550,1243–1267,1284–1304`。
- **再現・観測** — GPU 稼働中に PID 8101 の帰属を確認した後、同じ偽 worker cgroup に PID 8102 を追加し、停止直前の cgroup 照会を失敗させた。停止後の fake compute には PID 8102 が残存。 `finish` は成功し `BLOCKED_EXTERNAL` になった。以前一度も帰属できなかった条件の回帰テストは通過する。
- **原因** — 一度成功すると `attribution_known` が true のまま残る。停止直前に情報が欠けても、残存 PID と過去リストが交差しないだけで成功する。
- **修正・回帰** — 過去に自分のものと判明した PID と、今回の停止前の網羅性を分離する。最近の完全な帰属が欠け、残存 compute を説明できない場合は CLEANUP_UNVERIFIED と隔離。動作中に PID が入れ替わった状態で照会が落ちるテストを追加し、空の compute 観測による回復も確認する。

## S05 — Medium — atomic rename と容量走査の競合で上限を超える

- **要件・箇所** — R06/A10、`studio/storage/objects.py:101–113,307–379,550–558,592–625`。
- **再現・観測** — 2件の小さい PNG、上限157 B。二つ目が容量の事前確認を終え、正式予約の走査が一つ目の temp を列挙した後、正式名への rename を完了させた。走査は旧名を読めず、予約は既に materialise 済みのため、その1件を数えない。2件とも保存され、最終158 B、予約0。
- **原因** — ロックで保護された予約加算が、ロック外のファイル配置と整合しない。KI-5 の結果が安定しても、この順序は試験されない。また、worker が最初に staging へ書く bytes は collect より前には予約されない。後者はソース確認。
- **修正・回帰** — 容量の確定を安定した accounting に紐づけ、temp→object の所有移転中も必ず1回数える。worker staging と intake の予算も明示する。再現 barrier、生成と upload の混在、途中障害、再起動を追加し、保存後の usage と処理中の予約不変条件を検証する。

## S06 — Medium — 正常な初回ロードが公開 schema に反映されず、要求が暗黙に短くなる

- **要件・箇所** — R01/A12/A15、`studio/core/container.py:110–132`、`studio/api/catalog.py:72–83,97–110`、`studio/backends/stable_audio/__init__.py:667–681,735–776`。
- **再現・観測** — 上流の duration 上限3秒で1秒ジョブを成功させた。Adapter の schema は3秒、REST の getModel は30秒のまま。REST は4秒指定を受理して成功し、実際の fixture への要求は3秒。別途 `GET /v1/backends` を呼ぶと REST も3秒になった。
- **原因** — load は adapter の観測を更新するが、公開 registry の refresh は起動時と backends 読み取りに依存する。Studio が持つ上限を超えた要求は adapter 内で clamp される。
- **修正・回帰** — load の観測を通常のモデル取得・受付に伝え、既知の範囲外要求は受付で一貫して扱う。未知状態で受理した要求の差は明示する。backends の事前照会を省き、REST と MCP のモデル schema と同値の受付を確認する。

## S07 — Medium — 一時的な観測欠落が再キューでなく FAILED/INTERNAL になる

- **要件・箇所** — R03/A07、`studio/runtime/runtime.py:811–836,864–871`、`studio/core/dispatch.py:313–322`、`tests/runtime/test_execution_admission.py`、`docs/DECISIONS.md` D25。
- **再現・観測** — admit 通過後に1回だけ観測を欠落させた。worker start、load、run は0。REST の結果は FAILED/INTERNAL。既存テストも一部の欠測を INTERNAL として受け入れている。
- **原因** — `_admission_decision` の前に欠測を見て通常の RuntimeFault を送るため、Core に wait_reason が届かない。
- **修正・回帰** — 副作用のない欠測は `AdmissionWithdrawn(gpu_offline)` を返し、実行前の回復を待つ。1回の欠測で QUEUED、回復後に成功、GPU 待機期限超過時だけ RESOURCE_WAIT_EXPIRED。未回収の異常後に再実行しない条件を維持する。

## S08 — Medium — SQLite の busy timeout が先に返るとジョブの期限エラーを失う

- **要件・箇所** — R05/JOB_LIFECYCLE、`studio/core/db.py:89–96,108–134`、`studio/core/dispatch.py:374–411`。
- **再現・観測** — 1秒ジョブの公開開始後、SQLite writer lock を5.4秒保持すると FAILED/INTERNAL、公開0。1.25秒で lock を解放する前回の再現条件は修正されており、FAILED/TIMEOUT になる。
- **原因** — writer lock 取得後の guard は、SQLite が busy timeout で lock 取得自体を諦めると呼ばれない。通常の公開エラーに分類される。
- **修正・回帰** — 残り時間内で writer lock 取得を扱い、期限経過が起きた SQLITE_BUSY/LOCKED を期限経路に送る。短い競合、期限内に解放、busy timeout まで未解放、先行 cancel でコードと公開0を検証する。

## S09 — Medium — PNG の必須 palette と解凍失敗を取り扱う境界が残る

- **要件・箇所** — R08/A10/A11、`studio/core/media.py:252–320`、`studio/core/assets.py:175–208`。
- **再現・観測** — 正しい行長と CRC を持つ1×1 indexed PNG を、必須の PLTE なしで import すると201。CRC を正しく置いたまま圧縮データが壊れた小さな RGB PNG は500。前回の空・短い・余分なスキャンラインの拒否は通過した。
- **原因** — 行レイアウトの検査は追加されたが、indexed PNG の必須チャンクを検査していない。 `zlib.error` が InvalidMedia に変換されない。
- **修正・回帰** — 対応する PNG の必須チャンク、順序、圧縮ストリームを一貫して検査する。配列や payload のサイズも有界に保つ。PLTE なし・不正 deflate を import 422、生成 FAILED/ARTIFACT_INVALID にし、正常な indexed・Adam7 fixture を維持する。
