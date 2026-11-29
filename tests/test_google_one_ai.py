"""Google One AI snapshot and quota mapping tests (offline)."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
sys.path.insert(0, str(DASHBOARD))

spec = importlib.util.spec_from_file_location("test_google", DASHBOARD / "google_one_ai.py")
google = importlib.util.module_from_spec(spec)
sys.modules["test_google"] = google
spec.loader.exec_module(google)


class SanitizeTest(unittest.TestCase):
    def test_keeps_only_known_fields_and_drops_epoch_placeholders(self):
        payload = {
            "plan_tier": "Google AI Pro",
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.25, "reset_time": "2026-11-29T07:31:57+00:00"},
                "gemini-weekly": {"remaining_fraction": 0.75, "reset_in_seconds": 594695,
                                 "reset_time": "1970-01-01T00:00:00+00:00"},
                "3p-5h": {"remaining_fraction": 1, "disabled": True},
                "secret": {"remaining_fraction": 0.5},
            },
            "account": {"email": "private@example.com"},
        }
        snap = google.sanitize_snapshot(payload, now=1795929621.0)
        self.assertEqual(snap["plan"], "Google AI Pro")
        self.assertEqual(snap["quota"]["gemini-5h"]["remaining_fraction"], 0.25)
        self.assertIn("reset_time", snap["quota"]["gemini-5h"])
        self.assertNotIn("reset_time", snap["quota"]["gemini-weekly"])
        self.assertEqual(snap["quota"]["3p-5h"]["disabled"], True)
        self.assertNotIn("secret", snap["quota"])
        self.assertNotIn("account", snap)

    def test_invalid_payload_raises(self):
        with self.assertRaises(ValueError):
            google.sanitize_snapshot(["not", "a", "dict"])


class QuotaTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"XDG_CACHE_HOME": self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.path = Path(self.temp.name) / "ai-usage-tracker" / "agy-quota.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, observed_at, **overrides):
        quota = {
            "gemini-5h": {"remaining_fraction": 0.25,
                          "reset_time": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()},
            "gemini-weekly": {"remaining_fraction": 0.75,
                              "reset_time": (datetime.now(timezone.utc) + timedelta(days=6)).isoformat()},
        }
        quota.update(overrides)
        self.path.write_text(json.dumps({"observed_at": observed_at, "plan": "Google AI Pro", "quota": quota}),
                             encoding="utf-8")

    def test_windows_use_remaining_percent(self):
        self.write(time.time())
        result = google.quota()
        self.assertTrue(result["available"])
        self.assertEqual(result["plan"], "Google AI Pro")
        by_label = {w["label"]: w for w in result["windows"]}
        self.assertEqual(by_label["5h window"]["remaining_percent"], 25.0)
        self.assertEqual(by_label["5h window"]["used_percent"], 75.0)
        self.assertEqual(by_label["Weekly"]["remaining_percent"], 75.0)

    def test_stale_snapshot_is_flagged_not_zeroed(self):
        self.write(time.time() - 1800)
        result = google.quota()
        self.assertTrue(result["available"])
        self.assertIn("min old", " ".join(result["details"]))
        self.assertEqual(result["windows"][0]["remaining_percent"], 25.0)

    def test_missing_snapshot_explains_how_to_fix(self):
        result = google.quota()
        self.assertFalse(result["available"])
        self.assertIn("agy", result["unavailable_reason"])


if __name__ == "__main__":
    unittest.main()
