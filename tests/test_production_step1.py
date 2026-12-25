"""Step 1 of the production architecture: settings check, visitor address, shared lockout, password reset, CV files,
more than 1,000 rows, readiness, private monitoring. Run with:  python -m pytest tests"""
import io
import json
import logging
import os
import re
import time
import urllib.error
import zipfile
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

import app as app_module
import auth_common
import client_ip
import cv_files
import encryption
import job_store
import login_throttle
import monitoring
import runtime_config
import seeker_store



def _pdf():
    import pypdf
    writer, out = pypdf.PdfWriter(), io.BytesIO()
    writer.add_blank_page(300, 300)
    writer.write(out)
    return out.getvalue()


PDF = _pdf()
PROD = {"WEBSITE_SITE_NAME": "jobflex-prod", "SECRET_KEY": "x" * 48}


def docx(text="Python developer", extra=None, xml=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml or (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"))
        if extra:
            zf.writestr(extra, b"x")
    return buf.getvalue()


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


def sign_in(client, **ids):
    with client.session_transaction() as s:
        s.clear()
        s.update(ids, _csrf="tok", auth_at=time.time())
    return client


def upload(client, data, name="cv.pdf"):
    return client.post("/api/seeker/cv", data={"cv_file": (io.BytesIO(data), name)})


# ----------------------------------------------------------- settings --
def test_production_needs_a_secret_key():
    with mock.patch.dict(os.environ, {**PROD, "SECRET_KEY": ""}), pytest.raises(runtime_config.ConfigError) as err:
        runtime_config.check()
    assert "SECRET_KEY" in str(err.value)


def test_unresolved_key_vault_reference_stops_the_start():
    ref = "@Microsoft.KeyVault(SecretUri=https://v.vault.azure.net/secrets/SECRET-KEY/)"
    with mock.patch.dict(os.environ, {**PROD, "SECRET_KEY": ref}), pytest.raises(runtime_config.ConfigError) as err:
        runtime_config.check()
    assert "vault.azure.net" not in str(err.value)          # names only, never values


def test_complete_production_settings_and_local_start_are_accepted():
    with mock.patch.dict(os.environ, PROD):
        runtime_config.check()
    with mock.patch.dict(os.environ, {"WEBSITE_SITE_NAME": "", "SECRET_KEY": ""}):
        runtime_config.check()


# ----------------------------------------------------- visitor address --
@pytest.mark.parametrize("forwarded, cf, expected", [
    ("9.9.9.9, 172.64.1.1:4431", "203.0.113.7", "203.0.113.7"),        # through Cloudflare
    ("203.0.113.9:5511", "1.1.1.1", "203.0.113.9"),                    # straight to Azure with a forged header
    ("203.0.113.9:5511", None, "203.0.113.9"),
    ("172.64.1.1", "not-an-ip", "172.64.1.1"),
    ("[2400:cb00::1]:443", "2001:db8::5", "2001:db8::5"),
])
def test_visitor_address(forwarded, cf, expected):
    from werkzeug.middleware.proxy_fix import ProxyFix
    seen = {}
    inner = client_ip.ClientIPMiddleware(lambda env, start: seen.update(ip=env["REMOTE_ADDR"]) or [])
    env = {"REMOTE_ADDR": "169.254.1.1", "HTTP_X_FORWARDED_FOR": forwarded, "wsgi.url_scheme": "http"}
    if cf:
        env["HTTP_CF_CONNECTING_IP"] = cf
    ProxyFix(inner, x_for=1)(env, None)
    assert seen["ip"] == expected


def test_app_uses_the_visitor_address():
    seen = []
    with mock.patch.object(app_module.app, "dispatch_request",
                           side_effect=lambda: seen.append(__import__("flask").request.remote_addr) or "ok"):
        app_module.app.test_client().get("/healthz", headers={"X-Forwarded-For": "172.64.1.1",
                                                              "CF-Connecting-IP": "203.0.113.7"})
    assert seen == ["203.0.113.7"]


# ------------------------------------------------------ shared lockout --
def test_lockout_is_shared_between_servers(fake_db):
    key = "seeker|203.0.113.7|a@example.com"
    for _ in range(login_throttle.MAX_FAILED):
        login_throttle.record_failure(key)
        login_throttle.memory.clear()                       # the next attempt reaches a different server
    assert login_throttle.is_locked(key)
    assert "a@example.com" not in json.dumps(fake_db.rows["login_failures"])
    login_throttle.clear(key)
    assert not login_throttle.is_locked(key)


def test_lockout_ends_after_15_minutes(fake_db):
    old = (datetime.now(timezone.utc) - timedelta(minutes=16)).isoformat()
    for _ in range(9):
        fake_db.table("login_failures").insert({"key_hash": login_throttle._hash("k"), "failed_at": old}).execute()
    assert not login_throttle.is_locked("k")


def test_lockout_still_works_before_the_migration(fake_db):
    fake_db.missing_tables = {"login_failures"}
    for _ in range(login_throttle.MAX_FAILED):
        login_throttle.record_failure("k2")
    assert login_throttle.is_locked("k2")
    login_throttle.memory.clear()


# ------------------------------------------------------ password reset --
def test_forgot_password_asks_supabase_and_never_reveals_accounts(client):
    calls = []
    sign_in(client)
    with client.session_transaction(base_url="http://evil.example") as s:
        s["_csrf"] = "tok"
    with mock.patch.object(auth_common, "_http_json", side_effect=lambda r: calls.append(r) or {}), \
            mock.patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://jobs.example.com", "ALLOWED_HOSTS": ""}):
        known = client.post("/seeker/forgot", data={"email": "demo.seeker@jobflex.test", "csrf_token": "tok"},
                            base_url="http://evil.example")
        unknown = client.post("/seeker/forgot", data={"email": "nobody@example.com", "csrf_token": "tok"})
    assert known.status_code == unknown.status_code == 200
    assert calls and "redirect_to=https%3A%2F%2Fjobs.example.com%2Fseeker%2Freset" in calls[0].full_url


@pytest.mark.parametrize("role, home", [("seeker", "/seeker"), ("employer", "/employer")])
def test_new_password_is_saved_and_old_sessions_end(client, fake_db, role, home):
    table, other = role + "s", app_module.app.test_client()
    account = fake_db.rows[table][0]
    sign_in(other, **{f"{role}_id": account["id"]})
    with other.session_transaction() as s:
        s["auth_at"] = time.time() - 60                     # signed in a minute before the reset
    protected = "/seeker/resume" if role == "seeker" else "/applicants"
    assert other.get(protected).status_code == 200
    sent = []

    def supabase(req):
        sent.append((req.get_method(), req.full_url, json.loads(req.data), req.headers.get("Authorization")))
        return {"email": account["email"]}
    sign_in(client)
    with mock.patch.object(auth_common, "_http_json", side_effect=supabase):
        res = client.post(f"/{role}/reset", data={"csrf_token": "tok", "access_token": "abc", "password": "NewPass123"})
    assert res.status_code == 302 and res.location.endswith(f"/{role}/login")
    assert sent == [("PUT", "https://offline.supabase.invalid/auth/v1/user", {"password": "NewPass123"}, "Bearer abc")]
    assert other.get(protected).status_code == 302          # the old browser has to log in again


def test_custom_email_template_link(client):
    sent = []

    def supabase(req):
        sent.append(req.full_url.rsplit("/", 1)[-1])
        return {"access_token": "t"} if sent[-1] == "verify" else {"email": "x@example.com"}
    page = client.get("/seeker/reset?token_hash=h1")
    assert b'value="h1"' in page.data
    sign_in(client)
    with mock.patch.object(auth_common, "_http_json", side_effect=supabase):
        client.post("/seeker/reset", data={"csrf_token": "tok", "token_hash": "h1", "password": "NewPass123"})
    assert sent == ["verify", "user"]


@pytest.mark.parametrize("status, code, expected", [
    (403, "otp_expired", "expired"), (422, "same_password", "used here before"), (500, "x", "try again")])
def test_reset_errors_are_friendly(client, status, code, expected):
    sign_in(client)
    body = io.BytesIO(json.dumps({"error_code": code, "msg": "internal detail"}).encode())
    err = urllib.error.HTTPError("https://x", status, "no", {}, body)
    with mock.patch.object(auth_common, "_http_json", side_effect=err):
        page = client.post("/seeker/reset", data={"csrf_token": "tok", "access_token": "a", "password": "NewPass123"})
    assert expected in page.get_data(as_text=True) and "internal detail" not in page.get_data(as_text=True)


# ------------------------------------------------------------ CV files --
@pytest.mark.parametrize("data, name, message", [
    (b"", "cv.pdf", "empty"), (b"MZ\x90\x00", "cv.pdf", "not a real PDF"), (b"MZ\x90\x00", "cv.exe", "Upload a PDF"),
    (PDF, "cv.txt", "Upload a PDF"), (b"PK\x03\x04broken", "cv.docx", "not a real Word"),
    (docx(extra="word/vbaProject.bin"), "cv.docx", "macros"), (b"%PDF-" + b"0" * (5 * 1024 * 1024), "cv.pdf", "5 MB"),
    (docx(xml='<!DOCTYPE a [<!ENTITY b "c">]><a>&b;</a>'), "cv.docx", "not a real Word"),
])
def test_bad_files_are_refused(client, fake_db, data, name, message):
    res = upload(sign_in(client, seeker_id=1), data, name)
    assert res.status_code == 400 and message in res.get_json()["error"]
    assert not fake_db.files


def test_cv_life_cycle(client, fake_db):
    sign_in(client, seeker_id=1)
    assert upload(client, PDF, "..\\..\\My <CV>.pdf").status_code == 200
    (bucket, path), (stored, options) = next(iter(fake_db.files.items()))
    assert (bucket, stored, options["content-type"]) == ("candidate-cvs", PDF, "application/pdf")
    assert re.fullmatch(r"seekers/1/[0-9a-f]{32}\.pdf", path)
    row = fake_db.rows["seeker_cvs"][0]
    assert row["file_name"].startswith("enc:")
    assert encryption.decrypt_row("seeker_cvs", dict(row))["file_name"] == "My _CV.pdf"
    link = client.get("/seeker/cv")
    assert link.status_code == 302 and "exp=60" in link.location
    assert "My _CV.pdf" in client.get("/seeker/resume").get_data(as_text=True)
    assert upload(client, docx(), "new.docx").status_code == 200            # replaces: the old file is removed
    assert len(fake_db.files) == len(fake_db.rows["seeker_cvs"]) == 1
    assert client.post("/api/seeker/cv/delete").get_json()["ok"]
    assert not fake_db.files and not fake_db.rows["seeker_cvs"]
    assert client.get("/seeker/cv").status_code == 404


def test_cv_needs_login_and_refuses_other_websites(client):
    assert client.get("/seeker/cv").status_code == 302
    assert upload(client, PDF).status_code in (302, 401, 403)
    sign_in(client, seeker_id=1)
    res = client.post("/api/seeker/cv", data={"cv_file": (io.BytesIO(PDF), "cv.pdf")},
                      headers={"Sec-Fetch-Site": "cross-site"})
    assert res.status_code == 403
    assert upload(client, PDF).status_code == 200


def _application(fake_db, employer_id):
    job = fake_db.table("jobs").insert({"employer_id": employer_id, "title": "T", "company": "C",
                                        "status": "Published"}).execute().data[0]
    return fake_db.table("applications").insert({"seeker_id": 1, "job_id": job["id"]}).execute().data[0]["id"]


def test_only_the_employer_of_the_job_can_download_the_cv(client, fake_db):
    upload(sign_in(client, seeker_id=1), PDF)
    fake_db.table("employers").insert({"email": "other@example.com", "onboarding_complete": True}).execute()
    mine, theirs = _application(fake_db, 1), _application(fake_db, 2)
    job_store._cache.update(at=-1e9, jobs=None)
    assert client.get(f"/employer/applicants/{mine}/cv").status_code in (302, 401, 403)     # a seeker cannot
    assert "offline.supabase" not in (client.get(f"/employer/applicants/{mine}/cv").location or "")
    sign_in(client, employer_id=1)
    assert "offline.supabase" in client.get(f"/employer/applicants/{mine}/cv").location
    assert client.get(f"/employer/applicants/{theirs}/cv").status_code == 404
    assert client.get("/employer/applicants/999999/cv").status_code == 404


def test_account_deletion_removes_the_file_first(client, fake_db):
    upload(sign_in(client, seeker_id=1), PDF)
    fake_db.buckets.clear()                                                 # storage is down
    try:
        seeker_store.delete_seeker_account(1)
        assert any(r["id"] == 1 for r in fake_db.rows["seekers"])           # nothing half-deleted
    finally:
        fake_db.buckets.add("candidate-cvs")
    seeker_store.delete_seeker_account(1)
    assert not fake_db.files and not any(r["id"] == 1 for r in fake_db.rows["seekers"])


def test_site_works_before_the_migration(client, fake_db):
    fake_db.missing_tables = {"seeker_cvs", "login_failures", "seeker_interview_plans"}
    fake_db.missing_columns = {("seekers", "sessions_valid_after"), ("employers", "sessions_valid_after")}
    sign_in(client, seeker_id=1)
    assert client.get("/seeker/resume").status_code == 200
    assert upload(client, PDF).status_code == 503 and not fake_db.files     # no orphan file left behind
    seeker_store.save_interview_plan(1, {"days": [1]})
    assert seeker_store.get_interview_plan(1) == {"days": [1]}
    seeker_store._plan_memory.clear()
    sign_in(client, employer_id=1)
    assert client.get("/applicants").status_code == 200


def test_word_resume_can_be_analysed():
    assert cv_files.extract_text(docx("Senior nurse"), "cv.docx") == ("docx", "Senior nurse")
    assert cv_files.extract_text("Zoë – café".encode(), "cv.txt") == ("txt", "Zoë – café")


def test_interview_plan_is_shared_between_servers(fake_db):
    seeker_store.save_interview_plan(1, {"days": [{"day": 1}]})
    seeker_store._plan_memory.clear()
    assert seeker_store.get_interview_plan(1) == {"days": [{"day": 1}]}


def test_short_ai_interview_plan_is_completed():
    import groq_service
    reply = json.dumps({"days": [{"day": 1, "title": "Only one", "focus_area": "Care", "handwritten_note": "Be calm.",
                                  "mock_questions": [{"q": "Why nursing?", "a": "Tell a story."}],
                                  "diagnostic_quiz": [{"question": "First?", "options": ["Ask", "Leave"],
                                                       "correct_index": 0, "explanation": "Always ask."}]}]})
    with mock.patch.object(groq_service, "call_groq", return_value=(reply, None)):
        plan = next(getattr(groq_service, n) for n in dir(groq_service) if n.startswith("generate_interview"))
        days = plan("Nurse", target_days=3)["days"]
    assert [d["day"] for d in days] == [1, 2, 3] and days[0]["title"] == "Only one"


# -------------------------------------------------- more than 1,000 rows --
def test_all_jobs_are_listed_beyond_1000(fake_db):
    for i in range(1300):
        fake_db.table("jobs").insert({"employer_id": 1, "title": f"J{i}", "company": "C", "status": "Published"}).execute()
    rows = job_store._all_rows(lambda: fake_db.table("jobs").select("id").order("id"))
    assert len({r["id"] for r in rows}) == len(fake_db.rows["jobs"]) >= 1300


def test_no_invented_applications_in_production(client, fake_db):
    fake_db.rows["applications"].clear()
    sign_in(client, seeker_id=1)
    with mock.patch.object(auth_common, "demo_enabled", return_value=False):
        page = client.get("/seeker/applications")
    assert page.status_code == 200
    titles = {j["title"] for j in fake_db.rows["jobs"]}
    body = page.get_data(as_text=True)
    assert not any(t and f">{t}<" in body for t in titles)


# ----------------------------------------------------- health + privacy --
def test_readyz_reports_the_database(client, fake_db):
    app_module._ready["at"] = -1e9
    assert client.get("/readyz").status_code == 200
    fake_db.missing_tables = {"jobs"}
    assert client.get("/readyz").status_code == 200                          # answer reused for 5 seconds
    app_module._ready["at"] = -1e9
    res = client.get("/readyz")
    assert res.status_code == 503 and res.get_json() == {"ok": False}
    app_module._ready["at"] = -1e9
    assert client.get("/healthz").get_json() == {"ok": True}                 # never depends on the database


def test_health_probe_passes_the_host_check(client):
    with mock.patch.dict(os.environ, {"ALLOWED_HOSTS": "jobs.example.com"}):
        assert client.get("/healthz", headers={"Host": "169.254.130.4"}).status_code == 200
        assert client.get("/", headers={"Host": "169.254.130.4"}).status_code == 400


def test_logs_do_not_contain_personal_data(caplog):
    person = "ravi" + "@" + "example.com"                                   # not written in one piece: logs show source lines
    with caplog.at_level(logging.INFO):
        logging.getLogger("t").info("login %s failed token=%s", person, "abc123")
        try:
            raise ValueError(f"Key (email)=({person}) already exists")
        except ValueError:
            logging.getLogger("t").exception("insert failed")
    assert person not in caplog.text and "abc123" not in caplog.text
    assert "[email]" in caplog.text and "ValueError" in caplog.text


def test_traces_hide_queries_visitors_and_admin_address(caplog):
    pytest.importorskip("opentelemetry.instrumentation.httpx")
    import httpx
    from flask import Flask
    from opentelemetry import trace
    from opentelemetry.instrumentation.flask import FlaskInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    person = "ravi" + "@" + "example.com"
    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(monitoring.span_cleaner())                   # same order as in production
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    site = Flask("t")

    @site.get("/very-secret-admin-path/login")
    def admin():
        try:                                                                # nothing listens there: the call fails
            httpx.Client().get("http://127.0.0.1:9/rest/v1/seekers?email=eq." + person, timeout=3)
        except httpx.HTTPError:
            raise ValueError(f"Key (email)=({person}) already exists") from None
    site.add_url_rule("/healthz", "h", lambda: "ok")
    monitoring.hide_admin_address("/very-secret-admin-path")
    monitoring.instrument(site)
    try:
        c = site.test_client()
        c.get("/very-secret-admin-path/login?code=12345", environ_base={"REMOTE_ADDR": "203.0.113.7"})
        c.get("/healthz")
    finally:
        FlaskInstrumentor().uninstrument_app(site)
        HTTPXClientInstrumentor().uninstrument()
        monitoring.hide_admin_address("")
    spans = exporter.get_finished_spans()
    everything = " ".join(s.name + json.dumps(dict(s.attributes), default=str)
                          + "".join(str(dict(e.attributes)) for e in s.events) + str(s.status.description) for s in spans)
    assert len(spans) == 2, [s.name for s in spans]                         # request + database call, no health probe
    for private in ("very-secret-admin-path", "12345", "203.0.113.7", person):
        assert private not in everything, everything
    assert "Exception on /[admin]/login" in caplog.text


def test_monitoring_is_off_without_a_connection_string():
    assert monitoring.start(app_module.app) is False
