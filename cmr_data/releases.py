"""Extract as-published values from archived BLS news releases."""

from __future__ import annotations

import hashlib
import json
import re
from calendar import month_abbr, month_name
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unicodedata import normalize
from zoneinfo import ZoneInfo

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from cmr_data.archive_sources import MONTHS, archive_item
from cmr_data.indicators import HISTORY_START, months_before

SHORT_MONTHS = {name.lower(): number for number, name in enumerate(month_abbr) if name}
RELEASE_TITLES = {
    "cpi": ("CONSUMER PRICE INDEX",),
    "empsit": ("THE EMPLOYMENT SITUATION", "EMPLOYMENT SITUATION"),
    "ppi": ("PRODUCER PRICE INDEXES", "PRODUCER PRICE INDEX"),
    "jolts": ("JOB OPENINGS AND LABOR TURNOVER",),
}
EXPECTED = {
    "cpi": ("cpi_mom", "cpi_yoy", "core_cpi_mom", "core_cpi_yoy"),
    "empsit": ("nonfarm_payrolls", "unemployment_rate", "average_hourly_earnings"),
    "ppi": ("ppi_mom",),
    "jolts": ("jolts_job_openings",),
}
# BLS identifies these periods as first published in the following month's issue.
COMBINED_ISSUES = {
    ("jolts", date(2025, 12, 9), date(2025, 10, 1)): ("jolts_job_openings",),
    ("empsit", date(2025, 12, 16), date(2025, 11, 1)): ("nonfarm_payrolls", "average_hourly_earnings"),
    ("ppi", date(2026, 1, 14), date(2025, 11, 1)): ("ppi_mom",),
}
COMBINED_ISSUES_SOURCE = "https://www.bls.gov/bls/2025-lapse-revised-release-dates.htm"
DATE_TEXT = rf"({'|'.join(MONTHS)})(\d{{1,2}}),(\d{{4}})"
HEADER_MONTHS = MONTHS | SHORT_MONTHS | {"sept": 9}
MONTH_HEADER = rf"\b({'|'.join(HEADER_MONTHS)})(?:\.)?(?=\s|\d|$)"
NUMBER = r"(?:[+\-−]?(?:\d{1,3}(?:,\d{3})+|\d+)?\.\d+|[+\-−]?\d[\d,]*)"
MISSING = {"-", "--", "–", "—", "NA", "(NA)", "(1)", "(2)"}
CHANGE = rf"(?P<verb>increased|rose|advanced|movedup|edgedup|inchedup|fell|declined|decreased|edgeddown|incheddown|wasunchanged)(?:by)?(?:(?P<value>{NUMBER})percent)?"


@dataclass(frozen=True)
class PublishedValue:
    indicator: str
    reference_month: date
    value: Decimal
    locator: str


@dataclass(frozen=True)
class Release:
    family: str
    report_month: date
    published_on: date
    published_at: datetime | None
    values: tuple[PublishedValue, ...]
    corrected_on: date | None = None
    corrections: tuple[PublishedValue, ...] = ()

    def first_publication_evidence(self, row: PublishedValue) -> str | None:
        indicators = COMBINED_ISSUES.get((self.family, self.published_on, self.report_month), ())
        if row.indicator in indicators and row.reference_month == months_before(self.report_month, 1):
            return COMBINED_ISSUES_SOURCE
        return None


@dataclass(frozen=True)
class ArchiveDocument:
    path: Path
    metadata: dict | None
    digest: str | None
    release: Release | None
    error: tuple[str, str] | None = None


def number(text: str) -> Decimal:
    return Decimal(text.replace(",", "").replace("−", "-").lstrip("$"))


def plain_release_text(text: str) -> str:
    # Some archived PDFs omit the glyph mapping for their news-release text.
    # Only repair the legacy encoding if the embargo heading identifies it.
    if "7UDQVPLVVLRQ\x03RI\x03PDWHULDO" not in text:
        return text
    glyphs = {glyph: chr(glyph + 29) for glyph in range(3, 96) if glyph != ord("\n")}
    return text.translate(glyphs | {0x87: "•", 0xB1: "–"})


