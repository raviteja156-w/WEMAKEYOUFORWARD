"""Admin control over jobs, applications, prices and website texts, and who may do what."""
import pytest

import au_time
import data
import job_store
import price_plans
import seeker_store
import site_content
from tests.control_helpers import ALL, BASE, admin, job, seeker  # noqa: F401
import app as app_module

GOOD = {"title": "Chef", "company": "Cafe & Co", "location": "Perth", "type": data.JOB_TYPES[0], "mode": data.WORK_MODES[0],
        "experience": data.EXPERIENCE_LEVELS[0], "industry": data.INDUSTRIES[0], "salary_min": "60000",
        "salary_max": "70000", "status": "Approved", "tags": "Cooking, Menus", "responsibilities": "Cook\nClean"}
PRICE = {"name": "Two months", "price": "49.50", "days": "60", "features": "60 days\nFeatured",
         "featured": True, "active": True}


def public(path):
    """The page as a visitor sees it; /pricing as a signed-in employer."""
    client = app_module.app.test_client()
    if path == "/pricing":
        with client.session_transaction() as s:
            s["employer_id"] = 1
    return client.get(path).get_data(as_text=True)


# ------------------------------------------------------------ access --
PAGES = [("/payments", "payments.view"), ("/plans", "payments.view"), ("/jobs", "jobs.edit"), ("/jobs/new", "jobs.edit"),
         ("/applications", "applications.manage"), ("/prices", "prices.manage"), ("/content", "content.manage"),
         ("/content/home", "content.manage"), ("/reviews", "reviews.manage")]
CALLS = [("/jobs", "jobs.edit", False), ("/jobs/1", "jobs.edit", False),
         ("/applications", "applications.manage", False), ("/applications/1/stage", "applications.manage", False),
         ("/prices", "prices.manage", True), ("/prices/standard", "prices.manage", True),
         ("/prices/standard/active", "prices.manage", True), ("/prices/standard/delete", "prices.manage", True),
         ("/content/home", "content.manage", True), ("/content/home/reset", "content.manage", True),
         ("/reviews/1/status", "reviews.manage", False), ("/reviews/1/delete", "reviews.manage", True)]


def test_every_api_is_in_the_access_test():
    import admin_manage
    rules = [r for r in app_module.app.url_map.iter_rules() if r.endpoint.startswith("adminmanage.api_")]
    assert {r.endpoint for r in rules} == set(admin_manage.API_RULES) and len(rules) == len(CALLS)


@pytest.mark.parametrize("path,perm", PAGES)
def test_pages_need_login_and_permission(admin, monkeypatch, path, perm):
    admin.page(path)
    admin.permissions = [p for p in ALL if p != perm]
    admin.page(path, 403)
    monkeypatch.setattr("admin_auth.current_admin", lambda: None)
    assert app_module.app.test_client().get(BASE + path).status_code == 302


@pytest.mark.parametrize("path,perm,critical", CALLS)
def test_apis_need_login_permission_csrf_and_passkey(admin, monkeypatch, path, perm, critical):
    admin.post(path, status=403, csrf="wrong")
    admin.permissions = [p for p in ALL if p != perm]
    admin.post(path, status=403)
    admin.permissions, admin.fresh = [perm], False
    r = admin.client.post("/api/admin" + path, json={}, headers={"X-CSRF-Token": "csrf-test"})
    assert (r.status_code == 401 and r.get_json()["reauth_required"]) if critical else r.status_code in (400, 404)
    monkeypatch.setattr("admin_auth.current_admin", lambda: None)
    assert app_module.app.test_client().post("/api/admin" + path, json={}).status_code == 404


