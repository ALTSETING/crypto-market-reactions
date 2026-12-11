import "server-only";

import { createHash } from "node:crypto";

import { constantTimeKeyEquals } from "@/lib/api-v1/auth";
import { ApiV1Error } from "@/lib/api-v1/errors";
import { apiError, apiSuccess, CACHE_HEADERS } from "@/lib/api-v1/http";
import { apiV1RateHeaders, type ApiV1RateLimitResult } from "@/lib/api-v1/rate-limit";
import { getMacroPage, type ApiTier } from "@/lib/macro/data";
import { macroDatabase } from "@/lib/macro/database";
import { parseMacroQuery, type MacroResource } from "@/lib/macro/query";

const QUOTAS = { free: [30, 1_000], premium: [120, 10_000] } as const;
const unavailable = () => new ApiV1Error(503, "SERVICE_UNAVAILABLE", "The macro data API is temporarily unavailable.");
const unauthorized = () => new ApiV1Error(401, "UNAUTHORIZED", "A valid Bearer macro API key is required.");

export function macroAuthentication(request: Request): { tier: ApiTier; fingerprint: string } {
  const raw = request.headers.get("authorization");
  const provided = raw && raw.length <= 1_024 ? /^Bearer ([^\s]+)$/iu.exec(raw)?.[1] : undefined;
  if (!provided) throw unauthorized();
  const free = process.env.CMR_MACRO_FREE_API_KEY?.trim() ?? "";
  const premium = process.env.CMR_MACRO_PREMIUM_API_KEY?.trim() ?? "";
  if ((free.length < 32 && premium.length < 32) || (free && free === premium)) throw unavailable();
  const premiumMatch = constantTimeKeyEquals(provided, premium) && premium.length >= 32;
  const freeMatch = constantTimeKeyEquals(provided, free) && free.length >= 32;
  if (!premiumMatch && !freeMatch) throw unauthorized();
  return {
    tier: premiumMatch ? "premium" : "free",
    fingerprint: createHash("sha256").update(`cmr-macro-v1:${provided}`).digest("hex"),
  };
}

export async function macroApiResponse(request: Request, resource: MacroResource): Promise<Response> {
  let headers: Record<string, string> = {};
  try {
    const { tier, fingerprint } = macroAuthentication(request);
    const [minute, daily] = QUOTAS[tier];
    const { rows } = await macroDatabase().query<{ limits: ApiV1RateLimitResult }>(
      "SELECT cmr_macro.consume_rate_limit($1, $2, $3) AS limits", [fingerprint, minute, daily],
    );
    const rate = rows[0].limits;
    headers = apiV1RateHeaders(rate);
    if (!rate.minute.allowed || !rate.daily.allowed) {
      const reset = Math.max(rate.minute.allowed ? 0 : rate.minute.resetAt, rate.daily.allowed ? 0 : rate.daily.resetAt);
      headers["Retry-After"] = String(Math.max(1, Math.ceil((reset - Date.now()) / 1_000)));
      return apiError(new ApiV1Error(429, "RATE_LIMITED", "The macro API rate limit has been exceeded."), headers);
    }
    const { data, ...metadata } = await getMacroPage(resource, tier, parseMacroQuery(request.url, resource));
    const response = apiSuccess(data, CACHE_HEADERS.none, { tier, ...metadata });
    for (const [name, value] of Object.entries(headers)) response.headers.set(name, value);
    return response;
  } catch (error) {
    if (error instanceof ApiV1Error) {
      if (error.status === 401) headers["WWW-Authenticate"] = 'Bearer realm="CMR Macro"';
      return apiError(error, headers);
    }
    console.error("Macro API request failed", { name: error instanceof Error ? error.name : "UnknownError" });
    return apiError(unavailable(), headers);
  }
}
