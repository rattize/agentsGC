// @vitest-environment jsdom
// @vitest-environment-options {"url": "http://127.0.0.1:8765/"}
import { describe, expect, it, vi } from "vitest";
import { HttpResponse, http } from "msw";
import { server } from "../test/server";
import { operatorSession, gpu } from "../test/fixtures";
import { api } from "./client";

const TOKEN = "fixture-operator-token-0000000000000001";

describe("direct same-origin serving on 8765", () => {
  it("logs in against the page origin with the same-origin cookie mode", async () => {
    server.use(
      http.post("/v1/session", () => HttpResponse.json(operatorSession)),
    );
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    await api.createSession(TOKEN);

    expect(window.location.origin).toBe("http://127.0.0.1:8765");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe("http://127.0.0.1:8765/v1/session");
    expect(init?.method).toBe("POST");
    expect(init?.credentials).toBe("same-origin");
    // The browser supplies the Origin header; the client never sets one and
    // never falls back to an Authorization header for cookie sessions.
    expect(init?.headers).not.toHaveProperty("Authorization");
    expect(init?.headers).not.toHaveProperty("Origin");
    expect(JSON.parse(String(init?.body))).toEqual({ token: TOKEN });

    // The token is never persisted in browser storage.
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  it("derives every API URL from the 8765 page origin", async () => {
    server.use(http.get("/v1/gpu", () => HttpResponse.json(gpu())));
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    await api.getGpu();

    expect(fetchSpy.mock.calls[0][0]).toBe("http://127.0.0.1:8765/v1/gpu");
  });
});
