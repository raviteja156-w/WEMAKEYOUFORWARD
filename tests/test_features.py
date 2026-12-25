"""Notifications, messages, stages, job alerts, reports, billing and settings: what works, and who may not see it."""
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

import app as app_module
import auth_common
import job_alerts
import job_store
from tests.fake_supabase import MIGRATION_008, MIGRATION_008_COLUMNS


@pytest.fixture
def world(fake_db):
    """Employer 1 owns a live job; seeker 1 applied for it. Employer 2 and seeker 2 are strangers."""
    now = datetime.now(timezone.utc)
    add = lambda table, **row: fake_db.table(table).insert(row).execute().data[0]
    s2 = add("seekers", email="s2@example.test", full_name="Other Seeker")
    e2 = add("employers", email="e2@example.test", onboarding_complete=True)
    add("companies", employer_id=e2["id"], name="Other Co")
    employer = next(e for e in fake_db.rows["employers"] if e["id"] == 1)
    for person in [employer, next(s for s in fake_db.rows["seekers"] if s["id"] == 1)]:
        person["is_demo"] = False
    source = {k: v for k, v in fake_db.rows["jobs"][0].items() if k not in ("id",)}
    job = add("jobs", **{**source, "employer_id": 1, "is_demo": False, "title": "Zebra Keeper", "status": "Approved",
                         "location": "Perth, Australia", "published_at": now.isoformat(), "closing_date": None})
    application = add("applications", seeker_id=1, job_id=job["id"], stage="New", status="Applied")
    job_store._invalidate()
    return {"job": job["id"], "application": application["id"], "s2": s2["id"], "e2": e2["id"]}


def client_for(**ids):
    app_module.app.config["TESTING"] = True
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s.update(ids, _csrf="tok")
    return client


seeker = lambda i=1: client_for(seeker_id=i)
employer = lambda i=1: client_for(employer_id=i)
text = lambda response: response.get_data(as_text=True)


def talk(client, role, application, body, token="tok"):
    return client.post(f"/{role}/messages/{application}", data={"body": body, "csrf_token": token})


# ------------------------------------------------------------- messages --
def test_messages_reach_the_other_person_and_are_encrypted(world, fake_db):
    a = world["application"]
    assert talk(employer(), "employer", a, "Hello <b>there</b>").status_code == 302
    assert "Hello" not in fake_db.rows["messages"][0]["body"]
    notes = [n for n in fake_db.rows["notifications"] if n["kind"] == "message"]
    assert [n["seeker_id"] for n in notes] == [1] and "there" not in notes[0]["body"]
    s = seeker()
    assert "Zebra Keeper" in text(s.get("/seeker/messages"))
    page = text(s.get(f"/seeker/messages/{a}"))
    assert "Hello &lt;b&gt;there&lt;/b&gt;" in page and "<b>there" not in page
    assert all(n["read_at"] for n in fake_db.rows["notifications"] if n["kind"] == "message")
    talk(s, "seeker", a, "Thank you")
    assert "Thank you" in text(employer().get(f"/employer/messages/{a}"))


def test_strangers_cannot_read_or_write_messages(world, fake_db):
    a = world["application"]
    talk(employer(), "employer", a, "Secret")
    for client, role in ((seeker(world["s2"]), "seeker"), (employer(world["e2"]), "employer")):
        assert client.get(f"/{role}/messages/{a}").status_code == 404
        assert talk(client, role, a, "Hi").status_code == 404
        assert "Zebra Keeper" not in text(client.get(f"/{role}/messages"))
    assert client_for().get(f"/seeker/messages/{a}").status_code == 302
    assert employer().get(f"/seeker/messages/{a}").status_code == 302          # signed in, but as the other role
    assert len(fake_db.rows["messages"]) == 1


def test_message_checks(world, fake_db):
    a, s = world["application"], seeker()
    talk(s, "seeker", a, "no token", token="wrong")
    talk(s, "seeker", a, "   ")
    talk(s, "seeker", a, "x" * 2001)
    assert not fake_db.rows["messages"]
    for _ in range(25):
        talk(s, "seeker", a, "again")
    assert len(fake_db.rows["messages"]) == 20


# --------------------------------------------------------------- stages --
def move(client, application, **body):
    return client.post(f"/api/applicants/{application}/stage", json=body, headers={"X-CSRF-Token": "tok"})


