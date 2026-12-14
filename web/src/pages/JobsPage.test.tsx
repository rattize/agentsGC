import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { JobsPage } from "./JobsPage";
import { server } from "../test/server";
import { renderWithProviders } from "../test/render";
import { ASSET_ID, agentSession, job, jobPage } from "../test/fixtures";
import type { JobState } from "../api/types";

describe("JobsPage", () => {
  it("polls active jobs and shows the terminal state and produced assets", async () => {
    let calls = 0;
    server.use(
      http.get("/v1/jobs", () => {
        calls += 1;
        const succeeded = calls > 1;
        return HttpResponse.json(
          jobPage([
            job(
              succeeded
                ? {
                    state: "SUCCEEDED",
                    artifact_ids: [ASSET_ID],
                    progress: { stage: "DONE", percent: 100 },
                  }
                : {},
            ),
          ]),
        );
      }),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });

    expect(await screen.findByText("RUNNING")).toBeInTheDocument();
    const progress = screen.getByRole("progressbar");
    expect(progress).toHaveAttribute(
      "aria-valuetext",
      "In progress; percentage unknown",
    );
    expect(progress).not.toHaveAttribute("aria-valuenow");

    expect(await screen.findByText("SUCCEEDED")).toBeInTheDocument();
    expect(screen.getByRole("progressbar")).toHaveAttribute(
      "aria-valuenow",
      "100",
    );
    expect(await screen.findByText(/Open asset/)).toBeInTheDocument();
  });

  it("cancels an active job and reflects the returned state", async () => {
    let state: JobState = "RUNNING";
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(jobPage([job({ state })])),
      ),
      http.post("/v1/jobs/:jobId/cancel", () => {
        state = "CANCELLED";
        return HttpResponse.json(
          job({ state: "CANCELLED", progress: { stage: "CANCELLED", percent: null } }),
        );
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<JobsPage />, { route: "/jobs" });
    await screen.findByText("RUNNING");

    await user.click(screen.getByRole("button", { name: /cancel job/i }));
    expect(await screen.findByText("CANCELLED")).toBeInTheDocument();
  });

  it("shows the failure code and message without colour alone", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              state: "FAILED",
              progress: { stage: "FAILED", percent: null },
              error: {
                code: "GPU_OOM",
                message: "The GPU ran out of memory",
              },
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });
    expect(await screen.findByText("FAILED")).toBeInTheDocument();
    expect(screen.getByText("GPU_OOM")).toBeInTheDocument();
    expect(screen.getByText("The GPU ran out of memory")).toBeInTheDocument();
  });

  it("shows the wait reason", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              state: "QUEUED",
              wait_reason: "gpu_external",
              progress: { stage: "QUEUED", percent: null },
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });
    expect(
      await screen.findByText(/GPU busy with external compute/),
    ).toBeInTheDocument();
  });

  it("lets an agent cancel only its own jobs", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1",
              principal_id: "operator",
            }),
            job({
              id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2",
              principal_id: "bot",
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, {
      route: "/jobs",
      session: agentSession,
    });
    await screen.findAllByText("RUNNING");
    expect(
      screen.getAllByRole("button", { name: /cancel job/i }),
    ).toHaveLength(1);
  });

  it("shows LOADING as a distinct state with indeterminate progress", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              state: "LOADING",
              // Even a reported percentage is not shown while loading.
              progress: { stage: "loading", percent: 40 },
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });

    expect(await screen.findByText("LOADING")).toBeInTheDocument();
    const progress = screen.getByRole("progressbar");
    expect(progress).toHaveClass("progress--indeterminate");
    expect(progress).not.toHaveAttribute("aria-valuenow");
    expect(progress).toHaveAttribute(
      "aria-valuetext",
      "Loading; percentage unknown",
    );
    expect(
      screen.getByText(/model is loading into memory/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /cancel job/i }),
    ).toBeEnabled();
  });

  it.each<JobState>([
    "PREPARING",
    "LOADING",
    "RUNNING",
    "POST_PROCESSING",
    "CANCELLING",
  ])("offers cancel while the job is %s", async (state) => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              state,
              progress: { stage: "working", percent: null },
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });

    expect(await screen.findByText(state)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /cancel job/i }),
    ).toBeEnabled();
  });

  it.each<JobState>([
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    "INTERRUPTED",
  ])("does not offer cancel for the terminal state %s", async (state) => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({
              state,
              progress: { stage: "done", percent: 100 },
            }),
          ]),
        ),
      ),
    );

    renderWithProviders(<JobsPage />, { route: "/jobs" });

    expect(await screen.findByText(state)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /cancel job/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByText(/job is finished/i)).toBeInTheDocument();
  });
});
