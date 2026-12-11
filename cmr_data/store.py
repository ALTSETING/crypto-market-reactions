"""Transactions and provenance for the isolated macroeconomic schema."""

import gzip
import hashlib
from datetime import date, datetime
from decimal import Decimal

import psycopg2
from psycopg2.extras import Json, execute_values

from cmr_data.indicators import HISTORY_START, INDICATORS, calculate, months_before, raw_code, registry_rows
from cmr_data.sources import Use, require_use

SOURCE = "bls"
COLLECTOR_LOCK = 90123107646


def connect(database_url: str):
    return psycopg2.connect(database_url, connect_timeout=10, application_name="cmr_macro_collector")


def can_collect(cursor, *, lock: bool = False) -> bool:
    try:
        require_use(SOURCE, Use.COLLECT)
    except PermissionError:
        return False
    if lock:
        cursor.execute("SELECT cmr_macro.lock_collectable_source(%s)", (SOURCE,))
    else:
        cursor.execute(
            """SELECT collection_enabled AND 'collect' = ANY(allowed_uses)
               FROM cmr_macro.data_sources WHERE source_id = %s""",
            (SOURCE,),
        )
    row = cursor.fetchone()
    return bool(row and row[0])


def start_run(cursor, job: str) -> int | None:
    cursor.execute("SELECT pg_try_advisory_lock(%s)", (COLLECTOR_LOCK + int(job != "timeseries"),))
    if not cursor.fetchone()[0]:
        return None
    cursor.execute(
        """UPDATE cmr_macro.collection_runs SET status = 'failed', finished_at = clock_timestamp(),
              error_code = 'interrupted'
           WHERE source_id = %s AND job = %s AND status = 'running'""",
        (SOURCE, job),
    )
    cursor.execute(
        """INSERT INTO cmr_macro.collection_runs (source_id, job, status)
           VALUES (%s, %s, 'running') RETURNING id""",
        (SOURCE, job),
    )
    return cursor.fetchone()[0]


def finish_run(cursor, run_id: int, status: str, counts: dict, error: str | None,
               retrieved_at: datetime | None = None) -> None:
    cursor.execute(
        """
        WITH finished AS (
            UPDATE cmr_macro.collection_runs SET status = %s, finished_at = clock_timestamp(),
               counts = %s, error_code = %s WHERE id = %s
            RETURNING source_id, job, status, started_at, finished_at, error_code
        )
        INSERT INTO cmr_macro.source_health
            (source_id, job, status, last_attempt_at, last_success_at, consecutive_failures, error_code)
        SELECT source_id, job, status, started_at,
               CASE WHEN status = 'success' THEN coalesce(%s, finished_at) END,
               CASE WHEN status IN ('failed', 'partial') THEN 1 ELSE 0 END,
               error_code
        FROM finished
        ON CONFLICT (source_id, job) DO UPDATE SET status = excluded.status,
            last_attempt_at = excluded.last_attempt_at,
            last_success_at = greatest(excluded.last_success_at, source_health.last_success_at),
            consecutive_failures = CASE
                WHEN excluded.status = 'success' THEN 0
                ELSE source_health.consecutive_failures + excluded.consecutive_failures END,
            error_code = excluded.error_code
        """,
        (status, Json(counts), error, run_id, retrieved_at),
    )


def seed_indicators(cursor) -> None:
    execute_values(
        cursor,
        """INSERT INTO cmr_macro.economic_indicators
           (source_id, code, name, series_id, unit, seasonal_adjustment, methodology, is_public, display_order)
           VALUES %s ON CONFLICT (source_id, code) DO UPDATE SET
               name = excluded.name, series_id = excluded.series_id, unit = excluded.unit,
               seasonal_adjustment = excluded.seasonal_adjustment, methodology = excluded.methodology,
               is_public = excluded.is_public, display_order = excluded.display_order""",
        list(registry_rows()),
    )


def save_document(cursor, kind: str, url: str, raw: bytes, received_at: datetime, discovery_url: str | None = None) -> int:
    sha256 = hashlib.sha256(raw).hexdigest()
    identity = (SOURCE, url, sha256)
    cursor.execute(
        """SELECT id, discovery_url FROM cmr_macro.source_documents
           WHERE source_id = %s AND url = %s AND sha256 = %s""", identity,
    )
    prior = cursor.fetchone()
    if prior:
        if discovery_url and prior[1] is None:
            cursor.execute("UPDATE cmr_macro.source_documents SET discovery_url = %s WHERE id = %s", (discovery_url, prior[0]))
        return prior[0]
    cursor.execute(
        """INSERT INTO cmr_macro.source_documents
             (source_id, url, sha256, kind, retrieved_at, payload_gzip, discovery_url)
           VALUES (%s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (source_id, url, sha256) DO UPDATE
           SET discovery_url = coalesce(source_documents.discovery_url, excluded.discovery_url)
           RETURNING id""",
        (*identity, kind, received_at, gzip.compress(raw, compresslevel=4, mtime=0), discovery_url),
    )
    return cursor.fetchone()[0]


