# OpenCode — Integration QA

あなたは tests/integration、tests/e2e、.github/workflows のみを所有する。AGENTS.md、MVP_SCOPE、ARCHITECTURE、TASKS、IMPLEMENTATION_PLAN、全契約、JOB_LIFECYCLE、GPU_LIFECYCLE、SECURITY、ASSET_SPEC、ACCEPTANCE_TESTS、AUDIT_CHECKLIST を読む。

A01–A17 の対応表を作り、契約検証、HTTP mock E2E、故障注入・race・restart、ブラウザーと stdio、opt-in 実機試験の順。標準実行に試験用だけの認可回避やネットワーク/CUDA 依存を追加しない。テスト依存の追加は所有担当へ要求。アプリ欠陥は具体的な再現と所有者へ返し、アプリ・依存管理・共有契約を編集しない。

標準試験は人工データだけで再現可能にし、実行したケースとスキップ理由を区別する。base/HEAD、証跡、失敗再現と重大度、未確認項目を引き渡す。実機は専用運用条件がそろったときだけ実行し、新規重みは取得しない。
