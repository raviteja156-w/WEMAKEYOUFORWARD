"""Shared by tests/test_control_*.py: a signed-in admin, test accounts and signed Stripe messages (nothing real)."""
import hashlib
import hmac
import json
import time

import pytest

import admin_auth
import app as app_module
import job_store
import seeker_store

BASE = "/" + app_module.ADMIN_PATH
SECRET = "whsec_unit_test"
ALL = sorted(admin_auth.PERMISSIONS)


class Admin:
    """Calls admin pages and APIs. `permissions` and `fresh` (passkey check just done) can be changed in a test."""

    def __init__(self, monkeypatch):
        self.permissions, self.fresh, self.log = list(ALL), True, []
        me = {"id": "a1", "email": "boss@jobflex.test", "name": "Boss", "role": "admin", "status": "active"}
        monkeypatch.setattr(admin_auth, "current_admin", lambda: {**me, "permissions": self.permissions})
        monkeypatch.setattr(admin_auth, "reauth_fresh", lambda: self.fresh)
        monkeypatch.setattr(admin_auth, "audit", lambda event, **kw: self.log.append((event, kw)))
        self.client = app_module.app.test_client()
        with self.client.session_transaction() as s:
            s["_csrf"] = "csrf-test"

    def page(self, path, status=200):
        r = self.client.get(BASE + path)
        assert r.status_code == status, r.get_data(as_text=True)[-600:]
        return r.get_data(as_text=True)

    def post(self, path, body=None, status=200, csrf="csrf-test"):
        r = self.client.post("/api/admin" + path, json=body or {}, headers={"X-CSRF-Token": csrf})
        assert r.status_code == status, r.get_json()
        return r.get_json()


@pytest.fixture
def admin(monkeypatch):
    return Admin(monkeypatch)


@pytest.fixture
def stripe_on(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_unit")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)


def webhook(kind, obj, secret=SECRET):
    """Send an event signed the way Stripe signs it."""
    body = json.dumps({"id": "evt_1", "object": "event", "type": kind, "data": {"object": obj}})
    now = int(time.time())
    sig = hmac.new(secret.encode(), f"{now}.{body}".encode(), hashlib.sha256).hexdigest()
    return app_module.app.test_client().post("/stripe/webhook", data=body, content_type="application/json",
                                             headers={"Stripe-Signature": f"t={now},v1={sig}"})


def job(**fields):
    values = {"title": "Baker", "company": "Bread Pty", "location": "Sydney", "type": "Full-time", "mode": "On-site",
              "experience": "Mid level", "industry": "Technology", "salary_min": 1, "salary_max": 2, "employer_id": 1,
              "status": "Draft", "is_demo": False, "package": "standard", **fields}
    return job_store.create_job(values)


def seeker(email="ada@example.test", name="Ada Test"):
    return seeker_store.create_seeker(email, name)


def sale(job_id, sid="cs_1", cents=2900, days=30, **over):
    """What Stripe reports about a finished checkout of one job ad."""
    return {"id": sid, "object": "checkout.session", "payment_status": "paid", "status": "complete", "currency": "aud",
            "amount_total": cents, "payment_intent": "pi_" + sid,
            "metadata": {"kind": "job_package", "employer_id": "1", "job_id": str(job_id), "package": "standard",
                         "plan_name": "Standard", "unit": str(cents), "days": str(days), "featured": "0",
                         "currency": "aud"}, **over}
