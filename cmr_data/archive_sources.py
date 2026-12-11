"""Discover original BLS reports at official BLS and Department of Labor URLs."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
from calendar import month_name
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

from cmr_data.indicators import HISTORY_START
from cmr_data.sources import Use, require_use

BLS = "https://www.bls.gov"
DOL = "https://www.dol.gov"
ARCHIVE_PATHS = {BLS: "/news.release/archives/", DOL: "/newsroom/economicdata/"}
FAMILIES = ("cpi", "empsit", "ppi", "jolts")
MONTHS = {name.lower(): number for number, name in enumerate(month_name) if name}
MAX_DOCUMENT = 8 * 1024 * 1024
USER_AGENT = "CMR-Data/1.0 (+https://crypto-market-reactions.com/)"
# BLS's May 2021 JOLTS catalog entry links to HTML for both formats.
CATALOG_OMISSIONS = (f"{BLS}/news.release/archives/jolts_07072021.pdf",)


@dataclass(frozen=True)
class ArchiveItem:
    family: str
    issue_date: date
    url: str


class ArchivePage(HTMLParser):
    def __init__(self, content: bytes):
        super().__init__()
        self.links: list[str] = []
        self.feed(content.decode("utf-8"))

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        if tag == "a" and (href := dict(attributes).get("href")):
            self.links.append(href)


def archive_item(url: str) -> ArchiveItem | None:
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    prefix = ARCHIVE_PATHS.get(origin)
    if not prefix or not parts.path.startswith(prefix) or parts.query or parts.fragment:
        return None
    match = re.fullmatch(rf"({'|'.join(FAMILIES)})_(\d{{8}})\.pdf", parts.path.removeprefix(prefix))
    if not match:
        return None
    try:
        issue_date = datetime.strptime(match[2], "%m%d%Y").date()
    except ValueError:
        return None
    return ArchiveItem(match[1], issue_date, url)


def official_pdf(url: str) -> bool:
    return archive_item(url) is not None


class SameOriginRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        old, new = urlsplit(request.full_url), urlsplit(new_url)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            return None
        return super().redirect_request(request, fp, code, message, headers, new_url)


class Download:
    def __init__(self, should_continue: Callable[[], bool] | None = None, *, timeout: float = 20) -> None:
        self.last_request: dict[str, float] = {}
        self.robots: dict[str, RobotFileParser] = {}
        self.opener = build_opener(SameOriginRedirect())
        self.should_continue = should_continue
        self.timeout = timeout

    def fetch(self, url: str, delay: float, limit: int) -> bytes:
        host = urlsplit(url).netloc
        elapsed = time.monotonic() - self.last_request.get(host, 0)
        if elapsed < delay:
            time.sleep(delay - elapsed)
        if self.should_continue is not None and not self.should_continue():
            raise PermissionError("BLS collection was disabled")
        require_use("bls", Use.COLLECT)
        self.last_request[host] = time.monotonic()
        request = Request(url, headers={"User-Agent": USER_AGENT})
        with self.opener.open(request, timeout=self.timeout) as response:
            content = response.read(limit + 1)
        if len(content) > limit:
            raise ValueError("Archive response exceeds the configured size limit")
        return content

    def policy(self, url: str) -> RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in ARCHIVE_PATHS:
            raise ValueError("Unapproved archive origin")
        if origin not in self.robots:
            policy = RobotFileParser()
            try:
                robots = self.fetch(f"{origin}/robots.txt", 1, 512 * 1024)
            except HTTPError as error:
                if error.code not in {404, 410}:
                    raise
                robots = b"User-agent: *\nDisallow:"
            policy.parse(robots.decode("utf-8").splitlines())
            self.robots[origin] = policy
        return self.robots[origin]

    def __call__(self, url: str, *, limit: int = MAX_DOCUMENT) -> bytes:
        policy = self.policy(url)
        if not policy.can_fetch(USER_AGENT, url):
            raise ValueError("Archive URL disallowed by robots.txt")
        rates = policy.request_rate(USER_AGENT)
        delay = max(1, policy.crawl_delay(USER_AGENT) or 0, rates.seconds / rates.requests if rates else 0)
        return self.fetch(url, delay, limit)


def catalog_items(download: Download, url: str, start: date, end: date) -> list[ArchiveItem]:
    items = []
    for link in ArchivePage(download(url)).links:
        if (item := archive_item(urljoin(url, link))) and start <= item.issue_date <= end:
            items.append(item)
    return items


def download_archive(
    directory: Path, start: date, end: date, *, limit: int | None = None,
    should_continue: Callable[[], bool] | None = None, known_item_urls: set[str] | None = None,
    extra_urls: tuple[str, ...] = (),
) -> dict:
    require_use("bls", Use.COLLECT)
    directory.mkdir(parents=True, exist_ok=True)
    download = Download(should_continue)
    counts = {"discovered": 0, "downloaded": 0, "cached": 0, "failed": 0, "unavailable_catalogs": 0}
    items = set()
    for url in (*CATALOG_OMISSIONS, *extra_urls):
        item = archive_item(url)
        if not item:
            raise ValueError("Archive URL must identify an official BLS or DOL PDF")
        if start <= item.issue_date <= end:
            items.add(item)
    catalogs = [f"{DOL}/newsroom/economicdata", *(f"{BLS}/bls/news-release/{family}.htm" for family in FAMILIES)]
    unavailable_origins = set()
    for url in catalogs:
        origin = urlsplit(url).netloc
        if origin in unavailable_origins:
            continue
        try:
            items.update(catalog_items(download, url, start, end))
        except PermissionError:
            raise
        except (OSError, ValueError) as error:
            counts["unavailable_catalogs"] += 1
            print(json.dumps({"archive_catalog": url, "error": type(error).__name__,
                              "http_status": getattr(error, "code", None)}), flush=True)
            if isinstance(error, HTTPError) and (error.code in {401, 403, 429} or error.headers.get("Retry-After")):
                unavailable_origins.add(origin)

    counts["discovered"] = len(items)
    for item in sorted(items, key=lambda entry: (entry.issue_date, entry.url), reverse=True):
        origin = urlsplit(item.url).netloc
        if origin in unavailable_origins:
            continue
        key = f"{origin}-{item.family}-{item.issue_date}"
        pdf_path, meta_path = directory / f"{key}.pdf", directory / f"{key}.json"
        if item.url in (known_item_urls or ()) or (pdf_path.is_file() and meta_path.is_file()):
            counts["cached"] += 1
            continue
        if limit is not None and counts["downloaded"] + counts["failed"] >= limit:
            break
        try:
            payload = download(item.url)
            if not payload.startswith(b"%PDF-"):
                raise ValueError("Archive did not return a PDF")
            pdf_path.write_bytes(payload)
            metadata = {
                "family": item.family,
                "expected_month": None,
                "url": item.url,
                "discovery_url": item.url,
                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                "sha256": hashlib.sha256(payload).hexdigest(),
            }
            meta_path.write_text(json.dumps(metadata), encoding="utf-8")
            counts["downloaded"] += 1
        except PermissionError:
            raise
        except (OSError, ValueError) as error:
            counts["failed"] += 1
            print(json.dumps({"archive": item.url, "error": type(error).__name__,
                              "http_status": getattr(error, "code", None)}), flush=True)
            if isinstance(error, HTTPError) and (error.code in {401, 403, 429} or error.headers.get("Retry-After")):
                unavailable_origins.add(origin)
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=HISTORY_START)
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--limit", type=int)
    parser.add_argument("--url", action="append", default=[], help="Additional official PDF URL")
    args = parser.parse_args()
    counts = download_archive(args.directory, args.start, args.end, limit=args.limit, extra_urls=tuple(args.url))
    print(json.dumps(counts), flush=True)
    return int(bool(counts["failed"] or counts["unavailable_catalogs"]))


if __name__ == "__main__":
    raise SystemExit(main())
