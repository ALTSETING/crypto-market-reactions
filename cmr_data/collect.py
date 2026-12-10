"""Collect official BLS data into the isolated PostgreSQL macro schema."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from multiprocessing import get_context
from pathlib import Path
from urllib.error import HTTPError

import psycopg2
from psycopg2.extras import execute_values
from cmr_data.archive_sources import download_archive
from cmr_data.bls import fetch_bls, normalize, validate_years
from cmr_data.ces_vintage import collect_vintages
from cmr_data.indicators import HISTORY_START
from cmr_data.releases import EXPECTED, read_archive_document
from cmr_data.store import (
    SOURCE, can_collect, connect, finish_run, save_document, save_snapshot_rows, seed_indicators, start_run,
)


def emit(fields: dict, *, error: bool = False) -> None:
    print(json.dumps(fields), file=sys.stderr if error else sys.stdout, flush=True)


def now() -> datetime:
    return datetime.now(timezone.utc)


def load_snapshots(args, still_enabled) -> list[dict]:
    if args.snapshot:
        snapshots = []
        for path in args.snapshot:
            data = json.loads(path.read_text(encoding="utf-8"))
            start, end = data["requested_years"]
            snapshot = normalize(data["raw_response_utf8"].encode(), start, end,
                                 datetime.fromisoformat(data["observed_at"]))
            if snapshot["raw_sha256"] != data["raw_sha256"]:
                raise ValueError("Stored BLS capture hash does not match")
            snapshots.append(snapshot)
        return snapshots
    if not 1900 <= args.start_year <= args.end_year <= now().year:
        raise ValueError("Invalid collection year range")
    snapshots = []
    for start in range(args.start_year, args.end_year + 1, 10):
        if not still_enabled():
            raise PermissionError("BLS collection was disabled")
        end = min(start + 9, args.end_year)
        validate_years(start, end)
        raw = fetch_bls(start, end, retry_network=True)
        snapshot = normalize(raw, start, end, now())
        if snapshot["provider_notices"]:
            emit({"job": "timeseries", "bls_notices": snapshot["provider_notices"]})
        snapshots.append(snapshot)
    return snapshots


def save_releases(connection, directory: Path) -> dict:
    counts = {"parsed": 0, "failed": 0, "partial": 0, "inserted": 0}
    paths = sorted(directory.glob("*.json"))
    workers = min(4, os.cpu_count() or 1, len(paths))
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) if workers > 1 else None
    try:
        documents = pool.map(read_archive_document, paths) if pool else map(read_archive_document, paths)
        for document in documents:
            if document.error:
                counts["failed"] += 1
                emit({"archive_file": document.path.name, "error": document.error[0],
                      "detail": document.error[1]}, error=True)
            metadata, release = document.metadata, document.release
            if not metadata or (release and release.report_month < HISTORY_START):
                continue
            try:
                raw = document.path.with_suffix(".pdf").read_bytes()
            except OSError as error:
                counts["failed"] += 1
                emit({"archive_file": document.path.name, "error": type(error).__name__}, error=True)
                continue
            if hashlib.sha256(raw).hexdigest() != document.digest:
                counts["failed"] += 1
                emit({"archive_file": document.path.name, "error": "PayloadChangedDuringImport"}, error=True)
                continue
            retrieved_at = datetime.fromisoformat(metadata["retrieved_at"])
            with connection, connection.cursor() as cursor:
                if not can_collect(cursor, lock=True):
                    raise PermissionError("BLS collection was disabled")
                doc_id = save_document(cursor, "news_release", metadata["url"], raw, retrieved_at,
                                       metadata.get("discovery_url"))
                if release is None:
                    continue
                expected = set(EXPECTED[release.family])
                present = {row.indicator for row in release.values if row.reference_month == release.report_month}
                if gaps := sorted(expected - present):
                    counts["partial"] += 1
                    emit({"archive_file": document.path.name, "report_month": str(release.report_month),
                          "missing_current": gaps})
                values = [
                    (SOURCE, row.indicator, row.reference_month, release.report_month, row.value,
                     release.published_on, release.published_at, doc_id, row.locator,
                     release.first_publication_evidence(row))
                    for row in release.values
                ]
                result = execute_values(
                    cursor,
                    """INSERT INTO cmr_macro.economic_releases AS existing
                       (source_id, indicator, reference_month, report_month, value, published_on, published_at,
                        document_id, locator, first_publication_evidence)
                       VALUES %s
                       ON CONFLICT (source_id, indicator, reference_month, published_on, value)
                       DO UPDATE SET report_month = excluded.report_month, published_at = excluded.published_at,
                           document_id = excluded.document_id, locator = excluded.locator,
                           first_publication_evidence = excluded.first_publication_evidence
                       WHERE (excluded.first_publication_evidence IS NOT NULL AND
                              existing.first_publication_evidence IS NULL) OR EXISTS (
                           SELECT 1 FROM cmr_macro.source_documents d WHERE d.id = existing.document_id
                             AND NOT cmr_macro.approved_release_url(d.url)
                       )
                       RETURNING id""",
                    values, fetch=True,
                )
                counts["parsed"] += 1
                counts["inserted"] += len(result)
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
    return counts


def archives(connection, args, still_enabled) -> tuple[str, dict, str | None]:
    known_urls = set()
    with connection, connection.cursor() as cursor:
        seed_indicators(cursor)
        if args.skip_existing:
            cursor.execute(
                "SELECT discovery_url FROM cmr_macro.source_documents WHERE source_id = %s AND discovery_url IS NOT NULL",
                (SOURCE,),
            )
            known_urls = {row[0] for row in cursor}

    def collect_into(directory: Path):
        if not args.fetch:
            return save_releases(connection, directory)
        download = download_archive(directory, args.start, args.end, limit=args.limit,
                                    should_continue=still_enabled, known_item_urls=known_urls,
                                    extra_urls=tuple(args.url))
        return {**save_releases(connection, directory), "download": download}

    if args.directory:
        counts = collect_into(args.directory)
    else:
        with tempfile.TemporaryDirectory(prefix="cmr-bls-") as directory:
            counts = collect_into(Path(directory))
    if counts["parsed"] == 0 and not (args.skip_existing and counts.get("download", {}).get("cached") and not counts["failed"]):
        return "failed", counts, "no_verified_releases"
    download = counts.get("download", {})
    if counts["failed"] or counts["partial"] or download.get("failed") or download.get("unavailable_catalogs"):
        return "partial", counts, "archive_gaps"
    return "success", counts, None


def execute(connection, args) -> int:
    with connection, connection.cursor() as cursor:
        run_id = start_run(cursor, args.job)
    if run_id is None:
        emit({"job": args.job, "status": "skipped", "reason": "another collection is running"})
        return 0

    def still_enabled():
        with connection, connection.cursor() as cursor:
            return can_collect(cursor)

    status, counts, error_code = "skipped", {}, "source_disabled"
    try:
        if still_enabled():
            if args.job == "archives":
                status, counts, error_code = archives(connection, args, still_enabled)
            elif args.job == "vintages":
                counts = collect_vintages(connection, still_enabled)
                incomplete = counts["pending_issues"] or counts["conflicts"]
                status, error_code = ("partial", "ces_vintage_gaps") if incomplete else ("success", None)
            else:
                snapshots = load_snapshots(args, still_enabled)
                with connection, connection.cursor() as cursor:
                    if not can_collect(cursor, lock=True):
                        raise PermissionError("BLS collection was disabled")
                    seed_indicators(cursor)
                    counts = save_snapshot_rows(cursor, snapshots)
                    retrieved_at = max(datetime.fromisoformat(snapshot["observed_at"]) for snapshot in snapshots)
                    finish_run(cursor, run_id, "success", counts, None, retrieved_at)
                emit({"run_id": run_id, "job": args.job, "status": "success", **counts})
                return 0
    except PermissionError:
        pass
    except (OSError, KeyError, ValueError, TypeError, psycopg2.Error) as error:
        status = "failed"
        error_code = f"http_{error.code}" if isinstance(error, HTTPError) else type(error).__name__
        emit({"run_id": run_id, "job": args.job, "error": error_code}, error=True)
    with connection, connection.cursor() as cursor:
        finish_run(cursor, run_id, status, counts, error_code)
    emit({"run_id": run_id, "job": args.job, "status": status, **counts})
    return int(status in {"failed", "partial"})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="job", required=True)
    series = commands.add_parser("timeseries")
    series.add_argument("--start-year", type=int, default=HISTORY_START.year - 1)
    series.add_argument("--end-year", type=int, default=now().year)
    series.add_argument("--snapshot", action="append", type=Path, help="Reimport a verified local capture")
    commands.add_parser("vintages", help="Import published CES vintages using verified Employment Situation issues")
    press = commands.add_parser("archives")
    press.add_argument("--directory", type=Path)
    press.add_argument("--fetch", action="store_true")
    press.add_argument("--start", type=date.fromisoformat, default=now().date() - timedelta(days=120))
    press.add_argument("--end", type=date.fromisoformat, default=now().date())
    press.add_argument("--limit", type=int, default=24)
    press.add_argument("--skip-existing", action="store_true", help="Resume a historical backfill with stored discovery URLs")
    press.add_argument("--url", action="append", default=[], help="Additional official PDF URL to fetch")
    args = parser.parse_args()
    if args.job == "archives" and not args.fetch and not args.directory:
        parser.error("archives requires --fetch or --directory")
    if args.job == "archives" and args.url and not args.fetch:
        parser.error("--url requires --fetch")
    database_url = os.environ.get("CMR_MACRO_COLLECTOR_DATABASE_URL")
    if not database_url:
        emit({"status": "failed", "error": "CMR_MACRO_COLLECTOR_DATABASE_URL is missing"}, error=True)
        return 1
    try:
        with closing(connect(database_url)) as connection:
            return execute(connection, args)
    except psycopg2.Error as error:
        emit({"status": "failed", "error": type(error).__name__, "sqlstate": error.pgcode}, error=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
