"""Parser tests against a real Chromium DOM (synthetic, offline pages).

Run with the browser runtime:
    ~/.local/share/ai-usage-tracker/browser-runtime/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parent.parent / "dashboard"
sys.path.insert(0, str(DASHBOARD))

try:
    from playwright.sync_api import sync_playwright  # type: ignore
except ImportError:  # pragma: no cover - skipped without the runtime
    sync_playwright = None

import browser_reader  # noqa: E402


def _loader(name):
    spec = importlib.util.spec_from_file_location(f"test_extras_{name}", DASHBOARD / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BALANCE = """<!doctype html><html><body><main>
<section data-card><span>CREDIT BALANCE</span><strong>$7.45</strong></section>
<section data-card><span>CREDITS</span><strong>$99.00</strong></section>
</main></body></html>"""

HONCHO = """<!doctype html><html><body><main>
<section data-card><span>CREDIT BALANCE</span><strong>$7.45</strong></section>
<section data-card><span>Plan</span><span>Free</span></section>
</main></body></html>"""

HONCHO_AMBIGUOUS = """<!doctype html><html><body><main>
<section data-card><span>CREDIT BALANCE</span><span>$7.45</span><span>$99.00</span></section>
</main></body></html>"""

OPENDESIGN = """<!doctype html><html><body><main>
<section data-card><span>Credits</span><strong>$20.10</strong></section>
<section data-card><span>Weekly limit</span><b>100% left</b><span>Resets in 5d 15h 27m</span></section>
<section data-card><span>Plus</span><span>This period ends on November 27, 2027.</span></section>
</main></body></html>"""

OPENDESIGN_LIVE = """<!doctype html><html><body><main>
<section data-card><h2>Creditsⓘ</h2><div><strong>$20.10</strong><button>Top up</button></div>
  <p>Auto top-up</p></section>
<section data-card><div>Weekly limit<b>99% left</b><span>Resets in 5d 14h 17m</span></div>
  <h3>Coding Plan</h3></section>
<section data-card><span>Plus</span><span>This period ends on November 27, 2027.</span></section>
</main></body></html>"""

HONCHO_TOPUP = """<!doctype html><html><body><main>
<section data-card><p>Credit balance</p><p>$6.87</p><span>usd</span></section>
<section data-card><p>Credit details</p>
  <div><button>$5</button><button>$10</button><button>$25</button><button>$50</button><button>$100</button></div>
</section>
</main></body></html>"""


def _chrome():
    return browser_reader.chrome_binary()


@unittest.skipIf(sync_playwright is None, "playwright is not installed in this interpreter")
@unittest.skipIf(_chrome() is None, "Google Chrome is not installed")
class ParserTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._pw = sync_playwright().start()
        cls.browser = cls._pw.chromium.launch(executable_path=_chrome(), headless=True)
        cls.parser = (DASHBOARD / "billing_parser.js").read_text(encoding="utf-8").split("if (typeof module")[0]

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls._pw.stop()

    def parse(self, html: str, provider: str):
        page = self.browser.new_page()
        try:
            page.set_content(html)
            return page.evaluate("(" + self.parser + ")", provider)
        finally:
            page.close()

    def test_honcho_credit_balance(self):
        metrics = self.parse(HONCHO, "honcho")
        self.assertEqual(metrics, [{"label": "Credit balance", "value": "7.45", "unit": "USD"}])

    def test_honcho_ignores_second_balance_in_same_card(self):
        self.assertEqual(self.parse(HONCHO_AMBIGUOUS, "honcho"), [])

    def test_opendesign_balance_quota_plan_and_end(self):
        metrics = {m["label"]: m for m in self.parse(OPENDESIGN, "opendesign")}
        self.assertEqual(metrics["Credit balance"], {"label": "Credit balance", "value": "20.10", "unit": "USD"})
        self.assertEqual(metrics["Weekly quota remaining"], {"label": "Weekly quota remaining", "value": "100", "unit": "%"})
        self.assertEqual(metrics["Remaining reset duration"], {"label": "Remaining reset duration", "value": "5d 15h 27m", "unit": ""})
        self.assertEqual(metrics["Plan"], {"label": "Plan", "value": "Plus", "unit": ""})
        self.assertEqual(metrics["End date"], {"label": "End date", "value": "November 27, 2027", "unit": ""})

    def test_opendesign_live_markup_decorated_label_and_merged_weekly(self):
        metrics = {m["label"]: m for m in self.parse(OPENDESIGN_LIVE, "opendesign")}
        self.assertEqual(metrics["Credit balance"]["value"], "20.10")
        self.assertEqual(metrics["Weekly quota remaining"]["value"], "99")
        self.assertEqual(metrics["Remaining reset duration"]["value"], "5d 14h 17m")
        self.assertEqual(metrics["Plan"]["value"], "Plus")

    def test_honcho_topup_buttons_do_not_conflict_with_the_balance(self):
        metrics = self.parse(HONCHO_TOPUP, "honcho")
        self.assertEqual(metrics, [{"label": "Credit balance", "value": "6.87", "unit": "USD"}])

    def test_unknown_page_yields_nothing(self):
        self.assertEqual(self.parse(BALANCE.replace("CREDIT BALANCE", "BALANCE"), "honcho"), [])


class UrlStateTest(unittest.TestCase):
    def test_approved_requires_exact_target(self):
        target = "https://app.honcho.dev/billing"
        self.assertEqual(browser_reader._url_state(target, "honcho", target), "approved")
        self.assertEqual(browser_reader._url_state(target + "#x", "honcho", target), "unavailable")
        self.assertEqual(browser_reader._url_state("https://evil.example/billing", "honcho", target), "unavailable")

    def test_login_redirect_is_reported(self):
        target = "https://app.honcho.dev/billing"
        self.assertEqual(
            browser_reader._url_state("https://app.honcho.dev/login?next=/billing", "honcho", target),
            "login_required",
        )

    def test_opendesign_needs_a_workspace_selector(self):
        old = {k: os.environ.get(k) for k in (
            "AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE", "AI_MONITOR_OPENDESIGN_WORKSPACE", "XDG_CONFIG_HOME")}
        with tempfile.TemporaryDirectory() as config_home:
            try:
                for key in old:
                    os.environ.pop(key, None)
                os.environ["XDG_CONFIG_HOME"] = config_home
                self.assertIsNone(browser_reader.target("opendesign"))
                os.environ["AI_USAGE_TRACKER_OPENDESIGN_WORKSPACE"] = "wuc8venj5ffze35ontrc7xup"
                self.assertEqual(
                    browser_reader.target("opendesign"),
                    "https://open-design.ai/cloud/dashboard?workspaceId=wuc8venj5ffze35ontrc7xup",
                )
            finally:
                for key, value in old.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
