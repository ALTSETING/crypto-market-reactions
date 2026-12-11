"""Read the BLS release calendar and resolve its Eastern wall times."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from cmr_data.archive_sources import BLS

CALENDAR_URL = f"{BLS}/schedule/news_release/bls.ics"
EASTERN = ZoneInfo("America/New_York")
WARSAW = ZoneInfo("Europe/Warsaw")
FAMILIES = {
    "consumer price index": "cpi",
    "employment situation": "empsit",
    "producer price index": "ppi",
    "job openings and labor turnover survey": "jolts",
}


@dataclass(frozen=True)
class CalendarEvent:
    uid: str
    family: str
    scheduled_at: datetime
    sequence: int
    cancelled: bool

    @property
    def issue_on(self):
        return self.scheduled_at.astimezone(EASTERN).date()


def calendar_time(parameters: str, value: str) -> datetime:
    if value.endswith("Z"):
        if parameters:
            raise ValueError("UTC calendar time unexpectedly includes parameters")
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    if parameters not in {";TZID=US-Eastern", ";TZID=America/New_York"}:
        raise ValueError("Unsupported BLS calendar timezone")
    wall = datetime.strptime(value, "%Y%m%dT%H%M%S")
    local = wall.replace(tzinfo=EASTERN)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError("Ambiguous or nonexistent BLS release time")
    return local.astimezone(timezone.utc)


def parse_calendar(payload: bytes) -> list[CalendarEvent]:
    text = re.sub(r"\r?\n[ \t]", "", payload.decode("utf-8-sig")).replace("\r\n", "\n").strip()
    if not text.startswith("BEGIN:VCALENDAR\n") or not text.endswith("\nEND:VCALENDAR"):
        raise ValueError("Incomplete BLS calendar")
    if "PRODID:-//Department of Labor//Bureau of Labor Statistics//EN" not in text.split("\n"):
        raise ValueError("Unexpected calendar publisher")
    events: dict[str, CalendarEvent] = {}
    for block in re.findall(r"^BEGIN:VEVENT\n(.*?)\nEND:VEVENT$", text, flags=re.M | re.S):
        fields = {}
        for line in block.splitlines():
            field, colon, value = line.partition(":")
            name, semicolon, parameters = field.partition(";")
            if colon:
                fields[name] = (semicolon + parameters, value.strip())
        title = fields.get("SUMMARY", ("", ""))[1].lower()
        family = FAMILIES.get(title)
        if not family:
            continue
        uid = fields["UID"][1]
        if not re.fullmatch(r"[A-Za-z0-9._@-]{1,160}", uid):
            raise ValueError("Invalid BLS event identifier")
        event = CalendarEvent(uid, family, calendar_time(*fields["DTSTART"]),
                              int(fields.get("SEQUENCE", ("", "0"))[1]),
                              fields.get("STATUS", ("", ""))[1] == "CANCELLED")
        previous = events.get(uid)
        if previous is None or previous.sequence < event.sequence:
            events[uid] = event
        elif previous.sequence == event.sequence and previous != event:
            raise ValueError("Conflicting BLS event versions")
    if {event.family for event in events.values()} != set(FAMILIES.values()):
        raise ValueError("BLS calendar omits a release program")
    return sorted(events.values(), key=lambda event: event.scheduled_at)