# -------------------------------------------------------------- jobs --
def test_add_edit_and_delete_a_job(admin):
    jid = admin.post("/jobs", GOOD)["id"]
    ad = job_store.get_job(jid)
    assert ad["title"] == "Chef" and ad["days_left"] == 30 and ad["tags"] == ["Cooking", "Menus"] and not ad["is_demo"]
    assert "Cafe &amp; Co" in public(f"/jobs/{jid}")
    assert 'value="Chef"' in admin.page(f"/jobs/{jid}")
    day = au_time.day(ad["live_until"])
    admin.post(f"/jobs/{jid}", {**GOOD, "title": "Head Chef", "live_until": day, "status": "Paused"})
    after = job_store.get_job(jid)
    assert after["title"] == "Head Chef" and after["status"] == "Paused" and after["live_until"] == ad["live_until"]
    assert "Head Chef" in admin.page("/jobs?q=head+chef") and "Head Chef" not in admin.page("/jobs?show=live")
    admin.fresh = False
    admin.post(f"/jobs/{jid}/delete", status=401)
    admin.fresh = True
    admin.post(f"/jobs/{jid}/delete")
    assert job_store.get_job(jid) is None
    admin.post(f"/jobs/{jid}", GOOD, 404)


@pytest.mark.parametrize("change,field", [
    ({"title": ""}, "title"), ({"title": "x" * 121}, "title"), ({"type": "Slave"}, "type"), ({"status": "Deleted"}, "status"),
    ({"salary_max": "1"}, "salary_max"), ({"salary_min": "abc"}, "salary_min"), ({"live_until": "soon"}, "live_until"),
    ({"employer_id": "424242"}, "employer_id"), ({"responsibilities": "a\n" * 21}, "responsibilities")])
def test_wrong_job_input_is_refused(admin, change, field):
    assert admin.post("/jobs", {**GOOD, **change}, 400)["field"] == field


def test_job_text_is_escaped_and_colour_cannot_be_sent(admin):
    jid = admin.post("/jobs", {**GOOD, "about_role": "<script>alert(1)</script>", "company_color": '"><script>'})["id"]
    assert "<script>alert(1)" not in public(f"/jobs/{jid}")
    assert job_store.get_job(jid)["company_color"].startswith("#")


# ------------------------------------------------------ applications --
def test_add_move_and_delete_an_application(admin, fake_db):
    who, jid = seeker(), job(status="Approved")
    new = {"email": "ada@example.test", "job_id": str(jid)}
    aid = admin.post("/applications", new)["id"]
    assert "Ada Test" in admin.page(f"/applications?job={jid}")
    assert admin.post("/applications", new, 400)["error"].startswith("This person has already")
    admin.post(f"/applications/{aid}/stage", {"stage": "Interview"})
    assert seeker_store.get_applications(who)[0]["status"] == "Interview"
    admin.post(f"/applications/{aid}/stage", {"stage": "Rejected"})
    assert "Ada Test" in admin.page("/applications?show=Rejected")
    assert "Ada Test" not in admin.page("/applications?show=Interview")
    admin.post(f"/applications/{aid}/stage", {"stage": "Boss"}, 400)
    admin.post("/applications", {**new, "email": "nobody@example.test"}, 400)
    admin.post("/applications", {**new, "job_id": "999999"}, 400)
    admin.post(f"/applications/{aid}/delete")
    admin.post(f"/applications/{aid}/stage", {"stage": "New"}, 404)


def test_audit_log_gets_ids_but_no_personal_data(admin):
    seeker()
    admin.post("/applications", {"email": "ada@example.test", "job_id": str(job())})
    admin.post("/prices", PRICE)
    assert [e for e, _ in admin.log] == ["api:adminmanage.api_application_create", "api:adminmanage.api_price_create"]
    assert "ada" not in str(admin.log).lower() and "49.50" in str(admin.log)


# ------------------------------------------------------------ prices --
def test_new_price_is_on_every_page_and_can_be_bought(admin):
    pid = admin.post("/prices", PRICE)["id"]
    assert "Two months" in public("/pricing") and "49.50" in public("/pricing")
    assert price_plans.job_plan(pid, fresh=True)["days"] == 60
    admin.post(f"/prices/{pid}/active", {"active": False})
    assert "49.50" not in public("/pricing") and price_plans.job_plan(pid, fresh=True) is None
    assert "Two months" in admin.page("/prices")
    admin.post(f"/prices/{pid}/delete")
    assert "49.50" not in admin.page("/prices")
    admin.post(f"/prices/{pid}", PRICE, 404)


def test_edit_the_first_price(admin):
    admin.post("/prices/standard", {"name": "Job ad", "price": "35", "days": "45", "active": True})
    html = public("/pricing")
    assert "35" in html and "45 days" in html
    assert "A$35" in public("/terms") and "45 days" in public("/terms")


