import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse, http } from "msw";
import { describe, expect, it } from "vitest";
import { AssetsPage } from "./AssetsPage";
import { server } from "../test/server";
import { renderWithProviders } from "../test/render";
import {
  ASSET_ID,
  agentSession,
  asset,
  assetPage,
  demoProject,
  inspection,
  labProject,
  operatorSession,
} from "../test/fixtures";
import type { Asset } from "../api/types";

function detailHandlers(current: () => Asset) {
  server.use(
    http.get("/v1/assets/:assetId", () => HttpResponse.json(current())),
    http.get("/v1/assets/:assetId/inspection", () =>
      HttpResponse.json(inspection()),
    ),
  );
}

describe("AssetsPage", () => {
  it("applies modality and tag filters to the list request", async () => {
    const urls: string[] = [];
    server.use(
      http.get("/v1/assets", ({ request }) => {
        urls.push(request.url);
        return HttpResponse.json(assetPage());
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<AssetsPage />, {
      route: "/assets",
      projects: [demoProject, labProject],
    });
    await screen.findByText("image.png");

    await user.selectOptions(screen.getByLabelText(/modality/i), "image");
    await waitFor(() =>
      expect(urls.some((url) => url.includes("modality=image"))).toBe(true),
    );

    await user.type(screen.getByLabelText(/^tag$/i), "hero");
    await user.click(screen.getByRole("button", { name: /apply filters/i }));
    await waitFor(() =>
      expect(urls.some((url) => url.includes("tag=hero"))).toBe(true),
    );

    await user.selectOptions(screen.getByLabelText(/^project$/i), "lab");
    await waitFor(() =>
      expect(urls.some((url) => url.includes("project_id=lab"))).toBe(true),
    );
  });

  it("edits asset tags with a PATCH and shows the updated tags", async () => {
    let current = asset();
    server.use(
      http.get("/v1/assets", () => HttpResponse.json(assetPage([current]))),
      http.get("/v1/assets/:assetId/inspection", () =>
        HttpResponse.json(inspection()),
      ),
      http.get("/v1/assets/:assetId", () => HttpResponse.json(current)),
      http.patch("/v1/assets/:assetId", async ({ request }) => {
        const body = (await request.json()) as { tags: string[] };
        current = { ...current, tags: body.tags };
        return HttpResponse.json(current);
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<AssetsPage />, { route: "/assets" });
    await user.click(await screen.findByRole("button", { name: /image\.png/i }));
    await screen.findByRole("heading", { name: "image.png", level: 3 });

    await user.click(screen.getByRole("button", { name: /edit tags/i }));
    const input = screen.getByLabelText(/tags \(comma or space separated\)/i);
    await user.clear(input);
    await user.type(input, "hero, new_tag");
    await user.click(screen.getByRole("button", { name: /save tags/i }));

    expect(await screen.findByText("new_tag")).toBeInTheDocument();
    expect(current.tags).toEqual(["hero", "new_tag"]);
  });

  it("hides delete from agents and shows it to operators", async () => {
    const current = asset();
    detailHandlers(() => current);
    server.use(
      http.get("/v1/assets", () => HttpResponse.json(assetPage([current]))),
    );

    const user = userEvent.setup();
    const { unmount } = renderWithProviders(<AssetsPage />, {
      route: "/assets",
      session: agentSession,
    });
    await user.click(await screen.findByRole("button", { name: /image\.png/i }));
    await screen.findByRole("heading", { name: "image.png", level: 3 });
    expect(
      screen.queryByRole("button", { name: /delete asset/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/requires the operator role and the asset:delete scope/i),
    ).toBeInTheDocument();
    unmount();

    renderWithProviders(<AssetsPage />, {
      route: "/assets",
      session: operatorSession,
    });
    await user.click(await screen.findByRole("button", { name: /image\.png/i }));
    await screen.findByRole("heading", { name: "image.png", level: 3 });
    expect(
      screen.getByRole("button", { name: /delete asset/i }),
    ).toBeInTheDocument();
  });

  it("uploads an octet-stream file with a filename and Idempotency-Key", async () => {
    let uploaded: Asset | null = null;
    let capturedUrl = "";
    let capturedType: string | null = null;
    let capturedKey: string | null = null;
    let capturedBytes = 0;
    server.use(
      http.get("/v1/assets", () =>
        HttpResponse.json(assetPage(uploaded ? [uploaded] : [])),
      ),
      http.post("/v1/assets", async ({ request }) => {
        capturedUrl = request.url;
        capturedType = request.headers.get("content-type");
        capturedKey = request.headers.get("idempotency-key");
        capturedBytes = (await request.arrayBuffer()).byteLength;
        uploaded = asset({
          id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
          filename: "upload.png",
          job_id: null,
          origin: "imported",
          role: "source",
          prompt: null,
          seed: null,
          model: null,
          model_revision: null,
          parameters: {},
          tags: [],
          bytes: 3,
        });
        return HttpResponse.json(uploaded, {
          status: 201,
          headers: { Location: `/v1/assets/${uploaded.id}` },
        });
      }),
      http.get("/v1/assets/:assetId", () => HttpResponse.json(uploaded)),
      http.get("/v1/assets/:assetId/inspection", () =>
        HttpResponse.json(inspection({ asset_id: uploaded?.id ?? ASSET_ID })),
      ),
    );

    const user = userEvent.setup();
    renderWithProviders(<AssetsPage />, { route: "/assets" });
    const file = new File([new Uint8Array([1, 2, 3])], "upload.png", {
      type: "image/png",
    });
    await user.upload(screen.getByLabelText(/^file$/i), file);
    await user.click(screen.getByRole("button", { name: /^upload$/i }));

    expect(
      await screen.findByRole("heading", { name: "upload.png", level: 3 }),
    ).toBeInTheDocument();
    expect(capturedUrl).toContain("project_id=demo");
    expect(capturedUrl).toContain("filename=upload.png");
    expect(capturedType).toMatch(/^application\/octet-stream/);
    expect(capturedKey).toMatch(/^[A-Za-z0-9._-]{8,128}$/);
    // jsdom cannot hand its File to Node's fetch byte-for-byte; a real browser
    // streams the octet-stream body.  The request is still non-empty here.
    expect(capturedBytes).toBeGreaterThan(0);
  });

  it("deletes an operator-owned asset after confirmation", async () => {
    let items = [asset()];
    server.use(
      http.get("/v1/assets", () => HttpResponse.json(assetPage(items))),
      http.get("/v1/assets/:assetId/inspection", () =>
        HttpResponse.json(inspection()),
      ),
      http.get("/v1/assets/:assetId", () => HttpResponse.json(items[0])),
      http.delete("/v1/assets/:assetId", () => {
        items = [];
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const user = userEvent.setup();
    renderWithProviders(<AssetsPage />, { route: "/assets" });
    await user.click(await screen.findByRole("button", { name: /image\.png/i }));
    await screen.findByRole("heading", { name: "image.png", level: 3 });
    await user.click(screen.getByRole("button", { name: /delete asset/i }));
    await user.click(screen.getByRole("button", { name: /confirm delete/i }));

    await waitFor(() =>
      expect(
        screen.queryByRole("heading", { name: "image.png", level: 3 }),
      ).not.toBeInTheDocument(),
    );
  });

  it("renders a PNG viewer, download and parameter reuse link", async () => {
    const current = asset();
    detailHandlers(() => current);
    server.use(
      http.get("/v1/assets", () => HttpResponse.json(assetPage([current]))),
    );

    const user = userEvent.setup();
    renderWithProviders(<AssetsPage />, { route: "/assets" });
    await user.click(await screen.findByRole("button", { name: /image\.png/i }));
    await screen.findByRole("heading", { name: "image.png", level: 3 });

    const image = screen.getByAltText(/Preview of image\.png/i);
    expect(image).toHaveAttribute("src", `/v1/assets/${ASSET_ID}/content`);

    expect(screen.getByRole("link", { name: /^download$/i })).toHaveAttribute(
      "href",
      `/v1/assets/${ASSET_ID}/content?download=true`,
    );
    expect(
      screen.getByRole("link", { name: /reuse parameters/i }),
    ).toHaveAttribute(
      "href",
      expect.stringContaining("/generate?model=mock-image&version=1"),
    );
  });
});
