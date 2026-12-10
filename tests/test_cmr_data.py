import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from cmr_data.bls import SERIES, normalize, save_snapshot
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
