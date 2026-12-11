import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql
from psycopg2.extensions import make_dsn

from cmr_data.bls import SERIES, normalize
from cmr_data.indicators import INDICATORS
from cmr_data.store import (
    can_collect, finish_run, save_document, save_snapshot_rows, seed_indicators, start_run,
)

MIGRATION = Path(__file__).resolve().parents[1] / "database/migrations/010_cmr_macro.sql"
LIVE_MIGRATION = MIGRATION.with_name("011_cmr_live.sql")


class TestDatabaseDsn(str):
    __test__ = False

    def __repr__(self):
        return "<disposable PostgreSQL connection>"


@pytest.fixture(scope="module")
def database():
    dsn = os.getenv("CMR_MACRO_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Disposable PostgreSQL DSN not supplied")
    name = f"cmr_macro_test_{uuid4().hex}"
    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        test_dsn = make_dsn(dsn, dbname=name)
        try:
            with closing(psycopg2.connect(test_dsn)) as connection, connection.cursor() as cursor:
                connection.autocommit = True
                cursor.execute("CREATE TABLE public.events (event_id text PRIMARY KEY, title text NOT NULL)")
                cursor.execute("INSERT INTO public.events VALUES ('legacy', 'Historical event')")
                for _ in range(2):
                    cursor.execute(MIGRATION.read_text(encoding="utf-8"))
                for _ in range(2):
                    cursor.execute(LIVE_MIGRATION.read_text(encoding="utf-8"))
                cursor.execute("SELECT event_id, title FROM public.events")
                assert cursor.fetchall() == [("legacy", "Historical event")]
            yield TestDatabaseDsn(test_dsn)
        finally:
            with admin.cursor() as cursor:
                cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def snapshot(hour: int, value: str = "105"):
    raw = json.dumps({
        "status": "REQUEST_SUCCEEDED", "message": [],
        "Results": {"series": [
            {"seriesID": entry.series_id, "data": [
                {"year": "2025", "period": "M01", "value": "100"},
                {"year": "2025", "period": "M02", "value": value},
            ]} for entry in SERIES
        ]},
    }).encode()
    return normalize(raw, 2025, 2025, datetime(2025, 3, 5, hour, tzinfo=timezone.utc))


def test_snapshot_replay_revision_recovery_and_access_gates(database):
    with closing(psycopg2.connect(database)) as connection:
        with connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE cmr_macro_collector")
            run = start_run(cursor, "timeseries")
            assert run
            seed_indicators(cursor)
            assert can_collect(cursor, lock=True)
            first = snapshot(12)
            assert save_snapshot_rows(cursor, [first])["upserts"] == 2 * (len(SERIES) + len(INDICATORS))
            assert save_snapshot_rows(cursor, [first])["upserts"] == 0
            assert save_snapshot_rows(cursor, [snapshot(13, "106")])["revisions"] > 0
            assert save_snapshot_rows(cursor, [first])["revisions"] == 0
            finish_run(cursor, run, "success", {}, None)
            assert start_run(cursor, "archives")
        with closing(psycopg2.connect(database)) as worker, worker, worker.cursor() as cursor:
            assert start_run(cursor, "archives") is None
        with connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock_all()")
            assert start_run(cursor, "archives")
            cursor.execute("SELECT count(*) FROM cmr_macro.collection_runs WHERE error_code = 'interrupted'")
            assert cursor.fetchone()[0] == 1
            cursor.execute("SELECT count(*) FROM cmr_macro.source_documents")
            assert cursor.fetchone()[0] == 2
            cursor.execute("UPDATE cmr_macro.data_sources SET allowed_uses = ARRAY['collect','free_display'] WHERE source_id = 'bls'")
            cursor.execute("SET LOCAL ROLE cmr_macro_reader")
            cursor.execute("SELECT DISTINCT channel FROM cmr_macro.visible_observations")
            assert cursor.fetchall() == [("site",)]
            cursor.execute("SELECT value FROM cmr_macro.visible_observations WHERE indicator = 'cpi_mom' AND reference_month = '2025-02-01'")
            assert cursor.fetchone()[0] == 6
        with pytest.raises(psycopg2.errors.InsufficientPrivilege), connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE cmr_macro_reader")
            cursor.execute("SELECT payload_gzip FROM cmr_macro.source_documents")
        with connection, connection.cursor() as cursor:
            cursor.execute("UPDATE cmr_macro.data_sources SET collection_enabled = false, site_enabled = false, allowed_uses = ARRAY['collect','free_display','redistribute']")
            assert not can_collect(cursor, lock=True)
            cursor.execute("SET LOCAL ROLE cmr_macro_reader")
            cursor.execute("SELECT DISTINCT channel FROM cmr_macro.visible_revisions ORDER BY channel")
            assert cursor.fetchall() == [("free",), ("premium",)]


