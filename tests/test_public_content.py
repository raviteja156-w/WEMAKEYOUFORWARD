"""Public pages before testing: legal/contact pages, search engine files, no invented figures or old brand name."""
import os
import unittest
from datetime import date
from unittest import mock

import app
import data
import seeker_portal

JOB = {"id": 7, "title": "Nurse", "company": "Zoë & Co", "company_initials": "ZC", "company_color": "#5D4FE0",
       "location": "Perth, WA", "industry": "Healthcare", "type": "Full-time", "mode": "On-site", "featured": False,
       "salary_min": 1, "salary_max": 2, "status": "Approved"}


class PublicContentTests(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.c = app.app.test_client()

    def text(self, url):
        res = self.c.get(url)
        self.assertEqual(res.status_code, 200, url)
        return res.get_data(as_text=True)

    def test_no_old_brand_or_invented_content(self):
        for url in ("/", "/privacy", "/terms", "/contact", "/companies"):
            html = self.text(url)
            for bad in ("NEXORA Pty", "— NEXORA", "nexora.com.au", "681 492 110", "2,400", "98% Match", "Atlassian",
                        "Canva", "demonstration build"):
                self.assertNotIn(bad, html, f"{bad} on {url}")

    def test_footer_links_and_support_address(self):
        html = self.text("/")
        for link in ('href="/privacy"', 'href="/terms"', 'href="/contact"'):
            self.assertIn(link, html)
        self.assertIn("mailto:support@jobflex.com.au", self.text("/contact"))

    def test_home_counts_are_real(self):
        with mock.patch.object(data, "live_jobs", return_value=[]):
            self.assertNotIn('class="home-hero-stats mt-10', self.text("/"))
        with mock.patch.object(data, "live_jobs", return_value=[JOB]):
            self.assertIn("1 live role<", self.text("/"))

    def test_companies_come_from_live_jobs(self):
        with mock.patch.object(data, "live_jobs", return_value=[JOB, {**JOB, "id": 8, "company": "株式会社"}]):
            self.assertIn("/companies/zoe-co", self.text("/companies"))
            self.assertIn("Nurse", self.text("/companies/zoe-co"))
            self.assertIn("Nurse", self.text("/companies/" + app._slug("株式会社")))
        with mock.patch.object(data, "live_jobs", return_value=[]):
            self.assertIn("No companies available yet", self.text("/companies"))
            self.assertEqual(self.c.get("/companies/zoe-co").status_code, 404)

    def test_search_engines_blocked_until_launch(self):
        with mock.patch.dict(os.environ, {"SEARCH_INDEXING": ""}):
            self.assertEqual(self.text("/robots.txt"), "User-agent: *\nDisallow: /\n")
        with mock.patch.dict(os.environ, {"SEARCH_INDEXING": "1", "PUBLIC_BASE_URL": "https://jobflex.com.au"}):
            robots = self.text("/robots.txt")
            self.assertIn("Sitemap: https://jobflex.com.au/sitemap.xml", robots)
            self.assertNotIn(app.ADMIN_PATH, robots)
            with mock.patch.object(data, "live_jobs", return_value=[JOB]):
                self.assertIn("https://jobflex.com.au/jobs/7<", self.text("/sitemap.xml"))
        self.assertEqual(self.c.get("/favicon.ico").status_code, 200)

    def test_progress_chart_uses_real_months(self):
        apps = [{"applied_at": "2026-12-02T01:00:00Z", "status": "Interview"},
                {"applied_at": "2027-01-05T01:00:00Z", "status": "Applied"},
                {"applied_at": "2027-01-06T01:00:00Z", "status": "Applied"},
                {"applied_at": "2026-01-06T01:00:00Z", "status": "Applied"}]
        months = seeker_portal._progress_months(apps, today=date(2027, 1, 20))
        self.assertEqual([(m["label"], m["applied"], m["interviews"]) for m in months],
                         [("Nov", 0, 0), ("Dec", 1, 1), ("Jan", 2, 0)])
        self.assertEqual([m["applied_pct"] for m in months], [0, 50, 100])
        self.assertEqual({m["applied_pct"] for m in seeker_portal._progress_months([], date(2027, 1, 1))}, {0})


if __name__ == "__main__":
    unittest.main()
