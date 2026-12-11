import type { Metadata } from "next";
import Link from "next/link";

import { MacroChart } from "@/components/macro-chart";
import { getMacroDashboard } from "@/lib/macro/data";
import { macroDate, macroDateTime, macroMonth, macroValue } from "@/lib/macro/format";
import { siteUrl } from "@/lib/seo";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";
export const metadata: Metadata = {
  title: "Macro Economics",
  description: "Explore US inflation, employment, earnings and job openings with official Bureau of Labor Statistics data.",
  alternates: { canonical: siteUrl("/macro") },
};

const ranges = { "12m": "1 year", "5y": "5 years", all: "All history" } as const;
type Range = keyof typeof ranges;
const HISTORY_PAGE_SIZE = 12;

function macroLink(series: string, range: Range, page = 1) {
  const search = new URLSearchParams({ series, range });
  if (page > 1) search.set("page", String(page));
  return `/macro?${search.toString()}#macro-history`;
}

const panel = "rounded-2xl border border-white/10 bg-slate-900/45";
const rangeButton = "rounded-lg px-3 py-2 text-xs font-medium focus-visible:outline-2 focus-visible:outline-emerald-400";
const stateLabels = {
  available: "Collection up to date", paused: "Collection paused", pending: "Awaiting first collection",
  degraded: "Latest collection failed", stale: "Data may be stale",
};

interface Props {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}