def test_archived_vintages_stay_independent_and_limits_are_atomic(database):
    with closing(psycopg2.connect(database)) as connection, connection, connection.cursor() as cursor:
        seed_indicators(cursor)
        retrieved = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for published, value, report in [("2025-01-05", 195, "2024-12-01"), ("2024-12-10", 190, "2024-11-01")]:
            path = datetime.fromisoformat(published).strftime("empsit_%m%d%Y.pdf")
            document = save_document(cursor, "news_release", f"https://www.dol.gov/newsroom/economicdata/{path}", str(value).encode(), retrieved)
            cursor.execute(
                """INSERT INTO cmr_macro.economic_releases
                   (source_id, indicator, reference_month, report_month, value, published_on, document_id, locator)
                   VALUES ('bls','nonfarm_payrolls','2024-11-01',%s,%s,%s,%s,'Test publication')""",
                (report, value, published, document),
            )
        blocked = save_document(cursor, "news_release", "https://fraser.stlouisfed.org/files/docs/example.pdf", b"unapproved", retrieved)
        cursor.execute(
            """INSERT INTO cmr_macro.economic_releases
               (source_id, indicator, reference_month, report_month, value, published_on, document_id, locator)
               VALUES ('bls','nonfarm_payrolls','2024-11-01','2024-11-01',999,'2024-12-09',%s,'Test publication')""",
            (blocked,),
        )
        vintage = save_document(cursor, "ces_vintage", "https://www.bls.gov/web/empsit/cesvin00.xlsx", b"workbook", retrieved)
        cursor.execute(
            """INSERT INTO cmr_macro.economic_releases
               (source_id, indicator, reference_month, report_month, value, published_on, document_id, locator)
               VALUES ('bls','nonfarm_payrolls','2024-11-01','2024-12-01',123,'2025-01-05',%s,'Test vintage')""",
            (vintage,),
        )
        cursor.execute("SELECT value, vintage_kind FROM cmr_macro.visible_releases WHERE channel = 'free' ORDER BY published_on")
        assert [(int(value), kind) for value, kind in cursor.fetchall()] == [(190, "first_release"), (195, "official_vintage")]
        cursor.execute("SELECT previous_value, value FROM cmr_macro.visible_revisions WHERE channel = 'free' AND vintage_kind = 'official_release'")
        assert cursor.fetchall() == [(190, 195)]

        cursor.execute(
            """INSERT INTO cmr_macro.economic_releases
               (source_id, indicator, reference_month, report_month, value, published_on, document_id,
                locator, first_publication_evidence)
               VALUES ('bls','nonfarm_payrolls','2025-10-01','2025-11-01',-105,'2025-12-16',%s,
                       'Summary Table B',%s)""",
            (save_document(cursor, "news_release", "https://www.bls.gov/news.release/archives/empsit_12162025.pdf",
                           b"combined release", retrieved),
             "https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm"),
        )
        cursor.execute("SELECT value, report_month::text, vintage_kind FROM cmr_macro.visible_releases "
                       "WHERE channel = 'free' AND reference_month = '2025-10-01'")
        assert cursor.fetchall() == [(-105, "2025-11-01", "first_release")]

    def consume(_):
        with closing(psycopg2.connect(database)) as connection, connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE cmr_macro_reader")
            cursor.execute("SELECT cmr_macro.consume_rate_limit(%s, 100, 2)", ("a" * 64,))
            return cursor.fetchone()[0]["daily"]["allowed"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(consume, range(8))) == 2