def read_release_pdf(payload: bytes, family: str, observed_at: datetime, *, detailed: bool = False) -> Release:
    if not payload.startswith(b"%PDF-"):
        raise ValueError("Unrecognized release document")
    pages = PdfReader(BytesIO(payload)).pages
    limit = {"cpi": 3, "ppi": 1, "empsit": 7, "jolts": 7}[family]
    layout = "\n\f\n".join(page.extract_text(extraction_mode="layout") for page in pages[:limit])
    try:
        release = parse_release(family, layout, observed_at)
    except ValueError as error:
        try:
            excerpt = plain_release_text(pages[0].extract_text())
            release = parse_release(family, excerpt, observed_at)
        except ValueError:
            raise error from None
    if family == "empsit" and release.report_month >= HISTORY_START:
        if not any(row.locator.startswith("Employment Situation Summary Table B") for row in release.values):
            text = layout + "\n\f\n" + "\n\f\n".join(
                page.extract_text(extraction_mode="layout") for page in pages[limit:limit + 4]
            )
            try:
                extra = parse_release(family, text, observed_at)
            except ValueError:
                extra = release
            if len(extra.values) >= len(release.values):
                release = extra
    if detailed and family == "ppi" and release.report_month >= date(2021, 11, 1):
        for page in pages[5:21]:
            details = ppi_table_values(page.extract_text(extraction_mode="layout"), release.report_month)
            if details:
                original = {value.reference_month: value.value for value in release.values}
                if all(value.reference_month not in original or original[value.reference_month] == value.value for value in details):
                    extra = tuple(value for value in details if value.reference_month not in original)
                    release = Release(family, release.report_month, release.published_on, release.published_at, release.values + extra)
                break
    return release


def read_release(payload: bytes, metadata: dict) -> Release:
    item = archive_item(metadata["url"])
    if not item or item.family != metadata["family"]:
        raise ValueError("Unrecognized archive document")
    if metadata.get("sha256") and hashlib.sha256(payload).hexdigest() != metadata["sha256"]:
        raise ValueError("Archive PDF hash changed")
    release = read_release_pdf(payload, item.family, datetime.fromisoformat(metadata["retrieved_at"]), detailed=True)
    if release.published_on != item.issue_date:
        raise ValueError("Archive filename date disagrees with the document")
    if metadata["expected_month"] and str(release.report_month) != metadata["expected_month"]:
        raise ValueError("Archive catalog month disagrees with the document")
    return release


def read_archive_document(path: Path) -> ArchiveDocument:
    try:
        metadata = json.loads(path.read_text(encoding="utf-8"))
        raw = path.with_suffix(".pdf").read_bytes()
        retrieved_at = datetime.fromisoformat(metadata["retrieved_at"])
        digest = hashlib.sha256(raw).hexdigest()
        if (retrieved_at.utcoffset() is None or not archive_item(metadata["url"]) or not raw.startswith(b"%PDF-")
                or (metadata.get("sha256") and digest != metadata["sha256"])):
            raise ValueError("Invalid archive provenance")
    except (OSError, KeyError, TypeError, ValueError) as error:
        return ArchiveDocument(path, None, None, None, (type(error).__name__, str(error)[:160]))
    try:
        return ArchiveDocument(path, metadata, digest, read_release(raw, metadata))
    except (KeyError, TypeError, ValueError, PdfReadError) as error:
        return ArchiveDocument(path, metadata, digest, None, (type(error).__name__, str(error)[:160]))


def spaced(text: str) -> str:
    return r"\s*".join(re.escape(character) for character in text if not character.isspace())


