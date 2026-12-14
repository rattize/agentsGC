import { screen, within } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { DashboardPage } from "./DashboardPage";
import { server } from "../test/server";
import { renderWithProviders } from "../test/render";
import {
  ASSET_ID,
  asset,
  assetPage,
  gpu,
  job,
  jobPage,
} from "../test/fixtures";

describe("DashboardPage", () => {
  it("shows scoped queue counts, the GPU warning and the latest assets", async () => {
    server.use(
      http.get("/v1/jobs", () =>
        HttpResponse.json(
          jobPage([
            job({ id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1", state: "QUEUED" }),
            job({ id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2", state: "QUEUED" }),
            job({ id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3", state: "RUNNING" }),
          ]),
        ),
      ),
      http.get("/v1/assets", () => HttpResponse.json(assetPage([asset()]))),
      http.get("/v1/gpu", () =>
        HttpResponse.json(gpu({ state: "BLOCKED_EXTERNAL" })),
      ),
    );

    renderWithProviders(<DashboardPage />, { route: "/dashboard" });

    expect(await screen.findByText(/GPU is busy with external compute/i)).toBeInTheDocument();

    const queued = screen.getByText("Queued").closest("div");
    const running = screen.getByText("Running").closest("div");
    expect(queued).not.toBeNull();
    expect(running).not.toBeNull();
    expect(within(queued as HTMLElement).getByText("2")).toBeInTheDocument();
    expect(within(running as HTMLElement).getByText("1")).toBeInTheDocument();
    expect(
      screen.getByText(/Counts cover the most recent 3 jobs in Demo Project/),
    ).toBeInTheDocument();

    const assetLink = await screen.findByRole("link", { name: "image.png" });
    expect(assetLink).toHaveAttribute("href", `/assets?asset=${ASSET_ID}`);
    expect(screen.getByRole("link", { name: /open generate/i })).toHaveAttribute(
      "href",
      "/generate",
    );
  });
});
