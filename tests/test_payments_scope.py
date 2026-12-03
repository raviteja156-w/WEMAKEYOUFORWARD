"""Stripe payment security, admin location scope and CSP. No database or network needed."""
import os
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "t" * 40)
os.environ.setdefault("DATA_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")

from flask import Flask

import geo
import payments
import settings_store


def _session(**over):
    cs = {"id": "cs_test_1", "payment_status": "paid", "status": "complete", "currency": "aud",
          "amount_total": 2900, "metadata": {"kind": payments.KIND_JOB, "employer_id": "7", "job_id": "11", "package": "standard"}}
    cs.update(over)
    return cs


class FulfilmentTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x", "STRIPE_CURRENCY": "aud"})
        self.env.start()
        self.claim = mock.patch.object(payments, "_claim", return_value=True).start()
        self.publish = mock.patch.object(payments, "_publish_job", return_value=True).start()
        self.order = mock.patch.object(payments.job_store, "record_order").start()

    def tearDown(self):
        mock.patch.stopall()
        self.env.stop()

    def test_paid_session_publishes_job(self):
        self.assertEqual(payments.fulfill(_session()), (True, payments.KIND_JOB))
        self.publish.assert_called_once()
        self.order.assert_called_once()

    def test_unpaid_session_is_ignored(self):
        self.assertFalse(payments.fulfill(_session(payment_status="unpaid"))[0])
        self.publish.assert_not_called()

    def test_tampered_amount_is_rejected(self):
        self.assertFalse(payments.fulfill(_session(amount_total=100))[0])
        self.publish.assert_not_called()

    def test_wrong_currency_is_rejected(self):
        self.assertFalse(payments.fulfill(_session(currency="usd"))[0])

    def test_unknown_package_is_rejected(self):
        md = {"kind": payments.KIND_JOB, "employer_id": "7", "job_id": "11", "package": "free-lunch"}
        self.assertFalse(payments.fulfill(_session(metadata=md))[0])

    def test_duplicate_session_is_not_fulfilled_twice(self):
        self.claim.return_value = False                      # already in payments table
        self.assertTrue(payments.fulfill(_session())[0])
        self.publish.assert_not_called()
        self.order.assert_not_called()

    def test_premium_requires_exact_price(self):
        md = {"kind": payments.KIND_PREMIUM, "seeker_id": "3"}
        with mock.patch("seeker_store.update_seeker") as upd:
            self.assertFalse(payments.fulfill(_session(metadata=md, amount_total=1))[0])
            upd.assert_not_called()
            ok, _ = payments.fulfill(_session(metadata=md, amount_total=payments._minor(payments.premium_price())))
            self.assertTrue(ok)
            upd.assert_called_once_with(3, plan="premium")


class WebhookTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(payments.bp)
        self.c = app.test_client()

    def test_webhook_rejects_bad_signature(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x", "STRIPE_WEBHOOK_SECRET": "whsec_abc"}):
            r = self.c.post("/stripe/webhook", data=b'{"type":"checkout.session.completed"}',
                            headers={"Stripe-Signature": "t=1,v1=deadbeef"})
            self.assertEqual(r.status_code, 400)

    def test_webhook_disabled_without_keys(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "", "STRIPE_WEBHOOK_SECRET": ""}):
            self.assertEqual(self.c.post("/stripe/webhook", data=b"{}").status_code, 404)

    def test_enabled_requires_real_key_format(self):
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "pk_live_wrong"}):
            self.assertFalse(payments.enabled())


class LocationScopeTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(geo.bp)
        self.c = app.test_client()
        settings_store._cache.clear()

    def tearDown(self):
        settings_store._cache.clear()
        settings_store._local.clear()

    def test_australia_only(self):
        settings_store.set_location_scope("AU")
        self.assertEqual([c["code"] for c in self.c.get("/api/geo/countries?q=ind").get_json()], [])
        self.assertEqual(self.c.get("/api/geo/states?country=IN").get_json(), [])
        self.assertIn("Melbourne", self.c.get("/api/geo/cities?country=AU&state=Victoria&q=mel").get_json())
        labels = [r["label"] for r in self.c.get("/api/geo/search?q=hyd").get_json()]
        self.assertFalse(any("India" in l for l in labels))
        self.assertEqual(self.c.get("/api/geo/scope").get_json()["country"]["code"], "AU")

    def test_worldwide(self):
        settings_store.set_location_scope("WORLD")
        labels = [r["label"] for r in self.c.get("/api/geo/search?q=hyd").get_json()]
        self.assertTrue(labels[0].startswith("Hyderabad"))
        self.assertIsNone(self.c.get("/api/geo/scope").get_json()["country"])

    def test_rejects_unknown_scope(self):
        self.assertFalse(settings_store.set_location_scope("MARS")[0])


class AppSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module.app
        cls.c = cls.app.test_client()

    def test_csp_allows_inline_ui_and_stripe_only(self):
        csp = self.c.get("/").headers["Content-Security-Policy"]
        self.assertIn("'unsafe-inline'", csp)
        self.assertIn("form-action 'self' https://checkout.stripe.com", csp)
        self.assertIn("object-src 'none'", csp)

    def test_cross_site_api_post_is_blocked(self):
        r = self.c.post("/api/admin/settings/location-scope", json={"scope": "WORLD"},
                        headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)

    def test_scope_api_is_admin_only(self):
        r = self.c.post("/api/admin/settings/location-scope", json={"scope": "WORLD"})
        self.assertEqual(r.status_code, 404)        # admin APIs are invisible to non-admins

    def test_pricing_hidden_from_guests(self):
        r = self.c.get("/pricing")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        self.assertNotIn(b'href="/pricing"', self.c.get("/").data)

    def test_home_has_bigger_logo_and_tagline(self):
        html = self.c.get("/").data.decode()
        self.assertIn("Your next career", html)
        self.assertIn("h-[4.5rem]", html)


if __name__ == "__main__":
    unittest.main()
