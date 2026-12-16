# OpenCode 実行指示 — Creation Studio の再監査・修正・統合

Creation Studio の調査、修正、回帰、統合試験を最後まで担当する。既知の不具合 AC01–AC05 を修正し、同じ経路に残る障害も独立に調査して、再現できたものを同じ作業で修正する。調査結果や修正案の提出で止めず、変更を統合した HEAD で合格条件を確認し、結果を記録する。

## 1. 開始条件

- `git status --short --branch`、履歴、worktree を確認する。監査済み実装は `f624871`、監査資料は `684af50` 以降にある。AC の修正が既に進んでいる場合は、そのコミットを取り込んだ現行ブランチで、未達の箇所から続ける。既存の変更を巻き戻さない。
- `AGENTS.md`、`docs/ARCHITECTURE.md`、`docs/ACCEPTANCE_TESTS.md` の A04–A10、`audit/recheck-f624871/FINDINGS.md` と `ADDITIONAL_FINDINGS.md` を読む。未追跡の `audit/recheck-2bac20c/verify.py` と既存の監査診断を保全する。
- 一時ストア、隔離プロセス、ループバック、標準の fake Runtime を使用する。A16、実 GPU、既存 Stable Audio、実資格情報、モデル重み、公衆向けの待受は別工程。公開契約、認可、並行数、受入条件を変更して回帰を通さない。

## 2. 実装と合格条件

| 作業 | 対象 | 統合前の必須回帰 |
|---|---|---|
| **AC01** | `studio/storage/objects.py` と `studio/runtime/native_supervisor.py`。起動許可前の明確な状態を記録し、後継 Core が安全に確認できるようにする。 | lease 作成から起動許可の前後までを実 SIGKILL で検査する。旧 lease、回収未確認の拒否、回収確認済みの廃棄、再起動後の INTERRUPTED と次ジョブ成功を検証。 |
| **AC02** | `studio/core/dispatch.py` と必要なジョブ永続化。対象 fence の回収確認に基づき CPU/remote スロットを解放する。 | fake GPU の実ロック競合で縮退起動し、両 CPU スロットで清掃の一時障害を作る。清掃完了後も SQLite 競合中は保持し、解消後に解放して次ジョブを成功させる。独立した GPU 隔離と別 fence の保留を検証。 |
| **AC03** | `studio/api/assets.py`、`studio/core/storeio.py`、必要な Storage 境界。受信の I/O と清掃を追跡付きでループ外に出す。 | 書込み、`fsync`、清掃を個別に止めた状態で並行 GET と tick が完了。切断直後の旧ワーカーが引き渡し後に書かず、書込み・同期・清掃の順序と容量上限が保たれる。 |
| **AC04** | `studio/storage/objects.py`、`studio/core/storeio.py`、upload の終了処理。削除失敗を操作単位で保持し再試行する。 | 一度と連続の unlink 失敗の後、同じ Core で残留と容量が解消し、次の upload 成功。公開済み素材、再送の冪等性、別操作の一時出力を維持。永続的な失敗では残留を再試行対象に保持する。 |
| **AC05** | `studio/core/dispatch.py` と準備タスクの追跡。スロット単位で準備を進め、claim と実行の対応を保つ。 | 1 件目の準備をバリアで止めたまま、別の CPU スロットのジョブが成功。準備中の取消、期限、停止、異常終了で古い fence からの実行・公開がなく、実 I/O を待って清掃する。GPU 排他と優先順位を維持。 |

並行エージェントを使える場合は、AC01 と、AC02・AC05 の Dispatcher 作業と、AC03・AC04 の upload/StoreIO 作業を分担する。同じファイルは重複編集せず、`objects.py` は Storage 担当が差分を統合する。統合担当が変更順と共有境界を確認する。扱えない場合は同じ境界で順に作業する。

## 3. 自律的な追加調査と修正

修正に入る前に AC01–AC05 の診断を対象実装で再確認する。診断が想定どおりに失敗を観測することと、修正後のアプリが合格することは別々に記録する。旧挙動を assert する診断は資料として残す。

```bash
PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py
PYTHONPATH=. UV_OFFLINE=1 .venv/bin/python audit/recheck-f624871/reproduce.py cpu
UV_OFFLINE=1 .venv/bin/python -m pytest -q -s audit/recheck-f624871/test_additional_diagnostics.py
```

初回の調査と統合後の調査で、次の境界をそれぞれ確認する。

- lease の作成、起動許可、回収確定、廃棄、容量精算の各境界で、直前・直後の停止と後継 Core の再起動を確認する。
- 保留中の CPU、remote、GPU と、別 fence の後続ジョブを混在させる。各レーンで停止、清掃、SQLite コミットの順序を確認する。
- upload の切断、書込みまたは同期エラー、unlink の一時失敗、同時 upload、公開後の再送を確認する。ファイル、素材行、容量、所有権を照合する。
- claim から準備開始・準備終了・実行開始までの競合を確認する。取消、期限、再試行、隔離が別スロットの進行を妨げないことを確かめる。

新しい不具合は、影響を受ける要件とファイル、最小の隔離再現、観測、期待を書いてから、今回の経路に属するものを修正して回帰を加える。観測は修正エージェントの報告だけで確定せず、統合担当が実行する。再現できない疑いと、実機や承認が必要な検証は明記する。バグの件数は合格条件にしない。

## 4. 統合と終了条件

1. AC01–AC05 の修正後の回帰と、調査で確認された同範囲の不具合の回帰を実行する。試験が本来の原因を検出することを、修正前の既知の不合格または対照条件で確認する。
2. 統合 HEAD で契約検証、標準 pytest、MCP、Web 型検査・ビルド・試験、opt-in の Chromium と Firefox、実 stdio・wheel、ruff F821、`git diff --check` を実行する。既存の AA・AB 回帰を含める。変更した競合ケースは複数回再実行する。
3. 失敗時は診断、修正、関連テストの再実行、統合ゲートまで続ける。安全に進められる範囲の実装判断は自分で行う。実機、既存サービスの変更、適用外の権限が必要なら、その作業を保留して独立に進められる試験を終える。
4. 検証対象 SHA、正確なコマンド、合否・スキップ・警告、再現ログ、未検証範囲を記録する。実装とゲート記録を区別してコミットし、未追跡ファイルの保全と作業ツリーを確認する。実機受入の可否はソフトウェアゲートの結果と区別する。
