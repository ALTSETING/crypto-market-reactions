BEGIN;

ALTER TABLE cmr_macro.source_documents DROP CONSTRAINT source_documents_kind_check;
ALTER TABLE cmr_macro.source_documents ADD CONSTRAINT source_documents_kind_check
    CHECK (kind IN ('api_snapshot', 'news_release', 'ces_vintage', 'release_calendar', 'cpi_seasonal'));

CREATE OR REPLACE FUNCTION cmr_macro.approved_release_url(url text)
RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT url ~ '^https://www[.](bls[.]gov/news[.]release/archives/|dol[.]gov/newsroom/economicdata/)(cpi|empsit|ppi|jolts)_[0-9]{8}[.]pdf$'
           OR url ~ '^https://www[.]bls[.]gov/news[.]release/pdf/(cpi|empsit|ppi|jolts)[.]pdf$'
           OR url = 'https://www.bls.gov/web/empsit/cesvin00.xlsx'
$$;

ALTER TABLE cmr_macro.economic_releases ADD COLUMN IF NOT EXISTS is_correction boolean NOT NULL DEFAULT false;
GRANT UPDATE (is_correction) ON cmr_macro.economic_releases TO cmr_macro_collector;

CREATE OR REPLACE VIEW cmr_macro.visible_releases AS
SELECT r.id, r.source_id, r.indicator, r.reference_month, r.report_month, r.value, r.published_on,
       r.published_at, d.url AS source_url, d.sha256, d.retrieved_at AS source_retrieved_at, r.locator,
       CASE WHEN NOT r.is_correction AND (r.reference_month = r.report_month OR r.first_publication_evidence IS NOT NULL) AND
                 row_number() OVER (
                     PARTITION BY r.source_id, r.indicator, r.reference_month, i.channel
                     ORDER BY r.published_on, r.published_at NULLS LAST, r.id
                 ) = 1
            THEN 'first_release' ELSE 'official_vintage' END AS vintage_kind,
       i.channel
FROM cmr_macro.economic_releases r
JOIN cmr_macro.visible_indicators i ON (i.source_id, i.code) = (r.source_id, r.indicator)
JOIN cmr_macro.source_documents d ON d.id = r.document_id
WHERE cmr_macro.approved_release_url(d.url)
  AND (d.kind <> 'ces_vintage' OR NOT EXISTS (
      SELECT 1 FROM cmr_macro.economic_releases p
      JOIN cmr_macro.source_documents press ON press.id = p.document_id
      WHERE (p.source_id, p.indicator, p.reference_month, p.published_on) =
            (r.source_id, r.indicator, r.reference_month, r.published_on)
        AND press.kind = 'news_release' AND cmr_macro.approved_release_url(press.url)
  ));

CREATE TABLE IF NOT EXISTS cmr_macro.live_calendar (
    uid text PRIMARY KEY,
    family text NOT NULL CHECK (family IN ('cpi', 'empsit', 'ppi', 'jolts')),
    scheduled_at timestamptz NOT NULL,
    sequence integer NOT NULL CHECK (sequence >= 0),
    active boolean NOT NULL,
    calendar_document_id bigint NOT NULL REFERENCES cmr_macro.source_documents,
    calendar_seen_at timestamptz NOT NULL,
    armed_at timestamptz,
    next_attempt_at timestamptz,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_outcome text,
    document_id bigint REFERENCES cmr_macro.source_documents,
    reference_month date CHECK (EXTRACT(DAY FROM reference_month) = 1),
    published_at timestamptz,
    received_at timestamptz,
    reported_values jsonb,
    committed_by timestamptz,
    api_observed_at timestamptz,
    timing_kind text CHECK (timing_kind IN ('live', 'catch_up')),
    CHECK (published_at IS NULL OR received_at >= published_at),
    CHECK (committed_by IS NULL OR committed_by >= received_at),
    CHECK (api_observed_at IS NULL OR api_observed_at >= committed_by)
);
CREATE INDEX IF NOT EXISTS cmr_live_calendar_due ON cmr_macro.live_calendar (scheduled_at, next_attempt_at)
    WHERE active AND api_observed_at IS NULL;

CREATE TABLE IF NOT EXISTS cmr_macro.live_provider_backoff (
    host text PRIMARY KEY CHECK (host IN ('www.bls.gov', 'www.dol.gov')),
    retry_at timestamptz NOT NULL,
    status integer NOT NULL
);

CREATE TABLE IF NOT EXISTS cmr_macro.economic_annual_vintages (
    source_id text NOT NULL,
    indicator text NOT NULL,
    reference_month date NOT NULL CHECK (EXTRACT(DAY FROM reference_month) = 1),
    edition_year smallint NOT NULL CHECK (edition_year >= EXTRACT(YEAR FROM reference_month)),
    value numeric NOT NULL,
    baseline_index numeric NOT NULL CHECK (baseline_index > 0),
    current_index numeric NOT NULL CHECK (current_index > 0),
    document_id bigint NOT NULL,
    PRIMARY KEY (source_id, indicator, reference_month, edition_year, document_id),
    FOREIGN KEY (source_id, indicator) REFERENCES cmr_macro.economic_indicators,
    FOREIGN KEY (source_id, document_id) REFERENCES cmr_macro.source_documents (source_id, id)
);

CREATE OR REPLACE VIEW cmr_macro.visible_annual_revisions AS
WITH editions AS (
    SELECT v.source_id, v.indicator, v.reference_month, v.edition_year, v.value,
           d.url AS source_url, d.sha256, d.retrieved_at AS source_retrieved_at, i.channel,
           lag(v.value) OVER vintage AS previous_value,
           lag(d.sha256) OVER vintage AS previous_sha256,
           lag(v.edition_year) OVER vintage AS previous_edition_year
    FROM cmr_macro.economic_annual_vintages v
    JOIN cmr_macro.source_documents d ON (d.source_id, d.id) = (v.source_id, v.document_id)
    JOIN cmr_macro.visible_indicators i ON (i.source_id, i.code) = (v.source_id, v.indicator)
    WHERE d.kind = 'cpi_seasonal'
      AND d.url ~ '^https://www[.]bls[.]gov/cpi/tables/seasonal-adjustment/revised-seasonally-adjusted-indexes-[0-9]{4}[.]xlsx$'
    WINDOW vintage AS (
        PARTITION BY v.source_id, v.indicator, v.reference_month, i.channel
        ORDER BY v.edition_year, d.retrieved_at, d.id
    )
)
SELECT * FROM editions WHERE previous_sha256 IS NOT NULL AND value IS DISTINCT FROM previous_value;

GRANT SELECT, INSERT, UPDATE ON cmr_macro.live_calendar, cmr_macro.live_provider_backoff TO cmr_macro_collector;
GRANT SELECT, INSERT ON cmr_macro.economic_annual_vintages TO cmr_macro_collector;
GRANT SELECT ON cmr_macro.visible_annual_revisions TO cmr_macro_reader;

COMMIT;
