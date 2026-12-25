"""Screening questions, company reviews and the salary guide."""
import pytest

import encryption
import job_store
import questions
import reviews
import salary_guide
from tests import fake_supabase
from tests.control_helpers import admin, job, seeker  # noqa: F401
from tests.test_control_records import GOOD as ADMIN_JOB
from tests.test_job_form_rules import GOOD
import app as app_module

ASKED = [{"text": "Do you have a licence?", "kind": "yesno", "want": "Yes"},
         {"text": "When can you start?", "kind": "text", "want": ""}]
REVIEW = {"rating": "4", "title": "Fair process", "body": "They answered quickly and explained every step clearly."}


def client(**who):
    c = app_module.app.test_client()
    with c.session_transaction() as s:
        s.update(who)
    return c


@pytest.fixture
def employer():
    return client(employer_id=1)


@pytest.fixture
def ada():
    c = client(seeker_id=seeker())
    with c.session_transaction() as s:
        c.id = s["seeker_id"]
    return c


def text(c, path, status=200):
    r = c.get(path)
    assert r.status_code == status
    return r.get_data(as_text=True)


# --------------------------------------------------------- questions --
def test_questions_are_saved_with_the_job(employer):
    assert 'data-max="8"' in text(employer, "/post-job")
    raw = questions.json.dumps(ASKED + [{"text": "  ", "kind": "text"}])
    jid = employer.post("/api/post-job", json={**GOOD, "questions": raw}).get_json()["job_id"]
    assert job_store.get_job(jid)["questions"] == ASKED


@pytest.mark.parametrize("bad", ["{", "{}", "7", [1], [{"text": "x" * 201}], [{"text": f"Q{i}?"} for i in range(9)]])
def test_wrong_questions_are_refused(employer, admin, bad):
    assert employer.post("/api/post-job", json={**GOOD, "questions": bad}).status_code == 400
    assert admin.post("/jobs", {**ADMIN_JOB, "questions": bad}, 400)["field"] == "questions"


def test_answers_are_needed_encrypted_and_shown_to_the_employer(employer, ada, fake_db):
    jid = job(status="Approved", questions=ASKED)
    url = f"/api/jobs/{jid}/apply"
    quick = ada.post(url, json={})                                          # one click in a list: sent to the job page
    assert quick.get_json()["ok"] is False and quick.get_json()["next"] == f"/jobs/{jid}?apply=1"
    for answers in ([], ["Yes"], ["Yes", " "], ["Maybe", "Now"], "Yes", [None, 3]):
        r = ada.post(url, json={"answers": answers})
        assert r.status_code == 400 and "next" not in r.get_json()
    assert not fake_db.rows["applications"] or all(a["job_id"] != jid for a in fake_db.rows["applications"])
    assert ada.post(url, json={"answers": ["No", "<b>Monday</b>"]}).status_code == 200
    assert ada.post(url, json={}).get_json()["already_applied"] is True
    row = next(a for a in fake_db.rows["applications"] if a["job_id"] == jid)
    assert encryption.is_encrypted(row["answers"]) and "Monday" not in row["answers"]
    job_store.update_job(jid, questions=[])                                 # the answers keep their question
    page = text(employer, "/applicants")
    assert "Do you have a licence?" in page and "Monday" in page and "0 of 1 answers as hoped" in page
    assert "<b>Monday" not in page


def test_applicants_do_not_see_the_hoped_answer(ada, admin):
    jid = job(status="Approved", questions=[{"text": "Night work ok?", "kind": "yesno", "want": "No"}])
    page = text(ada, f"/jobs/{jid}")
    assert "Night work ok?" in page and "want" not in page.split("data-answer")[1].split("</fieldset>")[0]
    assert "Night work ok?" not in text(client(), "/jobs") and "Night work ok?" not in text(client(), f"/jobs/{jid}")
    aid = ada.post(f"/api/jobs/{jid}/apply", json={"answers": ["Yes"]}) and True
    assert aid and "Night work ok?" in admin.page(f"/applications?job={jid}")


def test_admin_edits_questions(admin):
    jid = admin.post("/jobs", {**ADMIN_JOB, "questions": questions.json.dumps(ASKED)})["id"]
    assert "Do you have a licence?" in admin.page(f"/jobs/{jid}")
    admin.post(f"/jobs/{jid}", {**ADMIN_JOB, "questions": "[]"})
    assert job_store.get_job(jid)["questions"] == []


def test_a_job_without_questions_works_as_before(ada):
    jid = job(status="Approved")
    assert ada.post(f"/api/jobs/{jid}/apply").get_json() == {"ok": True, "already_applied": False}


def test_everything_works_before_the_database_file_is_run(employer, ada, admin, fake_db):
    fake_db.missing_tables, fake_db.missing_columns = set(fake_supabase.MIGRATION_009), set(fake_supabase.MIGRATION_009_COLUMNS)
    jid = employer.post("/api/post-job", json={**GOOD, "questions": ASKED}).get_json()["job_id"]
    job_store.go_live(job_store.get_job(jid), 30)
    company = reviews.company_key(job_store.get_job(jid)["company"])
    assert ada.post(f"/api/jobs/{jid}/apply").status_code == 200
    for path in (f"/jobs/{jid}", "/companies", "/salary-guide"):
        text(ada, path)
    assert 'id="reviews"' not in text(ada, f"/companies/{company}")
    assert ada.post(f"/api/companies/{company}/review", json=REVIEW).status_code == 503
    assert "migration" in admin.page("/reviews", 503)