def parse_release(family: str, text: str, retrieved_at: datetime) -> Release:
    heading = re.search(
        rf"(?:{'|'.join(spaced(name) for name in RELEASE_TITLES[family])})\s*[-–—:]\s*"
        rf"({'|'.join(spaced(month) for month in MONTHS)})\s*(\d\s*\d\s*\d\s*\d)",
        text[:4500], flags=re.I,
    )
    if not heading or retrieved_at.utcoffset() is None:
        raise ValueError("Missing or invalid release identity")
    header = text[:heading.start()]
    published = re.search(DATE_TEXT, compact(header), flags=re.I)
    if not published or not re.search(r"U\s*S\s*D\s*L\s*[-–]?\s*\d(?:[ \t]*\d){1,3}\s*[-–]\s*\d(?:[ \t]*\d){2,4}\b", header):
        raise ValueError("Missing BLS publication date or identifier")
    report_month = date(int(compact(heading[2])), MONTHS[compact(heading[1]).lower()], 1)
    published_on = date(int(published[3]), MONTHS[published[1].lower()], int(published[2]))
    if not report_month < published_on <= retrieved_at.date():
        raise ValueError("Unexpected archived publication date")
    clock = re.search(r"\b(\d{1,2}):(\d{2})\s*([ap])\s*\.\s*m\s*\.?\s*\(\s*(ET|EDT|EST)\s*\)", header, flags=re.I)
    published_at = None
    if clock:
        hour = int(clock[1]) % 12 + (12 if clock[3].lower() == "p" else 0)
        local = datetime.combine(published_on, time(hour, int(clock[2])), ZoneInfo("America/New_York"))
        if clock[4].upper() in {"ET", local.tzname()}:
            published_at = local.astimezone(timezone.utc)
    values = EXTRACT[family](text[heading.end():], report_month) if report_month >= HISTORY_START else []
    corrected_on, corrections = None, ()
    if family == "empsit" and "correctedchangeintotalnonfarmemployment" in compact(header).lower():
        # A reissued document may retain the original embargo header even
        # though the corrected payroll values were published on a later date.
        correction = re.search(rf"On{DATE_TEXT},BLScorrectederrors", compact(header), flags=re.I)
        if correction:
            corrected_on = date(int(correction[3]), MONTHS[correction[1].lower()], int(correction[2]))
            if published_on < corrected_on <= retrieved_at.date():
                corrections = tuple(value for value in values if value.indicator == "nonfarm_payrolls"
                                    and value.reference_month >= months_before(report_month, 2)
                                    and value.locator.startswith("Employment Situation Summary Table B"))
        values = [value for value in values if value.indicator != "nonfarm_payrolls"]
    if not values and report_month >= HISTORY_START:
        raise ValueError("No verifiable numeric values in the release")
    return Release(family, report_month, published_on, published_at, tuple(values), corrected_on, corrections)


def table_body(text: str, heading: str, length: int) -> str:
    start = re.search(rf"^[ \t]*{heading}", text, flags=re.I | re.M)
    return text[start.end():start.end() + length] if start else ""


def table_row(table: str, label: str) -> tuple[str, list[Decimal | None]]:
    match = re.search(rf"^[ \t]*{label}\s*(?:\.[ \t]?){{3,}}[ \t]{{2,}}([^\n]+)", table, flags=re.I | re.M)
    if not match:
        return "", []
    cells = match[1].split()
    values = []
    for cell in cells:
        if cell in MISSING:
            values.append(None)
        elif re.fullmatch(rf"\$?(?:{NUMBER})(?:\([a-z0-9]+\)|p)?", cell, flags=re.I):
            values.append(number(re.sub(r"\([a-z0-9]+\)|p$", "", cell, flags=re.I)))
        else:
            return "", []
    return table[:match.start()], values


