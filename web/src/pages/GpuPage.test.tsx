import { screen } from "@testing-library/react";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { GpuPage } from "./GpuPage";
import { server } from "../test/server";
import { renderWithProviders } from "../test/render";
import { JOB_ID, gpu } from "../test/fixtures";

describe("GpuPage", () => {
  it("renders missing readings as unknown, never as zero", async () => {
    server.use(
      http.get("/v1/gpu", () =>
        HttpResponse.json(
          gpu({
            device_uuid: null,
            total_mib: null,
            free_mib: null,
            temperature_c: null,
            external_compute_count: null,
            observed_at: null,
            reason: null,
          }),
        ),
      ),
    );

    renderWithProviders(<GpuPage />, { route: "/gpu" });
    expect(await screen.findByText("IDLE")).toBeInTheDocument();

    expect(screen.getAllByText("unknown").length).toBeGreaterThanOrEqual(6);
    expect(screen.queryByText("0 MiB")).not.toBeInTheDocument();
    expect(screen.queryByText("0 °C")).not.toBeInTheDocument();
    expect(screen.queryByText("0")).not.toBeInTheDocument();
  });

  it("renders observed values, external compute, wait reason and the active job", async () => {
    server.use(
      http.get("/v1/gpu", () =>
        HttpResponse.json(
          gpu({
            state: "BLOCKED_EXTERNAL",
            total_mib: 24576,
            free_mib: 1024,
            temperature_c: 82,
            external_compute_count: 2,
            observed_at: "2026-01-01T12:00:00Z",
            active_job_id: JOB_ID,
            reason: "An external process is using the GPU",
          }),
        ),
      ),
    );

    renderWithProviders(<GpuPage />, { route: "/gpu" });
    expect(await screen.findByText("BLOCKED_EXTERNAL")).toBeInTheDocument();

    expect(screen.getByText("24,576 MiB")).toBeInTheDocument();
    expect(screen.getByText("23,552 MiB")).toBeInTheDocument();
    expect(screen.getByText("1,024 MiB")).toBeInTheDocument();
    expect(screen.getByText("82 °C")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: JOB_ID })).toHaveAttribute(
      "href",
      `/jobs?job=${JOB_ID}`,
    );
    expect(
      screen.getByText(/An external process is using the GPU/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Studio will wait and will not stop another process/i),
    ).toBeInTheDocument();
  });
});
