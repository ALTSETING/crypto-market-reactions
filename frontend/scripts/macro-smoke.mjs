import assert from "node:assert/strict";

const origin = process.env.SMOKE_BASE_URL ?? "http://127.0.0.1:3000";
const root = "/api/v1/macro";
const free = process.env.CMR_MACRO_FREE_API_KEY;
const premium = process.env.CMR_MACRO_PREMIUM_API_KEY;
assert(free && premium, "Macro FREE and PREMIUM keys are required for live verification.");

async function request(path, key) {
  return fetch(new URL(path, origin), {
    headers: key ? { authorization: `Bearer ${key}` } : undefined,
    signal: AbortSignal.timeout(15_000),
  });
}

async function json(path, key, status = 200) {
  const response = await request(path, key);
  assert.equal(response.status, status, path);
  return { response, body: await response.json() };
}

await json(`${root}/observations`, undefined, 401);
await json(`${root}/observations`, "invalid-key", 401);
await json(`${root}/observations?from=2025-02-29`, free, 400);
const { body: openapi } = await json(`${root}/openapi.json`);
assert.equal(openapi.openapi, "3.1.0");
assert.equal(Object.keys(openapi.paths).length, 5);

const { body: sources } = await json(`${root}/sources?source=bls`, free);
assert(sources.data.some((source) => source.source_id === "bls" && source.terms_urls.length > 0));
const { body: indicators } = await json(`${root}/indicators?source=bls`, premium);
assert.equal(indicators.tier, "premium");
assert.equal(indicators.data.length, 9);

const filters = "indicator=cpi_mom&from=2017-01-01&to=2017-12-01&limit=2";
const { response, body: observations } = await json(`${root}/observations?${filters}`, free);
assert.equal(response.headers.get("ratelimit-limit"), "30");
assert.match(response.headers.get("cache-control"), /no-store/u);
assert.equal(observations.data.length, 2);
assert.equal(observations.data[0].reference_month, "2017-12-01");
assert.equal(observations.data[0].published_at, null);
assert.equal(observations.data[0].vintage_kind, "cmr_calculation");
assert.equal(observations.pagination.next_page, 2);
assert.match(observations.data[0].sha256, /^[0-9a-f]{64}$/u);
assert(observations.sources[0].disclaimer.includes("BLS.gov"));

const { body: second } = await json(`${root}/observations?${filters}&page=2`, free);
assert.equal(second.data[0].reference_month, "2017-10-01");

const { body: releases } = await json(`${root}/releases?source=bls&limit=50`, free);
assert(releases.data.some((entry) => entry.vintage_kind === "first_release" && entry.published_at));
const { body: revisions } = await json(`${root}/revisions?source=bls`, premium);
assert(revisions.data.some((entry) => entry.vintage_kind === "official_release" && entry.previous_value !== entry.value));
const site = await request("/macro");
assert.equal(site.status, 200);
const html = await site.text();
assert.match(html, /Macro Economics/u);
assert.match(html, /US inflation, employment, earnings and job openings/u);
assert.match(html, /JOLTS Job Openings/u);
assert.match(html, /<canvas/u);
console.log("Live macro smoke passed for BLS database, website, OpenAPI, filters, pagination, access tiers and official revisions.");
