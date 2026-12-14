import { NavLink, Outlet } from "react-router-dom";
import { useApp } from "../app/AppState";
import { ErrorBanner } from "./ErrorBanner";

const NAV_ITEMS = [
  { to: "/dashboard", label: "Dashboard" },
  { to: "/generate", label: "Generate" },
  { to: "/jobs", label: "Jobs" },
  { to: "/assets", label: "Assets" },
  { to: "/models", label: "Models & Backends" },
  { to: "/gpu", label: "GPU" },
  { to: "/settings", label: "Settings" },
];

export function Layout() {
  const { session, activeProject, sessionError } = useApp();

  return (
    <div className="app-shell">
      <a className="skip-link" href="#main">
        Skip to main content
      </a>
      <header className="app-header">
        <div>
          <p className="app-title">Creation Studio</p>
          <p className="app-subtitle">
            {activeProject ? activeProject.name : "No active project"}
          </p>
        </div>
        {session ? (
          <p className="app-principal">
            Signed in as <strong>{session.principal_id}</strong> ({session.role})
          </p>
        ) : null}
      </header>
      <div className="app-body">
        <nav aria-label="Main">
          <ul className="nav-list">
            {NAV_ITEMS.map((item) => (
              <li key={item.to}>
                <NavLink
                  to={item.to}
                  className={({ isActive }) =>
                    isActive ? "nav-link nav-link--active" : "nav-link"
                  }
                >
                  {item.label}
                </NavLink>
              </li>
            ))}
          </ul>
        </nav>
        <main id="main" tabIndex={-1}>
          {sessionError ? (
            <ErrorBanner error={sessionError} title="Session error" />
          ) : null}
          <Outlet />
        </main>
      </div>
    </div>
  );
}
