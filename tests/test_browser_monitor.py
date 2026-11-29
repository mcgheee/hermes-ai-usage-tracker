"""Background monitor tests with an injected reader (no browser is launched)."""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
sys.path.insert(0, str(DASHBOARD))

spec = importlib.util.spec_from_file_location("test_browser_monitor", DASHBOARD / "browser_monitor.py")
monitor_mod = importlib.util.module_from_spec(spec)
sys.modules["test_browser_monitor"] = monitor_mod
spec.loader.exec_module(monitor_mod)

METRICS = [{"label": "Credit balance", "value": "7.45", "unit": "USD"}]


class FakeReader:
    def __init__(self):
        self.calls = []
        self.result = {"state": "ok", "metrics": METRICS, "reason": None}

    def __call__(self, provider):
        self.calls.append(provider)
        return self.result


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {"XDG_STATE_HOME": self.temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.reader = FakeReader()
        self.monitor = monitor_mod.BrowserMonitor(reader=self.reader, interval=3600, stale_after=0, cooldown=10)

    def wait_idle(self, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not any(self.monitor.rows[p]["running"] for p in monitor_mod.PROVIDERS):
                return
            time.sleep(0.02)
        self.fail("monitor did not finish")

    def test_check_runs_without_a_page_and_marks_stale(self):
        self.assertEqual(self.monitor.trigger(force=True), "started")
        self.wait_idle()
        self.assertEqual(sorted(self.reader.calls), ["honcho", "opendesign"])
        row = self.monitor.snapshot("honcho")
        self.assertEqual(row["state"], "ok")
        self.assertEqual(row["metrics"], METRICS)
        self.assertTrue(row["stale"])
        self.assertFalse(row["running"])

    def test_cooldown_coalesces_triggers(self):
        self.monitor.trigger(force=True)
        self.wait_idle()
        self.assertEqual(self.monitor.trigger(), "cooldown")
        self.assertEqual(self.monitor.trigger(force=True), "started")
        self.wait_idle()

    def test_failed_check_keeps_the_last_good_figure(self):
        self.monitor.trigger(force=True)
        self.wait_idle()
        self.reader.result = {"state": "login_required", "metrics": [], "reason": "Sign in again."}
        self.monitor.trigger(force=True)
        self.wait_idle()
        row = self.monitor.snapshot("honcho")
        self.assertEqual(row["state"], "login_required")
        self.assertEqual(row["metrics"], METRICS)  # last good reading survives
        self.assertTrue(row["stale"])

    def test_invalid_reader_output_is_unavailable(self):
        self.reader.result = {"state": "surprise", "metrics": []}
        self.monitor.trigger(force=True)
        self.wait_idle()
        for provider in monitor_mod.PROVIDERS:
            self.assertEqual(self.monitor.snapshot(provider)["state"], "unavailable")


if __name__ == "__main__":
    unittest.main()
