import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { Gpu } from "../api/types";
import { isActiveJob } from "../api/types";
import { usePolling, useResource } from "../api/polling";
import { useApp } from "../app/AppState";
import { EmptyState, ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import { GpuStateBadge } from "../components/StatusBadge";
import {
  formatBytes,
  formatDateTime,
  formatMib,
  waitReasonLabel,
} from "../lib/format";

function gpuWarning(gpu: Gpu | null): string | null {
  if (gpu === null) return null;
  if (gpu.state === "OFFLINE") return "The GPU is offline; GPU jobs will wait.";
  if (gpu.state === "BLOCKED_EXTERNAL") {
    return "The GPU is busy with external compute; GPU jobs will wait.";
  }
  if (gpu.state === "BLOCKED_THERMAL") {
    return "The GPU is above the thermal limit; GPU jobs will wait.";
  }
  if (gpu.state === "QUARANTINED") {
    return "The GPU is quarantined after an unverified cleanup.";
  }
  if (gpu.state === "DRAINING") {
    return "The GPU is draining the active job before the next one starts.";
  }
  if (
    gpu.free_mib !== null &&
    gpu.total_mib !== null &&
    gpu.free_mib < 2048
  ) {
    return `Only ${formatMib(gpu.free_mib)} of ${formatMib(
      gpu.total_mib,
    )} VRAM is free.`;
  }
  return null;
}

export function DashboardPage() {
  const { activeProject, projects, projectsError, polling } = useApp();
  const projectId = activeProject?.id ?? null;

  const jobs = useResource(
    (signal) =>
      projectId === null
        ? Promise.resolve(null)
        : api.listJobs(projectId, { limit: 100, signal }),
    [projectId],
  );
  const assets = useResource(
    (signal) =>
      projectId === null
        ? Promise.resolve(null)
        : api.listAssets(projectId, { limit: 5, signal }),
    [projectId],
  );
  const gpu = usePolling((signal) => api.getGpu(signal), {
    intervalMs: polling.gpuMs,
    minBackoffMs: polling.minBackoffMs,
    maxBackoffMs: polling.maxBackoffMs,
    enabled: projectId !== null,
    deps: [projectId],
  });

  if (activeProject === null) {
    return (
      <section aria-labelledby="dashboard-heading">
        <h1 id="dashboard-heading">Dashboard</h1>
        {projectsError ? (
          <ErrorBanner error={projectsError} title="Projects could not be loaded" />
        ) : null}
        {projects.length === 0 ? (
          <EmptyState>
            No projects are available to this principal. Ask an operator to
            grant project membership.
          </EmptyState>
        ) : (
          <p>
            Choose an active project in <Link to="/settings">Settings</Link>.
          </p>
        )}
      </section>
    );
  }

  const jobItems = jobs.data?.items ?? [];
  const queued = jobItems.filter((job) => job.state === "QUEUED").length;
  const running = jobItems.filter(
    (job) => job.state !== "QUEUED" && isActiveJob(job.state),
  ).length;
  const scope = `the ${
    jobs.data?.next_cursor ? "most recent 100" : `most recent ${jobItems.length}`
  } job${jobItems.length === 1 ? "" : "s"} in ${activeProject.name}`;
  const warning = gpuWarning(gpu.data);

  return (
    <section aria-labelledby="dashboard-heading">
      <h1 id="dashboard-heading">Dashboard</h1>
      <p className="lead">
        Project: <strong>{activeProject.name}</strong>{" "}
        <code>{activeProject.id}</code>
      </p>

      {warning !== null ? (
        <div className="notice notice--warning" role="status">
          <strong>GPU warning: </strong>
          {warning}{" "}
          <Link to="/gpu">Open GPU status</Link>
        </div>
      ) : null}

      <div className="card-grid">
        <article className="card" aria-labelledby="queue-heading">
          <h2 id="queue-heading">Job queue</h2>
          <dl className="stat-list">
            <div>
              <dt>Queued</dt>
              <dd>{queued}</dd>
            </div>
            <div>
              <dt>Running</dt>
              <dd>{running}</dd>
            </div>
          </dl>
          <p className="meta">Counts cover {scope}.</p>
          <Link to="/jobs">View all jobs</Link>
        </article>

        <article className="card" aria-labelledby="gpu-summary-heading">
          <h2 id="gpu-summary-heading">GPU</h2>
          {gpu.error ? <ErrorBanner error={gpu.error} /> : null}
          {gpu.data ? (
            <>
              <p>
                <GpuStateBadge state={gpu.data.state} />
                {gpu.data.simulated ? <span className="meta"> · simulated</span> : null}
              </p>
              <p>
                Free VRAM: <strong>{formatMib(gpu.data.free_mib)}</strong>
              </p>
              <p className="meta">
                Observed {formatDateTime(gpu.data.observed_at)}
                {gpu.data.reason ? ` · ${gpu.data.reason}` : ""}
              </p>
            </>
          ) : gpu.loading ? (
            <LoadingBlock label="Loading GPU status…" />
          ) : null}
          <Link to="/gpu">Open GPU status</Link>
        </article>

        <article className="card card--action" aria-labelledby="generate-heading">
          <h2 id="generate-heading">Create something</h2>
          <p>
            Pick a model, fill the schema-driven form and submit a job. Mock
            models work without a GPU or model weights.
          </p>
          <Link className="button" to="/generate">
            Open Generate
          </Link>
        </article>
      </div>

      <section aria-labelledby="latest-assets-heading">
        <h2 id="latest-assets-heading">Latest assets</h2>
        {assets.error ? <ErrorBanner error={assets.error} /> : null}
        {assets.loading ? <LoadingBlock label="Loading assets…" /> : null}
        {assets.data && assets.data.items.length === 0 ? (
          <EmptyState>No assets in this project yet.</EmptyState>
        ) : null}
        {assets.data && assets.data.items.length > 0 ? (
          <ul className="asset-list">
            {assets.data.items.map((asset) => (
              <li key={asset.id} className="asset-list__item">
                <Link to={`/assets?asset=${asset.id}`}>{asset.filename}</Link>
                <span className="meta">
                  {asset.modality} · {asset.format} · {formatBytes(asset.bytes)} ·{" "}
                  {formatDateTime(asset.created_at)}
                  {asset.mock ? " · mock" : ""}
                  {asset.origin === "imported" ? " · imported" : ""}
                </span>
              </li>
            ))}
          </ul>
        ) : null}
        <p>
          <Link to="/assets">View all assets</Link>
        </p>
      </section>

      {jobItems.some((job) => job.wait_reason !== null) ? (
        <section aria-labelledby="waiting-heading">
          <h2 id="waiting-heading">Jobs waiting</h2>
          <ul>
            {jobItems
              .filter((job) => job.wait_reason !== null)
              .slice(0, 5)
              .map((job) => (
                <li key={job.id}>
                  {job.model.id}@{job.model.version}:{" "}
                  {waitReasonLabel(job.wait_reason)}
                </li>
              ))}
          </ul>
        </section>
      ) : null}
    </section>
  );
}
