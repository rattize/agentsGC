import { ApiError, validationIssues } from "../api/client";
import type { ReactNode } from "react";

/**
 * Renders a typed API error.  Messages come from the Error envelope and are
 * rendered as text (never as HTML).  Request ids are shown so an operator can
 * correlate a report with the server log.
 */
export function ErrorBanner({
  error,
  title,
}: {
  error: unknown;
  title?: string;
}) {
  if (error === null || error === undefined) return null;
  const apiError = error instanceof ApiError ? error : null;
  const message =
    error instanceof Error ? error.message : "The request failed.";
  const issues = validationIssues(error);
  const heading = title ?? "Error";

  return (
    <div className="error-banner" role="alert" aria-live="assertive">
      <p className="error-banner__heading">
        <span aria-hidden="true">✕ </span>
        <strong>{heading}</strong>
      </p>
      {apiError ? (
        <p className="error-banner__code">
          <code>{apiError.code}</code>
          {apiError.status > 0 ? <span> · HTTP {apiError.status}</span> : null}
        </p>
      ) : null}
      <p className="error-banner__message">{message}</p>
      {issues.length > 0 ? (
        <ul className="error-banner__issues">
          {issues.map((issue, index) => (
            <li key={`${issue.path}-${index}`}>
              {issue.path ? <code>{issue.path}</code> : "request"}: {issue.reason}
            </li>
          ))}
        </ul>
      ) : null}
      {apiError?.requestId ? (
        <p className="error-banner__request">
          Request ID: <code>{apiError.requestId}</code>
        </p>
      ) : null}
    </div>
  );
}

export function LoadingBlock({ label = "Loading…" }: { label?: string }) {
  return (
    <p className="loading" role="status">
      {label}
    </p>
  );
}

export function EmptyState({ children }: { children: ReactNode }) {
  return <p className="empty-state">{children}</p>;
}
