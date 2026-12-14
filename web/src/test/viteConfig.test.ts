import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

// Reading the committed config keeps this check independent of the module
// graph (importing vite.config.ts pulls esbuild into the jsdom environment).
// Vitest runs with the web package as its working directory.
const config = readFileSync(resolve(process.cwd(), "vite.config.ts"), "utf8");

describe("development wiring", () => {
  it("proxies /v1 to the documented loopback Core port", () => {
    const proxy = config.match(/"\/v1":\s*\{([^}]*)\}/s)?.[1];
    expect(proxy).toBeDefined();
    expect(proxy).toContain('target: "http://127.0.0.1:8765"');
    // Keep the browser-visible Host so Core's Host/Origin allowlist matches
    // the dev origin exactly.
    expect(proxy).toContain("changeOrigin: false");
  });

  it("serves the development bundle on the allowed 5173 origin", () => {
    expect(config).toMatch(/port:\s*5173/);
    expect(config).toMatch(/strictPort:\s*true/);
  });
});
