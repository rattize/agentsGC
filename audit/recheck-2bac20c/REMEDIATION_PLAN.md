# OpenCode 修正計画

基点は `e5e0b10` のコード `2bac20c`。元の契約、公開 API、既存回帰を維持する。詳細な再現は [所見](FINDINGS.md)、実行の入口は [修正プロンプト](OPENCODE_FIX_PROMPT.md)。

| パッケージ | 所見・優先 | 所有範囲 | 依存・受入 |
|---|---|---|---|
| Core | U01 P1、U06 P2、U05 P3 | `studio/{core,storage}/`、`studio/app.py`、`tests/core/` | 独立着手。旧 commit/rollback と遅延 cleanup が残る間は次の Core が取得不能。引渡し後の SQLite・FS 更新が 0。並行進捗の同一 fence は 1 件/秒、終端後に marker 0。 |
| Backends | U03/U04 P2 | `studio/backends/`、`tests/backends/`、`ops/stable-audio/` | 独立着手。正の準備窓に全 HTTP 読取りを収め、失効後に GET/POST を開始しない。確認済み値は失敗した probe で上書きされず、初回 generate 失敗後も正しい値が公開される。 |
| Worker 出力予算 | U02 P2、直接書込みワーカー追加時の通過条件 | 保守担当が内部境界を決定。Core は `studio/storage/`、Backends は `studio/backends/`、Runtime は必要な場合に `studio/runtime/` と担当試験を所有 | Core と同じファイルの修正は Core 取り込み後。必要な契約変更は `IMPLEMENTATION_PLAN.md` の手順で先に承認・統合。境界を bypass したときも実行中の上限、並行 upload、取消後の清算を保証する。 |
| Integration QA | U01–U06 | `tests/integration/`、`tests/e2e/` | Core と Backends の取り込み後に、最終 commit 上で実 SQLite、Uvicorn、実 stdio、ローカル HTTP を使う。子プロセスの出力予算は Worker パッケージ後にゲート化。 |

Core は U01 の最終 commit と猶予超過 I/O のバリアを足し、正常停止、取消の CAS、SIGKILL 復旧を維持する。U05 は二つの CPU lane からの並行進捗で固定時計を使い、普通の進捗と状態遷移をそれぞれ検証する。U06 は writer 待ちをイベントループから外し、別レーンで DB が競合しても HTTP 読取りと公開期限の検証が進むことを確認する。

Backends は遅い応答ボディ、期限直前の接続拒否、認証拒否、取消、正常な一回限りの POST を検証する。資格の試験は失敗した再 probe と成功した再確認の両方を含める。QA は検証済み値が REST と MCP に一致することを確認する。

GPU 実機等の運用ゲートはコード修正パッケージと別に、運用者の許可済み環境で受け入れる。A16 では専用 unit、cgroup、fence、温度、回収前後の free MiB、idle と別キー切替の順序、外部 compute の継続、既設単体サービスの独立動作を記録する。
