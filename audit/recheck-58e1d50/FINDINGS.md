# 再監査の所見

対象は `58e1d50`。R01–R10 は再監査の番号。再現コードは [verify.py](verify.py)、結果と前提は [TEST_RESULTS.md](TEST_RESULTS.md)。実 GPU、実 systemd、既存 Stable Audio は操作していない。

## R01 — High — コールド状態から Stable Audio の最初のジョブを開始できない

- **関連** — CS-04/13、A15/A16、BACKEND_SPEC。 `studio/app.py:92–106`、`studio/runtime/runtime.py:364–378,1213–1227`、`studio/core/container.py:104–112`、`studio/core/registry.py:139–159,165–178`、`studio/core/jobs.py:205–219`、`studio/api/catalog.py:71–83,98–109`。
- **再現と結果** — 実 Core と StableAudioAdapter を、fake unit が動作中だけ接続可能な既存 HTTP fixture に接続。起動時回収で unit が止まり、モデルは unhealthy、submit は 503、start は 0。fixture を回復させると `/v1/backends` は ok に戻る一方、モデルと submit は unhealthy/503 のまま。上流上限 3 秒でも REST は 30 秒、Adapter の schema は最大 3 秒と既定値 10 秒を返す。
- **原因** — 起動時に management unit を回収してから HTTP 疎通で受付を無効化する。unit の起動は受付後の Runtime にあり、診断の再取得は registry を更新しない。registry は初回 `describe()` を保持し、health による schema の更新を反映しない。
- **修正と回帰** — 意図された冷状態、資格不足、一時故障を内部で区別する。測定・固定済みのモデルが停止中でも安全な受付で unit を起動でき、起動後に認証付き health/revision/cache を確認してから load/submit できるようにする。公開 schema と既定値は有効な範囲に収め、動的診断と実行 snapshot の意味を分ける。既存 adapter fixture を Core、Runtime、設定と結合し、初回・idle 後・故障と復旧・上限の REST/MCP 同等性を実装経路で検証する。

## R02 — High — 所有権の交差検証に失敗しても unit を停止する

- **関連** — CS-04、A07/A08/A16、GPU_LIFECYCLE。 `studio/app.py:92–105`、`studio/core/container.py:114–156`、`studio/runtime/runtime.py:203–219,364–378,1213–1227`。
- **再現と結果** — 設定側と adapter 側の fixture endpoint を意図的に不一致にする。Core は degraded=True にするが Runtime.start に進み、偽 unit に stop を1回発行した。unit 名自体の adapter 宣言との突合も `validate_backend_bindings()` の比較項目に含まれない。
- **原因** — 交差検証の例外を状態フラグに変えた後に制御対象を初期化する。Runtime のローカル設定検証では adapter と設定の不一致を判定できない。
- **修正と回帰** — unit/UUID/endpoint を副作用なしに一組として確定してから GPU の Runtime を開始する。無効な対象について start、stop、reclaim、health への接続がすべて 0 で、CPU 制御面は起動することを ASGI lifespan の統合試験で検証する。

## R03 — High — 最新の GPU 観測値で start 直前の入場を再判定しない

- **関連** — CS-02/11、A07/A08。 `studio/runtime/runtime.py:597–637,734–795`。
- **再現と結果** — fake GPU で admit 成功後に空き VRAM を 1 MiB、温度を 90°C、外部 compute を 1件に変更。admit を照会すると拒否するが execute は同じ状態で worker を1回起動した。
- **原因** — execute の新しい sample は欠測判定に使われるが外部 compute、温度、VRAM 判定には使われない。旧 worker 回収後の再観測でも同じ。
- **修正と回帰** — start または warm 再使用の直前に同じ入場条件を適用し、条件が崩れた場合は安全に再キューする。admit と execute の間に各条件を個別に変え、start/load/run 0 を確認する。外部プロセスの開始は観測される範囲で扱う。

## R04 — High — 停止前の cgroup 帰属が不明でも回収成功になる

- **関連** — CS-02、A07/A08、GPU_LIFECYCLE。 `studio/runtime/runtime.py:1138–1208,1213–1227`。
- **再現と結果** — unit が active の間だけ cgroup 照会が失敗する fixture。停止後は inactive・空だが fake GPU に compute context を残す。 `finish(keep_warm=False)` は成功し、状態は BLOCKED_EXTERNAL。停止前の帰属が不明で、残存 context を当該ワーカーから除外できない。
- **原因** — 停止前の例外を捨て、停止後の compute PID と既知 PID の集合比較を行う。帰属情報が空なら比較が常に成功する。
- **修正と回帰** — 停止前 PID/cgroup 観測の完全性を別状態で保持し、回収期限内に必要な帰属を証明できなければ隔離する。停止後に外部と区別できない compute が残る場合、クリーンな空サンプルに回復する場合、起動時回収、複数 GPU profile を fixture で確認する。

## R05 — High — SQLite の書込ロック待ちをまたぐと期限後に成功公開できる