# ----------------------------------------------------------- reviews --
def reviewed(who, **over):
    jid = job(status="Approved", company="Bread Pty")
    who.post(f"/api/jobs/{jid}/apply")
    return who.post("/api/companies/bread-pty/review", json={**REVIEW, **over})


def test_only_applicants_can_review(ada, employer, fake_db):
    job(status="Approved", company="Bread Pty")
    assert ada.post("/api/companies/bread-pty/review", json=REVIEW).status_code == 403
    for c in (client(), employer):
        assert c.post("/api/companies/bread-pty/review", json=REVIEW).status_code in (401, 403)
    assert "data-review-form" not in text(ada, "/companies/bread-pty") and not fake_db.rows["company_reviews"]


def test_a_review_waits_for_the_admin(ada, admin, fake_db):
    assert reviewed(ada).status_code == 200
    rid = fake_db.rows["company_reviews"][0]["id"]
    assert "Fair process" not in text(client(), "/companies/bread-pty")
    assert "not shown yet" in text(ada, "/companies/bread-pty") and "Fair process" in admin.page("/reviews")
    admin.post(f"/reviews/{rid}/status", {"status": "Published"})
    page = text(client(), "/companies/bread-pty")
    assert "Fair process" in page and "★ 4.0" in page and "Ada" not in page
    assert "★ 4.0 (1 review)" in text(client(), "/companies")
    assert "★ 4.0 (1 review)" in text(client(), f"/jobs/{fake_db.rows['jobs'][-1]['id']}")
    assert reviewed(ada, title="Changed my mind").status_code == 200        # one per person; checked again
    assert len(fake_db.rows["company_reviews"]) == 1 and fake_db.rows["company_reviews"][0]["status"] == "Waiting"
    assert "Changed my mind" not in text(client(), "/companies/bread-pty")
    admin.post(f"/reviews/{rid}/status", {"status": "Nonsense"}, 400)
    admin.post(f"/reviews/{rid}/delete")
    admin.post(f"/reviews/{rid}/delete", status=404)


@pytest.mark.parametrize("bad", [{"rating": 0}, {"rating": 6}, {"rating": "x"}, {"title": "a"}, {"title": "x" * 101},
                                 {"body": "Too short"}, {"body": "x" * 2001}])
def test_wrong_reviews_are_refused(ada, bad, fake_db):
    assert reviewed(ada, **bad).status_code == 400 and not fake_db.rows["company_reviews"]


def test_review_text_is_escaped_reported_and_removed_with_the_account(ada, employer, admin, fake_db):
    import seeker_store
    reviewed(ada, body="<script>alert(1)</script> and some more words")
    rid = fake_db.rows["company_reviews"][0]["id"]
    report = f"/api/reviews/{rid}/report"
    assert employer.post(report, json={"reason": "Not true"}).status_code == 404          # not published
    admin.post(f"/reviews/{rid}/status", {"status": "Published"})
    assert "<script>alert(1)" not in text(client(), "/companies/bread-pty")
    assert client().post(report, json={"reason": "Not true"}).status_code == 401
    before = len(fake_db.rows["admin_reports"])
    for _ in range(2):
        assert employer.post(report, json={"reason": "Not true"}).status_code == 200
    assert len(fake_db.rows["admin_reports"]) == before + 1
    assert seeker_store.delete_seeker_account(ada.id) and not fake_db.rows["company_reviews"]


def test_the_writer_can_delete_and_the_page_stays_without_open_jobs(ada, admin, fake_db):
    reviewed(ada)
    admin.post(f"/reviews/{fake_db.rows['company_reviews'][0]['id']}/status", {"status": "Published"})
    job_store.update_job(fake_db.rows["jobs"][-1]["id"], live_until="2020-01-01T00:00:00+00:00", closing_date=None)
    page = text(client(), "/companies/bread-pty")
    assert "Fair process" in page and "No jobs posted right now" in page
    assert ada.post("/api/companies/bread-pty/review/delete").status_code == 200
    text(client(), "/companies/bread-pty", 404)


# ------------------------------------------------------ salary guide --
def ads(n, **over):
    for i in range(n):
        job(**{"status": "Approved", "title": "Zookeeper", "location": "Perth, Western Australia, Australia",
               "salary_min": 60000 + i * 1000, "salary_max": 80000 + i * 1000, **over})


def test_salary_needs_enough_real_ads():
    ads(4)
    assert "Not enough job ads yet" in text(client(), "/salary-guide?q=zookeeper")
    ads(1, salary_min=64000, salary_max=84000)
    page = text(client(), "/salary-guide?q=zookeeper")
    assert "$72,000" in page and "$62,000 to $82,000" in page and "Based on 5 job ads" in page


@pytest.mark.parametrize("over", [{"location": "Austin, Texas, United States"}, {"salary_min": 30, "salary_max": 40},
                                  {"status": "Draft"}, {"status": "Rejected"}, {"salary_min": 90000, "salary_max": 1}])
def test_ads_that_do_not_count(over):
    ads(5, **over)
    assert salary_guide.build("zookeeper")["all"]["ads"] == 0


def test_salary_filters_and_strange_input():
    ads(5, type="Casual")
    assert salary_guide.build("zookeeper", type="Casual")["all"]["enough"]
    assert salary_guide.build("zookeeper", type="Contract")["all"]["ads"] == 0
    page = text(client(), "/salary-guide?q=<script>&industry=Nonsense")
    assert "<script>&" not in page and "/salary-guide" in text(client(), "/sitemap.xml")
