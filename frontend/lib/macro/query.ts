import { ApiV1Error } from "@/lib/api-v1/errors";

export const MACRO_RESOURCES = ["sources", "indicators", "observations", "releases", "revisions"] as const;
export type MacroResource = typeof MACRO_RESOURCES[number];

export interface MacroQuery {
  source: string | null;
  indicator: string | null;
  from: string | null;
  to: string | null;
  page: number;
  limit: number;
}

const DAY = /^\d{4}-\d{2}-\d{2}$/u;
const CODE = /^[a-z][a-z0-9_]{0,47}$/u;

function invalid(message: string): never {
  throw new ApiV1Error(400, "INVALID_PARAMETER", message);
}

function calendarDate(value: string | null, label: string) {
  if (value === null) return null;
  const parsed = new Date(value);
  if (!DAY.test(value) || value.startsWith("0000") || !Number.isFinite(parsed.getTime()) ||
      parsed.toISOString().slice(0, 10) !== value) {
    invalid(`${label} must be a valid YYYY-MM-DD date.`);
  }
  return value;
}

function boundedInt(value: string | null, fallback: number, cap: number, label: string) {
  if (value === null) return fallback;
  if (!/^[1-9]\d{0,3}$/u.test(value) || Number(value) > cap) invalid(`${label} must be between 1 and ${cap}.`);
  return Number(value);
}

export function parseMacroQuery(url: string, resource: MacroResource): MacroQuery {
  if (url.length > 2_048) invalid("The query URL is too long.");
  const query = new URL(url).searchParams;
  const allowed = new Set(["source", "page", "limit"]);
  if (resource !== "sources") allowed.add("indicator");
  if (resource !== "sources" && resource !== "indicators") {
    allowed.add("from");
    allowed.add("to");
  }
  for (const [key] of query) {
    if (!allowed.has(key) || query.getAll(key).length !== 1) invalid("Unsupported or repeated query parameter.");
  }
  const source = query.get("source");
  const indicator = query.get("indicator");
  if ((source !== null && !CODE.test(source)) || (indicator !== null && !CODE.test(indicator))) {
    invalid("Invalid source or indicator code.");
  }
  const from = calendarDate(query.get("from"), "from");
  const to = calendarDate(query.get("to"), "to");
  if (from && to && from > to) invalid("from must be on or before to.");
  return {
    source, indicator, from, to,
    page: boundedInt(query.get("page"), 1, 1000, "page"),
    limit: boundedInt(query.get("limit"), 25, 100, "limit"),
  };
}
