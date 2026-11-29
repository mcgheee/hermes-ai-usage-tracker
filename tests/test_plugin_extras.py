"""Plugin API tests for the added providers (offline; no network, no browser)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
sys.path.insert(0, str(DASHBOARD))

spec = importlib.util.spec_from_file_location("test_plugin_api", DASHBOARD / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
sys.modules["test_plugin_api"] = api
spec.loader.exec_module(api)

VENICE = {
    "data": {
        "balances": {"USD": 5, "DIEM": 12.5, "BUNDLED_CREDITS": 74.88334636},
        "accessPermitted": True,
        "apiTier": {"isCharged": True},
    }
}


class VeniceTest(unittest.TestCase):
    def test_details_keep_each_pool_separate(self):
        with patch.object(api, "_venice_key", return_value="key"), \
             patch.object(api, "_get_json", return_value=VENICE):
            quota = api._probe_venice()
        self.assertTrue(quota["available"])
        self.assertEqual(quota["windows"], [])
        self.assertIn("USD balance: $5.00", quota["details"])
        self.assertIn("DIEM remaining: 12.5 DIEM", quota["details"])
        self.assertIn("Bundled credits: $74.88", quota["details"])
        self.assertIn("Pay per use: Yes", quota["details"])

    def test_missing_key_is_explained(self):
        with patch.object(api, "_venice_key", return_value=None):
            quota = api._probe_venice()
        self.assertFalse(quota["available"])
        self.assertIn("VENICE_API_KEY", quota["unavailable_reason"])

    def test_rejected_key_is_reported_not_fatal(self):
        with patch.object(api, "_venice_key", return_value="key"), \
             patch.object(api, "_get_json", side_effect=api._ProbeAuthError("HTTP 401")):
            quota = api._probe_venice()
        self.assertFalse(quota["available"])
        self.assertIn("401", quota["unavailable_reason"])


class BrowserQuotaTest(unittest.TestCase):
    ROW = {
        "state": "ok",
        "metrics": [
            {"label": "Credit balance", "value": "20.10", "unit": "USD"},
            {"label": "Weekly quota remaining", "value": "100", "unit": "%"},
            {"label": "Remaining reset duration", "value": "5d 15h 27m", "unit": ""},
            {"label": "Plan", "value": "Plus", "unit": ""},
            {"label": "End date", "value": "November 27, 2027", "unit": ""},
        ],
        "stale": False,
        "last_success": "2026-11-29T05:10:00+00:00",
        "reason": None,
    }

    def test_opendesign_fields(self):
        quota = api._browser_quota("open-design", dict(self.ROW))
        self.assertTrue(quota["available"])
        self.assertEqual(quota["plan"], "Plus")
        self.assertEqual(quota["windows"][0]["label"], "Weekly")
        self.assertEqual(quota["windows"][0]["remaining_percent"], 100.0)
        self.assertIn("resets in 5d 15h 27m", quota["windows"][0]["detail"])
        self.assertIn("Credit balance: $20.10 USD", quota["details"])
        self.assertIn("Period ends: November 27, 2027", quota["details"])

    def test_honcho_balance_only(self):
        quota = api._browser_quota("honcho", {
            "state": "ok", "metrics": [{"label": "Credit balance", "value": "7.45", "unit": "USD"}],
            "stale": False, "last_success": "2026-11-29T05:10:00+00:00", "reason": None,
        })
        self.assertTrue(quota["available"])
        self.assertEqual(quota["windows"], [])
        self.assertEqual(quota["details"], ["Credit balance: $7.45 USD"])

    def test_sign_in_needed_is_reported(self):
        quota = api._browser_quota("honcho", {
            "state": "login_required", "metrics": [], "stale": True, "last_success": None,
            "reason": "Sign in again with scripts/browser-login honcho.",
        })
        self.assertFalse(quota["available"])
        self.assertIn("sign-in", quota["unavailable_reason"].lower())

    def test_last_good_reading_survives_a_failed_check(self):
        row = dict(self.ROW)
        row.update(state="login_required", reason="Session expired.")
        quota = api._browser_quota("open-design", row)
        self.assertTrue(quota["available"])
        self.assertIn("Latest check: sign-in needed.", quota["details"])


class CatalogTest(unittest.TestCase):
    def test_extra_ids_are_quota_capable_and_labelled(self):
        for pid, label in api._EXTRA_LABELS.items():
            self.assertIn(pid, api._QUOTA_CAPABLE)
            self.assertIn(pid, api._PROBES)
        labels = api._provider_labels()
        self.assertEqual(labels["google-one-ai"], "Google One AI")
        self.assertEqual(labels["venice"], "Venice.ai")


if __name__ == "__main__":
    unittest.main()