def test_interview_offer_and_feedback_reach_the_applicant(world, fake_db):
    a, e = world["application"], employer()
    when = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
    assert move(e, a, stage="Interview", interview_at=when, interview_details="Video call, ask for Sam").status_code == 200
    row = next(r for r in fake_db.rows["applications"] if r["id"] == a)
    assert "Sam" not in row["interview_details"] and row["status"] == "Interview"
    page = text(seeker().get("/seeker/applications"))
    assert "Video call, ask for Sam" in page
    assert "Interview" in text(seeker().get("/dashboard/seeker"))
    assert move(e, a, stage="Offer").status_code == 200
    assert move(e, a, stage="Rejected", feedback="Good talk, less experience than others").status_code == 200
    assert "less experience than others" in text(seeker().get("/seeker/applications"))
    titles = [n["title"] for n in fake_db.rows["notifications"] if n["seeker_id"] == 1]
    assert len(titles) == 3 and titles[0].startswith("Interview invitation")
    assert not any("Sam" in n["body"] or "experience" in n["body"] for n in fake_db.rows["notifications"])
    move(e, a, stage="Rejected", feedback="Good talk, less experience than others")          # nothing new: no second notice
    assert len([n for n in fake_db.rows["notifications"] if n["seeker_id"] == 1]) == 3
    assert "Interview invitation" in text(seeker().get("/seeker/notifications"))


def test_stage_changes_are_checked(world, fake_db):
    a = world["application"]
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert move(employer(), a, stage="Interview", interview_at=past).status_code == 400
    assert move(employer(), a, stage="Interview", interview_at="soon").status_code == 400
    assert move(employer(), a, stage="King").status_code == 404
    assert move(employer(world["e2"]), a, stage="Hired").status_code == 404
    assert move(seeker(), a, stage="Hired").status_code in (302, 401, 403)
    assert next(r for r in fake_db.rows["applications"] if r["id"] == a)["stage"] == "New"


# --------------------------------------------------------------- alerts --
def search(client, **body):
    return client.post("/api/seeker/searches", json=body, headers={"X-CSRF-Token": "tok"})


