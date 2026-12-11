-- Commercial macro data. All objects and grants are scoped to this module.
BEGIN;

SELECT pg_advisory_xact_lock(90123107648);

CREATE SCHEMA IF NOT EXISTS cmr_macro;
REVOKE ALL ON SCHEMA cmr_macro FROM PUBLIC;

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cmr_macro_reader') THEN
        CREATE ROLE cmr_macro_reader NOLOGIN;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'cmr_macro_collector') THEN
        CREATE ROLE cmr_macro_collector NOLOGIN;
    END IF;
END;
$$;
GRANT USAGE ON SCHEMA cmr_macro TO cmr_macro_reader, cmr_macro_collector;

CREATE TABLE IF NOT EXISTS cmr_macro.data_sources (
    source_id text PRIMARY KEY,
    name text NOT NULL,
    url text NOT NULL,
    data_type text NOT NULL,
    update_frequency text NOT NULL,
    history_start date NOT NULL,
    allowed_uses text[] NOT NULL DEFAULT '{}',
    free_eligible boolean NOT NULL DEFAULT false,
    premium_eligible boolean NOT NULL DEFAULT false,
    collection_enabled boolean NOT NULL DEFAULT false,
    site_enabled boolean NOT NULL DEFAULT false,
    api_enabled boolean NOT NULL DEFAULT false,
    terms_urls text[] NOT NULL,
    disclaimer text NOT NULL,
    rights_note text NOT NULL
);

INSERT INTO cmr_macro.data_sources (
    source_id, name, url, data_type, update_frequency, history_start, allowed_uses,
    free_eligible, premium_eligible, collection_enabled, site_enabled, api_enabled,
    terms_urls, disclaimer, rights_note
) VALUES (
    'bls', 'U.S. Bureau of Labor Statistics', 'https://www.bls.gov/', 'US macroeconomic statistics',
    'Monthly releases; daily collection', '2017-01-01', ARRAY['collect', 'free_display', 'redistribute'],
    true, true, true, true, true,
    ARRAY['https://www.bls.gov/opub/copyright-information.htm', 'https://www.bls.gov/developers/termsOfService.htm',
          'https://www.bls.gov/developers/api_faqs.htm', 'https://www.dol.gov/general/aboutdol/copyright'],
    'BLS.gov cannot vouch for the data or analyses derived from these data after the data have been retrieved from BLS.gov.',
    'Official BLS statistics. Cite the source and retrieval timestamp. CMR labels calculations separately.'
) ON CONFLICT (source_id) DO NOTHING;

INSERT INTO cmr_macro.data_sources (
    source_id, name, url, data_type, update_frequency, history_start, terms_urls, disclaimer, rights_note
) VALUES (
    'fraser', 'Federal Reserve Archival System for Economic Research', 'https://fraser.stlouisfed.org/',
    'Historical archive', 'Collection disabled', '2017-01-01',
    ARRAY['https://fraser.stlouisfed.org/terms-of-use'], '',
    'Automated collection and commercial use require separate authorization. Ineligible for site and API use.'
) ON CONFLICT (source_id) DO NOTHING;

CREATE TABLE IF NOT EXISTS cmr_macro.economic_indicators (
    source_id text REFERENCES cmr_macro.data_sources NOT NULL,
    code text NOT NULL CHECK (code ~ '^[a-z][a-z0-9_]{0,47}$'),
    name text NOT NULL,
    series_id text NOT NULL,
    unit text NOT NULL,
    seasonal_adjustment text NOT NULL CHECK (seasonal_adjustment IN ('SA', 'NSA')),
    methodology text NOT NULL,
    is_public boolean NOT NULL,
    display_order integer NOT NULL,
    PRIMARY KEY (source_id, code)
);

