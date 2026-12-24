"""Payments confirmed by Stripe's signed message, paid time of job ads, and the admin pages that show them."""
from datetime import timedelta

import pytest

import au_time
import job_store
import payments
import seeker_store
from tests.control_helpers import admin, job, sale, seeker, stripe_on, webhook  # noqa: F401


def rows(fake_db):
    return fake_db.rows["payments"]


def test_webhook_marks_paid_and_puts_the_ad_online_for_30_days(admin, stripe_on, fake_db):
    jid = job()
    assert webhook("checkout.session.completed", sale(jid)).status_code == 200
    ad = job_store.get_job(jid)
    assert ad["status"] == "Approved" and ad["days_left"] == 30
    html = admin.page("/payments")
    assert ">Paid</span>" in html and "$29 AUD" in html and "Baker" in html
    webhook("checkout.session.completed", sale(jid))              # Stripe repeats messages: no second month
    job_store.refresh()
    assert job_store.get_job(jid)["days_left"] == 30 and len(rows(fake_db)) == 1


def test_return_page_alone_is_never_shown_as_paid(admin, stripe_on, fake_db):
    jid = job()
    payments.fulfill(sale(jid))
    assert "Waiting for Stripe</span>" in admin.page("/payments")
    assert "Baker" not in admin.page("/payments?show=paid")
    webhook("checkout.session.completed", sale(jid))
    assert "Baker" in admin.page("/payments?show=paid")
    assert len(rows(fake_db)) == 1


def test_wrong_signature_changes_nothing(admin, stripe_on, fake_db):
    jid = job()
    assert webhook("checkout.session.completed", sale(jid), secret="whsec_wrong").status_code == 400
    assert job_store.get_job(jid)["status"] == "Draft" and not rows(fake_db)


def test_failed_payment_and_refund_are_listed(admin, stripe_on, fake_db):
    jid = job()
    webhook("payment_intent.payment_failed", {"id": "pi_x", "amount": 2900, "currency": "aud",
                                              "metadata": sale(jid)["metadata"]})
    assert "Failed</span>" in admin.page("/payments?show=failed")
    assert job_store.get_job(jid)["status"] == "Draft"
    webhook("checkout.session.completed", sale(jid))
    webhook("charge.refunded", {"id": "ch_1", "payment_intent": "pi_cs_1", "amount": 2900, "amount_refunded": 900})
    html = admin.page("/payments?show=refunded")
    assert "Partly refunded" in html and "$9 given back" in html
    assert "$20" in html                                          # received this month, refund taken off


def test_payment_that_cannot_be_applied_is_asked_for_again(stripe_on, monkeypatch):
    jid = job()
    monkeypatch.setattr(job_store, "go_live", lambda *a, **k: 1 / 0)
    assert webhook("checkout.session.completed", sale(jid)).status_code == 500
    monkeypatch.undo()


def test_price_change_after_checkout_opened_keeps_the_agreed_price(admin, stripe_on):
    jid = job()
    admin.post("/prices/standard", {"name": "Job ad", "price": "99", "days": "7", "active": True})
    assert webhook("checkout.session.completed", sale(jid)).status_code == 200
    assert job_store.get_job(jid)["days_left"] == 30


def test_ended_ad_leaves_the_website_and_can_be_paid_again(client_page, stripe_on):
    past = (job_store._now() - timedelta(days=1)).isoformat()
    jid = job(title="Old Baker", status="Approved", live_from=past, live_until=past)
    assert client_page(f"/jobs/{jid}").status_code == 410
    assert "Old Baker" not in client_page("/jobs").get_data(as_text=True)
    ad = job_store.get_job(jid)
    assert ad["ended"] and job_store.can_pay(ad)
    webhook("checkout.session.completed", sale(jid))
    assert job_store.get_job(jid)["days_left"] == 30


def test_suspended_ad_stays_offline_after_payment(stripe_on):
    jid = job(status="Suspended")
    webhook("checkout.session.completed", sale(jid))
    assert job_store.get_job(jid)["status"] == "Suspended"


@pytest.fixture
def client_page():
    import app as app_module
    return app_module.app.test_client().get


def test_plans_page_shows_due_soon_overdue_and_no_end_date(admin):
    now = job_store._now()
    for title, days in (("Soon ad", 3), ("Late ad", -2), ("Fine ad", 20)):
        job(title=title, status="Approved", live_from=now.isoformat(), live_until=(now + timedelta(days=days)).isoformat())
    who = seeker()
    seeker_store.grant_premium(who, "Premium", None)
    page = {k: admin.page(f"/plans?show={k}") for k in ("soon", "overdue", "ok", "none")}
    assert "Soon ad" in page["soon"] and "Late ad" not in page["soon"]
    assert "Late ad" in page["overdue"] and "Fine ad" in page["ok"]
    assert "Ada Test" in page["none"] and "Paid once, no end date" in page["none"]


def test_admin_changes_a_seekers_plan(admin):
    who = seeker()
    day = au_time.day(job_store._now() + timedelta(days=10))
    admin.post(f"/seekers/{who}/plan", {"plan": "premium", "until": day})
    row = seeker_store.get_seeker(who)
    assert row["plan"] == "premium" and au_time.day(row["plan_until"]) == day
    kept = row["plan_until"]
    admin.post(f"/seekers/{who}/plan", {"plan": "premium", "until": day})
    assert seeker_store.get_seeker(who)["plan_until"] == kept
    admin.post(f"/seekers/{who}/plan", {"plan": "gold"}, 400)
    admin.post(f"/seekers/{who}/plan", {"plan": "premium", "until": "31/12"}, 400)
    admin.post(f"/seekers/{who}/plan", {"plan": "free"})
    assert seeker_store.get_seeker(who)["plan"] == "free"
    admin.post("/seekers/99999/plan", {"plan": "free"}, 404)


