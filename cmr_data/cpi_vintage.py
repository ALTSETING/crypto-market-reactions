"""Preserve CPI benchmark workbooks and CMR changes computed from their stated SA indexes."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from urllib.parse import urljoin
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from psycopg2.extras import execute_values

from cmr_data.archive_sources import BLS, ArchivePage, Download
from cmr_data.indicators import HISTORY_START, INDICATORS_BY_CODE, calculate, months_before
from cmr_data.store import SOURCE, can_collect, save_document

CATALOG = f"{BLS}/cpi/tables/seasonal-adjustment/"
ANNUAL_WORKBOOK = re.compile(re.escape(CATALOG) + r"revised-seasonally-adjusted-indexes-(\d{4})[.]xlsx")
SERIES = {INDICATORS_BY_CODE[code].series_id: code for code in ("cpi_mom", "core_cpi_mom")}


def workbook_rows(payload: bytes, year: int) -> list[tuple]:
    try:
        with ZipFile(BytesIO(payload)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 60 * 1024 * 1024:
                raise ValueError("CPI workbook exceeds the configured size limit")
        workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, InvalidFileException) as error:
        raise ValueError("Invalid CPI workbook") from error
    try:
        indexes = {code: {} for code in SERIES.values()}
        sheet = workbook["U_S__CITY_AVG"]
        for row in sheet.iter_rows(min_col=3, max_col=17, values_only=True):
            series, kind, reference_year, *months = row
            code = SERIES.get(series)
            if code is None or kind != "SEASONALLY ADJUSTED INDEX" or not str(reference_year).isdecimal():
                continue
            ref_year = int(reference_year)
            if not year - 4 <= ref_year <= year:
                raise ValueError("CPI workbook contains an unexpected reference year")
            for month, value in enumerate(months, start=1):
                if type(value) not in (int, float):
                    continue
                reference = date(ref_year, month, 1)
                index = Decimal(str(value))
                if index > 0:
                    if reference in indexes[code]:
                        raise ValueError("Duplicate index in CPI workbook")
                    indexes[code][reference] = index
        if not all(indexes.values()):
            raise ValueError("Missing CPI headline or core index")
        rows = []
        for code, values in indexes.items():
            for reference, index in values.items():
                baseline = values.get(months_before(reference, 1))
                if reference >= HISTORY_START and baseline is not None:
                    value = calculate(INDICATORS_BY_CODE[code], index, baseline)
                    rows.append((SOURCE, code, reference, year, value, baseline, index))
        return rows
    finally:
        workbook.close()


def collect_cpi_vintages(connection, still_enabled) -> dict:
    download = Download(still_enabled)
    links = set()
    for path in ArchivePage(download(CATALOG)).links:
        url = urljoin(CATALOG, path)
        if (match := ANNUAL_WORKBOOK.fullmatch(url)) and int(match[1]) >= HISTORY_START.year:
            links.add((int(match[1]), url))
    if not links:
        raise ValueError("No official CPI benchmark workbooks found")
    counts = {"workbooks": 0, "calculated_values": 0, "inserted": 0}
    for year, url in sorted(links):
        payload = download(url)
        received = datetime.now(timezone.utc)
        rows = workbook_rows(payload, year)
        with connection, connection.cursor() as cursor:
            if not can_collect(cursor, lock=True):
                raise PermissionError("BLS collection was disabled")
            document = save_document(cursor, "cpi_seasonal", url, payload, received)
            result = execute_values(
                cursor,
                """INSERT INTO cmr_macro.economic_annual_vintages
                   (source_id, indicator, reference_month, edition_year, value, baseline_index, current_index, document_id)
                   VALUES %s ON CONFLICT DO NOTHING RETURNING document_id""",
                [(*row, document) for row in rows], fetch=True,
            )
        counts["workbooks"] += 1
        counts["calculated_values"] += len(rows)
        counts["inserted"] += len(result)
    return counts
