import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { App } from "./App";
import { AppProvider } from "./app/AppState";
import { server } from "./test/server";
import {
  FAST_POLLING,
  demoProject,
  errorEnvelope,
  operatorSession,
} from "./test/fixtures";

function renderApp(route: string, anonymous = false) {
  return render(
    <MemoryRouter initialEntries={[route]}>
      <AppProvider
        initialSession={anonymous ? null : operatorSession}
        initialProjects={anonymous ? [] : [demoProject]}
        initialPolling={FAST_POLLING}
      >
        <App />
      </AppProvider>
    </MemoryRouter>,
  );
}

describe("App routing", () => {
  it("redirects an anonymous visitor to the login screen", async () => {
    renderApp("/dashboard", true);
    expect(await screen.findByLabelText(/operator token/i)).toBeInTheDocument();
  });

  it("returns to sign-in when the cookie session is revoked (401)", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          errorEnvelope(
            "UNAUTHENTICATED",
            "Authentication required",
            "req-revoked",
          ),
          { status: 401 },
        ),
      ),
    );

    renderApp("/jobs");
    expect(await screen.findByLabelText(/operator token/i)).toBeInTheDocument();
  });
});
