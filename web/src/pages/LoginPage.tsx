import { useState, type FormEvent } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { useApp } from "../app/AppState";
import { ErrorBanner, LoadingBlock } from "../components/ErrorBanner";

export function LoginPage() {
  const { status, login, sessionError } = useApp();
  const navigate = useNavigate();
  const [token, setToken] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<unknown>(null);

  if (status === "authenticated") {
    return <Navigate to="/dashboard" replace />;
  }

  const onSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (token.trim() === "") {
      setError(new Error("Enter your operator token."));
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await login(token);
      setToken("");
      navigate("/dashboard", { replace: true });
    } catch (caught) {
      setError(caught);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="login-shell">
      <main className="login-card" aria-labelledby="login-heading">
        <h1 id="login-heading">Creation Studio</h1>
        <p>
          Sign in with the operator token from your client-only secrets file.
          The token is exchanged for an HttpOnly session cookie and is never
          stored in the browser.
        </p>
        {status === "loading" ? (
          <LoadingBlock label="Checking your session…" />
        ) : (
          <form onSubmit={onSubmit} noValidate>
            <div className="field">
              <label htmlFor="login-token">Operator token</label>
              <input
                id="login-token"
                type="password"
                name="token"
                value={token}
                onChange={(event) => setToken(event.target.value)}
                autoComplete="current-password"
                spellCheck={false}
                required
                aria-describedby="login-token-help"
                disabled={submitting}
              />
              <p className="field__help" id="login-token-help">
                The token stays in this form only. It is not written to local
                storage, session storage or the URL.
              </p>
            </div>
            <ErrorBanner error={error} title="Sign-in failed" />
            <ErrorBanner error={sessionError} title="Session error" />
            <button type="submit" className="button" disabled={submitting}>
              {submitting ? "Signing in…" : "Sign in"}
            </button>
          </form>
        )}
      </main>
    </div>
  );
}
