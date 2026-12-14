import { useState } from "react";
import { useApp } from "../app/AppState";
import { ErrorBanner } from "../components/ErrorBanner";
import { StatusBadge } from "../components/StatusBadge";

export function SettingsPage() {
  const {
    session,
    projects,
    activeProject,
    setActiveProjectId,
    polling,
    setPolling,
    logout,
  } = useApp();
  const [signingOut, setSigningOut] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const onLogout = async () => {
    setSigningOut(true);
    setError(null);
    try {
      await logout();
    } catch (caught) {
      setError(caught);
    } finally {
      setSigningOut(false);
    }
  };

  const numberSetting = (
    label: string,
    value: number,
    min: number,
    max: number,
    onChange: (next: number) => void,
  ) => (
    <div className="field">
      <label htmlFor={`setting-${label}`}>{label}</label>
      <input
        id={`setting-${label}`}
        type="number"
        min={min}
        max={max}
        step={100}
        value={value}
        onChange={(event) => {
          const parsed = Number(event.target.value);
          if (Number.isFinite(parsed)) {
            onChange(Math.min(max, Math.max(min, parsed)));
          }
        }}
      />
    </div>
  );

  return (
    <section aria-labelledby="settings-heading">
      <h1 id="settings-heading">Settings</h1>

      <section aria-labelledby="project-heading" className="panel">
        <h2 id="project-heading">Active project</h2>
        {projects.length === 0 ? (
          <p>No projects are available to this principal.</p>
        ) : (
          <div className="field">
            <label htmlFor="active-project">Project</label>
            <select
              id="active-project"
              value={activeProject?.id ?? ""}
              onChange={(event) => setActiveProjectId(event.target.value)}
            >
              {projects.map((project) => (
                <option key={project.id} value={project.id}>
                  {project.name} ({project.id})
                </option>
              ))}
            </select>
            <p className="field__help">
              Every job and asset view is scoped to this project. Project
              creation and membership are managed in the server configuration.
            </p>
          </div>
        )}
      </section>

      <section aria-labelledby="polling-heading" className="panel">
        <h2 id="polling-heading">Polling preferences</h2>
        <p>
          These values live in memory for this tab only. Polling pauses while
          the tab is hidden and backs off between 2 s and 15 s after a failure.
        </p>
        <div className="form-row">
          {numberSetting("Job polling (ms)", polling.jobsMs, 250, 60000, (next) =>
            setPolling({ jobsMs: next }),
          )}
          {numberSetting("GPU polling (ms)", polling.gpuMs, 250, 60000, (next) =>
            setPolling({ gpuMs: next }),
          )}
          {numberSetting(
            "Minimum backoff (ms)",
            polling.minBackoffMs,
            500,
            60000,
            (next) =>
              setPolling({
                minBackoffMs: next,
                maxBackoffMs: Math.max(polling.maxBackoffMs, next),
              }),
          )}
          {numberSetting(
            "Maximum backoff (ms)",
            polling.maxBackoffMs,
            500,
            60000,
            (next) =>
              setPolling({
                maxBackoffMs: Math.max(next, polling.minBackoffMs),
              }),
          )}
        </div>
      </section>

      <section aria-labelledby="session-heading" className="panel">
        <h2 id="session-heading">Session</h2>
        {session ? (
          <>
            <p>
              Signed in as <strong>{session.principal_id}</strong>.
            </p>
            <p className="badge-row">
              <StatusBadge label={session.role} tone="neutral" />
              {session.scopes.map((scope) => (
                <StatusBadge key={scope} label={scope} tone="neutral" />
              ))}
            </p>
            <p className="meta">
              The session is an HttpOnly cookie scoped to /v1. The operator
              token is never persisted by this application, and no secret is
              written to localStorage or sessionStorage.
            </p>
            <ErrorBanner error={error} title="Sign-out failed" />
            <button
              type="button"
              className="button button--danger"
              onClick={onLogout}
              disabled={signingOut}
            >
              {signingOut ? "Signing out…" : "Sign out"}
            </button>
          </>
        ) : (
          <p>No session.</p>
        )}
      </section>
    </section>
  );
}
