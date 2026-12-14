import { describe, expect, it } from "vitest";
import { HttpResponse, http } from "msw";
import { server } from "../test/server";
import { ASSET_ID, errorEnvelope } from "../test/fixtures";
import { ApiError, api, contentUrl, validationIssues } from "./client";

describe("api client", () => {
  it("parses the Error envelope into a typed ApiError", async () => {
    server.use(
      http.get("/v1/gpu", () =>
        HttpResponse.json(
          errorEnvelope(
            "FORBIDDEN",
            "The requested operation is not permitted",
            "req-42",
            {
              errors: [
                { path: "parameters/prompt", reason: "required" },
              ],
            },
          ),
          { status: 403 },
        ),
      ),
    );

    const caught = await api.getGpu().catch((error: unknown) => error);
    expect(caught).toBeInstanceOf(ApiError);
    const error = caught as ApiError;
    expect(error.status).toBe(403);
    expect(error.code).toBe("FORBIDDEN");
    expect(error.message).toBe("The requested operation is not permitted");
    expect(error.requestId).toBe("req-42");
    expect(validationIssues(error)).toEqual([
      { path: "parameters/prompt", reason: "required" },
    ]);
  });

  it("never surfaces a non-JSON error body", async () => {
    server.use(
      http.get(
        "/v1/gpu",
        () =>
          new HttpResponse("<html><body>stack trace</body></html>", {
            status: 500,
            headers: { "content-type": "text/html" },
          }),
      ),
    );

    const caught = await api.getGpu().catch((error: unknown) => error);
    expect(caught).toBeInstanceOf(ApiError);
    const error = caught as ApiError;
    expect(error.code).toBe("INTERNAL");
    expect(error.message).not.toContain("stack trace");
    expect(error.message).not.toContain("<html>");
  });

  it("maps a network failure to a stable NETWORK error", async () => {
    server.use(http.get("/v1/gpu", () => HttpResponse.error()));

    const caught = await api.getGpu().catch((error: unknown) => error);
    expect(caught).toBeInstanceOf(ApiError);
    expect((caught as ApiError).code).toBe("NETWORK");
  });

  it("builds same-origin relative content URLs", () => {
    expect(contentUrl(ASSET_ID)).toBe(`/v1/assets/${ASSET_ID}/content`);
    expect(contentUrl(ASSET_ID, true)).toBe(
      `/v1/assets/${ASSET_ID}/content?download=true`,
    );
  });
});