def test_premium_ends_by_itself(admin):
    who = seeker()
    seeker_store.grant_premium(who, "Premium", 30)
    past = (job_store._now() - timedelta(days=1)).isoformat()
    seeker_store.update_seeker(who, plan_until=past)
    assert seeker_store.get_seeker(who)["plan"] == "free"
    assert "Ada Test" in admin.page("/plans?show=overdue")


def test_email_search_keeps_the_address_out_of_the_url(admin):
    from tests.control_helpers import BASE
    who = seeker()
    r = admin.client.post(BASE + "/find-seeker", data={"csrf_token": "csrf-test", "to": "plans", "email": "ADA@example.test"})
    assert r.status_code == 302 and f"seeker={who}" in r.location and "@" not in r.location
    admin.permissions = ["payments.view"]
    r = admin.client.post(BASE + "/find-seeker", data={"csrf_token": "csrf-test", "to": "plans", "email": "ada@example.test"})
    assert r.status_code == 403


def test_payments_page_says_so_when_the_database_update_is_missing(admin, monkeypatch):
    import admin_records
    def missing(*a, **k):
        raise type("E", (Exception,), {"code": "42703"})()
    monkeypatch.setattr(admin_records, "_payment_query", missing)
    monkeypatch.setattr(admin_records, "payment_totals", lambda: [])
    assert "migration_008_admin_control.sql" in admin.page("/payments")


# ------------------------------------- a paid order that fails half-way --
def bulk(ids):
    cs = sale(ids[0], "cs_bulk")
    cs["amount_total"] = 2900 * len(ids)
    cs["metadata"] = {**cs["metadata"], "kind": "job_bulk", "job_ids": ",".join(map(str, ids))}
    return cs


@pytest.mark.parametrize("broken", ["record_order", "go_live"])
def test_bulk_order_that_fails_half_way_is_finished_without_giving_anything_twice(admin, stripe_on, fake_db, monkeypatch, broken):
    ids, real, calls = [job(), job(), job()], getattr(job_store, broken), []

    def fails_on_second(*args, **kw):
        calls.append(args)
        if len(calls) == 2:
            raise ConnectionError("database went away")
        return real(*args, **kw)

    monkeypatch.setattr(job_store, broken, fails_on_second)
    assert webhook("checkout.session.completed", bulk(ids)).status_code == 500
    assert "Waiting for Stripe" in admin.page("/payments")
    monkeypatch.setattr(job_store, broken, real)
    assert webhook("checkout.session.completed", bulk(ids)).status_code == 200
    job_store.refresh()
    assert [job_store.get_job(i)["days_left"] for i in ids] == [30, 30, 30]
    assert sorted(o["job_id"] for o in fake_db.rows["job_orders"] if o["job_id"] in ids) == ids
    assert [(r["status"], r["confirmed_by"]) for r in rows(fake_db)] == [("paid", "webhook")]


def test_premium_is_not_added_twice_when_saving_the_payment_failed(stripe_on, fake_db, monkeypatch):
    who, real = seeker(), payments._update_payment
    cs = sale(0, "cs_p", cents=1900)
    cs["metadata"] = {**cs["metadata"], "kind": "seeker_premium", "seeker_id": str(who), "package": "premium"}

    def fails(*args, **kw):
        raise ConnectionError("database went away")

    monkeypatch.setattr(payments, "_update_payment", fails)
    assert webhook("checkout.session.completed", cs).status_code == 500
    until = seeker_store.get_seeker(who)["plan_until"]
    monkeypatch.setattr(payments, "_update_payment", real)
    fake_db.rows["payments"][0]["updated_at"] = "2020-01-01T00:00:00+00:00"        # the abandoned attempt is old
    assert webhook("checkout.session.completed", cs).status_code == 200
    assert until and seeker_store.get_seeker(who)["plan_until"] == until
    assert rows(fake_db)[0]["status"] == "paid"


def test_an_order_being_applied_elsewhere_is_left_alone(stripe_on, fake_db):
    ids = [job(), job()]
    assert payments._claim("cs_bulk", "job_bulk", 58, "aud", employer_id=1, job_id=ids[0], source="webhook") is True
    assert webhook("checkout.session.completed", bulk(ids)).status_code == 500
    assert job_store.get_job(ids[0])["status"] == "Draft"


def test_early_extension_is_not_lost_when_the_first_attempt_failed(stripe_on, fake_db, monkeypatch):
    who, real = seeker(), seeker_store.grant_premium
    seeker_store.grant_premium(who, "Premium", 40)
    before = au_time.parse(seeker_store.get_seeker(who)["plan_until"])
    cs = sale(0, "cs_e", cents=1900)
    cs["metadata"] = {**cs["metadata"], "kind": "seeker_premium", "seeker_id": str(who), "package": "premium"}
    monkeypatch.setattr(seeker_store, "grant_premium", lambda *a: 1 / 0)
    assert webhook("checkout.session.completed", cs).status_code == 500
    monkeypatch.setattr(seeker_store, "grant_premium", real)
    assert webhook("checkout.session.completed", cs).status_code == 200
    assert au_time.parse(seeker_store.get_seeker(who)["plan_until"]) - before == timedelta(days=30)
