"""A paid Stripe session is applied exactly once, and never lost when something fails half-way.
Runs the real payments code against the offline database (nothing in payments.py is mocked)."""
import hashlib
import hmac
import json
import time
from unittest import mock

import pytest

import app as app_module
import job_store
import payments

SECRET = "whsec_unit_test"
EMPLOYER = 1


@pytest.fixture
def paid(monkeypatch, fake_db):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(payments, "WAIT_SECONDS", 0)
    with app_module.app.app_context():
        yield fake_db


def drafts(count):
    return [job_store.create_job({"employer_id": EMPLOYER, "title": f"Job {i}", "company": "Test", "status": "Draft"})
            for i in range(count)]


def session(kind, sid="cs_test_1", **metadata):
    ids = metadata.get("job_ids", "x").split(",")
    total = {"job_bulk": 2900 * len(ids), "job_package": 2900, "seeker_premium": 1900}[kind]
    return {"id": sid, "object": "checkout.session", "payment_status": "paid", "status": "complete", "currency": "aud",
            "amount_total": total, "metadata": {"kind": kind, "package": "standard", **metadata}}


def bulk(ids):
    return session("job_bulk", employer_id=str(EMPLOYER), job_ids=",".join(map(str, ids)))


def send(cs, event="checkout.session.completed"):
    body = json.dumps({"id": "evt_1", "object": "event", "type": event, "data": {"object": cs}})
    stamp = str(int(time.time()))
    sig = hmac.new(SECRET.encode(), f"{stamp}.{body}".encode(), hashlib.sha256).hexdigest()
    return app_module.app.test_client().post("/stripe/webhook", data=body, content_type="application/json",
                                             headers={"Stripe-Signature": f"t={stamp},v1={sig}"}).status_code


def ordered(db, ids):
    return sorted(o["job_id"] for o in db.rows["job_orders"] if o["job_id"] in ids)


def live(db, ids):
    return sorted(j["id"] for j in db.rows["jobs"] if j["id"] in ids and j["status"] == "Approved")


def test_bulk_payment_reported_twice_is_counted_once(paid):
    ids = drafts(3)
    assert send(bulk(ids)) == 200
    assert payments.fulfill(bulk(ids)) == (True, payments.KIND_JOB_BULK)        # the success page
    assert live(paid, ids) == ids and ordered(paid, ids) == ids
    rows = paid.rows["payments"]
    assert [(r["status"], r["amount"], r["job_id"]) for r in rows] == [("paid", 87.0, ids[0])]


def test_single_job_payment_reported_twice_is_counted_once(paid):
    ids = drafts(1)
    cs = session("job_package", employer_id=str(EMPLOYER), job_id=str(ids[0]))
    assert [send(cs), send(cs)] == [200, 200]
    assert live(paid, ids) == ids and ordered(paid, ids) == ids


def test_failure_half_way_is_retried_without_double_counting(paid):
    ids, real, calls = drafts(3), job_store.record_order, []

    def fails_on_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise ConnectionError("database went away")
        real(*args)

    with mock.patch.object(job_store, "record_order", fails_on_second):
        assert send(bulk(ids)) == 500                       # Stripe keeps the event and sends it again
    assert ordered(paid, ids) == ids[:1]
    assert send(bulk(ids)) == 200
    assert live(paid, ids) == ids and ordered(paid, ids) == ids
    assert [r["status"] for r in paid.rows["payments"]] == ["paid"]


def test_premium_upgrade_failure_is_retried(paid):
    import seeker_store
    cs = session("seeker_premium", seeker_id="1")
    with mock.patch.object(seeker_store, "update_seeker", side_effect=ConnectionError):
        assert send(cs) == 500
    assert send(cs) == 200
    assert next(s for s in paid.rows["seekers"] if s["id"] == 1)["plan"] == "premium"


def test_payment_that_cannot_be_saved_is_not_applied(paid):
    ids = drafts(2)
    paid.missing_tables.add("payments")
    assert send(bulk(ids)) == 500
    assert live(paid, ids) == [] and ordered(paid, ids) == []
    paid.missing_tables.clear()
    assert send(bulk(ids)) == 200
    assert ordered(paid, ids) == ids


def test_missing_job_is_reported_to_stripe(paid):
    ids = drafts(1) + [999999]
    assert send(bulk(ids)) == 500
    assert paid.rows["payments"][0]["status"] == "failed"


def test_another_worker_is_not_interrupted_but_a_crashed_one_is_replaced(paid):
    ids = drafts(2)
    assert payments._claim("cs_test_1", payments.KIND_JOB_BULK, 58, "aud", employer_id=EMPLOYER, job_id=ids[0])
    assert send(bulk(ids)) == 500 and ordered(paid, ids) == []                  # still being applied elsewhere
    paid.rows["payments"][0]["status"] = f"processing:{int(time.time()) - payments.STALE_SECONDS - 1}"
    assert send(bulk(ids)) == 200 and ordered(paid, ids) == ids


def test_events_that_need_no_action_are_accepted(paid):
    unpaid = {**bulk(drafts(1)), "payment_status": "unpaid"}                    # delayed method: a later event follows
    foreign = {**bulk([1]), "metadata": {}}                                     # not created by JOBFLEX
    assert [send(unpaid), send(foreign), send({}, "customer.created")] == [200, 200, 200]
    assert paid.rows["payments"] == []


def test_wrong_amount_is_never_applied_and_is_reported(paid):
    ids = drafts(3)
    assert send({**bulk(ids), "amount_total": 2900}) == 500
    assert live(paid, ids) == [] and paid.rows["payments"] == []