CREATE TABLE IF NOT EXISTS cmr_macro.source_documents (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text REFERENCES cmr_macro.data_sources NOT NULL,
    kind text NOT NULL,
    url text NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    retrieved_at timestamptz NOT NULL,
    payload_gzip bytea NOT NULL,
    UNIQUE (source_id, url, sha256),
    UNIQUE (source_id, id)
);
ALTER TABLE cmr_macro.source_documents DROP CONSTRAINT IF EXISTS source_documents_kind_check;
ALTER TABLE cmr_macro.source_documents ADD CONSTRAINT source_documents_kind_check
    CHECK (kind IN ('api_snapshot', 'news_release', 'ces_vintage'));
ALTER TABLE cmr_macro.source_documents ADD COLUMN IF NOT EXISTS discovery_url text;
CREATE INDEX IF NOT EXISTS cmr_documents_discovery_url ON cmr_macro.source_documents (source_id, discovery_url);

CREATE TABLE IF NOT EXISTS cmr_macro.collection_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text REFERENCES cmr_macro.data_sources NOT NULL,
    job text NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'success', 'failed', 'skipped', 'partial')),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    counts jsonb NOT NULL DEFAULT '{}',
    error_code text
);
ALTER TABLE cmr_macro.collection_runs DROP CONSTRAINT IF EXISTS collection_runs_job_check;
ALTER TABLE cmr_macro.collection_runs ADD CONSTRAINT collection_runs_job_check
    CHECK (job IN ('timeseries', 'archives', 'vintages'));
CREATE INDEX IF NOT EXISTS cmr_collection_runs_source_time
    ON cmr_macro.collection_runs (source_id, job, started_at DESC);

CREATE TABLE IF NOT EXISTS cmr_macro.source_health (
    source_id text REFERENCES cmr_macro.data_sources NOT NULL,
    job text NOT NULL,
    status text NOT NULL CHECK (status IN ('success', 'failed', 'skipped', 'partial')),
    last_attempt_at timestamptz NOT NULL,
    last_success_at timestamptz,
    consecutive_failures integer NOT NULL CHECK (consecutive_failures >= 0),
    error_code text,
    PRIMARY KEY (source_id, job)
);
ALTER TABLE cmr_macro.source_health DROP CONSTRAINT IF EXISTS source_health_job_check;
ALTER TABLE cmr_macro.source_health ADD CONSTRAINT source_health_job_check
    CHECK (job IN ('timeseries', 'archives', 'vintages'));

CREATE TABLE IF NOT EXISTS cmr_macro.economic_observations (
    source_id text NOT NULL,
    indicator text NOT NULL,
    reference_month date NOT NULL CHECK (EXTRACT(DAY FROM reference_month) = 1),
    value numeric,
    observed_at timestamptz NOT NULL,
    document_id bigint NOT NULL,
    baseline_document_id bigint,
    footnotes jsonb NOT NULL DEFAULT '[]',
    PRIMARY KEY (source_id, indicator, reference_month),
    FOREIGN KEY (source_id, indicator) REFERENCES cmr_macro.economic_indicators,
    FOREIGN KEY (source_id, document_id) REFERENCES cmr_macro.source_documents (source_id, id),
    FOREIGN KEY (source_id, baseline_document_id) REFERENCES cmr_macro.source_documents (source_id, id)
);
CREATE INDEX IF NOT EXISTS cmr_observations_by_month
    ON cmr_macro.economic_observations (reference_month DESC, indicator, source_id);

