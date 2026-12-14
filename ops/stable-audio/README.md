# Stable Audio HTTP backend (operator notes)

Creation Studio talks to Stable Audio over HTTP through
`studio/backends/stable_audio/`.  The adapter is **disabled by default** and the
standard test suite never contacts a real service: it drives the adapter through
`httpx.MockTransport` against the non-secret fixture in
[`openapi.fixture.yaml`](openapi.fixture.yaml).

Real generation is **out of scope for this implementation phase**.  A16 is a
separate operator-run hardware gate.  No model weights are downloaded here.

## Keep the existing service untouched

The existing Stable Audio service and repository must remain independently
usable.  Do not point this adapter at the shared instance, do not modify its
configuration, output directory or SQLite database, and do not reuse its token
for Studio.  Older MCP clients must not receive the Studio-dedicated token.

## What the operator must provision

A **dedicated** instance of the same implementation, with:

- a separate loopback port (the example uses `127.0.0.1:8321`);
- a separate bearer token in a file readable only by the Studio service user
  (mode `0600`), never in YAML, environment dumps or logs;
- a separate output directory and a separate SQLite database;
- the model cache mounted **read-only**;
- a dedicated systemd unit (for example
  `creation-stable-audio.service`) that Runtime may stop when a cancellation
  cannot be confirmed;
- an upstream idle timeout longer than Studio's idle timeout, so Studio's
  release policy wins;
- enough free VRAM for the measured peak plus the safety margin in
  `docs/GPU_LIFECYCLE.md`.

Record the measured peak only after the dedicated instance has been observed on
the target GPU.  The model is advertised as `ready` only when the configuration
sets `availability: ready` **and** a positive `peak_vram_mib`.  Otherwise it is
`unqualified` (or `disabled` when `enabled: false`).

## Enabling

1. Copy the `backends.stable-audio` block from
   [`studio.backend.example.yaml`](studio.backend.example.yaml) into the
   protected managed configuration.  `base_url` is required when enabled; if it
   is missing or invalid the adapter constructs no client and the model is
   reported as `unhealthy` rather than accidentally contacting another service.
2. Write the dedicated token to `token_file` with mode `0600`.
3. Set `enabled: true`.
4. Set `installation` to `installed` only after the service is installed.
5. Set `availability: ready` and `peak_vram_mib` only after the A16 measurement.
6. Restart Studio so the composition root rebuilds the adapter.  The adapter
   factory itself performs no network I/O.

## Adapter behaviour

| Studio action | Upstream calls |
|---|---|
| `describe` | none (configuration only; never starts inference) |
| `health` | `GET /health`, `GET /models` with the bearer token |
| `load` | `GET /health`, then `POST /models/load` |
| `run` | exactly one `POST /audio/generate`, then `GET /jobs/{id}` polling |
| collect | `GET /artifacts/{id}/metadata`, then `GET /artifacts/{id}?format=wav` (and `ogg` when requested) |
| `cancel` | `POST /jobs/{id}/cancel`, then `GET /jobs/{id}` confirmation |
| `unload` | `POST /models/unload` (409 is non-fatal) |

Hardening rules implemented by the adapter:

- fixed base URL, redirects disabled, connect timeout 2 s, read timeout 5 s
  (configurable), and the whole run bounded by `plan.timeout_seconds`;
- the request body is JSON with an explicit `Content-Length` and a 16 KiB cap;
- a lost `POST /audio/generate` response maps to `UPSTREAM_UNKNOWN` and is
  **never retried**;
- `409`/`429` map to `UPSTREAM_ERROR`/`MODEL_UNAVAILABLE`;
- upstream `interrupted` is surfaced as a failed job with `code=interrupted`;
- artifact downloads use only the fixed path and `format` query parameter;
  metadata `path`/`download_url` are ignored;
- WAV and OGG headers, sizes and digests are validated before anything is
  written below `plan.staging`;
- cancellation that cannot be confirmed raises `CLEANUP_UNVERIFIED` so Runtime
  can stop the dedicated unit and quarantine if recovery is uncertain;
- the token, prompt text, upstream bodies and host paths never appear in logs
  or public error messages.

## Local fixture tests

```sh
uv sync --locked --extra test
uv run pytest tests/backends -q
```

The tests use `httpx.MockTransport`, temporary token files and temporary
staging directories.  No sockets, CUDA, model weights or external network are
used.  The fixture documents the endpoint shapes the adapter is allowed to
call; changing the adapter's upstream assumptions requires updating both the
fixture and the tests.
