# Wave 2 — Frontend implementation brief

You are the Frontend implementation agent for Creation Studio.  Work **only**
inside the git worktree assigned to you.  Never read from or write to another
worktree, and never modify `contracts/`, `docs/`, `prompts/`, `studio/`,
`mcp/`, `tests/` or root dependency files.

Read first: `AGENTS.md`, `prompts/agent-frontend.md`, `docs/MVP_SCOPE.md`,
`docs/ARCHITECTURE.md`, `docs/TASKS.md`, `docs/IMPLEMENTATION_PLAN.md`,
`docs/UI_SPEC.md`, `docs/API_SPEC.md`, `docs/ASSET_SPEC.md`,
`docs/SECURITY.md`, `docs/ACCEPTANCE_TESTS.md`, `contracts/openapi.yaml`,
`contracts/schemas/types.json`, `docs/PROGRESS.md`, `docs/DECISIONS.md`.

## Ownership

Editable: `web/` only (including its own `package.json`, `package-lock.json`,
config, source and tests).

Forbidden: everything outside `web/`.  Read-only access to `contracts/` is
allowed for type generation.

## Environment

Node 22 and npm 10 are on `PATH`.  Install with `npm ci` (or `npm install` once
to create the lock, then commit `package-lock.json`).  Network is available for
the initial dependency install; the committed lock must make `npm ci`
reproducible.

## Deliverables

### 1. Project

- Vite + React + TypeScript in `web/`, strict TypeScript.
- Router for the screens in `docs/UI_SPEC.md`: Dashboard, Generate, Jobs,
  Assets, Models & Backends, GPU, Settings, plus login.
- API types derived from `contracts/openapi.yaml`:
  - add `openapi-typescript` as a devDependency,
  - `npm run codegen` reads `../contracts/openapi.yaml` and writes
    `src/api/generated.ts`,
  - commit the generated file so `npm run build` does not require codegen.
  - Never hand-edit generated output; wrap it with small typed helpers.
- One API client module (`src/api/client.ts`):
  - same-origin relative URLs only (`/v1/...`), `credentials: "same-origin"`,
  - Bearer support for non-browser tools is not needed; the GUI uses the
    cookie session,
  - parse the `Error` envelope into a typed `ApiError` (code/message/
    request_id), never show raw HTML or stack traces,
  - no `localStorage`/`sessionStorage` for tokens or secrets.
- Polling: non-terminal jobs every 1 s, GPU every 2 s, exponential backoff
  2–15 s on failure, paused when the tab is hidden.

### 2. Screens and behaviour

- **Login**: token field (password input, never persisted), POST `/v1/session`,
  error readout with `aria-live`, redirect to Dashboard.
- **Dashboard**: current project, latest assets, queued/running counts with
  their scope stated, GPU warning, link to Generate.
- **Generate**: modality → model → version selection showing
  installation/availability/mock/resources; form generated from the model
  `input_schema` (scalar/enum/object/array); unknown constructs fall back to a
  JSON editor; defaults displayed; client-side validation plus server 422
  details; asynchronous submit that returns the Job; double click reuses the
  same `Idempotency-Key`; cancel while in flight.
- **Jobs**: state, model, progress (indeterminate when `percent` is null),
  wait reason, failure code/message, cancel, link to produced assets.
- **Assets**: project/modality/tag filters, upload (octet-stream with
  filename + idempotency key), tag editing, delete (operator), download,
  provenance/parent links, "reuse parameters" opens Generate with the same
  model/parameters and a new key.  Agent-produced assets appear in the same
  list.
- **Models & Backends**: versions, installation, availability, mock, estimated
  VRAM, backend health; operator guidance that registration happens in the
  configuration file.
- **GPU**: observed time, used/free VRAM, temperature, external compute count,
  wait reason; unknown values render as "unknown", not zero.
- **Settings**: active project, polling preferences, logout.
- Viewers: PNG `img`; WAV/OGG `audio`; MP4/WebM `video`; GLB via
  `@google/model-viewer` (orbit/zoom, load error + download fallback); voxel
  JSON with a simple instanced 3D view capped at 4096 cells with a visible
  "thinned" notice; every unsupported format gets a download link.  All viewers
  bound their byte/GPU load.
- Accessibility: labelled controls, visible focus, keyboard operation, status
  conveyed without colour alone, errors announced, 1280 px and narrow
  viewports stack cards vertically.
- Security: `Origin` is sent by the browser automatically for same-origin
  requests; do not add permissive CORS assumptions.  Do not render
  server-provided HTML.

### 3. Tests

- Vitest + `@testing-library/react` + `jsdom` + MSW.
- Cover: login success/error, form generation from schema (scalar/enum/
  fallback JSON), submit double-click idempotency key reuse, job polling and
  cancel, asset filters and tag edit, operator vs agent affordances (delete
  hidden for agents), error envelope rendering, GPU unknown values, voxel
  thinning notice.
- `npm test` must run offline after install (MSW, no real network).
- Optionally add a Playwright smoke test marked as opt-in; do not make it part
  of `npm test`.

### 4. Build integration

- `npm ci && npm run build && npm test` must pass.
- `web/dist` is gitignored.
- Document in `web/README.md` how to run against the API:
  `CREATION_PROFILE=fake-api uv run uvicorn studio.app:app --port 8766` and
  `npm run dev` with a Vite proxy for `/v1` (same-origin in production).
- State clearly that the production deployment serves `web/dist` from the same
  origin as the API (Core/reverse proxy wiring is the maintainer's job).

## Commit and report

Commit on your branch: `feat(web): Creation Studio browser client`.

Report: base/HEAD SHA, changed paths, `npm ci`/`npm run build`/`npm test`
output summary, which A02/A03/A11/A13 UI conditions are covered, and any
browser behaviour that was not verified (real browsers, GLB rendering).
