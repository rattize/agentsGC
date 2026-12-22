# 仕様変更提案 A16-D01 — 共有 GPU 入場ポリシー

- **状態**: 提案中（保守担当の仕様変更承認待ち。凍結ベースラインは未変更）
- **トピック**: `a16-shared-gpu-admission`
- **起点**: `abc83fc`（実装 `449c92a` / 記録 `bb6a84b` の後の監査資料）
- **根拠**: `audit/a16-live/DESIGN_FINDING.md`、実測 2026-12-22 RTX 3090 24,576 MiB・空き 22,266 MiB・32°C・外部 compute 7 件
- **手順**: `docs/IMPLEMENTATION_PLAN.md` の SSOT 変更手順に従い、承認後に専用 `contract/<topic>` ブランチで仕様・受入・決定・例を一括更新し、契約検証後に実装へ取り込む。

## 1. 要求と問題

現行の `docs/GPU_LIFECYCLE.md` と A07/A16 は、Studio 管理外の compute コンテキストが 1 つでも観測されると新規 GPU 入場を `gpu_external` / `BLOCKED_EXTERNAL` で拒否する。実装はこの仕様に適合しているが、通常のデスクトップ利用ではブラウザー・表示・デスクトップ統合・既存 ComfyUI などが常時コンテキストを持つため、空き VRAM が十分でも Studio の GPU ジョブが永続的に開始されない。

一方、Studio が保証すべき責務は、Studio の管理対象ワークロード間の排他（単一 GPU スロット、フェンス、ホストロック、専用ユニットの停止・回収確認）と、明示的に登録した専用ユニットだけを操作することである。外部コンテキストは Studio の所有物ではなく、停止・シグナル・所有権の推測の対象にしない。外部コンテキストの存在はテレメトリとして正確に保持する。

## 2. 提案する設定とポリシー

### 2.1 新しい運用設定キー

`runtime:` マッピングに明示的なポリシーキーを追加する。

```yaml
runtime:
  external_compute_policy: strict   # strict（既定） | shared
```

- **キー名**: `external_compute_policy`
- **値**: `strict`（既定）または `shared`。文字列以外・大文字小文字違い・未知値は `ConfigError` とし、Runtime 起動時に既存の設定エラー経路で `RuntimeFault(INTERNAL, "Runtime configuration is invalid")` になる。ロック取得・ユニット操作・アダプター呼び出しより前に拒否する。
- **後方互換**: 既存設定はキー未指定なのですべて `strict` として動作する。既存の strict テスト・既定設定・既存運用を弱めない。`shared` は明示的な opt-in に限る。
- **安全幅**: 既存の `warm_vram_headroom_mib`（既定 1024）を設定可能な容量安全幅として共用する。名前は後方互換のため維持する。strict の既存計算は変えない。shared では cold 開始と warm 再利用の双方で、最新の空き VRAM が **model の測定 peak（マイグレーション済み資源プロファイルの `peak_vram_mib`）+ この安全幅** を満たすことを要求する。resident 差分だけを根拠にしない（外部ワークロードの解放・増加と Studio 常駐量の差分を混同しないため）。`peak_vram_mib` が未知・不正な unqualified プロファイルは両ポリシーで拒否する。

### 2.2 strict（既定・変更なし）

- 外部 compute コンテキストが 1 つでもあれば `_admission_block` は従来どおり `gpu_external`、status は `BLOCKED_EXTERNAL`、reason は `external GPU compute detected`。
- `finish(keep_warm=True)` は外部コンテキストがあれば従来どおりワーカーを停止する。idle tick も同様に停止する。
- 外部コンテキストを含む優先順位・拒否条件・停止検証・隔離はすべて既存テストのとおり。既存 strict 回帰は変更せず残す。

### 2.3 shared（明示的 opt-in）

**所有権とテレメトリ**
- Studio の管理対象は従来どおり、明示的に登録された専用 systemd ユニットとその cgroup、Studio が開始した単一ワーカー、単一 GPU スロット、フェンス、ホストロックのみ。外部コンテキストの PID・プロセス名・メモリ量・利用率から所有権や停止対象を推測しない。外部 PID には一切シグナルを送らず、管理対象外ユニットを停止・変更しない。
- `external_compute_count` は両ポリシーで NVML の全 compute PID から Studio 管理 cgroup の既知 PID を除いた件数をテレメトリとして返す。外部コンテキストがあっても `shared` では状態を `BLOCKED_EXTERNAL` にしない。
- 物理 GPU のホストロック、単一 `gpu:0` スロット、claim/fence 順序、停止・回収検証（ユニット inactive・再帰 cgroup 空・帰属済みコンテキスト消失）は変更しない。停止検証で外部コンテキストを Studio の残留と誤認しない既存の帰属規則を維持する。