- **関連** — CS-05、A05/A08/A09、JOB_LIFECYCLE。 `studio/core/dispatch.py:365–379`、`studio/core/assets.py:646–675`、`studio/core/db.py:79–85,98–112`。
- **再現と結果** — 実 SQLite を使う1秒の正常 mock ジョブで、公開関数に入るときに他の接続から writer lock を1.25秒保持。ロック解除後に `SUCCEEDED`、asset 1件になった。
- **原因** — deadline は publish の呼び出し前だけで検査される。 `BEGIN IMMEDIATE` が待つ時間を成功 CAS が検査していない。
- **修正と回帰** — claim の残り時間を publish に伝え、トランザクション取得後と commit 準備完了時に再検査する。期限切れは TIMEOUT の終端経路へ送り、コピーを回収し、先行した cancel と停止確認の順序を保つ。実 writer contention で FAILED/TIMEOUT、asset 行と公開ファイルが 0 になることを検証する。

## R06 — Medium — 並行書き込みでストア上限を越えられる

- **関連** — CS-07/12、A10、ASSET_SPEC。 `studio/storage/objects.py:181–200,215–237,396–439,441–470,548–575`、`studio/api/assets.py:73–97,144–159`。
- **再現と結果** — 実 ObjectStore で2件の小型 PNG を、両方が容量確認を通過した直後の barrier から並行配置。157 B 上限で158 B が登録された。HTTP の受信自体と private input copy にも確保枠がないことはソースで確認した。
- **原因** — 使用量確認と書込みが別々で、同時処理分の予約がない。upload の並列数制御はバイト予算を持たない。
- **修正と回帰** — staging、incoming、検証用コピー、公開前 object 用に共通の容量予約を確立し、書き込み中に消費、エラー時に返却する。小さい予算で同時 upload・同時生成・混合を検証し、上限超過を 503、既存 bytes の維持、再起動後の回収を確認する。

## R07 — Medium — preview だけの結果を契約違反の成功として公開する

- **関連** — CS-06、A01/A09。 `studio/storage/objects.py:441–450`、`studio/core/assets.py:646–675,729–740`、`studio/core/jobs.py:492–502`、`contracts/schemas/types.json` の Job。
- **再現と結果** — 有効な PNG を role=preview として1件返す adapter fixture で、REST は `SUCCEEDED`、`artifact_ids=[]`。同じレスポンスを共有 Job schema で検証すると不適合。
- **原因** — 少なくとも1成果物は検査するが、公開 artifact に含める source/derived があるかを検査していない。
- **修正と回帰** — 結果全体の role、親、preview 種別と型を公開前に検証する。preview-only は FAILED/ARTIFACT_INVALID とし、asset 行と公開 bytes を残さない。混合 source/preview と API/MCP の Job schema を検証する。

## R08 — Medium — PNG の画像データが空でも import できる

- **関連** — CS-06、A10/A11。 `studio/core/media.py:172–242`、`studio/core/assets.py:175–208`。
- **再現と結果** — 1×1 RGB を宣言する CRC と zlib 終端の正しい PNG に、画素とフィルター行を一切含めずに隔離 API へ渡すと 201。旧来のヘッダだけの PNG は拒否する回帰試験が通っており、別の入力条件。
- **原因** — 解凍上限と stream の終端は検査するが、色型・bit depth・寸法から要求されるスキャンライン長を照合しない。
- **修正と回帰** — 対応する PNG の画像レイアウトを上限付きで検証し、必要な行長とフィルター情報の不足を拒否する。空の IDAT、短いスキャンライン、対応する正常 PNG、interlace 対応範囲、CRC 不正をそれぞれ確認する。

## R09 — Medium — 旧 DB の待機ジョブに残る互換性の穴

- **関連** — CS-09、A06、DATABASE_SPEC。 `migrations/0003_job_execution_snapshot.sql:1–10`、`studio/core/jobs.py:337–401,798–838`。
- **確認** — ソース確認。旧 DB で fingerprint が NULL なら、保持済み model digest との比較より先に互換と判定する。backfill は現在の digest に更新する一方、plan は旧 model_json のまま。既存の migration 試験は同じモデル定義の肯定例。
- **修正と回帰** — 旧行も保持済み model digest と現定義を比較し、不一致では MODEL_UNAVAILABLE。過去の backend 設定を証明できないケースは移行方針を記録する。旧 DB から同一モデルと同一版変更を別々に移行し、後者の Adapter 実行が 0 になることを確認する。

## R10 — Low — getSession の宣言済み 403 と実際の認可が一致しない

- **関連** — KI-4、A01。 `contracts/openapi.yaml:50–64`、`studio/api/session.py:68–74`、`tests/integration/test_openapi_matrix.py:48,908–943`。
- **確認** — W6 で特定済み。GET session は認証後に本人の文書を返し、独自の scope 要件がない。宣言済み 403 は matrix の例外で、テストが 403 の動作を証明したという扱いにはできない。
- **修正と回帰** — 保守担当が本人情報の取得仕様を決定し、契約に合わせる。現在の意味を維持する場合は契約変更手順で不要な 403 を整理する。権限条件を追加する場合は Bearer と cookie の 200/401/403 の意味を試験で固定する。