export default async function MacroPage({ searchParams }: Props) {
  const query = await searchParams;
  const selected = typeof query.series === "string" ? query.series : undefined;
  const range = query.range === "12m" || query.range === "5y" ? query.range : "all";
  let dashboard: Awaited<ReturnType<typeof getMacroDashboard>> | undefined;
  try {
    dashboard = await getMacroDashboard(selected);
  } catch (error) {
    console.error("Macro page data unavailable", { name: error instanceof Error ? error.name : "UnknownError" });
  }
  const selection = dashboard?.selection;
  const seriesKey = selection ? `${selection.source_id}:${selection.code}` : "";
  const history = dashboard?.history ?? [];
  const limit = range === "12m" ? 12 : range === "5y" ? 60 : history.length;
  const latest = history[0] ? new Date(history[0].reference_month) : undefined;
  latest?.setUTCMonth(latest.getUTCMonth() - limit + 1);
  const threshold = latest?.toISOString().slice(0, 10) ?? "";
  const rangeHistory = history.filter((row) => row.reference_month >= threshold);
  const pages = Math.max(1, Math.ceil(rangeHistory.length / HISTORY_PAGE_SIZE));
  const page = typeof query.page === "string" && /^[1-9]\d{0,3}$/u.test(query.page) ? Math.min(Number(query.page), pages) : 1;
  const tableRows = rangeHistory.slice((page - 1) * HISTORY_PAGE_SIZE, page * HISTORY_PAGE_SIZE);

  return (
    <main className="mx-auto min-h-screen w-full max-w-6xl px-4 pb-16 pt-24 sm:px-6 sm:pt-28 lg:px-8">
      <header className="mb-8 flex flex-wrap items-end justify-between gap-4">
        <div>
          <h1 className="text-4xl font-semibold tracking-tight text-white sm:text-5xl">Macro Economics</h1>
          <p className="mt-3 text-sm text-slate-400 sm:text-base">US inflation, employment, earnings and job openings</p>
        </div>
        <Link className="text-sm font-semibold text-emerald-400 hover:underline" href="/api/v1/macro/openapi.json" prefetch={false}>API documentation</Link>
      </header>

      {!dashboard ? (
        <p role="status" className={`${panel} p-6 text-slate-300`}>Macro data is temporarily unavailable.</p>
      ) : dashboard.sources.length === 0 ? (
        <p role="status" className={`${panel} p-6 text-slate-300`}>Macro data is currently unavailable for public display.</p>
      ) : (
        <>
          <div className="mb-4 flex flex-wrap gap-3 text-xs text-slate-400" aria-label="Source status">
            {dashboard.sources.map((source) => (
              <span className="rounded-full border border-white/10 bg-slate-900/45 px-3 py-1.5" key={source.source_id}>
                <span className={source.status === "available" ? "text-emerald-400" : "text-amber-100"}>{stateLabels[source.status]}</span>
                {source.last_success_at ? ` · Updated ${macroDateTime(source.last_success_at)}` : null}
              </span>
            ))}
          </div>
          {dashboard.summaries.length === 0 ? <p className={`${panel} p-6`}>No observations have been collected yet.</p> : null}
          <section aria-label="Latest observations" className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 sm:gap-3">
            {dashboard.summaries.map((entry) => {
              const key = `${entry.source_id}:${entry.code}`;
              const active = seriesKey === key;
              const official = entry.first_release_month !== null && (
                entry.reference_month === null || entry.first_release_month > entry.reference_month ||
                (entry.first_release_month === entry.reference_month && entry.value === null)
              );
              const month = official ? entry.first_release_month : entry.reference_month;
              const value = official ? entry.first_release_value : entry.value;
              return (
                <Link
                  aria-current={active ? "true" : undefined}
                  className={`min-w-0 rounded-2xl border bg-slate-900/45 p-3 transition focus-visible:outline-2 focus-visible:outline-emerald-400 sm:p-4 ${active ? "border-emerald-500/60 bg-emerald-500/5" : "border-white/10 hover:border-white/25"}`}
                  href={macroLink(key, range)} key={key} prefetch={false}
                >
                  <span className="block break-words text-xs font-semibold text-slate-300 sm:text-sm">{entry.name}</span>
                  <span className="mt-2 block text-xl font-semibold tabular-nums text-white sm:text-2xl">{macroValue(value, entry.unit)}</span>
                  <span className="mt-1 block text-xs text-slate-400">
                    {month ? macroMonth(month) : "Awaiting data"}
                    {official ? " · Official first release" : entry.methodology.startsWith("CMR calculation") ? " · CMR calculation" : null}
                    {entry.unit === "thousand jobs" || entry.unit === "thousand positions" ? ` · ${entry.unit}` : null}
                  </span>
                </Link>
              );
            })}
          </section>

          {selection ? (
            <section id="macro-history" aria-labelledby="history-title" className={`${panel} mt-7 scroll-mt-24 p-3 sm:p-6`}>
              <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 id="history-title" className="text-2xl font-semibold tracking-tight text-white">{selection.name}</h2>
                  <p className="mt-1 text-xs text-slate-400">{selection.seasonal_adjustment === "SA" ? "Seasonally adjusted" : "Not seasonally adjusted"} · {selection.series_id}</p>
                </div>
                <nav aria-label="History range" className="flex items-center rounded-xl border border-white/10 p-0.5">
                  {(Object.entries(ranges) as [Range, string][]).map(([key, label]) => (
                    <Link aria-current={range === key ? "true" : undefined} key={key} prefetch={false}
                      className={`${rangeButton} ${range === key ? "bg-emerald-500/10 text-emerald-400" : "text-slate-400 hover:text-white"}`}
                      href={macroLink(seriesKey, key)}>{label}</Link>
                  ))}
                </nav>
              </div>
              {rangeHistory.some(({ value }) => value !== null) ? (
                <MacroChart key={`${seriesKey}:${range}`} name={selection.name} unit={selection.unit}
                  points={rangeHistory.slice().reverse().map(({ reference_month, value }) => ({ month: reference_month, value }))} />
              ) : <p className="my-8 text-sm text-slate-400">No values are available for this range.</p>}
              <p className="pb-4 text-xs leading-5 text-slate-400">{selection.methodology}</p>

              {tableRows.length > 0 ? (
                <>
                  <div className="overflow-x-auto">
                    <table className="w-full border-collapse text-left text-xs tabular-nums sm:text-sm">
                      <caption className="sr-only">{selection.name} monthly observations and first releases</caption>
                      <thead className="border-y border-white/10 text-slate-400">
                        <tr>
                          {["Month", "Current", "First release", "Published"].map((heading) => (
                            <th className="p-2 font-semibold sm:px-3" scope="col" key={heading}>{heading}</th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {tableRows.map((row) => (
                          <tr key={row.reference_month} className="border-b border-white/8">
                            <th className="p-2 font-medium whitespace-nowrap text-slate-300 sm:px-3" scope="row">{macroMonth(row.reference_month)}</th>
                            <td className="p-2 whitespace-nowrap text-white sm:px-3" title={row.footnotes.map(({ text }) => text).filter(Boolean).join(" ") || undefined}>{macroValue(row.value, selection.unit)}</td>
                            <td className="p-2 whitespace-nowrap text-slate-300 sm:px-3">{row.release_value === null ? "—" : macroValue(row.release_value, selection.unit)}</td>
                            <td className="p-2 text-slate-400 sm:px-3">
                              {row.published_on && row.release_url ? (
                                <a className="text-emerald-400 hover:underline" href={row.release_url}>
                                  {row.published_at ? macroDateTime(row.published_at) : macroDate(row.published_on)}
                                </a>
                              ) : "—"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {pages > 1 ? (
                    <nav aria-label="History pages" className="mt-4 flex flex-wrap items-center justify-between gap-3 text-xs text-slate-400">
                      <span>Page {page} of {pages}</span>
                      <div className="flex gap-2">
                        {page > 1 ? <Link className={`${rangeButton} border border-white/10`} href={macroLink(seriesKey, range, page - 1)} prefetch={false}>Previous</Link> : null}
                        {page < pages ? <Link className={`${rangeButton} border border-white/10`} href={macroLink(seriesKey, range, page + 1)} prefetch={false}>Next</Link> : null}
                      </div>
                    </nav>
                  ) : null}
                </>
              ) : null}
            </section>
          ) : null}

          <footer className="mt-8 space-y-3 text-xs leading-5 text-slate-400">
            {dashboard.sources.map((source) => (
              <div key={source.source_id}>
                <a className="font-semibold text-emerald-400 hover:underline" href={source.url}>{source.name}</a>
                {source.terms_urls[1] ? <a className="ml-3 hover:underline" href={source.terms_urls[1]}>Data terms</a> : null}
                <p>{source.disclaimer}</p>
              </div>
            ))}
          </footer>
        </>
      )}
    </main>
  );
}
