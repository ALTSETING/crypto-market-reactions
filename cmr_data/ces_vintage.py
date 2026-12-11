"""Import BLS's published CES over-the-month vintage table."""

from __future__ import annotations

import re
from calendar import month_abbr
from datetime import date, datetime, timezone
from io import BytesIO
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from psycopg2.extras import execute_values

from cmr_data.archive_sources import BLS, Download
from cmr_data.indicators import HISTORY_START
from cmr_data.store import SOURCE, can_collect, save_document

CES_VINTAGE_URL = f"{BLS}/web/empsit/cesvin00.xlsx"
CES_INDICATOR = "nonfarm_payrolls"
# BLS did not issue a standalone Employment Situation for this reference month.
CANCELED_ISSUES = {date(2025, 10, 1)}
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024
MAX_WORKBOOK_BYTES = 300 * 1024 * 1024
MONTH_ABBREVIATIONS = {month: i for i, month in enumerate(month_abbr) if month}


def read_vintages(payload: bytes) -> list[tuple[date, date, int, str]]:
    """Read the agency's cached changes and preserve each BLS cell reference."""
    try:
        with ZipFile(BytesIO(payload)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > MAX_WORKBOOK_BYTES:
                raise ValueError("CES workbook exceeds the configured size limit")
        workbook = load_workbook(BytesIO(payload), read_only=True, data_only=True, keep_links=False)
    except (BadZipFile, DefusedXmlException, InvalidFileException, ParseError) as error:
        raise ValueError("Invalid CES workbook") from error

    try:
        identity = list(workbook["Last Modified Date"].values)
        if [row[0] for row in identity[:2]] != ["Total nonfarm (0000000000)", "(Seasonally Adjusted)"]:
            raise ValueError("Unexpected CES series or adjustment")
        sheet = workbook["OTM Data"]
        dates = list(sheet.iter_rows(min_row=2, max_row=2, values_only=True))[0]
        if dates[0] != "Relating to Period":
            raise ValueError("Missing CES reference-month headings")
        columns = {}
        year = datetime.now(timezone.utc).year
        for column, heading in enumerate(dates[2:], start=2):
            if isinstance(heading, str) and (period := re.fullmatch(r"([A-Z][a-z]{2})_(\d{2})", heading)):
                candidate = year // 100 * 100 + int(period[2])
                month = date(candidate if candidate <= year else candidate - 100, MONTH_ABBREVIATIONS[period[1]], 1)
                if month >= HISTORY_START:
                    columns[column] = month
        if not columns or sorted(set(columns.values())) != list(columns.values()):
            raise ValueError("Invalid CES reference-month headings")

        entries = []
        for line, row in enumerate(sheet.iter_rows(min_row=7, values_only=True), start=7):
            if not isinstance(row[0], datetime) or row[0].day != 1:
                continue
            report = row[0].date()
            for column, reference in columns.items():
                value = row[column]
                # The workbook can include corrected figures in its initial month.
                # The contemporaneous bulletin supplies evidence for the initial value.
                if reference < report and type(value) is int:
                    entries.append((report, reference, value, f"OTM Data!{get_column_letter(column + 1)}{line}"))
        if not entries:
            raise ValueError("No eligible CES historical vintages")
        return entries
    except (DefusedXmlException, ParseError) as error:
        raise ValueError("Invalid CES worksheet") from error
    finally:
        workbook.close()


def collect_vintages(connection, still_enabled) -> dict:
    payload = Download(still_enabled)(CES_VINTAGE_URL, limit=MAX_DOWNLOAD_BYTES)
    retrieved_at = datetime.now(timezone.utc)
    entries = read_vintages(payload)
    counts = {"workbook_values": len(entries), "confirmed": 0, "missing_issue": 0, "conflicts": 0, "inserted": 0}
    missing_issues = set()
    with connection, connection.cursor() as cursor:
        if not can_collect(cursor, lock=True):
            raise PermissionError("BLS collection was disabled")
        cursor.execute(
            """SELECT DISTINCT ON (r.report_month) r.report_month, r.published_on, r.published_at, d.url
               FROM cmr_macro.economic_releases r JOIN cmr_macro.source_documents d ON d.id = r.document_id
               WHERE r.source_id = %s AND r.indicator = 'unemployment_rate' AND r.reference_month = r.report_month
                 AND d.kind = 'news_release' AND cmr_macro.approved_release_url(d.url)
               ORDER BY r.report_month, r.published_on, r.published_at NULLS LAST, r.id""",
            (SOURCE,),
        )
        issues = {month: (day, timestamp, url) for month, day, timestamp, url in cursor}
        cursor.execute(
            """SELECT r.reference_month, r.published_on, r.value
               FROM cmr_macro.economic_releases r JOIN cmr_macro.source_documents d ON d.id = r.document_id
               WHERE r.source_id = %s AND r.indicator = %s AND cmr_macro.approved_release_url(d.url)
               ORDER BY (d.kind = 'news_release')""",
            (SOURCE, CES_INDICATOR),
        )
        existing = {(reference, day): value for reference, day, value in cursor}
        document = save_document(cursor, "ces_vintage", CES_VINTAGE_URL, payload, retrieved_at)
        values = []
        for report, reference, value, cell in entries:
            issue = issues.get(report)
            if not issue:
                counts["missing_issue"] += 1
                missing_issues.add(report)
                continue
            day, timestamp, publication_url = issue
            if (reference, day) in existing:
                result = "confirmed" if existing[reference, day] == value else "conflicts"
                counts[result] += 1
                continue
            values.append((SOURCE, CES_INDICATOR, reference, report, value, day, timestamp, document,
                           f"{cell} · release date from {publication_url}"))
        inserted = execute_values(
            cursor,
            """INSERT INTO cmr_macro.economic_releases
               (source_id, indicator, reference_month, report_month, value, published_on, published_at,
                document_id, locator)
               VALUES %s ON CONFLICT DO NOTHING RETURNING id""",
            values, fetch=True,
        )
    counts["inserted"] = len(inserted)
    counts["missing_issues"] = sorted(issue.isoformat() for issue in missing_issues)
    counts["pending_issues"] = sorted(issue.isoformat() for issue in missing_issues - CANCELED_ISSUES)
    return counts