def table_months(header: str, report: date, count: int) -> list[date]:
    tokens = re.findall(MONTH_HEADER, header, flags=re.I)
    if len(tokens) != count or not tokens or HEADER_MONTHS[tokens[-1].lower()] != report.month:
        return []
    result = [report]
    for token in reversed(tokens[:-1]):
        previous = result[-1]
        lag = (previous.month - HEADER_MONTHS[token.lower()]) % 12 or 12
        result.append(months_before(previous, lag))
    if result[0].year - result[-1].year > 1:
        return []
    return list(reversed(result))


def values_for(indicator: str, months: list[date], values: list[Decimal | None], locator: str) -> list[PublishedValue]:
    return [PublishedValue(indicator, month, value, locator)
            for month, value in zip(months, values)
            if value is not None and month >= HISTORY_START]


def compact(text: str) -> str:
    # PDF layout extraction can split words and numbers or remove their spaces.
    return re.sub(r"\s+", "", text.replace("‐", "-"))


def match_change(text: str, pattern: str) -> Decimal | None:
    match = re.search(pattern, text, flags=re.I)
    if not match:
        return None
    verb, value = match["verb"].lower(), match["value"]
    if verb == "wasunchanged":
        return Decimal(0)
    if value is None:
        return None
    result = number(value)
    return -abs(result) if verb in {"fell", "declined", "decreased", "edgeddown", "incheddown"} else result


def cpi_values(text: str, report: date) -> list[PublishedValue]:
    table = table_body(text, r"Table A\.\s*Percent changes in CPI", 6500)
    summary = compact(text.split("\f", 1)[0])[:2500]
    month = month_name[report.month]
    prior = month_name[months_before(report, 1).month]
    result = []
    for base, label, subject in (
        ("cpi", "All items", r"TheConsumerPriceIndexforAllUrbanConsumers\(CPI-U\)"),
        ("core_cpi", "All items less food and energy", r"Theindexforallitemslessfoodandenergy"),
    ):
        prefix, cells = table_row(table, label)
        # A final heading repeating the report month identifies the NSA annual-change column.
        nsa = re.search(r"\b(?:ended|ending)\s+(?:[A-Za-z]+\.?\s*)?\d{4}", prefix, flags=re.I)
        month_tokens = re.findall(MONTH_HEADER, prefix[:nsa.start()] if nsa else prefix, flags=re.I)
        dates = table_months(" ".join(month_tokens), report, len(cells) - 1) if nsa else []
        if dates:
            result.extend(values_for(f"{base}_mom", dates, cells[:-1], "CPI Table A · SA one-month change"))
            result.extend(values_for(f"{base}_yoy", [report], cells[-1:], "CPI Table A · NSA 12-month change"))
            continue
        monthly_context = rf"(?:in{month}|for{month}|overthemonth|forthe(?:second|third|fourth|fifth|sixth)consecutivemonth|after(?:rising|falling|increasing|declining|beingunchanged)(?:{NUMBER}percent)?in{prior})"
        mom = match_change(
            summary,
            rf"{subject}{CHANGE}(?:(?:,?onaseasonallyadjustedbasis,?)?{monthly_context}"
            r"|onaseasonallyadjustedbasis(?=,|\.))",
        )
        nsa_all = r"(?:Overthelast12months,?theallitemsindex|Theallitemsindex)"
        nsa_core = r"(?:Theindexforallitemslessfoodandenergy|Theallitemslessfoodandenergyindex)"
        nsa_subject = nsa_all if base == "cpi" else nsa_core
        yoy = match_change(
            summary,
            rf"{nsa_subject}(?:also)?{CHANGE}(?:beforeseasonaladjustment|(?:over|for)the(?:last|past)?12-?months|overtheyear|,thelargest12-?month(?:change|increase|decline))",
        )
        if base == "core_cpi" and yoy is None:
            unchanged = re.search(
                rf"The12-?monthchangeintheindexforallitemslessfoodandenergyremainedat({NUMBER})percent",
                summary, flags=re.I,
            )
            if unchanged:
                yoy = number(unchanged[1])
        result.extend(values_for(f"{base}_mom", [report], [mom], "CPI release summary · SA one-month change"))
        result.extend(values_for(f"{base}_yoy", [report], [yoy], "CPI release summary · NSA 12-month change"))
    return result