**状態と公開契約**
- 公開 enum（`GpuState`、`WaitReason`）、`GET /v1/gpu` のフィールド、Runtime protocol は変更しない。新しい状態・待機理由・API フィールド・DB マイグレーションを追加しない。
- `shared` の status は、Studio 自身の状態として `IDLE` / `RESIDENT_IDLE` / `RESERVED` / `DRAINING` / `OFFLINE` / `BLOCKED_THERMAL` / `QUARANTINED` を返す。外部コンテキストだけを理由に `BLOCKED_EXTERNAL` を返さない。`external_compute_count` は常に実測値を返し、利用者・GUI・MCP はテレメトリとして参照できる。`reason` は Studio 側の待機理由（例: `worker kept warm`、`GPU temperature above limit`、`module`/所有権の理由）を既存の安全な文字列で返す。
- strict の `BLOCKED_EXTERNAL` / `gpu_external` はそのまま有効であり、状態・理由の意味を共有モードで上書きしない。

**入場・再利用・実行直前の証拠**
- 両ポリシーで、欠測・古い（stale）・不完全な NVML 証拠、温度不明・温度上限超過、VRAM 不足、unqualified な peak、隔離中は入場を拒否する。`shared` でも compute リストが不明なサンプルを「外部 0 件」と解釈しない。
- `shared` の新規入場は、最新の完全な証拠で、温度が既存の `thermal_limit_c`（80°C、`thermal_release_c=75` の連続 2 サンプル解除）内にあり、空き VRAM が `peak_vram_mib + warm_vram_headroom_mib` 以上である場合だけ許可する。足りない場合は `gpu_memory`、温度超過は `gpu_thermal`、欠測は `gpu_offline`。
- `execute` は `admit` と独立に、実際の cold 開始・warm 再利用の直前および stale ワーカー回収後の再サンプルで同じ判定を再適用する。`admit` 後に外部アプリが VRAM を確保して必要安全幅を割った場合、`execute` は管理対象ユニットを開始せず、adapter の load/run も呼ばず、`AdmissionWithdrawn(gpu_memory)` で Core に再キューさせる。外部コンテキストが増えても安全幅を満たす場合は shared の判定どおり許可する。
- `shared` では warm 再利用も resident 差分による過小評価をせず、上記の `peak + headroom` を要求する。warm 利用時も同じ最新サンプルの証拠・温度・容量・所有権を再確認する。

**常駐ワーカーの維持**
- `shared` では外部コンピュートの出現だけを理由に Studio の常駐ワーカーを停止しない（`finish(keep_warm=True)` と idle tick の両方）。`keep_warm` の既存条件（healthy、unknown でない、keep_warm 禁止でない、完全で新鮮な証拠、温度が上限以下）は維持する。
- 外部コンテキストがあっても、温度超過、ワーカー異常、失敗・OOM、明示的 `keep_warm=False`、idle 期限、別 `reuse_key` への切替、明示的取消、隔離・清掃不能は従来どおり管理対象ワーカーを停止・検証する。外部プロセスは停止しない。
- 実行中の外部アプリによる追加確保や OOM は Studio 自身のワーカー回収・隔離経路で扱う。shared は排他ハードウェアを保証せず、実行前スナップショット後の外部確保で OOM になり得ることを明示する。外部との協調排他が必要な場合は strict を選ぶ。

**停止・清掃・取消・shutdown**
- 外力による証拠変化と自発的な失敗の扱いは既存 Runtime の責務を維持し、取消・期限・shutdown の停止検証は変更しない。shared でも外部プロセスにシグナルを送らず、Studio の登録済みユニットだけを操作する。

## 3. 影響範囲の列挙（変更手順のチェックリスト）

