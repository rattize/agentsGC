# 認証と運用境界

最初の運用者と各エージェントには個別のランダムな 256-bit token を配布する。設定には token の固定長 SHA-256 digest、principal slug、role、scopes、プロジェクト所属を置き、比較は一定時間とする。平文はクライアント専用 secrets file（0600）から読む。推論サービス用 token は別の権限で管理。env/ログ/URL に平文を出さない。MVP の MCP 子プロセスには環境変数で token ファイルのパスだけを渡す。

| scope | 権限 |
|---|---|
| read | 許可プロジェクトのジョブと素材の参照、モデル、GPU、バックエンド診断 |
| generate | 許可プロジェクトで生成と本人ジョブの取消。operator は同じプロジェクトの全ジョブと interactive 指定 |
| asset:write | 許可プロジェクトで取り込みとタグの編集 |
| asset:delete | operator のみ、許可プロジェクトで素材を削除 |

POST /v1/session は operator の token のみを受理して 12 時間のランダムセッションに交換する。DB は hash を保存。cookie は HttpOnly、SameSite=Strict、Path=/v1、HTTPS では Secure。HTTP は loopback の SSH 転送でのみ許容する。cookie を使う全変更系とログインには設定した完全一致 Origin が必須。Bearer クライアントは cookie にフォールバックしない。DELETE /v1/session は cookie を失効し、Bearer では 403。POST と DELETE で機密データをキャッシュしない。token の無効化・ローテーションは管理設定を反映する再起動で実施し、対応するセッションも失効させる。

初期は 127.0.0.1 バインド、Host allowlist、CORS 無効。リモートの GUI と stdio MCP は SSH ローカルポート転送を使用。公開 bind とリバースプロキシは別途運用者が設定し、TLS・ネットワーク範囲・正確な Origin/Host を検証する。Remote MCP は後続の Streamable HTTP（TLS と MCP 仕様の認可、クライアント実機確認）として扱う。 [MCP トランスポート](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)

受付の既定値は全体 64 非終端・主体 16 非終端、主体あたり生成 30 回/分とインポート 10 回/分、ログイン 10 回/分/IP。JSON 64 KiB、アップロード 256 MiB を見かけの Length と実読取の両方で制限。ffprobe/Blender 等の解析は CPU の制約付きプロセス、ネットワークなし、外部参照なし、固定 argv + `shell=False`、専用 temp/data、秘密と認証環境変数を除去。実行可能バックエンドや custom nodes の登録は信頼済み運用者のみ。シェル、任意ファイル操作、モデルインストール、外部 URI を公開操作に含めない。エラーは許可された code と一般化した message。ログは principal slug、request/job ID、状態、経過時間、サイズとエラーコードに限定する。
