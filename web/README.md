# Creation Studio — browser client

React + TypeScript + Vite client for the Creation Studio REST API.  The GUI
talks to the same origin only (`/v1/...`), authenticates with the HttpOnly
cookie session and never stores a token in the browser.

## Requirements

- Node 22 and npm 10 (the versions used for the committed lock file).
- A running Creation Studio API on loopback for development.

## Install, build and test

```sh
npm ci
npm run build   # tsc --noEmit && vite build -> web/dist
npm test        # Vitest + Testing Library + MSW, offline
```

`npm run codegen` regenerates `src/api/generated.ts` from
`../contracts/openapi.yaml`.  The generated file is committed so `npm run
build` does not need the contracts directory; never edit it by hand.

## Run against the API

The GUI uses relative `/v1` URLs.  In development Vite proxies `/v1` to
`http://127.0.0.1:8765` (see `vite.config.ts`), so the browser still sees a
single origin.  Run the API from the repository root:

```sh
# Real control plane with deterministic mock adapters (SQLite + real REST):
CREATION_DATA_DIR=/tmp/creation-studio \
CREATION_CONFIG=config/studio.yaml \
CREATION_PROFILE=mock \
uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
```

The test-only contract-shaped server is also supported:

```sh
CREATION_DATA_DIR=/tmp/creation-studio \
CREATION_CONFIG=config/studio.yaml \
CREATION_PROFILE=fake-api \
uv run uvicorn studio.app:app --host 127.0.0.1 --port 8765
```

Then:

```sh
npm run dev     # http://127.0.0.1:5173 (or http://localhost:5173)
```

Sign in with the development operator token from `config/tokens.example`
(`fixture-operator-token-0000000000000001`).  The login form exchanges it for
a 12-hour HttpOnly session cookie; the token itself is never persisted.

`config/studio.yaml` allows the Vite dev origins (`http://127.0.0.1:5173`,
`http://localhost:5173`) and the direct same-origin API origins
(`http://127.0.0.1:8765`, `http://localhost:8765`).  Serving `web/dist` from
Core on 8765 therefore logs in with the same relative `/v1/session` call and
the exact `http://127.0.0.1:8765` Origin; no CORS exception is involved.  If you
change the dev port, update the configuration (or use SSH local port
forwarding, which keeps the loopback origin).

## Production wiring

`web/dist` must be served from **the same origin as the API**, either by Core
or by a reverse proxy that forwards `/v1` unchanged.  The maintainer owns that
wiring; this project only builds static assets and does not add CORS
exceptions.  Cookies are `Path=/v1`, `SameSite=Strict` and `Secure` on HTTPS;
state-changing requests are checked against the exact `Origin` allowlist.

## Structure

| Path | Purpose |
|---|---|
| `src/api/generated.ts` | OpenAPI types produced by `npm run codegen` (committed). |
| `src/api/types.ts` | Small wrappers that widen `parameters`/`input_schema` to JSON. |
| `src/api/client.ts` | The single fetch client, typed `ApiError`, relative `/v1` URLs, `credentials: "same-origin"`. |
| `src/api/polling.ts` | 1 s job / 2 s GPU polling, 2–15 s exponential backoff, paused while hidden. |
| `src/lib/schemaForm.ts` | JSON Schema → form derivation, defaults, client-side validation. |
| `src/components/SchemaForm.tsx` | Scalar/enum/array/object controls and the JSON fallback editor. |
| `src/components/viewers/` | PNG/audio/video viewers, GLB via `@google/model-viewer`, instanced voxel preview capped at 4096 cells. |
| `src/pages/` | Login, Dashboard, Generate, Jobs, Assets, Models & Backends, GPU, Settings. |

## Behaviour notes

- Submissions and imports send an `Idempotency-Key`; a double click reuses the
  key and a failed submission retries with the same key.  A new model or a
  reused-parameters link starts a new key.
- Jobs poll every second while non-terminal; GPU status polls every two
  seconds.  Both pause while `document.visibilityState` is `hidden` (including
  the first request on a tab opened in the background) and resume immediately
  when visible.  Failures back off exponentially from 2 s to 15 s.
- `LOADING` is a distinct job state.  Its bar is always indeterminate, even if
  an adapter reports a percentage, and the card says that the model is loading.
  Cancel is offered for every non-terminal state (`PREPARING`, `LOADING`,
  `RUNNING`, `POST_PROCESSING`, `CANCELLING`, and `QUEUED`).
- Missing GPU readings render as “unknown”, never as zero.
- Asset previews are bounded: 64 MiB for image/audio/video, 32 MiB for GLB and
  8 MiB for voxel JSON.  Larger files and unsupported formats always offer a
  download link.
- The voxel viewer renders at most 4096 cells and displays a visible “thinned”
  notice when the document is larger.
- Status is conveyed with text and a symbol, not colour alone.  All controls
  are labelled, errors use `role="alert"`, and layouts stack at narrow widths.

## Tests

`npm test` runs entirely offline with MSW and `onUnhandledRequest: "error"`.
Coverage includes login success/failure, same-origin login from a page served on
`http://127.0.0.1:8765`, the Vite `/v1` proxy target and dev port, schema-driven
forms (scalar/enum/JSON fallback), double-click idempotency reuse, job polling
and cancel, the `LOADING` indeterminate state, polling backoff (2–15 s) and
visibility pause, asset filters, tag editing, upload, operator vs agent
affordances, the Error envelope, unknown GPU readings and voxel thinning.

Browser-only behaviour (real WebGL rendering of GLB and voxel content, audio
and video playback, the 1280 px and narrow layouts in two real browsers) is not
exercised by jsdom; verify it manually against the mock API.
