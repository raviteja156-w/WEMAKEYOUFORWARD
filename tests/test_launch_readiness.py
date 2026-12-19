"""Launch readiness: testing shortcuts switch off in production, health check, real revenue chart data."""
import os
import unittest
from datetime import date
from unittest import mock

from dotenv import load_dotenv

load_dotenv()
import app  # noqa: E402
import auth_common  # noqa: E402
import job_store  # noqa: E402
import seeker_portal  # noqa: E402

def _table(rows):
    """A query builder whose every step returns itself and whose result is `rows`."""
    q = mock.MagicMock()
    for step in ("select", "order", "gte", "range"):
        getattr(q, step).return_value = q
    q.execute.return_value.data = rows
    return q


SHORTCUTS = [("GET", "/seeker/skip"), ("POST", "/seeker/skip"), ("GET", "/employer/skip"),
             ("POST", "/employer/skip"), ("GET", "/skip-seeker"), ("GET", "/skip-employer"), ("POST", "/api/demo-role")]


class DemoSwitchTests(unittest.TestCase):
    def test_default_follows_production_detection(self):
        with mock.patch.dict(os.environ, {"JOBFLEX_DEMO_MODE": "", "WEBSITE_SITE_NAME": "", "ADMIN_ENV": "",
                                          "SESSION_COOKIE_SECURE": "0"}):
            self.assertTrue(auth_common.demo_enabled())
        with mock.patch.dict(os.environ, {"JOBFLEX_DEMO_MODE": "", "WEBSITE_SITE_NAME": "jobflex-prod"}):
            self.assertFalse(auth_common.demo_enabled())
        with mock.patch.dict(os.environ, {"JOBFLEX_DEMO_MODE": "", "SESSION_COOKIE_SECURE": "1"}):
            self.assertFalse(auth_common.demo_enabled())

    def test_explicit_flag_wins(self):
        with mock.patch.dict(os.environ, {"JOBFLEX_DEMO_MODE": "1", "WEBSITE_SITE_NAME": "jobflex-prod"}):
            self.assertTrue(auth_common.demo_enabled())
        with mock.patch.dict(os.environ, {"JOBFLEX_DEMO_MODE": "0", "WEBSITE_SITE_NAME": ""}):
            self.assertFalse(auth_common.demo_enabled())


class ProductionModeTests(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        patcher = mock.patch.object(auth_common, "demo_enabled", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_shortcut_is_gone(self):
        for method, url in SHORTCUTS:
            with self.subTest(url=url, method=method):
                res = self.client.open(url, method=method, json={"role": "seeker"} if url.startswith("/api") else None)
                self.assertEqual(res.status_code, 404)

    def test_login_pages_show_no_skip_buttons(self):
        for url in ("/seeker/login", "/employer/login"):
            with self.subTest(url=url):
                html = self.client.get(url).get_data(as_text=True)
                self.assertNotIn("data-skip-login", html)
                self.assertNotIn("Testing Phase", html)
                self.assertNotIn('id="demo-switcher"', html)

    def test_home_page_has_no_role_switcher(self):
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('id="demo-switcher"', html)

    def test_no_free_premium_switch(self):
        app.app.config["TESTING"] = False
        try:
            with app.app.app_context(), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("JOBFLEX_DEMO_UPGRADE", None)
                os.environ.pop("NEXORA_DEMO_UPGRADE", None)
                self.assertFalse(seeker_portal._demo_upgrades_enabled())
        finally:
            app.app.config["TESTING"] = True

    def test_database_outage_shows_no_fake_data(self):
        with mock.patch.object(job_store, "get_db", side_effect=RuntimeError("down")):
            self.assertEqual(job_store._load_jobs(), [])
            self.assertEqual(job_store.reports(), [])
            self.assertEqual(job_store.platform_stats(), {"total_users": 0, "employers": 0, "revenue_month": 0})

    def test_sample_jobs_are_hidden(self):
        rows = [{"id": 1, "is_demo": True, "status": "Approved"}, {"id": 2, "is_demo": False, "status": "Approved"}]
        fake = mock.MagicMock()
        fake.table.side_effect = lambda name: _table(rows if name == "jobs" else [])
        with mock.patch.object(job_store, "get_db", return_value=fake):
            self.assertEqual([j["id"] for j in job_store._load_jobs()], [2])


class DemoModeStillWorksTests(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()

    def test_login_page_keeps_skip_buttons_in_demo_mode(self):
        with mock.patch.object(auth_common, "demo_enabled", return_value=True):
            html = self.client.get("/seeker/login").get_data(as_text=True)
        self.assertIn("data-skip-login", html)


class HealthCheckTests(unittest.TestCase):
    def test_healthz_needs_no_database(self):
        client = app.app.test_client()
        with mock.patch.object(job_store, "get_db", side_effect=AssertionError("must not touch the database")):
            res = client.get("/healthz")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"ok": True})
        self.assertEqual(res.headers.get("Cache-Control"), "no-store")


class RevenueTrendTests(unittest.TestCase):
    def _fake_orders(self, rows):
        fake = mock.MagicMock()
        fake.table.return_value = _table(rows)
        return fake

    def test_six_months_ending_this_month_with_real_sums(self):
        today = date.today()
        this_month = today.strftime("%Y-%m")
        rows = [{"amount": 29, "created_at": f"{this_month}-01T10:00:00+00:00"},
                {"amount": "58.00", "created_at": f"{this_month}-02T10:00:00+00:00"},
                {"amount": 999, "created_at": "1999-01-01T00:00:00+00:00"},   # outside the window
                {"amount": 5, "created_at": None}]                           # malformed row is ignored
        with mock.patch.object(job_store, "get_db", return_value=self._fake_orders(rows)):
            trend = job_store.revenue_by_month()
        self.assertEqual(len(trend), 6)
        self.assertEqual(trend[-1], (today.strftime("%b"), 87))
        self.assertEqual(sum(v for _, v in trend), 87)

    def test_months_roll_over_the_year(self):
        class Jan(date):
            @classmethod
            def today(cls):
                return cls(2027, 1, 15)
        with mock.patch.object(job_store, "date", Jan), \
                mock.patch.object(job_store, "get_db", return_value=self._fake_orders([])):
            self.assertEqual([m for m, _ in job_store.revenue_by_month()], ["Aug", "Sep", "Oct", "Nov", "Dec", "Jan"])

    def test_database_error_gives_zero_not_fake_numbers(self):
        with mock.patch.object(job_store, "get_db", side_effect=RuntimeError("down")):
            self.assertTrue(all(v == 0 for _, v in job_store.revenue_by_month()))


if __name__ == "__main__":
    unittest.main()
