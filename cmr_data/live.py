"""Collect scheduled BLS bulletins on a persistent host."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, build_opener

import psycopg2
from psycopg2.extras import Json, RealDictCursor, execute_values
from pypdf.errors import PdfReadError

from cmr_data.archive_sources import BLS, DOL, Download, SameOriginRedirect
from cmr_data.calendar import CALENDAR_URL, EASTERN, WARSAW, CalendarEvent, parse_calendar
from cmr_data.collect import execute as run_collection
from cmr_data.indicators import HISTORY_START
from cmr_data.releases import read_release_pdf
from cmr_data.store import can_collect, connect, save_document, save_release_values, seed_indicators

CALENDAR_INTERVAL = 300
CALENDAR_MAX_AGE = timedelta(hours=4)
ARM_AHEAD = timedelta(seconds=90)
CATCH_UP_WINDOW = timedelta(hours=30)
LOCK_KEY = 90123107649
LOG = logging.getLogger("cmr.live")


def now() -> datetime:
    return datetime.now(timezone.utc)


def log(event: str, **fields) -> None:
    LOG.info(json.dumps({"event": event, "at": now().isoformat(), **fields}, default=str))


def release_urls(event: CalendarEvent) -> tuple[str, str]:
    return (f"{BLS}/news.release/pdf/{event.family}.pdf",
            f"{DOL}/newsroom/economicdata/{event.family}_{event.issue_on:%m%d%Y}.pdf")


def retry_until(error: HTTPError, observed: datetime) -> datetime | None:
    header = error.headers.get("Retry-After") if error.headers else None
    fallback = 900 if error.code in {401, 403} else 60 if error.code == 429 or header else None
    if header:
        try:
            if header.isdecimal():
                return observed + timedelta(seconds=int(header))
            requested = parsedate_to_datetime(header)
            if requested.utcoffset() is not None:
                return max(observed, requested)
        except (OverflowError, TypeError, ValueError):
            pass
    return observed + timedelta(seconds=fallback) if fallback is not None else None


def release_retry_delay(scheduled_at: datetime, observed: datetime) -> int:
    age = observed - scheduled_at
    if age < timedelta(minutes=1):
        return 5
    if age < timedelta(minutes=10):
        return 20
    return 300


@dataclass(frozen=True)
class Probe:
    origin: str
    key: str
    bypass: str | None = None

    def __post_init__(self):
        url = urlsplit(self.origin)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1", "localhost"}):
            raise ValueError("The API probe requires HTTPS or loopback")
        if not url.hostname or url.username or url.password or url.path not in {"", "/"} or url.query or url.fragment:
            raise ValueError("The API probe requires an origin without credentials or a path")

    def confirm(self, event: dict) -> bool:
        month = event["reference_month"].isoformat()
        query = urlencode({"source": "bls", "from": month, "to": month, "limit": 100})
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json", "Cache-Control": "no-cache"}
        if self.bypass:
            headers["x-vercel-protection-bypass"] = self.bypass
        request = Request(f"{self.origin.rstrip('/')}/api/v1/macro/releases?{query}", headers=headers)
        # A redirect to a sign-in host must never receive the macro key or bypass secret.
        with build_opener(SameOriginRedirect()).open(request, timeout=6) as response:
            payload = response.read(512 * 1024 + 1)
        if len(payload) > 512 * 1024:
            return False
        data = json.loads(payload)["data"]
        expected = {key: Decimal(value) for key, value in event["reported_values"].items()}
        for row in data:
            indicator = row.get("indicator")
            if indicator in expected and row.get("published_at") and row.get("reference_month") == month:
                if datetime.fromisoformat(row["published_at"]) == event["published_at"] and Decimal(row["value"]) == expected[indicator]:
                    del expected[indicator]
        return not expected


class Collector:
    def __init__(self, connection, dsn: str, probe: Probe | None):
        self.connection = connection
        self.dsn = dsn
        self.probe = probe
        self.download = Download(self.collectable, timeout=6)
        self.next_sync = 0.0
        self.wait_seconds = 15

    def collectable(self) -> bool:
        with self.connection, self.connection.cursor() as cursor:
            return can_collect(cursor)

    def request(self, url: str, *, warm: bool = False) -> bytes | None:
        hostname = urlsplit(url).hostname
        with self.connection, self.connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM cmr_macro.live_provider_backoff WHERE host = %s AND retry_at > now()", (hostname,))
            if cursor.fetchone():
                return None
        try:
            if warm:
                self.download.policy(url)
                return None
            return self.download(url)
        except HTTPError as error:
            if retry := retry_until(error, now()):
                with self.connection, self.connection.cursor() as cursor:
                    cursor.execute(
                        """INSERT INTO cmr_macro.live_provider_backoff (host, retry_at, status) VALUES (%s, %s, %s)
                           ON CONFLICT (host) DO UPDATE SET retry_at = greatest(live_provider_backoff.retry_at, excluded.retry_at),
                           status = excluded.status""", (hostname, retry, error.code),
                    )
            log("provider_response", host=hostname, status=error.code, retry_at=retry)
        except (OSError, ValueError) as error:
            log("provider_unavailable", host=hostname, error=type(error).__name__)
        return None

    def synchronize(self) -> bool:
        payload = self.request(CALENDAR_URL)
        if payload is None:
            return False
        observed = now()
        try:
            events = parse_calendar(payload)
            if events[-1].scheduled_at < observed - timedelta(days=2):
                raise ValueError("BLS calendar does not cover the current date")
        except (KeyError, ValueError) as error:
            log("calendar_invalid", error=type(error).__name__)
            return False
        with self.connection, self.connection.cursor() as cursor:
            if not can_collect(cursor, lock=True):
                return False
            document = save_document(cursor, "release_calendar", CALENDAR_URL, payload, observed)
            rows = [(event.uid, event.family, event.scheduled_at, event.sequence, not event.cancelled, document, observed)
                    for event in events]
            execute_values(
                cursor,
                """INSERT INTO cmr_macro.live_calendar AS calendar
                   (uid, family, scheduled_at, sequence, active, calendar_document_id, calendar_seen_at) VALUES %s
                   ON CONFLICT (uid) DO UPDATE SET family = excluded.family, scheduled_at = excluded.scheduled_at,
                       sequence = excluded.sequence, active = excluded.active, calendar_document_id = excluded.calendar_document_id,
                       calendar_seen_at = excluded.calendar_seen_at,
                       armed_at = CASE WHEN calendar.scheduled_at = excluded.scheduled_at AND calendar.active = excluded.active
                                       THEN calendar.armed_at END,
                       next_attempt_at = CASE WHEN calendar.scheduled_at = excluded.scheduled_at AND calendar.active = excluded.active
                                              THEN calendar.next_attempt_at END
                   WHERE calendar.document_id IS NULL AND excluded.sequence >= calendar.sequence""", rows,
            )
            cursor.execute(
                """UPDATE cmr_macro.live_calendar SET active = false, calendar_document_id = %s, calendar_seen_at = %s,
                       last_outcome = 'removed_from_calendar'
                   WHERE active AND document_id IS NULL AND scheduled_at >= %s AND NOT (uid = ANY(%s))""",
                (document, observed, observed - CATCH_UP_WINDOW, [event.uid for event in events]),
            )
        upcoming = next((event for event in events if not event.cancelled and event.scheduled_at >= observed), None)
        log("calendar_synchronized", count=len(events), next_program=upcoming.family if upcoming else None,
            next_utc=upcoming.scheduled_at if upcoming else None,
            next_warsaw=upcoming.scheduled_at.astimezone(WARSAW).isoformat() if upcoming else None)
        return True

    def pending(self, observed: datetime) -> list[dict]:
        with self.connection, self.connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """SELECT * FROM cmr_macro.live_calendar
                   WHERE active AND api_observed_at IS NULL AND scheduled_at BETWEEN %s AND %s
                     AND (document_id IS NOT NULL OR calendar_seen_at >= %s)
                   ORDER BY scheduled_at, family""",
                (observed - CATCH_UP_WINDOW, observed + ARM_AHEAD, observed - CALENDAR_MAX_AGE),
            )
            return cursor.fetchall()

    def persist(self, event: dict, url: str, payload: bytes, release, received: datetime) -> bool:
        report = {row.indicator: str(row.value) for row in release.values if row.reference_month == release.report_month}
        with self.connection, self.connection.cursor() as cursor:
            if not can_collect(cursor, lock=True):
                return False
            document = save_document(cursor, "news_release", url, payload, received)
            inserted = save_release_values(cursor, release, document)
            timing = "live" if event["armed_at"] and event["armed_at"] < event["scheduled_at"] else "catch_up"
            cursor.execute(
                """UPDATE cmr_macro.live_calendar SET document_id = %s, reference_month = %s, published_at = %s,
                       received_at = %s, reported_values = %s, timing_kind = %s, last_outcome = 'stored',
                       attempts = attempts + 1, next_attempt_at = NULL WHERE uid = %s AND document_id IS NULL""",
                (document, release.report_month, release.published_at, received, Json(report), timing, event["uid"]),
            )
        committed = now()
        with self.connection, self.connection.cursor() as cursor:
            cursor.execute("UPDATE cmr_macro.live_calendar SET committed_by = %s WHERE uid = %s AND committed_by IS NULL",
                           (committed, event["uid"]))
        log("publication_stored", family=release.family, month=release.report_month, timing=timing, published_at=release.published_at,
            received_at=received, committed_by=committed, inserted=inserted, covered=sorted(report))
        return True

    def fetch_event(self, row: dict, observed: datetime) -> bool:
        event = CalendarEvent(row["uid"], row["family"], row["scheduled_at"], row["sequence"], False)
        if observed < event.scheduled_at:
            if not row["armed_at"]:
                with self.connection, self.connection.cursor() as cursor:
                    cursor.execute("UPDATE cmr_macro.live_calendar SET armed_at = %s WHERE uid = %s", (observed, event.uid))
                for url in release_urls(event):
                    self.request(url, warm=True)
                log("collector_armed", family=event.family, scheduled_at=event.scheduled_at)
            return False
        for url in release_urls(event):
            payload = self.request(url)
            retrieved = now()
            if not payload:
                continue
            try:
                release = read_release_pdf(payload, event.family, retrieved)
            except (KeyError, ValueError, PdfReadError):
                continue
            if (release.published_on == event.issue_on and release.published_at is not None
                    and event.scheduled_at - timedelta(minutes=5) <= release.published_at <= retrieved
                    and any(value.reference_month == release.report_month for value in release.values)):
                return self.persist(row, url, payload, release, retrieved)
        with self.connection, self.connection.cursor() as cursor:
            cursor.execute(
                """UPDATE cmr_macro.live_calendar SET attempts = attempts + 1, last_outcome = 'awaiting_publication',
                       next_attempt_at = %s WHERE uid = %s""",
                (now() + timedelta(seconds=release_retry_delay(event.scheduled_at, observed)), event.uid),
            )
        return False

    def check_api(self, row: dict) -> None:
        if not self.probe:
            return
        committed = row["committed_by"] or now()
        try:
            available = self.probe.confirm(row)
            retry = now() + timedelta(seconds=8)
        except (OSError, ValueError, KeyError, TypeError, InvalidOperation) as error:
            available = False
            retry = (retry_until(error, now()) if isinstance(error, HTTPError) else None) or now() + timedelta(minutes=2)
            log("api_probe_retry", status=error.code if isinstance(error, HTTPError) else type(error).__name__)
        checked = now() if available else None
        with self.connection, self.connection.cursor() as cursor:
            cursor.execute(
                """UPDATE cmr_macro.live_calendar SET committed_by = coalesce(committed_by, %s), api_observed_at = %s,
                       next_attempt_at = %s, last_outcome = %s WHERE uid = %s""",
                (committed, checked, None if checked else retry, "api_visible" if checked else "awaiting_api", row["uid"]),
            )
        if checked:
            delays = {}
            if row["timing_kind"] == "live":
                delays = {f"{name}_seconds": (value - row["published_at"]).total_seconds()
                          for name, value in (("received", row["received_at"]), ("committed_by", committed), ("api_observed", checked))}
            log("api_visible", family=row["family"], month=row["reference_month"], timing=row["timing_kind"], checked_at=checked, **delays)

    def tick(self) -> bool:
        if not self.collectable():
            return False
        synced = True
        if time.monotonic() >= self.next_sync:
            synced = self.synchronize()
            self.next_sync = time.monotonic() + (CALENDAR_INTERVAL if synced else 60)
        stored = False
        observed = now()
        pending = self.pending(observed)
        self.wait_seconds = 2 if any(row["scheduled_at"] >= observed - timedelta(minutes=10) for row in pending) else 15
        for row in pending:
            if row["next_attempt_at"] and row["next_attempt_at"] > observed:
                continue
            if row["document_id"] is None:
                stored = self.fetch_event(row, now()) or stored
            else:
                self.check_api(row)
        if stored:
            # Confirm official values through the API ahead of the slower statistical snapshot.
            for row in self.pending(now()):
                if row["document_id"] is not None and row["next_attempt_at"] is None:
                    self.check_api(row)
            with closing(connect(self.dsn)) as connection:
                args = argparse.Namespace(job="timeseries", snapshot=None, start_year=HISTORY_START.year - 1, end_year=now().year)
                log("timeseries_followup", exit_code=run_collection(connection, args))
        return synced


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Private JSON mapping of CMR environment variable names to values")
    parser.add_argument("--log-file", type=Path)
    parser.add_argument("--once", action="store_true", help="Synchronize and process the current window once")
    args = parser.parse_args()
    handler = RotatingFileHandler(args.log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8") if args.log_file else logging.StreamHandler()
    LOG.addHandler(handler)
    LOG.setLevel(logging.INFO)
    try:
        config = {**os.environ, **(json.loads(args.config.read_text(encoding="utf-8-sig")) if args.config else {})}
        dsn = config["CMR_MACRO_COLLECTOR_DATABASE_URL"]
        probe = Probe(config["CMR_MACRO_PROBE_URL"], config["CMR_MACRO_FREE_API_KEY"],
                      config.get("CMR_MACRO_PREVIEW_BYPASS_SECRET")) if config.get("CMR_MACRO_PROBE_URL") else None
        while True:
            try:
                with closing(connect(dsn)) as connection:
                    with connection, connection.cursor() as cursor:
                        cursor.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,))
                        if not cursor.fetchone()[0]:
                            log("another_collector_running")
                            return 0
                        if can_collect(cursor, lock=True):
                            seed_indicators(cursor)
                    worker = Collector(connection, dsn, probe)
                    while True:
                        succeeded = worker.tick()
                        if args.once:
                            return int(not succeeded)
                        time.sleep(worker.wait_seconds)
            except psycopg2.Error as error:
                log("database_retry", category=type(error).__name__, sqlstate=error.pgcode)
                if args.once:
                    return 1
                time.sleep(10)
    except (OSError, ValueError, KeyError, TypeError) as error:
        log("configuration_error", category=type(error).__name__)
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
