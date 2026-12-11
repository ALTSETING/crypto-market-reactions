"""Published series and reproducible transformations for the macro dataset."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from cmr_data.bls import BY_ID, SERIES

HISTORY_START = date(2017, 1, 1)


@dataclass(frozen=True)
class Indicator:
    code: str
    name: str
    series_id: str
    unit: str
    lag: int = 0
    percent_change: bool = False

    @property
    def series(self):
        return BY_ID[self.series_id]

    @property
    def methodology(self) -> str:
        if self.percent_change:
            baseline = "t−1" if self.lag == 1 else "t−12"
            level = "earnings" if self.series_id == "CES0500000003" else "index"
            return f"CMR calculation · 100 × ({level}[t] ÷ {level}[{baseline}] − 1) · 2 decimal places"
        if self.lag:
            return "CMR calculation · employment[t] − employment[t−1]"
        return "BLS time-series value"


INDICATORS = (
    Indicator("cpi_mom", "CPI MoM", "CUSR0000SA0", "%", 1, True),
    Indicator("cpi_yoy", "CPI YoY", "CUUR0000SA0", "%", 12, True),
    Indicator("core_cpi_mom", "Core CPI MoM", "CUSR0000SA0L1E", "%", 1, True),
    Indicator("core_cpi_yoy", "Core CPI YoY", "CUUR0000SA0L1E", "%", 12, True),
    Indicator("nonfarm_payrolls", "Nonfarm Payrolls", "CES0000000001", "thousand jobs", 1),
    Indicator("unemployment_rate", "Unemployment Rate", "LNS14000000", "%"),
    Indicator("average_hourly_earnings", "Average Hourly Earnings", "CES0500000003", "USD/hour"),
    Indicator("average_hourly_earnings_mom", "Average Hourly Earnings MoM", "CES0500000003", "%", 1, True),
    Indicator("average_hourly_earnings_yoy", "Average Hourly Earnings YoY", "CES0500000003", "%", 12, True),
    Indicator("ppi_mom", "PPI Final Demand MoM", "WPSFD4", "%", 1, True),
    Indicator("jolts_job_openings", "JOLTS Job Openings", "JTS000000000000000JOL", "thousand positions"),
)
INDICATORS_BY_CODE = {indicator.code: indicator for indicator in INDICATORS}


def raw_code(series_id: str) -> str:
    return f"bls_{series_id.lower()}"


def registry_rows():
    for order, entry in enumerate(INDICATORS, start=1):
        yield (
            "bls", entry.code, entry.name, entry.series_id, entry.unit, entry.series.seasonal_adjustment,
            entry.methodology, True, order,
        )
    for series in SERIES:
        yield (
            "bls", raw_code(series.series_id), series.name, series.series_id, series.unit,
            series.seasonal_adjustment, "BLS monthly series in native units", False, 0,
        )


def months_before(month: date, count: int) -> date:
    year, month_index = divmod(month.year * 12 + month.month - 1 - count, 12)
    return date(year, month_index + 1, 1)


def calculate(indicator: Indicator, current: Decimal | None, baseline: Decimal | None) -> Decimal | None:
    if current is None or not indicator.lag:
        return current
    if baseline is None:
        return None
    if not indicator.percent_change:
        return current - baseline
    if baseline == 0:
        return None
    return ((current / baseline - 1) * 100).quantize(Decimal("0.01"))