| 対象 | 変更 | 内容 |
|---|---|---|
| 公開契約 | **なし（提案）** | `contracts/openapi.yaml`、operationId、`contracts/schemas/types.json`（`GpuState`、`WaitReason`、`Gpu`）、`contracts/interfaces/runtime.pyi`、`job-transitions.json`、`mcp-tools.json` は変更しない。enum・フィールド・応答形状の互換性を維持する。 |
| 状態・遷移 | **なし** | GPU 状態語彙・ジョブ遷移・待機理由の値は既存のまま。shared は既存状態のどれを報告するかのポリシー差だけ。 |
| DB・マイグレーション | **なし** | 永続状態・スキーマ・移行なし。 |
| 設定スキーマ（内部運用 YAML） | **追加** | `runtime.external_compute_policy: strict(default) \| shared` を Runtime の設定パーサで明示的に検証。既存の未知キー無視は維持。`warm_vram_headroom_mib` の意味は文書化を明確化し、strict の計算は不変。 |
| Core 配線 | **原則なし（確認のみ）** | Core は `settings.runtime` マッピングを `build_runtime` にそのまま渡すため配線変更は不要想定。必要なら Core 所有者が設定例・起動試験だけを担当。DB スロット・ディスパッチャ・キューの意味は変更しない。 |
| クライアント（GUI/MCP） | **必須変更なし** | 既存の `Gpu` schema・enum で shared status を表示可能。QA で schema 適合と表示意味を確認する。 |
| 文書（承認後） | **更新** | `docs/GPU_LIFECYCLE.md`（strict/shared の状態・入場・常駐・制限）、`docs/ACCEPTANCE_TESTS.md`（A07・A16 の shared 条件）、`docs/DECISIONS.md`（新規決定）、`ops/runtime/README.md`、`config/managed.example.yaml`（既定 strict の明示と opt-in shared 例）。専用 `contract/a16-shared-gpu-admission` ブランチで契約検証後に先に統合する。 |
| A07 既存テスト | **維持＋追加** | strict 既定の既存回帰は変更しない。同じ分離 fixture で strict/shared 両方を比較する追加回帰。欠測・stale・不完全 compute・温度・VRAM・unqualified・隔離・ホストロック・スロット・外部 PID 無シグナルを両モードで確認。 |
| A16 実機受入 | **更新（承認後）** | 既存の実機条件を維持し、共有ポリシーを有効化した専用ユニット・一時ストア・既存キャッシュで、実観測→入場→短い WAV→warm 再利用→idle unload→取消→故障/OOM/モデル切替を記録。外部 7 コンテキストを含むデスクトップで外部を停止せず、CUDA/cgroup 消失と VRAM 前後を記録する。実機受入は別承認・実装/受入証跡を別コミットにする。 |

## 4. 承認後の担当割当（提案）

| 担当 | 所有範囲 | 作業 |
|---|---|---|
| 仕様保守担当（リポジトリ保守） | 専用 `contract/a16-shared-gpu-admission` ブランチの `docs/`、契約検証 | 本提案の承認記録、`GPU_LIFECYCLE`/`ACCEPTANCE_TESTS`/`DECISIONS` の仕様改訂、変更なし契約の確認と統合 |
| Runtime/config 担当 | `studio/runtime/`、`ops/runtime/`、`tests/runtime/` | `RuntimeSettings.external_compute_policy` と検証、shared の状態・入場・容量・温度・execute 再検査・常駐/監視ポリシー、strict 既定の維持、strict/shared 別 fixture 回帰、Runtime 運用 README |
| Core 担当 | `config/`、`studio/core/config.py` 必要時のみ、`tests/core/` 必要時 | `config/managed.example.yaml` の strict 既定例と shared opt-in 記述、raw runtime mapping の配線確認。不要なコード変更は行わない。 |
| QA 担当 | `tests/integration/`、受入記録 | 既存全回帰の維持、strict/shared の分離統合回帰、Core からの `gpu_memory` 再キュー・wait_reason・状態 schema を確認。承認済み実機 A16 の証跡を実装コミットと分離して記録 |

## 5. 承認を求める決定事項

以下を仕様変更として承認されたい。承認までは凍結ベースライン（`docs/GPU_LIFECYCLE.md`、`docs/ACCEPTANCE_TESTS.md`、`docs/DECISIONS.md`、`contracts/`、`config/`、`studio/runtime/` の仕様・実装）を変更しない。

1. `runtime.external_compute_policy` を追加し、既定値を `strict` とする。未知値は起動時設定エラーとして拒否する。
2. `strict` の既存挙動とテストを一切維持し、外部コンテキストがある場合の `gpu_external` / `BLOCKED_EXTERNAL` を保持する。
3. `shared` では外部コンテキストをテレメトリとして保持しつつ、完全・新鮮な証拠、温度上限、`peak_vram_mib + warm_vram_headroom_mib` の容量、所有権・隔離条件で入場・execute 再検査・warm 再利用を判定し、外部コンテキストの出現だけでは常駐ワーカーを停止しない。外部プロセスへのシグナル、所有権推測、外部サービス変更は行わない。
4. 公開 API 契約・enum・DB マイグレーションは変更せず、上記文書・設定例・テストのみを更新する。実機 A16 はソフトウェアゲート後に別承認で実施し、実装と受入証跡を別コミットにする。

**承認結果**: 未承認（本ファイルは提案記録であり、`docs/IMPLEMENTATION_PLAN.md` の仕様変更承認を得るまで実装・ベースライン変更に着手しない）。