def test_the_last_job_price_cannot_be_switched_off_or_deleted(admin):
    for path, body in (("/prices/standard/delete", {}), ("/prices/standard/active", {"active": False}),
                       ("/prices/standard", {"name": "Job ad", "price": "29", "days": "30", "active": False})):
        assert "only price" in admin.post(path, body, 400)["error"]


@pytest.mark.parametrize("change,field", [({"price": "0"}, "price"), ({"price": "-5"}, "price"), ({"price": "NaN"}, "price"),
                                          ({"price": "1.999"}, "price"), ({"days": ""}, "days"), ({"days": "0"}, "days"),
                                          ({"name": ""}, "name"), ({"days": ""}, "days")])
def test_wrong_price_input_is_refused(admin, change, field):
    assert admin.post("/prices", {**PRICE, **change}, 400)["field"] == field


# ----------------------------------------------------- website texts --
def home(**change):
    return {**{k: v for k, v in site_content.values("home").items()}, **change}


def test_home_page_text_changes_and_goes_back(admin):
    admin.post("/content/home", home(slide_1_title="Hello <b>Australia</b>", slide_2_title="", card_1_title=""))
    html = public("/")
    assert "Hello &lt;b&gt;Australia" in html and "<b>Australia" not in html
    assert "Clearer connections" not in html and "Discover roles built" not in html
    assert "Changed by you" in admin.page("/content")
    admin.post("/content/home/reset")
    assert "Find work that moves you forward." in public("/") and "Clearer connections" in public("/")


@pytest.mark.parametrize("text", ["{{ 7*7 }}", "{% raw %}", "</script><script>alert(1)</script>", "{config}"])
def test_typed_code_is_only_text(admin, text):
    admin.post("/content/home", home(slide_1_title=text, slide_2_text=text))
    html = public("/")
    assert "<script>alert(1)" not in html and "49" not in html.split("hero-heading")[1][:300]


def test_contact_details_are_used_everywhere(admin):
    form = {**site_content.values("contact"), "support_email": "help@example.test", "acn": "123456789"}
    admin.post("/content/contact", form)
    for path in ("/contact", "/privacy"):
        assert "help@example.test" in public(path) and "123 456 789" in public(path)
    assert admin.post("/content/contact", {**form, "support_email": "x"}, 400)["field"] == "support_email"
    assert admin.post("/content/contact", {**form, "acn": "12"}, 400)["field"] == "acn"


def test_announcement_shows_until_its_last_day(admin):
    form = {"on": True, "text": "Closed on Monday", "until": "2099-01-01"}
    admin.post("/content/announcement", form)
    assert "Closed on Monday" in public("/") and "Closed on Monday" in public("/jobs")
    admin.post("/content/announcement", {**form, "until": "2020-01-01"})
    assert "Closed on Monday" not in public("/")
    assert admin.post("/content/announcement", {"on": True, "text": ""}, 400)["field"] == "text"


def test_legal_sections_can_be_added_and_removed(admin):
    admin.post("/content/terms", {"subtitle": "Effective: 1 January 2027", "section_title": ["1. Rules", "2. Price", ""],
                                  "section_body": ["Be **kind**.\n\n- one\n- two <img src=x>", "A${job_price}", ""]})
    html = public("/terms")
    assert "Effective: 1 January 2027" in html and "<strong>kind</strong>" in html and "<li>one</li>" in html
    assert "<img src=x>" not in html and "A$29" in html and "Limitation of Liability" not in html
    admin.post("/content/terms", {"subtitle": "x", "section_title": [], "section_body": []}, 400)
    admin.post("/content/terms", {"subtitle": "x", "section_title": ["a"], "section_body": [""]}, 400)
    admin.post("/content/terms/reset")
    assert "Limitation of Liability" in public("/terms")


def test_nothing_is_reported_saved_when_the_database_fails(admin, monkeypatch):
    def down():
        raise RuntimeError("down")
    form = home(slide_1_title="Never stored")
    monkeypatch.setattr(site_content, "get_db", down)
    assert "Not saved" in admin.post("/content/home", form, 503)["error"]
    assert "Never stored" not in public("/")
