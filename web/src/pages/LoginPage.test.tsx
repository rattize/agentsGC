import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { AppProvider } from "../app/AppState";
import { LoginPage } from "./LoginPage";
import { server } from "../test/server";
import {
  FAST_POLLING,
  demoProject,
  errorEnvelope,
  operatorSession,
} from "../test/fixtures";

function renderLogin() {
  return render(
    <MemoryRouter initialEntries={["/login"]}>
      <AppProvider initialProjects={[demoProject]} initialPolling={FAST_POLLING}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
          <Route path="/dashboard" element={<div>Dashboard screen</div>} />
        </Routes>
      </AppProvider>
    </MemoryRouter>,
  );
}

describe("LoginPage", () => {
  it("signs in with the operator token and redirects to the dashboard", async () => {
    let submitted: unknown = null;
    server.use(
      http.get("/v1/session", () =>
        HttpResponse.json(
          errorEnvelope("UNAUTHENTICATED", "Authentication required", "req-anon"),
          { status: 401 },
        ),
      ),
      http.post("/v1/session", async ({ request }) => {
        submitted = await request.json();
        return HttpResponse.json(operatorSession);
      }),
    );

    const user = userEvent.setup();
    renderLogin();
    const input = await screen.findByLabelText(/operator token/i);
    await user.type(input, "fixture-operator-token-0000000000000001");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByText("Dashboard screen")).toBeInTheDocument();
    expect(submitted).toEqual({
      token: "fixture-operator-token-0000000000000001",
    });
    // The token must never be persisted in browser storage.
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("announces a failed sign-in with the Error envelope", async () => {
    server.use(
      http.get("/v1/session", () =>
        HttpResponse.json(
          errorEnvelope("UNAUTHENTICATED", "Authentication required", "req-anon"),
          { status: 401 },
        ),
      ),
      http.post("/v1/session", () =>
        HttpResponse.json(
          errorEnvelope(
            "UNAUTHENTICATED",
            "Authentication required",
            "req-login-1",
          ),
          { status: 401 },
        ),
      ),
    );

    const user = userEvent.setup();
    renderLogin();
    const input = await screen.findByLabelText(/operator token/i);
    await user.type(input, "wrong-token-value");
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("UNAUTHENTICATED");
    expect(alert).toHaveTextContent("Authentication required");
    expect(alert).toHaveTextContent("req-login-1");
    expect(screen.queryByText("Dashboard screen")).not.toBeInTheDocument();
    expect(screen.getByLabelText(/operator token/i)).toBeInTheDocument();
  });

  it("rejects an empty token without a request", async () => {
    server.use(
      http.get("/v1/session", () =>
        HttpResponse.json(
          errorEnvelope("UNAUTHENTICATED", "Authentication required", "req-anon"),
          { status: 401 },
        ),
      ),
    );

    const user = userEvent.setup();
    renderLogin();
    await screen.findByLabelText(/operator token/i);
    await user.click(screen.getByRole("button", { name: /sign in/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Enter your operator token.",
    );
  });
});
