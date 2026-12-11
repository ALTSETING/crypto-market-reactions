import { MACRO_RESOURCES, type MacroResource } from "@/lib/macro/query";

const string = { type: "string" };
const code = { ...string, pattern: "^[a-z][a-z0-9_]{0,47}$" };
const date = { type: ["string", "null"], format: "date" };
const timestamp = { type: ["string", "null"], format: "date-time" };
const number = { type: ["string", "null"], description: "Decimal as a string or null when unavailable." };
const sha = { ...string, pattern: "^[a-f0-9]{64}$" };
const uri = { type: "string", format: "uri" };
const common = {
  source_id: code, indicator: code, reference_month: { type: "string", format: "date" }, value: number,
  source_url: uri, source_retrieved_at: timestamp, sha256: sha,
};
const schemas = {
  sources: {
    source_id: code, name: string, url: uri, data_type: string, update_frequency: string, history_start: date,
    available_from: date, available_through: date, allowed_uses: { type: "array", items: string },
    free_eligible: { type: "boolean" }, premium_eligible: { type: "boolean" },
    terms_urls: { type: "array", items: uri }, rights_note: string, disclaimer: string,
    status: { type: "string", enum: ["available", "stale", "degraded", "pending", "paused"] },
    last_success_at: timestamp, last_attempt_at: timestamp,
  },
  indicators: {
    source_id: code, code, name: string, series_id: string, unit: string,
    seasonal_adjustment: { type: "string", enum: ["SA", "NSA"] }, methodology: string,
  },
  observations: {
    ...common, observed_at: timestamp, published_at: timestamp,
    vintage_kind: { type: "string", enum: ["cmr_calculation", "api_snapshot", "first_release", "official_vintage"] },
    baseline_sha256: { anyOf: [sha, { type: "null" }] }, footnotes: { type: "array", items: { type: "object" } },
  },
  releases: {
    ...common, report_month: date, published_on: date, published_at: timestamp, locator: string,
    vintage_kind: { type: "string", enum: ["first_release", "official_vintage"] },
  },
  revisions: {
    ...common, previous_value: number, previous_sha256: sha, published_on: date, published_at: timestamp,
    previous_published_on: date, observed_at: timestamp, previous_observed_at: timestamp,
    vintage_kind: { type: "string", enum: ["official_release", "observed_snapshot", "cmr_annual_calculation"] },
    edition_year: { type: ["integer", "null"], description: "Last reference year of a BLS CPI seasonal workbook." },
    previous_edition_year: { type: ["integer", "null"] },
  },
};

const summaries: Record<MacroResource, string> = {
  sources: "Source rights, eligibility, provenance terms, freshness and available history",
  indicators: "Indicators, BLS series IDs, units, seasonal adjustment and methodology",
  observations: "Current-vintage statistics or the latest verified official edition at a Point-in-Time cutoff",
  releases: "Values printed in archived official releases and confirmed publication dates",
  revisions: "Changes across archived official releases or CMR snapshots",
};

function row(resource: MacroResource) {
  return { type: "object", properties: schemas[resource], required: Object.keys(schemas[resource]) };
}

function operation(resource: MacroResource) {
  const parameters: { name: string; in: "query"; schema: Record<string, unknown>; description?: string }[] = [
    { name: "source", in: "query", schema: code },
    { name: "page", in: "query", schema: { type: "integer", minimum: 1, maximum: 1000, default: 1 } },
    { name: "limit", in: "query", schema: { type: "integer", minimum: 1, maximum: 100, default: 25 } },
  ];
  if (resource !== "sources") parameters.push({ name: "indicator", in: "query", schema: code });
  if (resource !== "sources" && resource !== "indicators") {
    for (const param of ["from", "to"]) {
      parameters.push({ name: param, in: "query", schema: { ...string, format: "date" } });
    }
  }
  if (resource === "observations") parameters.push({
    name: "as_of", in: "query", schema: { ...string, format: "date-time" },
    description: "UTC cutoff with an explicit offset. Only values from official bulletins with confirmed publication times are eligible.",
  });
  const properties = {
    data: { type: "array", items: row(resource) },
    tier: { type: "string", enum: ["free", "premium"] },
    pagination: {
      type: "object", required: ["page", "limit", "next_page"],
      properties: { page: { type: "integer" }, limit: { type: "integer" }, next_page: { type: ["integer", "null"] } },
    },
    ...(resource === "sources" ? {} : { sources: { type: "array", items: row("sources") } }),
  };
  const quotaHeaders = Object.fromEntries(
    ["RateLimit-Limit", "RateLimit-Remaining", "RateLimit-Reset", "X-Daily-Limit", "X-Daily-Remaining", "X-Daily-Reset"]
      .map((name) => [name, { schema: { type: "integer" } }]),
  );
  return {
    get: {
      summary: summaries[resource],
      description: "The date bounds are inclusive and apply to the first day of each reference month. Dates and observed UTC timestamps are distinct.",
      parameters,
      responses: {
        "200": {
          description: "Page of authorized data", headers: quotaHeaders,
          content: { "application/json": { schema: { type: "object", properties, required: Object.keys(properties) } } },
        },
        "400": { description: "Invalid or repeated query parameter" },
        "401": { description: "Missing or invalid macro API key" },
        "429": { description: "Quota exceeded", headers: { ...quotaHeaders, "Retry-After": { schema: { type: "integer" } } } },
        "503": { description: "Macro service unavailable" },
      },
    },
  };
}

export const MACRO_OPENAPI_SCHEMA = {
  openapi: "3.1.0",
  info: {
    title: "CMR Macro Economics API", version: "1.0.0",
    description: "Read-only access with dedicated FREE and PREMIUM bearer keys. FREE quotas are 30/minute and 1,000/day. PREMIUM quotas are 120/minute and 10,000/day. Limits are shared across deployments using the same database. Cite the source, retrieval date and disclaimer listed in source metadata.",
  },
  security: [{ bearerAuth: [] }],
  components: { securitySchemes: { bearerAuth: { type: "http", scheme: "bearer" } } },
  paths: Object.fromEntries(MACRO_RESOURCES.map((resource) => [`/api/v1/macro/${resource}`, operation(resource)])),
};
