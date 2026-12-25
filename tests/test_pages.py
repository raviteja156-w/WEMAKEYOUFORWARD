"""Automated route and page smoke tests for JOBFLEX."""
import os
import unittest
from unittest import mock
from dotenv import load_dotenv

load_dotenv()
import app


class NexoraPageSmokeTests(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()

    def test_public_pages_return_200(self):
        pages = [
            "/",
            "/jobs",
            "/jobs/1000",
            "/companies",
            "/companies/northlane-digital",
            "/employer/login",
            "/employer/register",
            "/employer/forgot",
            "/seeker/login",
            "/seeker/register",
            "/seeker/forgot",
        ]
        for url in pages:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200, f"Page {url} returned {res.status_code}")

    def test_unauthenticated_protected_routes_redirect(self):
        protected_employer = ["/dashboard/employer", "/post-job", "/checkout", "/applicants", "/employer/setup"]
        for url in protected_employer:
            with self.subTest(url=url):
                client = app.app.test_client()
                res = client.get(url, follow_redirects=False)
                self.assertEqual(res.status_code, 302)
                self.assertIn("/employer/login", res.headers.get("Location", ""))

        protected_seeker = [
            "/dashboard/seeker", "/seeker/profile", "/seeker/resume",
            "/seeker/applications", "/seeker/matches",
            "/seeker/saved", "/seeker/interview-practice", "/seeker/alerts"
        ]
        for url in protected_seeker:
            with self.subTest(url=url):
                client = app.app.test_client()
                res = client.get(url, follow_redirects=False)
                self.assertEqual(res.status_code, 302)
                self.assertIn("/seeker/login", res.headers.get("Location", ""))

    def test_job_seekers_are_never_offered_a_paid_plan(self):
        with self.client.session_transaction() as sess:
            sess["seeker_id"] = 1
        for url in ("/dashboard/seeker", "/seeker/matches", "/seeker/profile", "/seeker/applications", "/seeker/resume",
                    "/seeker/saved", "/seeker/interview-practice", "/seeker/alerts", "/jobs", "/companies"):
            with self.subTest(url=url):
                html = self.client.get(url).get_data(as_text=True).lower()
                for text in ("premium", "seeker/upgrade", "choose your plan", "view plans"):
                    self.assertNotIn(text, html)
        self.assertEqual(self.client.get("/seeker/upgrade").status_code, 404)
        self.assertEqual(self.client.post("/seeker/upgrade", data={"plan": "premium"}).status_code, 404)

    def test_every_match_is_shown(self):
        import data
        jobs = [dict(j, id=9000 + i) for i, j in enumerate([data.live_jobs()[0]] * 7)]
        ranked = [{"job": j, "score": 80, "matched": []} for j in jobs]
        with self.client.session_transaction() as sess:
            sess["seeker_id"] = 1
        with mock.patch("matching.rank_jobs", return_value=ranked):
            html = self.client.get("/seeker/matches").get_data(as_text=True)
        self.assertEqual(html.count("data-apply=\""), 7)

    def test_authenticated_seeker_pages_return_200(self):
        with self.client.session_transaction() as sess:
            sess["seeker_id"] = 1

        seeker_pages = [
            "/dashboard/seeker", "/seeker/profile", "/seeker/resume",
            "/seeker/applications", "/seeker/matches",
            "/seeker/saved", "/seeker/interview-practice", "/seeker/alerts"
        ]
        for url in seeker_pages:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200, f"Seeker page {url} returned {res.status_code}")

    def test_authenticated_employer_pages_return_200(self):
        with self.client.session_transaction() as sess:
            sess.clear()
            sess["employer_id"] = 1

        employer_pages = ["/dashboard/employer", "/post-job", "/checkout", "/applicants", "/employer/setup"]
        for url in employer_pages:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 200, f"Employer page {url} returned {res.status_code}")

    def test_404_page(self):
        res = self.client.get("/non-existent-random-page")
        self.assertEqual(res.status_code, 404)


if __name__ == "__main__":
    unittest.main()
