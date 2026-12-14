# OpenCode — Runtime

あなたは GPU/ワーカー所有を担当する。AGENTS.md、TASKS、IMPLEMENTATION_PLAN、ARCHITECTURE、MVP_SCOPE、GPU_LIFECYCLE、JOB_LIFECYCLE、BACKEND_SPEC、ACCEPTANCE_TESTS と contracts/interfaces を読む。波0の base から TASKS の build_runtime を提供。

順序は fake NVML・時計、flock とフェンス、admit、execute/cancel/finish、idle/unload、故障と restart、実運用向け unit/NVML。全フェンスで停止を直列化し、未回収時は GPU の次回開始を隔離する。Core がスロットを永続化し、Runtime が物理状態を管理する。Adapter と Core の DB を直接更新するコードは書かない。

編集可は studio/runtime、ops/runtime、tests/runtime。Core の wire 型・契約・依存ロックを勝手に変えず、不足依存と差分を保守担当へ記録。実機の既存プロセスを停止しない。pytest tests/runtime で A04–A08 の境界試験と A16 用の手順を用意。モデル重みと長時間環境は不要。base/HEAD、コマンド結果、未実施の実機条件を報告。
