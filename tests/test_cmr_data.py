import json
import os
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from openpyxl import Workbook

from cmr_data.archive_sources import official_pdf
from cmr_data.bls import SERIES, normalize, save_snapshot
from cmr_data.calendar import WARSAW, calendar_time, parse_calendar
from cmr_data.ces_vintage import read_vintages
from cmr_data.indicators import INDICATORS_BY_CODE, calculate, months_before
from cmr_data.live import retry_until
from cmr_data.releases import parse_release, ppi_table_values
from cmr_data.sources import Use, require_use


OBSERVED = datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc)


def fixture():
    return {"status": "REQUEST_SUCCEEDED", "message": [], "Results": {"series": [
        {"seriesID": series.series_id, "data": [
            {"year": "2025", "period": "M12", "value": "100.25", "footnotes": [{}]},
            {"year": "2025", "period": "M11", "value": "-", "footnotes": []},
            {"year": "2025", "period": "M13", "value": "123", "footnotes": []},
        ]}
        for series in SERIES
    ]}}


def parse(payload):
    return normalize(json.dumps(payload).encode(), 2025, 2025, OBSERVED)


class CommercialDataTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"CMR_DISABLED_SOURCES": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_rights_gate(self):
        require_use("bls", Use.FREE_DISPLAY)
        require_use("bls", Use.REDISTRIBUTE)
        for source in ("external_consensus", "cex_market", "unknown"):
            for use in Use:
                with self.assertRaises(PermissionError):
                    require_use(source, use)
        with patch.dict(os.environ, {"CMR_DISABLED_SOURCES": "bls"}):
            with self.assertRaises(PermissionError):
                require_use("bls", Use.COLLECT)

    def test_normalization_and_missing_data(self):
        snap = parse(fixture())
        self.assertEqual(len(snap["observations"]), len(SERIES) * 2)
        self.assertEqual(sum(r["value"] is None for r in snap["observations"]), len(SERIES))
        self.assertTrue(all(r["published_at"] is None for r in snap["observations"]))
        self.assertTrue(all(r["vintage_kind"] == "api_snapshot" for r in snap["observations"]))
        self.assertEqual(len(snap["raw_sha256"]), 64)

    def test_incomplete_or_failed_response_rejected(self):
        payload = fixture()
        payload["Results"]["series"].pop()
        with self.assertRaises(ValueError):
            parse(payload)
        payload = fixture()
        payload["status"] = "REQUEST_FAILED"
        with self.assertRaises(ValueError):
            parse(payload)

    def test_only_catalog_warning_is_nonfatal(self):
        payload = fixture()
        payload["message"] = ["Unable to get Catalog Data for series JTS000000000000000JOL"]
        self.assertEqual(parse(payload)["provider_notices"], payload["message"])
        payload["Results"]["series"].pop()
        with self.assertRaises(ValueError):
            parse(payload)
        payload = fixture()
        payload["message"] = ["The daily request threshold has been reached"]
        with self.assertRaises(ValueError):
            parse(payload)

    def test_indicator_formulas_require_exact_prior_month(self):
        cpi = INDICATORS_BY_CODE["cpi_mom"]
        core = INDICATORS_BY_CODE["core_cpi_yoy"]
        payrolls = INDICATORS_BY_CODE["nonfarm_payrolls"]
        self.assertEqual(cpi.series.seasonal_adjustment, "SA")
        self.assertEqual(core.series.seasonal_adjustment, "NSA")
        self.assertEqual(months_before(date(2026, 1, 1), 1), date(2025, 12, 1))
        self.assertEqual(calculate(cpi, Decimal("102.075"), Decimal(100)), Decimal("2.08"))
        self.assertEqual(calculate(payrolls, Decimal(157024), Decimal(157030)), Decimal(-6))
        self.assertIsNone(calculate(cpi, Decimal(100), None))

    def test_press_edition_keeps_embargo_and_published_values(self):
        text = """
USDL-26-1764
8:30 a.m. (ET) Thursday, December 10, 2026
CONSUMER PRICE INDEX – NOVEMBER 2026
The Consumer Price Index for All Urban Consumers (CPI-U) de creased 0.1 percent on a seasonally
adjusted basis in November. Over the last 12 months, the all items index increased 3.7 percent before seasonal adjustment.
The index for all items less food and energyrose 0.2 percent in November.
The all items less food andenergy index rose 2.9 percent over the year.
"""
        release = parse_release("cpi", text, OBSERVED)
        self.assertEqual(release.published_at, datetime(2026, 12, 10, 13, 30, tzinfo=timezone.utc))
        self.assertEqual(release.report_month, date(2026, 11, 1))
        self.assertEqual({value.indicator: value.value for value in release.values}, {
            "cpi_mom": Decimal("-0.1"), "cpi_yoy": Decimal("3.7"),
            "core_cpi_mom": Decimal("0.2"), "core_cpi_yoy": Decimal("2.9"),
        })

    def test_two_month_cpi_change_is_excluded_from_one_month_output(self):
        text = """
USDL-25-1611
December 18, 2025
CONSUMER PRICE INDEX – NOVEMBER 2025
The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.2 percent
over the two months from September to November on a seasonally adjusted basis.
Over the last 12 months, the all items index increased 2.7 percent before seasonal adjustment.
"""
        release = parse_release("cpi", text, OBSERVED)
        self.assertIsNone(release.published_at)
        self.assertEqual([value.indicator for value in release.values], ["cpi_yoy"])

    def test_payroll_revisions_require_the_correct_series_and_month(self):
        text = """
USDL 2      6-0367
8:30 a.m. (ET) Friday, March 6, 2026
THE EMPLOYMENT SITUATION — FEBRUARY 2026
Total nonfarm payroll employment edged down by 92,000 in February, and the unemployment rate
changed little at 4.4 percent, the U.S. Bureau of Labor Statistics reported today.
The change in total nonfarm payroll employment for December was revised down by 65,000,
from +48,000 to -17,000, and the change for January was revised down by 4,000, from +130,000 to +126,000.
"""
        release = parse_release("empsit", text, OBSERVED)
        payrolls = {value.reference_month: value.value for value in release.values if value.indicator == "nonfarm_payrolls"}
        self.assertEqual(payrolls, {date(2025, 12, 1): -17, date(2026, 1, 1): 126, date(2026, 2, 1): -92})

    def test_release_documents_use_only_approved_official_origins(self):
        self.assertTrue(official_pdf("https://www.bls.gov/news.release/archives/jolts_12012026.pdf"))
        self.assertTrue(official_pdf("https://www.dol.gov/newsroom/economicdata/cpi_12102026.pdf"))
        self.assertFalse(official_pdf("https://fraser.stlouisfed.org/files/docs/releases/jolts/jolts_20170316.pdf"))
        self.assertFalse(official_pdf("https://www.dol.gov/newsroom/economicdata/cpi_02312026.pdf"))
        self.assertFalse(official_pdf("https://www.bls.gov.example.test/news.release/archives/jolts_12012026.pdf"))

    def test_release_calendar_uses_latest_sequence_and_resolves_dst(self):
        parts = ["BEGIN:VCALENDAR", "PRODID:-//Department of Labor//Bureau of Labor Statistics//EN"]
        for uid, title, start, sequence in (
            ("cpi", "Consumer Price Index", "20260305T083000", 1),
            ("cpi", "Consumer Price Index", "20260310T083000", 2),
            ("jobs", "Employment Situation", "20260306T083000", 1),
            ("ppi", "Producer Price Index", "20261027T083000", 1),
            ("jolts", "Job Openings and Labor Turnover Survey", "20260303T100000", 1),
        ):
            parts.extend(["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{title}", f"SEQUENCE:{sequence}",
                          f"DTSTART;TZID=US-Eastern:{start}", "END:VEVENT"])
        calendar = {event.family: event for event in parse_calendar("\r\n".join([*parts, "END:VCALENDAR"]).encode())}
        self.assertEqual(calendar["cpi"].scheduled_at.isoformat(), "2026-03-10T12:30:00+00:00")
        self.assertEqual(calendar["cpi"].scheduled_at.astimezone(WARSAW).isoformat(), "2026-03-10T13:30:00+01:00")
        self.assertEqual(calendar["ppi"].scheduled_at.astimezone(WARSAW).isoformat(), "2026-10-27T13:30:00+01:00")
        with self.assertRaises(ValueError):
            calendar_time(";TZID=US-Eastern", "20260308T023000")

    def test_retry_after_is_respected_for_numeric_and_absolute_headers(self):
        url = "https://www.bls.gov/"
        for header in ("120", "Thu, 10 Dec 2026 20:02:00 GMT"):
            error = HTTPError(url, 429, "rate limited", {"Retry-After": header}, None)
            self.assertEqual(retry_until(error, OBSERVED).isoformat(), "2026-12-10T20:02:00+00:00")

    def test_ppi_table_checks_series_and_month_headings(self):
        table = """
Table 1. Producer price index percentage changes and weights for Final Demand-Intermediate Demand
  [October 2026]
  Seasonally adjusted 1-month percent change
  June toJulyp      July toAug.p      Aug. toSept.p      Sept. toOct.p
  Final demand. . . . . . . . . . .   FD  4  100.000  6.5  -0.1  0.1  0.4  1.4  0.3
"""
        values = ppi_table_values(table, date(2026, 10, 1))
        self.assertEqual([(entry.reference_month.month, entry.value) for entry in values], [
            (6, Decimal("-0.1")), (7, Decimal("0.1")), (8, Decimal("0.4")),
            (9, Decimal("1.4")), (10, Decimal("0.3")),
        ])
        self.assertEqual(ppi_table_values(table.replace("Sept. toOct", "Aug. toOct"), date(2026, 10, 1)), [])

    def test_ces_workbook_keeps_published_revisions_and_cell_provenance(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "OTM Data"
        sheet.append([])
        sheet.append(["Relating to Period", None, "Jan_17", "Feb_17", "Mar_17"])
        for column, value in {"A": datetime(2017, 3, 1), "C": 182, "D": "Unavailable", "E": 98}.items():
            sheet[f"{column}7"] = value
        identity = workbook.create_sheet("Last Modified Date")
        identity.append(["Total nonfarm (0000000000)"])
        identity.append(["(Seasonally Adjusted)"])
        payload = BytesIO()
        workbook.save(payload)
        workbook.close()
        self.assertEqual(read_vintages(payload.getvalue()), [(date(2017, 3, 1), date(2017, 1, 1), 182, "OTM Data!C7")])

    def test_duplicate_and_invalid_values_rejected(self):
        payload = fixture()
        data = payload["Results"]["series"][0]["data"]
        data.append(data[0].copy())
        with self.assertRaises(ValueError):
            parse(payload)
        payload = fixture()
        payload["Results"]["series"][0]["data"][0]["value"] = "NaN"
        with self.assertRaises(ValueError):
            parse(payload)

    def test_archive_preserves_captures_and_checks_gate(self):
        snap = parse(fixture())
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            first = save_snapshot(snap, directory)
            second = save_snapshot(snap, directory)
            self.assertNotEqual(first, second)
            self.assertEqual(json.loads(first.read_text(encoding="utf-8")), snap)
            self.assertEqual(len(list(directory.glob("*.json"))), 2)
            with patch.dict(os.environ, {"CMR_DISABLED_SOURCES": "bls"}):
                with self.assertRaises(PermissionError):
                    save_snapshot(snap, directory)


if __name__ == "__main__":
    unittest.main()
