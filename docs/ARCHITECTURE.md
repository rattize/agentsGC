# アーキテクチャ

**新規開発は制御面に限定する。** ComfyUI の推論・ワークフロー、既存 Stable Audio の音声生成、FFmpeg・Blender の処理を再利用する。ジョブ、GPU 所有、来歴、アクセス権を Studio が一元管理する。既存候補の比較は [調査](RESEARCH.md)。

```mermaid
flowchart LR
  UI[Browser] --> API[Creation REST API]
  MCP[MCP stdio] --> API
  CLI[CLI / SDK] --> API
  subgraph Studio[単一 Core プロセス]
    API --> S[認可・ジョブ・アセット・レジストリ]
    S --> DB[(SQLite)]
    S --> FS[ローカル SSD]
    S --> R[ディスパッチと Runtime]
  end
  R --> W[隔離された推論プロセス]
  R --> X[CPU ツール / 外部 HTTP]
  W --> GPU[RTX 3090]
```

Python 3.12、FastAPI/Pydantic、sqlite3 とバージョン付き SQL マイグレーション、Uvicorn 1 worker。TypeScript/React/Vite と JSON Schema フォーム、GLB viewer、Python MCP SDK の stdio と httpx。ジョブ・素材のバイナリはホスト SSD。Linux の systemd と NVML は実運用の GPU 経路に限定。Core は PyTorch を import しない。依存のバージョンとロックは各担当の初回 PR で固定し、ネイティブ推論の環境はアダプターごとに分離する。

Core は API、DB、永続状態、候補選択、素材の公開を所有する。Runtime はプロセスと GPU の物理状態を所有する。Adapter は API/コマンドへの変換と生成成果物を所有する。GPU の物理所有を回復できない場合でも CPU mock、素材取得と状態照会は継続する。MCP は REST クライアントであり、GUI は同一オリジンで同じ REST を呼ぶ。設定で宣言した小規模な共有プロジェクトを認可の単位とする。

運用時は Core を loopback にバインドし、専用ユーザーで単一インスタンスを起動する。GPU 識別は UUID。ホストロックと DB スロットを併用する。推論プロセスは Core と別アドレス空間で、GPU ワーカーは制御可能な専用 cgroup 配下とする。ブラウザー配信は同一プロセスまたは同一オリジンの静的リバースプロキシとする。

MVP はポーリング。DB イベントバス、Redis、専用 DAM、モデル配布サービス、動的プラグインと分散構成は導入を延期する。CPU 同時実行は 2、GPU は 1。外部 HTTP のリソース分類は登録時に固定する。

主要リスクは外部 CUDA デーモンとの競合、上流 POST の応答喪失、上流ワークフロー互換性、バイナリ公開と DB の故障境界、モデル別ライセンス。Stable Audio の管理対象サービスを既存運用と並存させる方法、対象ホストの systemd 権限・実測 VRAM、ComfyUI の固定ワークフローとモデル選定、Windows/macOS の実ブラウザー動作は各段階の確認事項。
