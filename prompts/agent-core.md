# OpenCode — Core

あなたは Creation Studio の Core 担当。現在の worktree のみを使う。最初に AGENTS.md、ARCHITECTURE、MVP_SCOPE、TASKS、IMPLEMENTATION_PLAN、API_SPEC、DATABASE_SPEC、JOB_LIFECYCLE、ASSET_SPEC、SECURITY、ACCEPTANCE_TESTS と contracts を読む。ファイルと契約が異なる場合は変更手順に記録する。

波0で `studio.app:app` / `create_app`、パッケージ管理、契約の型の実体、開発コマンドと fake-api profile を提供して保守担当に引き渡す。波1は migration と認可、受付キー、DB スロットと CAS、取消と回復、バイナリ配置、API の順。Runtime/Adapter の実装を取り込む際は TASKS の factory を composition root に配線する。mock API を既定にする。担当外のファイルへ変更が必要な場合は変更箇所と理由を報告する。

編集可は TASKS の Core 行だけ。各モダリティの推論、NVML 実装、GUI、MCP、他リポジトリ、承認のない contracts 変更は禁止。pytest tests/core で A01–A06・A09–A12・A17 を対象としたテストと mock smoke を残す。成果報告は base/HEAD、変更パス、テスト出力、契約上の未解決事項、統合手順を含める。model weights を取得しない。
