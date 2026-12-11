import { afterEach, describe, expect, it, vi } from "vitest";

import { macroAuthentication } from "@/lib/macro/api";
import { MACRO_OPENAPI_SCHEMA } from "@/lib/macro/openapi";
import { parseMacroQuery } from "@/lib/macro/query";

afterEach(() => vi.unstubAllEnvs());

const free = "test-free-key-with-enough-characters";
const premium = "test-premium-key-with-enough-characters";
const url = "https://example.test/api/v1/macro/observations";

describe("macro API contract", () => {
  it("authenticates independent free and premium keys", () => {
    vi.stubEnv("CMR_MACRO_FREE_API_KEY", free);
    vi.stubEnv("CMR_MACRO_PREMIUM_API_KEY", premium);
    const request = (key: string) => new Request(url, { headers: { authorization: `Bearer ${key}` } });
    const freeConsumer = macroAuthentication(request(free));
    const premiumConsumer = macroAuthentication(request(premium));
    expect(freeConsumer.tier).toBe("free");
    expect(premiumConsumer.tier).toBe("premium");
    expect(freeConsumer.fingerprint).toMatch(/^[a-f0-9]{64}$/u);
    expect(freeConsumer.fingerprint).not.toBe(premiumConsumer.fingerprint);
    expect(() => macroAuthentication(request("wrong"))).toThrow(/valid Bearer/u);
    expect(() => macroAuthentication(new Request(url))).toThrow(/valid Bearer/u);
  });

  it("fails closed when the same key is assigned to both tiers", () => {
    vi.stubEnv("CMR_MACRO_FREE_API_KEY", free);
    vi.stubEnv("CMR_MACRO_PREMIUM_API_KEY", free);
    const request = new Request(url, { headers: { authorization: `Bearer ${free}` } });
    expect(() => macroAuthentication(request)).toThrow(/temporarily unavailable/u);
  });

  it("returns bounded filters and rejects invalid dates or duplicate parameters", () => {
    expect(parseMacroQuery(`${url}?from=2024-02-29&indicator=cpi_mom&limit=2&page=3`, "observations"))
      .toEqual({ source: null, indicator: "cpi_mom", from: "2024-02-29", to: null, asOf: null, limit: 2, page: 3 });
    for (const search of [
      "from=2025-02-29", "from=2025-04-31", "from=2025-11-01&to=2025-01-01",
      "page=1001", "limit=101", "limit=1&limit=2", "unknown=1", "indicator=invalid-code!",
    ]) {
      expect(() => parseMacroQuery(`${url}?${search}`, "observations")).toThrow();
    }
    expect(() => parseMacroQuery(`${url}?from=2024-02-29`, "sources")).toThrow();
    expect(parseMacroQuery(`${url}?as_of=2026-03-10T14:30:00%2B01:00`, "observations").asOf)
      .toBe("2026-03-10T14:30:00+01:00");
    expect(() => parseMacroQuery(`${url}?as_of=2026-03-10T14:30:00`, "observations")).toThrow();
    expect(() => parseMacroQuery(`${url}?as_of=2026-02-29T14:30:00Z`, "observations")).toThrow();
  });

  it("documents all five protected endpoints separately from the legacy API", () => {
    expect(MACRO_OPENAPI_SCHEMA.openapi).toBe("3.1.0");
    expect(MACRO_OPENAPI_SCHEMA.security).toEqual([{ bearerAuth: [] }]);
    expect(Object.keys(MACRO_OPENAPI_SCHEMA.paths)).toHaveLength(5);
    expect(MACRO_OPENAPI_SCHEMA.paths).toHaveProperty(["/api/v1/macro/releases", "get", "responses", "429"]);
  });
});