def employment_values(text: str, report: date) -> list[PublishedValue]:
    household = table_body(text, r"Summary table A\.\s*Household data,\s*seasonally adjusted", 9300)
    establishment = table_body(text, r"Summary table B\.\s*Establishment data,\s*seasonally adjusted", 21000)
    prefix, payroll = table_row(establishment, "Total nonfarm")
    months = table_months(prefix, report, len(payroll))
    result = values_for("nonfarm_payrolls", months, payroll, "Employment Situation Summary Table B · monthly change")
    prefix, rate = table_row(household, "Unemployment rate")
    months_a = [months_before(report, lag) for lag in (12, 2, 1, 0)]
    header_months = Counter(HEADER_MONTHS[m.lower()] for m in re.findall(MONTH_HEADER, prefix, flags=re.I))
    expected_months = Counter(month.month for month in months_a + months_a[-2:])
    if len(rate) != 5 or header_months != expected_months:
        months_a = []
    result.extend(values_for("unemployment_rate", months_a, rate[:-1], "Employment Situation Summary Table A"))
    _, earnings = table_row(establishment, "Average hourly earnings")
    if len(earnings) == len(months):
        result.extend(values_for("average_hourly_earnings", months, earnings, "Employment Situation Summary Table B · all private employees"))
    summary = compact(text)[:11000]
    report_name = month_name[report.month]
    first_paragraph = summary[:summary.lower().find("reportedtoday") + len("reportedtoday")] if "reportedtoday" in summary.lower() else ""
    nfp = re.search(
        rf"Totalnonfarmpayrollemployment(?:"
        rf"(?P<verb>rose|increased|declined|decreased|fell|edgedup|edgeddown)by(?P<change>{NUMBER})in{report_name}"
        rf"|(?:changedlittle|wasessentiallyunchanged|waslittlechanged)in{report_name}\((?P<parenthetical>{NUMBER})\))",
        summary[:4500], flags=re.I,
    )
    rate_match = re.search(rf"unemploymentrate(?:was|remained|changedlittle|held|edgedup|edgeddown|rose|declined|fell|decreased|increased)[a-z]{{0,28}}?(?P<rate>{NUMBER})percent",
                           first_paragraph, flags=re.I)
    earnings_match = re.search(
        rf"averagehourlyearnings(?:for|of)allemployeesonprivatenonfarmpayrolls[^$]{{0,110}}\$(?P<earnings>{NUMBER})",
        summary, flags=re.I,
    )
    current_codes = {entry.indicator for entry in result if entry.reference_month == report}
    if nfp and "nonfarm_payrolls" not in current_codes:
        value = number(nfp["change"] or nfp["parenthetical"]) / 1000
        if nfp["verb"] and nfp["verb"].lower() in {"declined", "decreased", "fell", "edgeddown"}:
            value = -abs(value)
        result.extend(values_for("nonfarm_payrolls", [report], [value], "Employment Situation release summary"))
    if rate_match and "unemployment_rate" not in current_codes:
        result.extend(values_for("unemployment_rate", [report], [number(rate_match["rate"])], "Employment Situation release summary"))
    if earnings_match and "average_hourly_earnings" not in current_codes:
        result.extend(values_for("average_hourly_earnings", [report], [number(earnings_match["earnings"])], "Employment Situation · private payroll earnings"))
    for lag in (1, 2):
        prior = months_before(report, lag)
        if any(entry.indicator == "nonfarm_payrolls" and entry.reference_month == prior for entry in result):
            continue
        revised = re.search(rf"(?:thechange(?:intotalnonfarmpayrollemployment)?for){month_name[prior.month]}wasrevised(?:up|down)by{NUMBER},from{NUMBER}to(?P<value>{NUMBER})",
                            summary, flags=re.I)
        if revised:
            result.extend(values_for("nonfarm_payrolls", [prior], [number(revised["value"]) / 1000], "Employment Situation · revisions in release text"))
    return result