CREATE TABLE IF NOT EXISTS cmr_macro.economic_releases (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id text NOT NULL,
    indicator text NOT NULL,
    reference_month date NOT NULL CHECK (EXTRACT(DAY FROM reference_month) = 1),
    report_month date NOT NULL CHECK (EXTRACT(DAY FROM report_month) = 1 AND report_month >= reference_month),
    value numeric NOT NULL,
    published_on date NOT NULL,
    published_at timestamptz,
    document_id bigint NOT NULL,
    locator text NOT NULL,
    CHECK (published_at IS NULL OR (published_at AT TIME ZONE 'America/New_York')::date = published_on),
    UNIQUE (source_id, indicator, reference_month, published_on, value),
    FOREIGN KEY (source_id, indicator) REFERENCES cmr_macro.economic_indicators,
    FOREIGN KEY (source_id, document_id) REFERENCES cmr_macro.source_documents (source_id, id)
);
ALTER TABLE cmr_macro.economic_releases ADD COLUMN IF NOT EXISTS first_publication_evidence text;
CREATE INDEX IF NOT EXISTS cmr_releases_indicator_month
    ON cmr_macro.economic_releases (source_id, indicator, reference_month, published_on);
CREATE INDEX IF NOT EXISTS cmr_releases_by_month
    ON cmr_macro.economic_releases (reference_month DESC, indicator, source_id, published_on);

CREATE TABLE IF NOT EXISTS cmr_macro.economic_revisions (
    source_id text NOT NULL,
    indicator text NOT NULL,
    reference_month date NOT NULL CHECK (EXTRACT(DAY FROM reference_month) = 1),
    observed_at timestamptz NOT NULL,
    previous_observed_at timestamptz NOT NULL CHECK (previous_observed_at < observed_at),
    previous_value numeric,
    value numeric,
    previous_document_id bigint NOT NULL,
    document_id bigint NOT NULL,
    CHECK (previous_value IS DISTINCT FROM value),
    PRIMARY KEY (source_id, indicator, reference_month, observed_at),
    FOREIGN KEY (source_id, indicator) REFERENCES cmr_macro.economic_indicators,
    FOREIGN KEY (source_id, document_id) REFERENCES cmr_macro.source_documents (source_id, id),
    FOREIGN KEY (source_id, previous_document_id) REFERENCES cmr_macro.source_documents (source_id, id)
);
CREATE INDEX IF NOT EXISTS cmr_revisions_by_month
    ON cmr_macro.economic_revisions (reference_month DESC, indicator, source_id, observed_at);

CREATE OR REPLACE FUNCTION cmr_macro.approved_release_url(url text)
RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT url ~ '^https://www[.](bls[.]gov/news[.]release/archives/|dol[.]gov/newsroom/economicdata/)(cpi|empsit|ppi|jolts)_[0-9]{8}[.]pdf$'
           OR url = 'https://www.bls.gov/web/empsit/cesvin00.xlsx'
$$;

CREATE OR REPLACE VIEW cmr_macro.visible_sources AS
SELECT s.source_id, s.name, s.url, s.data_type, s.update_frequency, s.history_start, s.allowed_uses,
       s.free_eligible, s.premium_eligible, s.terms_urls, s.disclaimer, s.rights_note,
       h.last_success_at, h.last_attempt_at,
       CASE
           WHEN NOT (s.collection_enabled AND 'collect' = ANY(s.allowed_uses)) THEN 'paused'
           WHEN h.status IN ('failed', 'partial') THEN 'degraded'
           WHEN h.last_success_at IS NULL THEN 'pending'
           WHEN h.last_success_at < now() - interval '72 hours' THEN 'stale'
           ELSE 'available'
       END AS status,
       audience.channel
FROM cmr_macro.data_sources s
LEFT JOIN cmr_macro.source_health h ON h.source_id = s.source_id AND h.job = 'timeseries'
CROSS JOIN LATERAL (
    SELECT 'site' AS channel WHERE s.site_enabled AND s.free_eligible AND 'free_display' = ANY(s.allowed_uses)
    UNION ALL SELECT 'free' WHERE s.api_enabled AND s.free_eligible AND 'redistribute' = ANY(s.allowed_uses)
    UNION ALL SELECT 'premium' WHERE s.api_enabled AND s.premium_eligible AND 'redistribute' = ANY(s.allowed_uses)
) audience;

