import { render, type RenderResult } from "@testing-library/react";
import type { ReactElement } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { AppProvider } from "../app/AppState";
import type { PollingSettings } from "../api/polling";
import type { Project, Session } from "../api/types";
import { FAST_POLLING, demoProject, operatorSession } from "./fixtures";

export interface RenderOptions {
  session?: Session;
  projects?: Project[];
  polling?: Partial<PollingSettings>;
  route?: string;
  /** Render as an anonymous principal without calling GET /v1/session. */
  anonymous?: boolean;
  /** Exercise the provider's session bootstrap (GET /v1/session). */
  bootstrap?: boolean;
}

export function renderWithProviders(
  ui: ReactElement,
  options: RenderOptions = {},
): RenderResult {
  const {
    session = operatorSession,
    projects = [demoProject],
    polling = FAST_POLLING,
    route = "/",
    anonymous = false,
    bootstrap = false,
  } = options;

  return render(
    <MemoryRouter initialEntries={[route]}>
      <AppProvider
        {...(bootstrap
          ? {}
          : { initialSession: anonymous ? null : session })}
        initialProjects={projects}
        initialPolling={polling}
      >
        <Routes>
          <Route path="*" element={ui} />
        </Routes>
      </AppProvider>
    </MemoryRouter>,
  );
}
