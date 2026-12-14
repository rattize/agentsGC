import { Navigate, Route, Routes } from "react-router-dom";
import { useApp } from "./app/AppState";
import { Layout } from "./components/Layout";
import { LoadingBlock } from "./components/ErrorBanner";
import { LoginPage } from "./pages/LoginPage";
import { DashboardPage } from "./pages/DashboardPage";
import { GeneratePage } from "./pages/GeneratePage";
import { JobsPage } from "./pages/JobsPage";
import { AssetsPage } from "./pages/AssetsPage";
import { ModelsPage } from "./pages/ModelsPage";
import { GpuPage } from "./pages/GpuPage";
import { SettingsPage } from "./pages/SettingsPage";

function ProtectedLayout() {
  const { status } = useApp();
  if (status === "loading") {
    return (
      <div className="centered">
        <LoadingBlock label="Restoring session…" />
      </div>
    );
  }
  if (status === "anonymous") {
    return <Navigate to="/login" replace />;
  }
  return <Layout />;
}

function NotFoundPage() {
  return (
    <section aria-labelledby="notfound-heading">
      <h1 id="notfound-heading">Page not found</h1>
      <p>The requested screen does not exist.</p>
      <p>
        <a href="/dashboard">Go to the dashboard</a>
      </p>
    </section>
  );
}

export function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route element={<ProtectedLayout />}>
        <Route index element={<Navigate to="/dashboard" replace />} />
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/generate" element={<GeneratePage />} />
        <Route path="/jobs" element={<JobsPage />} />
        <Route path="/assets" element={<AssetsPage />} />
        <Route path="/models" element={<ModelsPage />} />
        <Route path="/gpu" element={<GpuPage />} />
        <Route path="/settings" element={<SettingsPage />} />
      </Route>
      <Route path="*" element={<NotFoundPage />} />
    </Routes>
  );
}
