# 素材と派生物

一つのファイルに一つの Asset UUID。ファイルに直接 job フォルダーの URL を与えず、API の ID を媒介する。staging と objects を同じ FS に配置し、private な `objects/<uuid の先頭2文字>/<uuid>` をサーバーで生成する。各 job の staging は fence 専用。asset の filename は表示・Content-Disposition のみ。SHA-256 を計算するが MVP は重複排除しない。

## 書き込みと回収

1. アダプター出力はディレクトリ FD から通常ファイルとして開く。シンボリックリンク、ハードリンク、デバイス、絶対パス、部分パスへの逸脱は拒否する。生成プロセスが変更できない Core 管理の一時ファイルへコピーして検査する。
2. ファイルとディレクトリを fsync し、同じ FS 内で衝突を許さない原子的配置を行う。すべての物体が配置済みの段階で job/asset 参照を DB にコミットする。読取りは公開済み DB 行に限定。
3. クラッシュで未登録 objects が残り得る。起動時、他の Core/管理ワーカーを除外して DB と照合し、未登録と未完了 staging を回収。通常運用時は tracked pending set を保護し、失敗単位のファイルを回収する。DB 登録済みでファイル欠落の場合は障害とし、監査ログに記録して内容の取得を失敗させる。
4. 削除は operator が tombstone を同一 DB トランザクションに記録。同一プロジェクトの queue/active input の利用中は 409。元と異なる asset ID を持つ派生物を削除に巻き込まない。取消や tombstone 後も来歴リンクを保持。取得済み FD のストリーム完了後に物理削除し、再起動で失敗した回収を安全に再試行する。同じ ID の同じ削除は 204。リストと取得は tombstone を除外する。

インポートは octet-stream の単一ファイルを最大 256 MiB。実測 bytes とヘッダ整合を確認し、format/MIME を内容で決定して登録。MVP の必須許可型は PNG/WAV/GLB/voxel-json（application/vnd.creation-studio.voxel+json）。OGG は Stable Audio 段階、MP4/WebM は任意の検査機能付き構成。OBJ/VOX/NPZ は後続の明示的 allowlist。NPZ は pickle 禁止かつ展開上限を設ける。GLB は外部 URI・未承認拡張を拒否。URL インポートやユーザー指定のルートパスは受理しない。最大 8 artifacts/job・合計 512 MiB、ストア既定 50 GiB、空き SSD 2 GiB を予約し、staging と配信前コピーも監視する。

出力は MIME を登録し、ブラウザーへは実データの MIME、Content-Length、単一バイト Range（206、無効な範囲は 416）、attachment 指定、`nosniff` を返す。別名前空間へエクスポートする場合はクライアントが HTTP でダウンロードする。タグ PATCH は配列置換。source、derived、preview で編集元と派生を区別。mock ファイルから派生した場合も mock=true を継承。別プロジェクトへの暗黙コピーは行わない。

## ボクセルと検査

Voxel の sparse cells は各 `[x,y,z,palette_index]`、0 起点、軸は右手系 Y-up。origin はセル (0,0,0) の最小角のメートル座標。寸法・voxel_size を別に保存し、セル座標と palette index の範囲、座標の一意性を JSON Schema 後に検証。surface は表面サンプルとして扱い、solid の内部占有も物性の実測値とは別。将来は VOX や GLB 変換時に変換元、scale、軸変換、占有方法を来歴として保存する。

inspection は既存 metadata と登録済み preview ID の取得に限定。PNG 幅/高、WAV 長さ・サンプルレート・チャンネル・ピーク、GLB プリミティブ数・境界、ボクセル寸法・占有数を必須検査とする。画像は自身の content を preview にできる。標準 mock ではサーバー側の WAV 波形または PNG 派生を一つ用意して親リンクを検証。動画コンタクトシート、スペクトログラム、3D 多視点は FFmpeg/Blender の登録済み変換を将来追加する。検査結果は品質評価の手掛かりで、知覚・美的判断を保証しない。
