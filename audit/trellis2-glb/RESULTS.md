# TRELLIS.2 実機検証

Studio 971e69a、RTX 3090、Python 3.12.16、torch 2.14.1+cu130、CUDA 13.0、Transformers 5.24.1。既存の重みを使い、専用ディレクトリでオフライン推論した。Studio の本番設定や既存サービスへの変更はない。

- TRELLIS2 75fbf0183001ed9876c8dbb35de6b68552ee08bd、CuMesh 12289e1062f0603f2f0d0771b02e1395d247f26f、FlexGEMM 6dd94a859c26ee8246888502eada3dd8ad85532e、nvdiffrast v0.4.0。
- 専用ビルドの C++20 設定、CUDA 13.0.88 のローカルヘッダーに rsqrt/rsqrtf の noexcept 指定、Eigen 3.4.0。疎な Attention は同梱の SDPA 互換層を使用。2系列の可変長 cross attention を明示的な softmax 計算と照合した。
- 入力は既存の王冠サンプルの合成済み RGB 画像 trellis2-input.png（SHA-256 f98ab2aeadd034b84b952d82c4eb789f4cbeccc0707eee4a8b44562a50aa755d）。512、seed 42、low_vram、remesh 無効、1024² PNG テクスチャ。元画像と出力はモデル実験ディレクトリに保管。
- 開始から重み読込み 31.89 秒、推論終了 89.23 秒、GLB 出力完了 94.98 秒。初回の Triton コンパイルを含む。PyTorch のピーク allocated 2708.93 MiB、reserved 3244 MiB。外部 CUDA 確保を含む総ピークは未計測。登録用 VRAM 値の確定には追加計測が必要。
- 生の形状は 2,691,450 三角形。GLB は 7,717,652 bytes、99,554 頂点、100,664 三角形、埋込みの色・金属度/粗さテクスチャ。SHA-256 9a28b2638e1ccf869ad1b07f4703bd82aaae43adff93380a2bf89a0d87a9a0e0。
- trimesh で再読込みし、頂点・UV の有限性、面インデックス、画像のデコードを確認。UV と法線の違いを無視して頂点を統合後、面の辺共有で 585 成分、最大 91,340 面。閉じた形状ではない。二方向の簡易描画に浮いた装飾と粗い縁が見える。
- 一時 Studio へ REST で取り込み 201、Asset 契約、imported、mock=false、SHA-256、取得した全バイト一致。実 stdio MCP の initialize、get_asset の同一 SHA-256、inspect_asset の契約と素材 ID を確認。取り込み経路の検証であり、生成アダプター経由のジョブは未検証。

## 再実行

既存の creation-studio-model-lab/glb-lab に同梱 Python ファイルを置き、専用の env.sh でビルド済み拡張、CUDA、キャッシュを選択する。generate.py は同じ出力名を使うので、再実行前に成果物を保管する。

```bash
cd ../creation-studio-model-lab/glb-lab
source env.sh
"$PY" -u generate.py
"$PY" preview.py
```

Studio ルートの別シェルから実行する。

```bash
UV_OFFLINE=1 PYTHONPATH=. .venv/bin/python audit/trellis2-glb/verify.py ../creation-studio-model-lab/glb-lab/crown.glb
```