CREATE OR REPLACE VIEW cmr_macro.visible_indicators AS
SELECT i.source_id, i.code, i.name, i.series_id, i.unit, i.seasonal_adjustment, i.methodology,
       i.display_order, s.channel
FROM cmr_macro.economic_indicators i
JOIN cmr_macro.visible_sources s USING (source_id)
WHERE i.is_public;

CREATE OR REPLACE VIEW cmr_macro.visible_observations AS
SELECT o.source_id, o.indicator, o.reference_month, o.value, o.observed_at, o.footnotes,
       d.url AS source_url, d.sha256, d.retrieved_at AS source_retrieved_at,
       b.sha256 AS baseline_sha256, i.channel
FROM cmr_macro.economic_observations o
JOIN cmr_macro.visible_indicators i ON (i.source_id, i.code) = (o.source_id, o.indicator)
JOIN cmr_macro.source_documents d ON d.id = o.document_id
LEFT JOIN cmr_macro.source_documents b ON b.id = o.baseline_document_id;

CREATE OR REPLACE VIEW cmr_macro.visible_releases AS
SELECT r.id, r.source_id, r.indicator, r.reference_month, r.report_month, r.value, r.published_on,
       r.published_at, d.url AS source_url, d.sha256, d.retrieved_at AS source_retrieved_at, r.locator,
       CASE WHEN (r.reference_month = r.report_month OR r.first_publication_evidence IS NOT NULL) AND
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

CREATE OR REPLACE VIEW cmr_macro.visible_revisions AS
WITH official AS (
    SELECT r.*,
           lag(r.value) OVER vintage AS previous_value,
           lag(r.published_on) OVER vintage AS previous_published_on,
           lag(r.sha256) OVER vintage AS previous_sha256
    FROM cmr_macro.visible_releases r
    WINDOW vintage AS (
        PARTITION BY r.source_id, r.indicator, r.reference_month, r.channel
        ORDER BY r.published_on, r.published_at NULLS LAST, r.id
    )
)
SELECT source_id, indicator, reference_month, value, previous_value,
       published_on, published_at, previous_published_on, NULL::timestamptz AS observed_at,
       NULL::timestamptz AS previous_observed_at, source_url, sha256, source_retrieved_at,
       previous_sha256, 'official_release'::text AS vintage_kind, channel
FROM official
WHERE previous_published_on < published_on AND previous_value IS DISTINCT FROM value
UNION ALL
SELECT r.source_id, r.indicator, r.reference_month, r.value, r.previous_value,
       NULL::date, NULL::timestamptz, NULL::date, r.observed_at, r.previous_observed_at,
       d.url, d.sha256, d.retrieved_at, p.sha256, 'observed_snapshot'::text, i.channel
FROM cmr_macro.economic_revisions r
JOIN cmr_macro.visible_indicators i ON (i.source_id, i.code) = (r.source_id, r.indicator)
JOIN cmr_macro.source_documents d ON d.id = r.document_id
JOIN cmr_macro.source_documents p ON p.id = r.previous_document_id;

CREATE TABLE IF NOT EXISTS cmr_macro.rate_limit_buckets (
    consumer_hash text NOT NULL,
    window_seconds integer NOT NULL,
    window_start timestamptz NOT NULL,
    hits integer NOT NULL,
    PRIMARY KEY (consumer_hash, window_seconds, window_start)
);
CREATE INDEX IF NOT EXISTS cmr_rate_limit_window_start ON cmr_macro.rate_limit_buckets (window_start);

CREATE OR REPLACE FUNCTION cmr_macro.lock_collectable_source(requested_source text)
RETURNS boolean
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, cmr_macro, pg_temp
AS $$
    SELECT collection_enabled AND 'collect' = ANY(allowed_uses)
    FROM cmr_macro.data_sources WHERE source_id = requested_source FOR SHARE
$$;

