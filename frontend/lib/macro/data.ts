import "server-only";

import type { PoolClient } from "pg";

import { macroDatabase } from "@/lib/macro/database";
import type { MacroQuery, MacroResource } from "@/lib/macro/query";

export type ApiTier = "free" | "premium";
type Channel = ApiTier | "site";

interface Source {
  source_id: string;
  name: string;
  url: string;
  data_type: string;
  history_start: string;
  available_from: string | null;
  available_through: string | null;
  update_frequency: string;
  allowed_uses: string[];
  terms_urls: string[];
  disclaimer: string;
  rights_note: string;
  free_eligible: boolean;
  premium_eligible: boolean;
  last_success_at: Date | null;
  last_attempt_at: Date | null;
  status: "available" | "paused" | "pending" | "degraded" | "stale";
}

interface Indicator {
  source_id: string;
  code: string;
  name: string;
  series_id: string;
  unit: string;
  seasonal_adjustment: "SA" | "NSA";
  methodology: string;
}

interface Summary extends Indicator {
  value: string | null;
  reference_month: string | null;
}

export interface HistoryPoint {
  reference_month: string;
  value: string | null;
  release_value: string | null;
  published_on: string | null;
  published_at: Date | null;
  release_url: string | null;
  footnotes: { text?: string }[];
}

const SOURCE_FIELDS = `s.source_id, s.name, s.url, s.data_type, s.update_frequency,
  s.history_start::text, s.allowed_uses, s.free_eligible, s.premium_eligible,
  s.terms_urls, s.disclaimer, s.rights_note, s.last_success_at, s.last_attempt_at, s.status,
  bounds.available_from, bounds.available_through`;

const SOURCE_FROM = `FROM cmr_macro.visible_sources s
  CROSS JOIN LATERAL (
    SELECT min(o.reference_month)::text AS available_from, max(o.reference_month)::text AS available_through
    FROM cmr_macro.visible_observations o WHERE o.source_id = s.source_id AND o.channel = s.channel
      AND o.value IS NOT NULL
  ) bounds`;

const INDICATOR_FIELDS = "i.source_id, i.code, i.name, i.series_id, i.unit, i.seasonal_adjustment, i.methodology";

const DATA_SQL = {
  sources: `SELECT ${SOURCE_FIELDS} ${SOURCE_FROM}
    WHERE s.channel = $1 AND ($2::text IS NULL OR s.source_id = $2)
    ORDER BY s.source_id LIMIT $3 OFFSET $4`,
  indicators: `SELECT ${INDICATOR_FIELDS} FROM cmr_macro.visible_indicators i
    WHERE i.channel = $1 AND ($2::text IS NULL OR i.source_id = $2)
      AND ($5::text IS NULL OR i.code = $5)
    ORDER BY i.source_id, i.display_order, i.code LIMIT $3 OFFSET $4`,
  observations: `SELECT o.source_id, o.indicator, o.reference_month::text, o.value::text, o.observed_at,
      NULL::timestamptz AS published_at, o.source_url, o.source_retrieved_at, o.sha256, o.baseline_sha256,
      o.footnotes, CASE WHEN i.methodology LIKE 'CMR calculation%' THEN 'cmr_calculation'
                      ELSE 'api_snapshot' END AS vintage_kind
    FROM cmr_macro.visible_observations o
    JOIN cmr_macro.visible_indicators i ON (i.source_id, i.code, i.channel) = (o.source_id, o.indicator, o.channel)
    WHERE o.channel = $1 AND ($2::text IS NULL OR o.source_id = $2) AND ($5::text IS NULL OR o.indicator = $5)
      AND ($6::date IS NULL OR o.reference_month >= $6) AND ($7::date IS NULL OR o.reference_month <= $7)
    ORDER BY o.reference_month DESC, o.indicator, o.source_id LIMIT $3 OFFSET $4`,
  releases: `SELECT source_id, indicator, reference_month::text, report_month::text, value::text, published_on::text,
      published_at, source_url, source_retrieved_at, sha256, locator, vintage_kind
    FROM cmr_macro.visible_releases
    WHERE channel = $1 AND ($2::text IS NULL OR source_id = $2) AND ($5::text IS NULL OR indicator = $5)
      AND ($6::date IS NULL OR reference_month >= $6) AND ($7::date IS NULL OR reference_month <= $7)
    ORDER BY reference_month DESC, indicator, source_id, published_on DESC, id DESC LIMIT $3 OFFSET $4`,
  revisions: `SELECT source_id, indicator, reference_month::text, value::text, previous_value::text, published_on::text,
      published_at, previous_published_on::text, observed_at, previous_observed_at, source_url,
      source_retrieved_at, sha256, previous_sha256, vintage_kind
    FROM cmr_macro.visible_revisions
    WHERE channel = $1 AND ($2::text IS NULL OR source_id = $2) AND ($5::text IS NULL OR indicator = $5)
      AND ($6::date IS NULL OR reference_month >= $6) AND ($7::date IS NULL OR reference_month <= $7)
    ORDER BY reference_month DESC, indicator, source_id, vintage_kind, published_on DESC, observed_at DESC, sha256
    LIMIT $3 OFFSET $4`,
} as const;