def ppi_values(text: str, report: date) -> list[PublishedValue]:
    summary = compact(text.split("\f", 1)[0])[:1000]
    summary = re.split(r"Leadingthe|Chart1\.", summary, maxsplit=1, flags=re.I)[0]
    target_month = month_name[report.month]
    result = []
    if "seasonallyadjusted" in summary.lower():
        value = match_change(summary, rf"(?:The)?ProducerPriceIndexforfinaldemand{CHANGE}in{target_month}")
        result.extend(values_for("ppi_mom", [report], [value], "PPI release summary · SA final demand"))
        for lag in (1, 2):
            prior = months_before(report, lag)
            month = month_name[prior.month]
            value = match_change(
                summary, rf"(?:Finaldemandprices(?:also)?|and){CHANGE}in{month}(?:{prior.year})?(?=,|\.|and|\()",
            )
            result.extend(values_for("ppi_mom", [prior], [value], "PPI release summary · SA previous-month value"))
    return result


def ppi_table_values(text: str, report: date) -> list[PublishedValue]:
    text = normalize("NFKC", text)
    if not re.search(r"Table 1\.\s*Producer price index percentage changes and weights for Final Demand", text, re.I):
        return []
    if not re.search(rf"\[\s*{month_name[report.month]}\s+{report.year}\s*\]", text, re.I):
        return []
    row = re.search(r"^[ \t]*Final demand[ \t]*(?:\.[ \t]?){3,}[ \t]{2,}(FD\s+4\s+[^\n]+)", text, re.M | re.I)
    if not row:
        return []
    prefix = text[:row.start()]
    if not re.search(r"Seasonally adjusted 1-month percent change", prefix, re.I):
        return []
    # Since November 2021 the SA section reports five monthly changes.
    # Check the four adjacent headings after the first column's wrapped label.
    dates = [months_before(report, lag) for lag in (4, 3, 2, 1, 0)]
    names = "|".join(HEADER_MONTHS)
    pairs = re.findall(rf"\b({names})\.?\s*to\s*({names})(?:\.|p|\s|$)", prefix, re.I)
    months = [(HEADER_MONTHS[left.lower()], HEADER_MONTHS[right.lower()]) for left, right in pairs]
    expected = [(left.month, right.month) for left, right in zip(dates, dates[1:])]
    cells = row[1].split()
    if months[-4:] != expected or len(cells) != 9:
        return []
    if any(cell not in MISSING and not re.fullmatch(NUMBER, cell) for cell in cells[-5:]):
        return []
    values = [None if cell in MISSING else number(cell) for cell in cells[-5:]]
    return values_for("ppi_mom", dates, values, "PPI Table 1 · FD 4 seasonally adjusted monthly change")


def jolts_values(text: str, report: date) -> list[PublishedValue]:
    for title, groups in (
        (r"Table A\.\s*Job openings,\s*hires,\s*and total separations by industry,\s*seasonally adjusted", 3),
        (r"Table 1\.\s*Job openings levels and rates by industry and region,\s*seasonally adjusted", 2),
    ):
        table = table_body(text, title, 4800)
        prefix, cells = table_row(table, r"Total(?:\s+nonfarm)?")
        if not cells or len(cells) % groups:
            continue
        count = len(cells) // groups
        tokens = re.findall(MONTH_HEADER, prefix, flags=re.I)
        if len(tokens) < count:
            continue
        months = table_months(" ".join(tokens[:count]), report, count)
        if months:
            return values_for("jolts_job_openings", months, cells[:count], "JOLTS · total nonfarm job openings levels (SA)")
    return []


EXTRACT = {"cpi": cpi_values, "empsit": employment_values, "ppi": ppi_values, "jolts": jolts_values}
