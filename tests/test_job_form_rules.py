"""What an employer must fill in, and how late a job can close."""
import re
from datetime import timedelta

import pytest

import excel_service as es
import price_plans
from tests.control_helpers import admin  # noqa: F401
import app as app_module

GOOD = {"title": "Chef", "description": "Cook good food.", "location": "Perth, WA, Australia", "industry": "Technology",
        "type": "Full-time", "mode": "On-site", "salary_min": 60000, "salary_max": 70000,
        "responsibilities": "Cook\nClean", "requirements": "2 years of experience"}


@pytest.fixture
def employer():
    client = app_module.app.test_client()
    with client.session_transaction() as s:
        s["employer_id"] = 1
    return client


def issues(**changes):
    return es.normalize_job({**GOOD, **changes})[1]


@pytest.mark.parametrize("key", ["responsibilities", "requirements"])
@pytest.mark.parametrize("value", ["", None, "   ", "\n \n", " - ", []])
def test_responsibilities_and_requirements_are_required(employer, key, value):
    assert any(es.LABELS[key] in i for i in issues(**{key: value}))
    assert employer.post("/api/post-job", json={**GOOD, key: value}).status_code == 400


def test_a_complete_job_is_saved(employer):
    assert issues() == []
    assert employer.post("/api/post-job", json=GOOD).status_code == 200


def test_closing_date_stays_inside_the_paid_days(employer):
    first, last = es.closing_limits()
    assert (last - first).days == 29                                   # tomorrow up to 30 days from today
    for day in (first, last, None, ""):
        assert issues(closing_date=day and day.isoformat()) == []
    for day in (first - timedelta(days=1), last + timedelta(days=1), last + timedelta(days=200)):
        assert issues(closing_date=day.isoformat())
        assert employer.post("/api/post-job", json={**GOOD, "closing_date": day.isoformat()}).status_code == 400


def test_a_longer_price_allows_a_later_closing_date(monkeypatch):
    monkeypatch.setattr(price_plans, "plans", lambda *a, **k: [{"days": 30}, {"days": 60}])
    first, last = es.closing_limits()
    assert (last - first).days == 59


def test_the_form_shows_the_limits(employer):
    page = employer.get("/post-job").get_data(as_text=True)
    first, last = es.closing_limits()
    assert f'min="{first}" max="{last}"' in page
    for key in ("responsibilities", "requirements"):
        assert re.search(rf'<textarea id="job-{key}"[^>]* required ', page)
    assert not re.search(r'<textarea id="job-benefits"[^>]* required ', page)


def test_bulk_upload_does_not_offer_a_price_that_is_switched_off(admin, employer):
    admin.post("/prices", {"name": "Hidden price", "price": "49", "days": "60", "features": "x", "active": False})
    assert "Hidden price" not in employer.get("/dashboard/employer").get_data(as_text=True)