async function readConsistently<T>(read: (client: PoolClient) => Promise<T>): Promise<T> {
  const client = await macroDatabase().connect();
  let committed = false;
  try {
    await client.query("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY");
    const result = await read(client);
    await client.query("COMMIT");
    committed = true;
    return result;
  } finally {
    // Discard the connection on error, which also rolls back the transaction.
    client.release(!committed);
  }
}

async function getSources(client: PoolClient, channel: Channel, source: string | null) {
  const result = await client.query<Source>(
    `SELECT ${SOURCE_FIELDS} ${SOURCE_FROM}
      WHERE s.channel = $1 AND ($2::text IS NULL OR s.source_id = $2) ORDER BY s.source_id`, [channel, source],
  );
  return result.rows;
}

export function getMacroPage(resource: MacroResource, channel: ApiTier, filters: MacroQuery) {
  return readConsistently(async (client) => {
    const offset = (filters.page - 1) * filters.limit;
    const parameters = [channel, filters.source, filters.limit + 1, offset];
    if (resource !== "sources") parameters.push(filters.indicator);
    if (resource !== "sources" && resource !== "indicators") parameters.push(filters.from, filters.to);
    const { rows } = await client.query(DATA_SQL[resource], parameters);
    const data = rows.slice(0, filters.limit);
    const sourceIds = new Set(data.map((row) => row.source_id));
    const sources = resource === "sources" ? undefined :
      (await getSources(client, channel, filters.source)).filter((source) => sourceIds.has(source.source_id));
    return {
      data, sources,
      pagination: {
        page: filters.page, limit: filters.limit,
        next_page: rows.length > filters.limit && filters.page < 1000 ? filters.page + 1 : null,
      },
    };
  });
}

export function getMacroDashboard(selected: string | undefined) {
  return readConsistently(async (client) => {
    const sources = await getSources(client, "site", null);
    const { rows: summaries } = await client.query<Summary>(
      `SELECT ${INDICATOR_FIELDS}, o.reference_month::text, o.value::text
       FROM cmr_macro.visible_indicators i
       LEFT JOIN LATERAL (
         SELECT o.reference_month, o.value FROM cmr_macro.visible_observations o
         WHERE (o.channel, o.source_id, o.indicator) = (i.channel, i.source_id, i.code)
         ORDER BY o.reference_month DESC LIMIT 1
       ) o ON true
       WHERE i.channel = 'site' ORDER BY i.source_id, i.display_order, i.code`,
    );
    const selection = summaries.find((entry) => `${entry.source_id}:${entry.code}` === selected) ?? summaries[0];
    let history: HistoryPoint[] = [];
    if (selection) {
      const { rows } = await client.query<HistoryPoint>(
        `SELECT o.reference_month::text, o.value::text, o.footnotes,
           r.value::text AS release_value, r.published_on::text, r.published_at, r.source_url AS release_url
         FROM cmr_macro.visible_observations o
         LEFT JOIN cmr_macro.visible_releases r ON (r.channel, r.source_id, r.indicator, r.reference_month)
           = (o.channel, o.source_id, o.indicator, o.reference_month) AND r.vintage_kind = 'first_release'
         WHERE o.channel = 'site' AND o.source_id = $1 AND o.indicator = $2
         ORDER BY o.reference_month DESC LIMIT 600`,
        [selection.source_id, selection.code],
      );
      history = rows;
    }
    return { sources, summaries, selection, history };
  });
}
