"""Discover original BLS releases preserved by FRASER and the Department of Labor."""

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
from urllib.request import Request, urlopen

from cmr_data.indicators import HISTORY_START
from cmr_data.sources import Use, require_use

FRASER = "https://fraser.stlouisfed.org"
DOL = "https://www.dol.gov"
CATALOGS = {
    "cpi": "consumer-price-index-6838",
    "empsit": "employment-situation-144",
    "ppi": "producer-price-indexes-6837",
    "jolts": "job-openings-labor-turnover-9620",
}
MONTHS = {name.lower(): number for number, name in enumerate(month_name) if name}
MAX_DOCUMENT = 8 * 1024 * 1024


@dataclass(frozen=True)
class ArchiveItem:
    family: str
    expected_month: date | None
    url: str


class ArchivePage(HTMLParser):
    def __init__(self, content: bytes):
        super().__init__()
        self.links: list[str] = []
        self.pdf: str | None = None
        self.feed(content.decode("utf-8"))

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        attrs = dict(attributes)
        if tag == "a" and (href := attrs.get("href")):
            self.links.append(href)
        if tag == "meta" and attrs.get("name") == "citation_pdf_url":
            self.pdf = attrs.get("content")


def catalog_items(family: str, page: ArchivePage, start: date, end: date) -> list[ArchiveItem]:
    prefix = f"/title/{CATALOGS[family]}/"
    items = {}
    for link in page.links:
        if not link.startswith(prefix):
            continue
        slug = link.removeprefix(prefix)
        if not re.fullmatch(r"[a-z0-9-]+-\d+", slug):
            continue
        match = re.search(rf"(?:^|-)({'|'.join(MONTHS)})-(\d{{4}})-", slug)
        if not match:
            continue
        month = date(int(match[2]), MONTHS[match[1]], 1)
        if start <= month <= end:
            items[link] = ArchiveItem(family, month, urljoin(FRASER, link))
    return list(items.values())


def official_pdf(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.path.endswith(".pdf"):
        return False
    return (parts.netloc, parts.path.split("/")[1:3]) in (
        ("fraser.stlouisfed.org", ["files", "docs"]),
        ("www.dol.gov", ["newsroom", "economicdata"]),
        ("www.bls.gov", ["news.release", "archives"]),
    )


def fraser_pdf(page: ArchivePage) -> str:
    if not page.pdf:
        raise ValueError("FRASER item has no PDF link")
    parts = urlsplit(page.pdf)
    url = f"{FRASER}/files/{parts.path.lstrip('/')}"
    if parts.netloc != "fraser.stlouisfed.org" or not official_pdf(url):
        raise ValueError("Unexpected FRASER PDF link")
    return url


class Download:
    def __init__(self, should_continue: Callable[[], bool] | None = None) -> None:
        self.last_request: dict[str, float] = {}
        self.should_continue = should_continue

    def __call__(self, url: str) -> bytes:
        host = urlsplit(url).netloc
        # FRASER publishes a ten-second Crawl-delay in robots.txt.
        delay = 10 if host == "fraser.stlouisfed.org" else 1
        elapsed = time.monotonic() - self.last_request.get(host, 0)
        if elapsed < delay:
            time.sleep(delay - elapsed)
        if self.should_continue is not None and not self.should_continue():
            raise PermissionError("BLS collection was disabled")
        require_use("bls", Use.COLLECT)
        self.last_request[host] = time.monotonic()
        request = Request(url, headers={"User-Agent": "CMR-Data/1.0 (+https://crypto-market-reactions.com/)"})
        with urlopen(request, timeout=20) as response:
            if urlsplit(response.url).netloc != urlsplit(url).netloc:
                raise ValueError("Unexpected archive redirect")
            content = response.read(MAX_DOCUMENT + 1)
        if len(content) > MAX_DOCUMENT:
            raise ValueError("Archive document exceeds the configured size limit")
        return content


def archive_items(download: Download, start: date, end: date, *, include_dol: bool) -> list[ArchiveItem]:
    items = []
    if include_dol:
        page = ArchivePage(download(f"{DOL}/newsroom/economicdata"))
        for link in page.links:
            url = urljoin(DOL, link)
            match = re.fullmatch(r"/newsroom/economicdata/(cpi|empsit|ppi|jolts)_\d{8}\.pdf", urlsplit(url).path)
            if match and official_pdf(url):
                items.append(ArchiveItem(match[1], None, url))
    for family, slug in CATALOGS.items():
        for decade in range(start.year // 10 * 10, end.year // 10 * 10 + 1, 10):
            page = ArchivePage(download(f"{FRASER}/title/{slug}?browse={decade}s"))
            items.extend(catalog_items(family, page, start, end))
    return sorted(set(items), key=lambda item: (item.expected_month or end, item.family, item.url), reverse=True)


def item_key(item: ArchiveItem) -> str:
    return f"{item.family}-{urlsplit(item.url).path.rsplit('/', 1)[-1].removesuffix('.pdf')}"


def download_archive(
    directory: Path, start: date, end: date, *, include_dol: bool = True, limit: int | None = None,
    should_continue: Callable[[], bool] | None = None, known_item_urls: set[str] | None = None,
) -> dict:
    require_use("bls", Use.COLLECT)
    directory.mkdir(parents=True, exist_ok=True)
    download = Download(should_continue)
    items = archive_items(download, start, end, include_dol=include_dol)
    counts = {"discovered": len(items), "downloaded": 0, "cached": 0, "failed": 0}
    for item in items:
        if known_item_urls and item.url in known_item_urls:
            counts["cached"] += 1
            continue
        key = item_key(item)
        pdf_path, meta_path = directory / f"{key}.pdf", directory / f"{key}.json"
        if pdf_path.is_file() and meta_path.is_file():
            counts["cached"] += 1
            continue
        if limit is not None and counts["downloaded"] + counts["failed"] >= limit:
            break
        try:
            pdf_url = item.url if official_pdf(item.url) else fraser_pdf(ArchivePage(download(item.url)))
            payload = download(pdf_url)
            if not payload.startswith(b"%PDF-"):
                raise ValueError("Archive did not return a PDF")
            pdf_path.write_bytes(payload)
            metadata = {
                "family": item.family,
                "expected_month": str(item.expected_month) if item.expected_month else None,
                "url": pdf_url,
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
            if isinstance(error, HTTPError) and (error.code in {403, 429} or error.headers.get("Retry-After")):
                break
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--start", type=date.fromisoformat, default=HISTORY_START)
    parser.add_argument("--end", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    parser.add_argument("--limit", type=int)
    parser.add_argument("--fraser-only", action="store_true")
    args = parser.parse_args()
    counts = download_archive(args.directory, args.start, args.end, include_dol=not args.fraser_only,
                              limit=args.limit)
    print(json.dumps(counts), flush=True)
    return int(bool(counts["failed"]))


if __name__ == "__main__":
    raise SystemExit(main())