CREATE OR REPLACE FUNCTION cmr_macro.consume_rate_limit(consumer text, minute_cap integer, day_cap integer)
RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, cmr_macro, pg_temp
AS $$
DECLARE
    current_time_utc timestamptz := clock_timestamp();
    minute_start timestamptz := date_trunc('minute', current_time_utc, 'UTC');
    day_start timestamptz := date_trunc('day', current_time_utc, 'UTC');
    minute_hits integer;
    day_hits integer;
BEGIN
    IF consumer IS NULL OR consumer !~ '^[0-9a-f]{64}$'
       OR minute_cap IS NULL OR minute_cap NOT BETWEEN 1 AND 1000
       OR day_cap IS NULL OR day_cap NOT BETWEEN 1 AND 1000000 THEN
        RAISE EXCEPTION 'Invalid macro rate limit arguments';
    END IF;
    INSERT INTO cmr_macro.rate_limit_buckets VALUES (consumer, 60, minute_start, 1)
    ON CONFLICT (consumer_hash, window_seconds, window_start)
    DO UPDATE SET hits = LEAST(cmr_macro.rate_limit_buckets.hits, minute_cap) + 1
    RETURNING hits INTO minute_hits;

    INSERT INTO cmr_macro.rate_limit_buckets VALUES (consumer, 86400, day_start, 1)
    ON CONFLICT (consumer_hash, window_seconds, window_start)
    DO UPDATE SET hits = LEAST(cmr_macro.rate_limit_buckets.hits, day_cap) + 1
    RETURNING hits INTO day_hits;

    RETURN jsonb_build_object(
        'minute', jsonb_build_object(
            'allowed', minute_hits <= minute_cap, 'limit', minute_cap,
            'remaining', greatest(0, minute_cap - minute_hits),
            'resetAt', extract(epoch FROM minute_start + interval '1 minute') * 1000
        ),
        'daily', jsonb_build_object(
            'allowed', day_hits <= day_cap, 'limit', day_cap,
            'remaining', greatest(0, day_cap - day_hits),
            'resetAt', extract(epoch FROM day_start + interval '24 hours') * 1000
        )
    );
END;
$$;

REVOKE ALL ON ALL TABLES IN SCHEMA cmr_macro FROM PUBLIC;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA cmr_macro FROM PUBLIC;
REVOKE ALL ON FUNCTION cmr_macro.consume_rate_limit(text, integer, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION cmr_macro.lock_collectable_source(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION cmr_macro.approved_release_url(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION cmr_macro.consume_rate_limit(text, integer, integer) TO cmr_macro_reader;
GRANT EXECUTE ON FUNCTION cmr_macro.lock_collectable_source(text) TO cmr_macro_collector;
GRANT EXECUTE ON FUNCTION cmr_macro.approved_release_url(text) TO cmr_macro_reader, cmr_macro_collector;
GRANT SELECT ON cmr_macro.visible_sources, cmr_macro.visible_indicators, cmr_macro.visible_observations,
    cmr_macro.visible_releases, cmr_macro.visible_revisions TO cmr_macro_reader;
GRANT SELECT ON cmr_macro.data_sources TO cmr_macro_collector;
GRANT SELECT, INSERT ON cmr_macro.source_documents, cmr_macro.economic_releases,
    cmr_macro.economic_revisions TO cmr_macro_collector;
GRANT UPDATE (discovery_url) ON cmr_macro.source_documents TO cmr_macro_collector;
GRANT UPDATE (report_month, published_at, document_id, locator, first_publication_evidence)
    ON cmr_macro.economic_releases TO cmr_macro_collector;
GRANT SELECT, INSERT, UPDATE ON cmr_macro.economic_indicators, cmr_macro.economic_observations,
    cmr_macro.collection_runs, cmr_macro.source_health TO cmr_macro_collector;
GRANT SELECT, DELETE ON cmr_macro.rate_limit_buckets TO cmr_macro_collector;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA cmr_macro TO cmr_macro_collector;

COMMIT;