def save_release_values(cursor, release, document_id: int) -> int:
    values = [
        (SOURCE, row.indicator, row.reference_month, release.report_month, row.value,
         release.published_on, release.published_at, document_id, row.locator,
         release.first_publication_evidence(row), False)
        for row in release.values
    ]
    values.extend(
        (SOURCE, row.indicator, row.reference_month, release.report_month, row.value,
         release.corrected_on, None, document_id, f"{row.locator} · BLS correction", None, True)
        for row in release.corrections
    )
    result = execute_values(
        cursor,
        """INSERT INTO cmr_macro.economic_releases AS existing
           (source_id, indicator, reference_month, report_month, value, published_on, published_at,
            document_id, locator, first_publication_evidence, is_correction)
           VALUES %s
           ON CONFLICT (source_id, indicator, reference_month, published_on, value)
           DO UPDATE SET report_month = excluded.report_month, published_at = excluded.published_at,
               document_id = excluded.document_id, locator = excluded.locator, is_correction = excluded.is_correction,
               first_publication_evidence = coalesce(excluded.first_publication_evidence, existing.first_publication_evidence)
           WHERE (excluded.first_publication_evidence IS NOT NULL AND existing.first_publication_evidence IS NULL)
              OR EXISTS (
                SELECT 1 FROM cmr_macro.source_documents old_doc, cmr_macro.source_documents new_doc
                WHERE old_doc.id = existing.document_id AND new_doc.id = excluded.document_id
                  AND (NOT cmr_macro.approved_release_url(old_doc.url)
                    OR (old_doc.url LIKE 'https://www.bls.gov/news.release/pdf/%%'
                      AND new_doc.url NOT LIKE 'https://www.bls.gov/news.release/pdf/%%'
                      AND excluded.published_at IS NOT DISTINCT FROM existing.published_at))
              )
           RETURNING id""",
        values, fetch=True,
    )
    return len(result)


def snapshot_rows(cursor, snapshots: list[dict]) -> tuple[list[tuple], dict]:
    raw_rows = {}
    for snapshot in snapshots:
        observed_at = datetime.fromisoformat(snapshot["observed_at"])
        doc_id = save_document(cursor, "api_snapshot", snapshot["source_url"],
                               snapshot["raw_response_utf8"].encode(), observed_at)
        for row in snapshot["observations"]:
            month = date.fromisoformat(f"{row['reference_month']}-01")
            value = Decimal(row["value"]) if row["value"] is not None else None
            key = row["series_id"], month
            prior = raw_rows.get(key)
            if prior and prior[0] != value:
                raise ValueError(f"Conflicting BLS observations for {key[0]} {month}")
            if prior is None or prior[1] < observed_at:
                raw_rows[key] = (value, observed_at, doc_id, row["footnotes"])

    observations = []
    counts = {"native_rows": len(raw_rows), "native_values": sum(row[0] is not None for row in raw_rows.values()),
              "indicator_rows": 0, "indicator_values": 0}
    for (series_id, month), (value, observed_at, doc_id, footnotes) in raw_rows.items():
        observations.append((SOURCE, raw_code(series_id), month, value, observed_at, doc_id, None, Json(footnotes)))
    for indicator in INDICATORS:
        for (series_id, month), (value, observed_at, doc_id, footnotes) in raw_rows.items():
            if series_id != indicator.series_id or month < HISTORY_START:
                continue
            baseline = raw_rows.get((series_id, months_before(month, indicator.lag))) if indicator.lag else None
            notes = list(footnotes)
            if indicator.lag and (baseline is None or baseline[0] is None or (indicator.percent_change and baseline[0] == 0)):
                notes.append({"text": "Baseline index or level unavailable for this comparison."})
            result = calculate(indicator, value, baseline[0] if baseline else None)
            observations.append((
                SOURCE, indicator.code, month, result, max(observed_at, baseline[1]) if baseline else observed_at,
                doc_id, baseline[2] if baseline else None, Json(notes),
            ))
            counts["indicator_rows"] += 1
            counts["indicator_values"] += result is not None
    return observations, counts


def save_snapshot_rows(cursor, snapshots: list[dict]) -> dict:
    observations, counts = snapshot_rows(cursor, snapshots)
    result = execute_values(
        cursor,
        """
        WITH incoming(source_id, indicator, reference_month, value, observed_at, document_id,
                      baseline_document_id, footnotes) AS (VALUES %s),
        revisions AS (
            INSERT INTO cmr_macro.economic_revisions (
                source_id, indicator, reference_month, observed_at, previous_observed_at,
                previous_value, value, previous_document_id, document_id
            )
            SELECT i.source_id, i.indicator, i.reference_month, i.observed_at, o.observed_at,
                   o.value, i.value, o.document_id, i.document_id
            FROM incoming i JOIN cmr_macro.economic_observations o USING (source_id, indicator, reference_month)
            WHERE o.observed_at < i.observed_at AND o.value IS DISTINCT FROM i.value
            ON CONFLICT DO NOTHING RETURNING 1
        ),
        updated AS (
            INSERT INTO cmr_macro.economic_observations AS o (
                source_id, indicator, reference_month, value, observed_at, document_id, baseline_document_id, footnotes
            ) SELECT * FROM incoming
            ON CONFLICT (source_id, indicator, reference_month) DO UPDATE SET
                value = excluded.value, observed_at = excluded.observed_at, document_id = excluded.document_id,
                baseline_document_id = excluded.baseline_document_id, footnotes = excluded.footnotes
            WHERE o.observed_at < excluded.observed_at
            RETURNING 1
        )
        SELECT (SELECT count(*) FROM revisions), (SELECT count(*) FROM updated)
        """,
        observations,
        template="(%s,%s,%s::date,%s::numeric,%s::timestamptz,%s::bigint,%s::bigint,%s::jsonb)",
        page_size=500, fetch=True,
    )
    counts["revisions"] = sum(row[0] for row in result)
    counts["upserts"] = sum(row[1] for row in result)
    cursor.execute("DELETE FROM cmr_macro.rate_limit_buckets WHERE window_start < now() - interval '2 days'")
    return counts