def test_alert_is_sent_once_and_can_be_stopped_from_the_email(world, fake_db, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://jobs.example.test")
    r = search(seeker(), keywords="zebra", location="Perth, Australia", frequency="instant", filters={}).get_json()
    assert r["ok"] and r["search"]["url"].startswith("/jobs?q=zebra")
    row = fake_db.rows["saved_searches"][0]
    row["last_run_at"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    sent = []
    with mock.patch.object(auth_common, "send_email", lambda to, subject, body, *a, **k: sent.append((to, subject, body))):
        with app_module.app.app_context():
            job_alerts.run_due()
            job_alerts.run_due()
    assert len(sent) == 1 and "Zebra Keeper" in sent[0][2]
    link = "/alerts/stop/" + sent[0][2].split("/alerts/stop/")[1].split()[0]
    visitor = client_for()
    assert visitor.get(link).status_code == 200 and fake_db.rows["saved_searches"][0]["frequency"] == "instant"
    visitor.post(link, data={"csrf_token": "tok"})
    assert fake_db.rows["saved_searches"][0]["frequency"] == "off"
    assert visitor.get("/alerts/stop/forged").status_code == 404


def test_weekly_alert_waits(world, fake_db):
    search(seeker(), keywords="zebra", frequency="weekly")
    fake_db.rows["saved_searches"][0]["last_run_at"] = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    with app_module.app.app_context():
        job_alerts.run_due()
    assert not [n for n in fake_db.rows["notifications"] if n["kind"] == "alert"]


def test_saved_searches_belong_to_one_person(world, fake_db):
    assert search(seeker()).status_code == 400
    sid = search(seeker(), keywords="zebra").get_json()["search"]["id"]
    assert search(seeker(), keywords="zebra").status_code == 409
    stranger = seeker(world["s2"])
    head = {"X-CSRF-Token": "tok"}
    assert stranger.post(f"/api/seeker/searches/{sid}/delete", json={}, headers=head).status_code == 404
    assert stranger.post(f"/api/seeker/searches/{sid}/frequency", json={"frequency": "off"}, headers=head).status_code == 404
    assert "zebra" in text(seeker().get("/jobs")) and "zebra" not in text(stranger.get("/seeker/alerts")).lower()
    assert seeker().post(f"/api/seeker/searches/{sid}/delete", json={}, headers=head).status_code == 200


@pytest.mark.parametrize("search_values, found", [
    ({"keywords": "keeper zebra"}, True), ({"keywords": "lion"}, False), ({"location": "Perth"}, True),
    ({"location": "Sydney"}, False), ({"filters": {"min_salary": 10 ** 6}}, False)])
def test_matching(world, search_values, found):
    with app_module.app.app_context():
        job = job_store.get_job(world["job"])
    assert job_alerts.matches({"keywords": "", "location": "", "filters": {}, **search_values}, job) is found


# -------------------------------------------------------------- reports --
def test_report_once_and_admin_sees_it(world, fake_db):
    before = len(fake_db.rows["admin_reports"])
    url, head = f"/api/jobs/{world['job']}/report", {"X-CSRF-Token": "tok"}
    assert seeker().post(url, json={"reason": "made up"}, headers=head).status_code == 400
    for _ in range(2):
        assert seeker().post(url, json={"reason": "It looks like a scam", "details": "asks for cash"}, headers=head).status_code == 200
    assert len(fake_db.rows["admin_reports"]) == before + 1
    assert client_for().post(url, json={"reason": "It looks like a scam"}, headers=head).status_code in (302, 401)


# ------------------------------------------------- billing and settings --
def test_invoices_belong_to_the_employer(world, fake_db):
    order = fake_db.table("job_orders").insert({"employer_id": 1, "job_id": world["job"], "package": "standard", "amount": 29,
                                                "created_at": "2026-12-01T00:00:00+00:00"}).execute().data[0]["id"]
    assert f"JF-{order:06d}" in text(employer().get("/employer/billing"))
    assert "Zebra Keeper" in text(employer().get(f"/employer/billing/{order}"))
    assert employer(world["e2"]).get(f"/employer/billing/{order}").status_code == 404
    assert "JF-" not in text(employer(world["e2"]).get("/employer/billing"))
    assert seeker().get("/employer/billing").status_code == 302


def test_emails_can_be_switched_off(world, fake_db):
    s = seeker()
    assert s.get("/seeker/account").status_code == employer().get("/employer/account").status_code == 200
    s.post("/seeker/account/emails", data={"csrf_token": "tok"})
    with mock.patch.object(auth_common, "send_email") as send:
        move(employer(), world["application"], stage="Shortlisted")
    send.assert_not_called()
    assert [n for n in fake_db.rows["notifications"] if n["kind"] == "stage"]


# ------------------------------------------------------ before migration --
def test_everything_opens_before_migration_008(world, fake_db):
    fake_db.missing_tables, fake_db.missing_columns = set(MIGRATION_008), set(MIGRATION_008_COLUMNS)
    for table, column in MIGRATION_008_COLUMNS:
        for row in fake_db.rows[table]:
            row.pop(column, None)
    job_store._invalidate()
    assert move(employer(), world["application"], stage="Shortlisted").status_code == 200
    assert search(seeker(), keywords="zebra").status_code == 503
    for path in ("/dashboard/seeker", "/seeker/applications", "/seeker/notifications", "/seeker/messages",
                 "/seeker/alerts", "/seeker/account", "/jobs"):
        assert seeker().get(path).status_code == 200, path
    for path in ("/dashboard/employer", "/applicants", "/employer/notifications", "/employer/messages",
                 "/employer/billing", "/employer/account"):
        assert employer().get(path).status_code == 200, path


# --------------------------------------------------------- public pages --
def test_public_pages_and_ended_jobs(world, fake_db):
    guest = client_for()
    assert "Career Resources" in text(guest.get("/career-resources"))
    assert "Zebra Keeper" in text(guest.get("/"))
    assert guest.get(f"/jobs/{world['job']}").status_code == 200
    row = next(j for j in fake_db.rows["jobs"] if j["id"] == world["job"])
    row["published_at"] = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat()
    job_store._invalidate()
    ended = guest.get(f"/jobs/{world['job']}")
    assert ended.status_code == 410 and "Zebra Keeper" not in text(ended)      # "this job ad has ended"
    assert "Zebra Keeper" not in text(guest.get("/jobs"))
    assert seeker().get(f"/jobs/{world['job']}").status_code == 200             # someone who applied can still read it


def test_no_unfinished_features_are_advertised(world):
    for client, paths in ((client_for(), ["/", "/jobs", "/career-resources"]),
                          (seeker(), ["/dashboard/seeker", "/jobs", "/seeker/applications", "/seeker/alerts"]),
                          (employer(), ["/dashboard/employer", "/applicants", "/employer/billing"])):
        for path in paths:
            page = text(client.get(path)).lower()
            for words in ("coming soon", "upgrade to premium", "not implemented", "in the next release"):
                assert words not in page, (path, words)
