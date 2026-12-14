# Web GUI

アセット制作に必要な操作をデスクトップ優先で表示し、狭い幅ではカードと詳細を縦に積む。React/Vite、API 型は OpenAPI から作成。バッチ操作や巨大キャンバスを持たない。キーボード操作、フォーカス、ラベル、エラーの読み上げ、カラーに依存しないステータスを用意する。

| 画面 | 初期の機能 |
|---|---|
| Dashboard | 現プロジェクト、最新素材、キュー中と実行中の件数、主要 GPU 警告、生成への導線。件数がページ内だけなら範囲を明示。 |
| Generate | modality・モデル・バージョン、installed/availability/mock、必要資源、作成先。schema の scalar/enum/object/array を form へ変換し、未知の表現は JSON 編集へフォールバック。検証結果と既定値表示、取消可能な非同期 submit。Double click を同一キーで送る。 |
| Jobs | 状態・対象・進捗・wait reason・失敗、取消、成功した素材への導線。状態が不明な進捗は indeterminate。 |
| Assets | プロジェクト・モダリティ・タグフィルター、アップロード、タグ編集、削除、ダウンロード、来歴と親子リンク。エージェントの生成物も同じ一覧で扱う。再利用は同じパラメータでフォームを開き、対応モデルを確認し新規キーで投稿。 |
| Models & Backends | モデルのバージョン・設置・健全性・mock・推定 VRAM、バックエンド診断。運用者向けに設定ファイルでの登録を案内。 |
| GPU | 観測時刻、使用/空き VRAM、温度、外部占有の件数、待機理由。欠測は不明表示。 |
| Settings | アクティブプロジェクト、ポーリングや表示上の好み、ログアウト。機密情報をブラウザーの localStorage に保存しない。 |

PNG は img、WAV/OGG は audio、対応動画は video。GLB は model-viewer（orbit/zoom、ロードエラーとダウンロード）、voxel JSON は色付きインスタンスを用いた簡易 3D 表示（表示上限 4096 セルで間引きを明示）。ブラウザーで表示できない形式にもダウンロードを提供する。すべてのビューアーにバイナリや GPU の読み込み上限を設定する。 [model-viewer](https://github.com/google/model-viewer)
