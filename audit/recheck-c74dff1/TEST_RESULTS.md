# c74dff1 独立再監査の試験結果

Linux x86_64、Python 3.12.16、Node v22.14.0。一時 SQLite と一時ストア、ASGI または loopback と fixture の資格情報で実行した。既存の実サービス、実 GPU、モデル重み、公開 bind は使っていない。

| コマンド | 結果 |
|---|---|
| .venv/bin/python contracts/validate.py | OK。 |
| .venv/bin/python -m pytest -q | 895 passed、4 skipped、257.37 秒。4 件は opt-in browser。 |
| (cd mcp && .venv/bin/python -m pytest -q) | 123 passed、5.29 秒。 |
| (cd web && npm run typecheck && npm run build && npm test) | 型検査・ビルド OK、54 passed。Vite のチャンクサイズ警告あり。 |
| env -u CREATION_WEB_BASE CREATION_BROWSER_TESTS=1 .venv/bin/python -m pytest -q tests/e2e/test_browser_smoke.py | 4 passed、57.57 秒。Chromium/Firefox と 2 解像度。 |
| .venv/bin/python -m pytest -q tests/integration/test_recheck5_regressions.py tests/e2e/test_mcp_stdio.py tests/core/test_wheel_packaging.py | 20 passed、25.93 秒。追加統合 11、実 stdio と wheel 9。 |
| uvx --offline ruff check --select F821 studio mcp/src mcp/tests tests contracts audit | OK。 |
| git diff --check 82184b0..c74dff1 | exit 2。tests/backends/test_stable_audio_recheck5.py:271 の EOF 空行。監査で既存試験を編集していない。 |
| PYTHONUNBUFFERED=1 PYTHONPATH=. .venv/bin/python audit/recheck-c74dff1/reproduce.py | exit 0。下記の反証を再現。 |

```text
parallel imports: completed HTTP 201 retains temp, next import gets DISK_FULL
native writer timeout: old reader recreated a directory after hand-off
REST submit writer wait: 40 ms callback ran after 0.440s
inherited stdout: leader exit=0; communicate() did not start group cleanup
real Core SIGKILL: next startup recovered INTERRUPTED; native worker still alive
SQLite busy at deadline and fallback: PREPARING still occupies cpu:0 after 3 ticks
staging symlink cleanup: unrelated fixture mode changed 0644 -> 0600
```

終了時の OS スレッドの再現は 50 ms の試験猶予を用いた。引き渡しは同一プロセス内の別 Container の実 flock で確認。クラッシュ試験は別プロセスの Core を SIGKILL し、生成ジョブを持つ同一ストアを再起動した。生存を確認したのは監査が起動した fixture worker で、終了合図で回収した。V02 の容量は一時ファイルのサイズと台帳の測定。W03 は故障注入の 75 ms と既定の 5 秒の両方で再現した。

実 GPU/NVML/systemd、実 Stable Audio と資格情報、物理 ENOSPC/電断、GitHub Actions、製品別 MCP クライアント、実 SSH/TLS は今回も未実施。既存の未追跡 verify.py を保存し、旧欠陥を assert する前回の reproduce.py は今回の合否に使っていない。
