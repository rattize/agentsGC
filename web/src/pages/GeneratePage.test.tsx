import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, delay, http } from "msw";
import { describe, expect, it } from "vitest";
import { GeneratePage } from "./GeneratePage";
import { server } from "../test/server";
import { renderWithProviders } from "../test/render";
import {
  JOB_ID,
  assetPage,
  errorEnvelope,
  job,
  modelPage,
} from "../test/fixtures";

function modelHandlers() {
  server.use(
    http.get("/v1/models", () => HttpResponse.json(modelPage())),
    http.get("/v1/assets", () => HttpResponse.json(assetPage([]))),
  );
}

describe("GeneratePage", () => {
  it("submits the schema form asynchronously and returns the Job", async () => {
    modelHandlers();
    let capturedKey: string | null = null;
    let capturedBody: unknown = null;
    server.use(
      http.post("/v1/jobs", async ({ request }) => {
        capturedKey = request.headers.get("idempotency-key");
        capturedBody = await request.json();
        return HttpResponse.json(job({ state: "QUEUED" }), {
          status: 202,
          headers: { Location: `/v1/jobs/${JOB_ID}` },
        });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<GeneratePage />, { route: "/generate" });

    const prompt = await screen.findByLabelText(/prompt/i);
    await user.type(prompt, "a cat");
    await user.click(screen.getByRole("button", { name: /submit job/i }));

    expect(await screen.findByText(/Job accepted/i)).toBeInTheDocument();
    expect(capturedKey).toMatch(/^[A-Za-z0-9._-]{8,128}$/);
    expect(capturedBody).toMatchObject({
      project_id: "demo",
      model: { id: "mock-image", version: "1" },
      parameters: { prompt: "a cat", seed: 0, simulate: "ok" },
    });
  });

  it("reuses one Idempotency-Key across a double click and a retry", async () => {
    modelHandlers();
    const keys: string[] = [];
    let calls = 0;
    server.use(
      http.post("/v1/jobs", async ({ request }) => {
        calls += 1;
        keys.push(request.headers.get("idempotency-key") ?? "");
        if (calls === 1) {
          await delay(30);
          return HttpResponse.json(
            errorEnvelope(
              "INTERNAL",
              "The server could not complete the request.",
              "req-500",
            ),
            { status: 500 },
          );
        }
        return HttpResponse.json(job({ state: "QUEUED" }), { status: 202 });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<GeneratePage />, { route: "/generate" });
    await user.type(await screen.findByLabelText(/prompt/i), "a cat");
    const submit = screen.getByRole("button", { name: /submit job/i });

    await user.dblClick(submit);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("INTERNAL");
    expect(calls).toBe(1);

    await user.click(submit);
    expect(await screen.findByText(/Job accepted/i)).toBeInTheDocument();
    expect(keys).toHaveLength(2);
    expect(keys[0]).toBe(keys[1]);
    expect(keys[0]).toMatch(/^[A-Za-z0-9._-]{8,128}$/);
  });

  it("cancels an in-flight submit", async () => {
    modelHandlers();
    server.use(
      http.post("/v1/jobs", async () => {
        await delay(1000);
        return HttpResponse.json(job({ state: "QUEUED" }), { status: 202 });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<GeneratePage />, { route: "/generate" });
    await user.type(await screen.findByLabelText(/prompt/i), "a cat");
    await user.click(screen.getByRole("button", { name: /submit job/i }));

    const cancel = await screen.findByRole("button", { name: /cancel request/i });
    await user.click(cancel);
    expect(await screen.findByText(/request was cancelled/i)).toBeInTheDocument();
  });

  it("renders server 422 validation details from the Error envelope", async () => {
    modelHandlers();
    server.use(
      http.post("/v1/jobs", () =>
        HttpResponse.json(
          errorEnvelope("INVALID_INPUT", "The request is not valid", "req-422", {
            errors: [
              {
                path: "parameters/prompt",
                reason: "String should have at least 1 character",
              },
            ],
          }),
          { status: 422 },
        ),
      ),
    );

    const user = userEvent.setup();
    renderWithProviders(<GeneratePage />, { route: "/generate" });
    await user.type(await screen.findByLabelText(/prompt/i), "a cat");
    await user.click(screen.getByRole("button", { name: /submit job/i }));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("INVALID_INPUT");
    expect(alert).toHaveTextContent("parameters/prompt");
    expect(alert).toHaveTextContent("String should have at least 1 character");
    expect(alert).toHaveTextContent("req-422");
  });

  it("reopens the form with reused parameters and a fresh submission", async () => {
    modelHandlers();
    const parameters = encodeURIComponent(
      JSON.stringify({ prompt: "reused prompt", seed: 7, simulate: "failure" }),
    );
    renderWithProviders(<GeneratePage />, {
      route: `/generate?model=mock-image&version=1&parameters=${parameters}`,
    });

    expect(await screen.findByLabelText(/prompt/i)).toHaveValue("reused prompt");
    expect(screen.getByLabelText(/seed/i)).toHaveValue(7);
    expect(screen.getByLabelText(/simulation/i)).toHaveValue("failure");
    expect(screen.getByText(/Parameters were reused/i)).toBeInTheDocument();
  });

  it("shows model installation, availability, mock and resource details", async () => {
    modelHandlers();
    renderWithProviders(<GeneratePage />, { route: "/generate" });

    await screen.findByLabelText(/prompt/i);
    expect(screen.getByText("Mock Image")).toBeInTheDocument();
    expect(screen.getAllByText("installed").length).toBeGreaterThan(0);
    expect(screen.getAllByText("ready").length).toBeGreaterThan(0);
    expect(screen.getByText("Mock")).toBeInTheDocument();
    expect(screen.getByText("1,024 MiB")).toBeInTheDocument();
    expect(screen.getByText("120 s")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByLabelText(/simulation/i)).toHaveValue("ok"),
    );
  });
});
