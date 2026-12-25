"""Payments confirmed by Stripe's signed message, paid time of job ads, and the admin pages that show them."""
from datetime import timedelta

import pytest

import au_time
import job_store
import payments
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


def test_plans_page_shows_due_soon_overdue_and_on_time(admin):
    now = job_store._now()
    for title, days in (("Soon ad", 3), ("Late ad", -2), ("Fine ad", 20)):
        job(title=title, status="Approved", live_from=(now - timedelta(days=9)).isoformat(),
            live_until=(now + timedelta(days=days)).isoformat())
    page = {k: admin.page(f"/plans?show={k}") for k in ("soon", "overdue", "ok")}
    assert "Soon ad" in page["soon"] and "Late ad" not in page["soon"]
    assert "Late ad" in page["overdue"] and "Fine ad" in page["ok"]


def test_the_employers_own_closing_date_ends_the_ad_sooner(stripe_on):
    day = (job_store._now() + timedelta(days=10)).date().isoformat()
    jid = job(closing_date=day)
    webhook("checkout.session.completed", sale(jid))
    ad = job_store.get_job(jid)
    assert ad["closing_date"] == day and 10 <= ad["days_left"] <= 11


def test_existing_ad_gets_its_new_days_although_its_old_closing_date_is_over():
    now = job_store._now()                      # what migration_008_admin_control does with ads that are online
    jid = job(status="Approved", closing_date="2026-01-31", live_from=now.isoformat(),
              live_until=(now + timedelta(days=30)).isoformat())
    ad = job_store.get_job(jid)
    assert ad["status"] == "Approved" and ad["days_left"] == 30 and ad["closing_date"] > "2026-01-31"


def test_paying_early_adds_days_to_a_live_ad_and_is_not_a_new_job(stripe_on):
    now = job_store._now()
    end = now + timedelta(days=3)
    jid = job(status="Approved", live_from=(now - timedelta(days=27)).isoformat(), live_until=end.isoformat(),
              published_at=(now - timedelta(days=27)).isoformat(), closing_date=au_time.day(end))
    webhook("checkout.session.completed", sale(jid))
    ad = job_store.get_job(jid)
    assert ad["days_left"] == 33 and ad["posted_days_ago"] == 27


@pytest.mark.parametrize("columns", ["MIGRATION_008_COLUMNS", "MIGRATION_008_ADMIN_COLUMNS", "both"])
def test_a_paid_job_goes_online_when_a_database_file_was_not_run(stripe_on, fake_db, columns):
    from tests import fake_supabase as fs
    jid = job()
    fake_db.missing_columns = (fs.MIGRATION_008_COLUMNS | fs.MIGRATION_008_ADMIN_COLUMNS if columns == "both"
                               else getattr(fs, columns))
    for table, column in fake_db.missing_columns:
        for row in fake_db.rows[table]:
            row.pop(column, None)
    try:
        for _ in range(2):
            assert webhook("checkout.session.completed", sale(jid)).status_code == 200
        ad = job_store.get_job(jid)
        assert ad["status"] == "Approved" and 30 <= ad["days_left"] <= 31
        assert [r["status"] for r in rows(fake_db)] == ["paid"]
    finally:
        fake_db.missing_columns = set()


def test_email_search_keeps_the_address_out_of_the_url(admin):
    from tests.control_helpers import BASE
    who = seeker()
    r = admin.client.post(BASE + "/find-seeker", data={"csrf_token": "csrf-test", "email": "ADA@example.test"})
    assert r.status_code == 302 and f"seeker={who}" in r.location and "@" not in r.location
    admin.permissions = ["payments.view"]
    r = admin.client.post(BASE + "/find-seeker", data={"csrf_token": "csrf-test", "email": "ada@example.test"})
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
    assert "Paid, but the job is not online" in admin.page("/payments")
    monkeypatch.setattr(job_store, broken, real)
    assert webhook("checkout.session.completed", bulk(ids)).status_code == 200
    job_store.refresh()
    assert [job_store.get_job(i)["days_left"] for i in ids] == [30, 30, 30]
    assert sorted(o["job_id"] for o in fake_db.rows["job_orders"] if o["job_id"] in ids) == ids
    assert [(r["status"], r["confirmed_by"]) for r in rows(fake_db)] == [("paid", "webhook")]


def test_an_order_being_applied_elsewhere_is_left_alone(stripe_on, monkeypatch):
    monkeypatch.setattr(payments, "WAIT_SECONDS", 0)
    ids = [job(), job()]
    assert payments._claim("cs_bulk", "job_bulk", 58, "aud", employer_id=1, job_id=ids[0])
    assert webhook("checkout.session.completed", bulk(ids)).status_code == 500
    assert job_store.get_job(ids[0])["status"] == "Draft"


def test_a_repeated_message_after_a_refund_changes_nothing(stripe_on, fake_db):
    jid = job()
    webhook("checkout.session.completed", sale(jid))
    webhook("charge.refunded", {"id": "ch_1", "payment_intent": "pi_cs_1", "amount": 2900, "amount_refunded": 2900})
    assert webhook("checkout.session.completed", sale(jid)).status_code == 200
    assert rows(fake_db)[0]["status"] == "refunded"
