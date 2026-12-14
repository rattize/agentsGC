import { Link } from "react-router-dom";
import { api } from "../api/client";
import { usePolling } from "../api/polling";
import { useApp } from "../app/AppState";
import { ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import { GpuStateBadge, MetaBadge } from "../components/StatusBadge";
import { formatDateTime, formatMib } from "../lib/format";

function formatTemperature(value: number | null): string {
  return value === null ? "unknown" : `${value} °C`;
}

function formatCount(value: number | null): string {
  return value === null ? "unknown" : value.toLocaleString("en-US");
}

export function GpuPage() {
  const { polling } = useApp();
  const gpu = usePolling((signal) => api.getGpu(signal), {
    intervalMs: polling.gpuMs,
    minBackoffMs: polling.minBackoffMs,
    maxBackoffMs: polling.maxBackoffMs,
    deps: [],
  });

  const data = gpu.data;
  const used =
    data !== null && data.total_mib !== null && data.free_mib !== null
      ? data.total_mib - data.free_mib
      : null;

  return (
    <section aria-labelledby="gpu-heading">
      <h1 id="gpu-heading">GPU</h1>
      <p className="lead">
        Physical GPU status, refreshed every {polling.gpuMs / 1000} s. Missing
        readings are reported as <strong>unknown</strong>, never as zero.
      </p>

      <div className="button-row">
        <button
          type="button"
          className="button button--secondary"
          onClick={gpu.refresh}
        >
          Refresh now
        </button>
      </div>

      <ErrorBanner error={gpu.error} title="GPU status could not be refreshed" />
      {gpu.loading && data === null ? (
        <LoadingBlock label="Loading GPU status…" />
      ) : null}

      {data !== null ? (
        <article className="card" aria-labelledby="gpu-state-heading">
          <h2 id="gpu-state-heading">State</h2>
          <p className="badge-row">
            <GpuStateBadge state={data.state} />
            {data.simulated ? <MetaBadge value="simulated" /> : null}
          </p>
          <dl className="meta-grid">
            <div>
              <dt>Observed at</dt>
              <dd>{formatDateTime(data.observed_at)}</dd>
            </div>
            <div>
              <dt>Device UUID</dt>
              <dd>
                <code>{data.device_uuid ?? "unknown"}</code>
              </dd>
            </div>
            <div>
              <dt>Total VRAM</dt>
              <dd>{formatMib(data.total_mib)}</dd>
            </div>
            <div>
              <dt>Used VRAM</dt>
              <dd>{formatMib(used)}</dd>
            </div>
            <div>
              <dt>Free VRAM</dt>
              <dd>{formatMib(data.free_mib)}</dd>
            </div>
            <div>
              <dt>Temperature</dt>
              <dd>{formatTemperature(data.temperature_c)}</dd>
            </div>
            <div>
              <dt>External compute processes</dt>
              <dd>{formatCount(data.external_compute_count)}</dd>
            </div>
            <div>
              <dt>Active job</dt>
              <dd>
                {data.active_job_id ? (
                  <Link to={`/jobs?job=${data.active_job_id}`}>
                    {data.active_job_id}
                  </Link>
                ) : (
                  "none"
                )}
              </dd>
            </div>
          </dl>
          <p>
            <strong>Reason: </strong>
            {data.reason ?? "none reported"}
          </p>
          {data.state === "BLOCKED_EXTERNAL" ? (
            <p className="notice notice--warning" role="status">
              External compute is using the GPU. Studio will wait and will not
              stop another process.
            </p>
          ) : null}
          {data.state === "BLOCKED_THERMAL" ? (
            <p className="notice notice--warning" role="status">
              The GPU is above the thermal limit. GPU jobs wait until it cools.
            </p>
          ) : null}
          {data.state === "QUARANTINED" ? (
            <p className="notice notice--warning" role="status">
              The GPU is quarantined after an unverified cleanup. GPU jobs do
              not start until an operator resolves it.
            </p>
          ) : null}
        </article>
      ) : null}
    </section>
  );
}
