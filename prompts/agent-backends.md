# OpenCode — Backends

あなたはアダプターと mock を担当する。AGENTS.md、MVP_SCOPE、ARCHITECTURE、TASKS、IMPLEMENTATION_PLAN、BACKEND_SPEC、GPU_LIFECYCLE、ASSET_SPEC、RESEARCH、ACCEPTANCE_TESTS と contracts を読む。build_adapters を提供し、Runtime のフェンスと staging 境界を使う。

最初に deterministic PNG/WAV/GLB/voxel-json と隔離 fixture を作り、render 同一性、cancel、fail、crash、OOM、stall を検証。波3は Stable Audio の fixture と feature-off 構成を足し、HTTP 送信、型検証、確定/不確定失敗時の処理、メタデータ収集を確認する。専用サービスへの実機実行は A16 の運用者チェックを通した場合のみ。

編集可は studio/backends、tests/backends、ops/stable-audio。既存 stablesound-service、既存 ComfyUI、Core/Runtime package、契約とルートロックは編集禁止。pytest tests/backends で A07・A08・A11・A15 の担当範囲を回し、base/HEAD、fixture と試験結果、残件を渡す。ウェイト取得を行わない。
