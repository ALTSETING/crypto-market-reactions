"""Collect an observed vintage of official BLS monthly statistics, without a key."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cmr_data.sources import Use, require_use

API_URL = "https://api.bls.gov/publicAPI/v1/timeseries/data/"
MAX_BYTES = 4 * 1024 * 1024
DISCLAIMER = (
    "BLS.gov cannot vouch for the data or analyses derived from these data "
    "after the data have been retrieved from BLS.gov."
)


@dataclass(frozen=True)
class Series:
    series_id: str
    name: str
    unit: str
    seasonal_adjustment: str


SERIES = (
    Series("CUUR0000SA0", "CPI-U all items", "index (1982–84=100)", "NSA"),
    Series("CUSR0000SA0", "CPI-U all items", "index (1982–84=100)", "SA"),
    Series("CUUR0000SA0L1E", "CPI-U less food and energy", "index (1982–84=100)", "NSA"),
    Series("CUSR0000SA0L1E", "CPI-U less food and energy", "index (1982–84=100)", "SA"),
    Series("CES0000000001", "Total nonfarm payroll employment", "thousand jobs", "SA"),
    Series("LNS14000000", "Unemployment rate", "percent", "SA"),
    Series("CES0500000003", "Average hourly earnings, total private", "USD/hour", "SA"),
    Series("WPSFD4", "PPI final demand", "index (Nov 2009=100)", "SA"),
    Series("JTS000000000000000JOL", "JOLTS total nonfarm job openings", "thousand positions", "SA"),
)
BY_ID = {s.series_id: s for s in SERIES}


def validate_years(start: int, end: int) -> None:
    if not (1900 <= start <= end <= datetime.now(timezone.utc).year and end - start < 10):
        raise ValueError("Request must span 1–10 calendar years, no future years")


def fetch_bls(start: int, end: int, *, retry_network: bool = False) -> bytes:
    require_use("bls", Use.COLLECT)
    validate_years(start, end)
    body = json.dumps({
        "seriesid": list(BY_ID),
        "startyear": str(start),
        "endyear": str(end),
    }).encode("utf-8")
    request = Request(API_URL, data=body, headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "CMR-Data/0.1",
    }, method="POST")
    attempts = 3 if retry_network else 1
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read(MAX_BYTES + 1)
            break
        except HTTPError as exc:
            if attempt == attempts - 1 or exc.code not in {500, 502, 503, 504} or exc.headers.get("Retry-After"):
                raise
        except (URLError, TimeoutError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** (attempt + 1))
    if len(raw) > MAX_BYTES:
        raise ValueError("BLS response exceeds the configured size limit")
    return raw


def _number(value: object) -> str | None:
    if not isinstance(value, str):
        raise ValueError("Expected BLS value as a string")
    if value.strip() in {"", "-", "--", "–", "—"}:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("Invalid BLS numeric value") from exc
    if not number.is_finite():
        raise ValueError("Non-finite BLS value")
    return str(number)


def normalize(raw: bytes, start: int, end: int, observed_at: datetime) -> dict:
    policy = require_use("bls", Use.COLLECT)
    validate_years(start, end)
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ValueError("observed_at must be timezone aware")
    observed_at = observed_at.astimezone(timezone.utc)
    payload = json.loads(raw)
    if payload.get("status") != "REQUEST_SUCCEEDED":
        raise ValueError("BLS did not report REQUEST_SUCCEEDED")
    messages = payload.get("message", [])
    # BLS v1 omits catalog metadata. The independent series validation below
    # still requires data for every requested ID before accepting this notice.
    catalog_notices = {f"Unable to get Catalog Data for series {sid}" for sid in BY_ID}
    if not isinstance(messages, list) or any(
        not isinstance(message, str) or message not in catalog_notices for message in messages
    ):
        raise ValueError("BLS reported a data or quota warning")
    series_list = payload["Results"]["series"]
    if not isinstance(series_list, list):
        raise ValueError("Malformed BLS series list")
    returned = set()
    observations = []
    for series in series_list:
        sid = series["seriesID"]
        if sid not in BY_ID or sid in returned:
            raise ValueError("Unexpected or duplicate BLS series")
        returned.add(sid)
        metadata = BY_ID[sid]
        periods = set()
        for item in series["data"]:
            period = item["period"]
            if period == "M13":  # annual average, not a calendar month
                continue
            if not isinstance(period, str) or not re.fullmatch(r"M(0[1-9]|1[0-2])", period):
                raise ValueError("Unexpected non-monthly BLS period")
            year = int(item["year"])
            if not start <= year <= end:
                raise ValueError("BLS observation outside requested range")
            month = f"{year:04d}-{period[1:]}"
            if month in periods:
                raise ValueError("Duplicate BLS observation")
            periods.add(month)
            if month > observed_at.strftime("%Y-%m"):
                raise ValueError("Future BLS observation")
            value = _number(item["value"])
            footnotes = item.get("footnotes", [])
            if not isinstance(footnotes, list) or any(not isinstance(note, dict) for note in footnotes):
                raise ValueError("Malformed BLS footnotes")
            observations.append({
                "series_id": sid,
                "name": metadata.name,
                "reference_month": month,
                "value": value,
                "unit": metadata.unit,
                "seasonal_adjustment": metadata.seasonal_adjustment,
                "footnotes": footnotes,
                "published_at": None,
                "observed_at": observed_at.isoformat(),
                "vintage_kind": "api_snapshot",
            })
        if not periods or not any(
            row["value"] is not None for row in observations if row["series_id"] == sid
        ):
            raise ValueError(f"No usable observations for {sid}")
    if returned != set(BY_ID):
        raise ValueError("Missing requested BLS series")
    observations.sort(key=lambda row: (row["series_id"], row["reference_month"]))
    return {
        "schema_version": "cmr.bls.snapshot.v1",
        "source_id": policy.source_id,
        "source_name": policy.name,
        "source_url": API_URL,
        "rights_evidence": list(policy.evidence),
        "disclaimer": DISCLAIMER,
        "provider_notices": messages,
        "observed_at": observed_at.isoformat(),
        "requested_years": [start, end],
        "raw_sha256": hashlib.sha256(raw).hexdigest(),
        "raw_response_utf8": raw.decode("utf-8"),
        "observations": observations,
    }


def save_snapshot(snapshot: dict, directory: Path) -> Path:
    require_use("bls", Use.COLLECT)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"bls-{uuid.uuid4().hex}.json"
    path = directory / name
    # Stage in the same directory and publish only a completely written snapshot.
    fd, temp = tempfile.mkstemp(prefix=".bls-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return path


def main() -> int:
    year = datetime.now(timezone.utc).year
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-year", type=int, default=year - 2)
    parser.add_argument("--end-year", type=int, default=year)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = fetch_bls(args.start_year, args.end_year)
        snapshot = normalize(raw, args.start_year, args.end_year, datetime.now(timezone.utc))
        path = save_snapshot(snapshot, args.output_dir)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"BLS collection failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"path": str(path), "rows": len(snapshot["observations"]),
                      "observed_at": snapshot["observed_at"], "sha256": snapshot["raw_sha256"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
