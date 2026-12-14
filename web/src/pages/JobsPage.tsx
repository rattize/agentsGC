import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import type { Job, JobState, Progress } from "../api/types";
import { isActiveJob, isTerminalJob } from "../api/types";
import { usePolling } from "../api/polling";
import { useApp } from "../app/AppState";
import { EmptyState, ErrorBanner, LoadingBlock } from "../components/ErrorBanner";
import { JobStateBadge, MetaBadge } from "../components/StatusBadge";
import { formatDateTime, waitReasonLabel } from "../lib/format";

function JobProgress({
  progress,
  state,
}: {
  progress: Progress;
  state: JobState;
}) {
  // LOADING has no measurable percentage even if an adapter reports one; it is
  // always shown as an indeterminate bar (UI_SPEC: unknown progress).
  const percent = progress.percent;
  if (state === "LOADING" || percent === null) {
    const valueText =
      state === "LOADING"
        ? "Loading; percentage unknown"
        : "In progress; percentage unknown";
    return (
      <div
        className="progress progress--indeterminate"
        role="progressbar"
        aria-label={`${progress.stage} progress`}
        aria-valuetext={valueText}
      >
        <div className="progress__bar" />
      </div>
    );
  }
  const rounded = Math.round(percent);
  return (
    <div
      className="progress"
      role="progressbar"
      aria-label={`${progress.stage} progress`}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={rounded}
      aria-valuetext={`${rounded}%`}
    >
      <div className="progress__bar" style={{ width: `${rounded}%` }} />
    </div>
  );
}

function JobCard({
  job,
  highlighted,
  canCancel,
  cancelling,
  onCancel,
}: {
  job: Job;
  highlighted: boolean;
  canCancel: boolean;
  cancelling: boolean;
  onCancel: (jobId: string) => void;
}) {
  return (
    <li
      className={highlighted ? "job-card job-card--highlighted" : "job-card"}
      aria-current={highlighted ? "true" : undefined}
    >
      <div className="job-card__header">
        <JobStateBadge state={job.state} />
        <span className="job-card__model">
          {job.model.id}@{job.model.version}
        </span>
        <MetaBadge value={job.modality} />
        <MetaBadge value={job.priority} />
        {job.mock ? <MetaBadge value="mock" /> : null}
        {highlighted ? <span className="meta">(linked job)</span> : null}
      </div>

      <dl className="meta-grid">
        <div>
          <dt>Created</dt>
          <dd>{formatDateTime(job.created_at)}</dd>
        </div>
        <div>
          <dt>Updated</dt>
          <dd>{formatDateTime(job.updated_at)}</dd>
        </div>
        <div>
          <dt>Revision</dt>
          <dd>{job.revision}</dd>
        </div>
        <div>
          <dt>Principal</dt>
          <dd>{job.principal_id}</dd>
        </div>
      </dl>

      <p className="progress-label">
        {job.progress.stage}
        {job.state === "LOADING" || job.progress.percent === null
          ? " · percentage unknown"
          : ""}
      </p>
      <JobProgress progress={job.progress} state={job.state} />
      {job.state === "LOADING" ? (
        <p className="meta" role="status">
          The model is loading into memory; no percentage is reported yet.
        </p>
      ) : null}

      {job.wait_reason !== null ? (
        <p className="notice notice--warning" role="status">
          Waiting: {waitReasonLabel(job.wait_reason)}
        </p>
      ) : null}

      {job.error !== null ? (
        <div className="job-card__error" role="alert">
          <p>
            <code>{job.error.code}</code>
          </p>
          <p>{job.error.message}</p>
        </div>
      ) : null}

      {job.artifact_ids.length > 0 ? (
        <div>
          <p className="field__label">Produced assets</p>
          <ul className="inline-list">
            {job.artifact_ids.map((assetId) => (
              <li key={assetId}>
                <Link to={`/assets?asset=${assetId}`}>Open asset {assetId.slice(0, 8)}…</Link>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <div className="button-row">
        {isActiveJob(job.state) && canCancel ? (
          <button
            type="button"
            className="button button--secondary"
            onClick={() => onCancel(job.id)}
            disabled={cancelling}
          >
            {cancelling ? "Cancelling…" : "Cancel job"}
          </button>
        ) : null}
        {isTerminalJob(job.state) ? (
          <span className="meta">This job is finished.</span>
        ) : null}
      </div>
    </li>
  );
}

export function JobsPage() {
  const { activeProject, polling, hasScope, session, isOperator } = useApp();
  const [searchParams] = useSearchParams();
  const highlighted = searchParams.get("job");
  const projectId = activeProject?.id ?? null;
  const [hasActive, setHasActive] = useState(true);
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [actionError, setActionError] = useState<unknown>(null);

  const jobs = usePolling(
    (signal) =>
      projectId === null
        ? Promise.resolve(null)
        : api.listJobs(projectId, { limit: 50, signal }),
    {
      intervalMs: polling.jobsMs,
      minBackoffMs: polling.minBackoffMs,
      maxBackoffMs: polling.maxBackoffMs,
      enabled: projectId !== null && hasActive,
      deps: [projectId],
    },
  );

  useEffect(() => {
    if (jobs.data === null) return;
    setHasActive(jobs.data.items.some((job) => isActiveJob(job.state)));
  }, [jobs.data]);

  useEffect(() => {
    setHasActive(true);
  }, [projectId]);

  const onCancel = async (jobId: string) => {
    setCancelling(jobId);
    setActionError(null);
    try {
      await api.cancelJob(jobId);
      setHasActive(true);
      jobs.refresh();
    } catch (caught) {
      setActionError(caught);
    } finally {
      setCancelling(null);
    }
  };

  const onRefresh = () => {
    setHasActive(true);
    jobs.refresh();
  };

  if (projectId === null) {
    return (
      <section aria-labelledby="jobs-heading">
        <h1 id="jobs-heading">Jobs</h1>
        <p>
          Choose an active project in <Link to="/settings">Settings</Link>.
        </p>
      </section>
    );
  }

  const items = jobs.data?.items ?? [];

  return (
    <section aria-labelledby="jobs-heading">
      <h1 id="jobs-heading">Jobs</h1>
      <p className="lead">
        Showing the most recent {items.length} job{items.length === 1 ? "" : "s"}{" "}
        in <strong>{activeProject?.name}</strong>. Active jobs refresh every{" "}
        {polling.jobsMs / 1000} s; terminal jobs stop polling.
      </p>

      <div className="button-row">
        <button type="button" className="button button--secondary" onClick={onRefresh}>
          Refresh
        </button>
      </div>

      <ErrorBanner error={jobs.error} title="Jobs could not be refreshed" />
      <ErrorBanner error={actionError} title="Cancel failed" />

      {jobs.loading && jobs.data === null ? (
        <LoadingBlock label="Loading jobs…" />
      ) : null}
      {jobs.data !== null && items.length === 0 ? (
        <EmptyState>
          No jobs in this project yet. <Link to="/generate">Create one</Link>.
        </EmptyState>
      ) : null}

      {items.length > 0 ? (
        <ul className="job-list">
          {items.map((job) => (
            <JobCard
              key={job.id}
              job={job}
              highlighted={job.id === highlighted}
              canCancel={
                hasScope("generate") &&
                (isOperator || job.principal_id === session?.principal_id)
              }
              cancelling={cancelling === job.id}
              onCancel={onCancel}
            />
          ))}
        </ul>
      ) : null}
    </section>
  );
}
