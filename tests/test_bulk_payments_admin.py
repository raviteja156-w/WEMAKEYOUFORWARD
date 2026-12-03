"""Per-job AUD pricing, bulk upload (all file formats), bulk payment and admin 2FA / secret URL.
No database, network or Stripe account needed: Supabase and Stripe calls are mocked."""
import io
import os
import time
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "t" * 40)
os.environ.setdefault("DATA_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")

import data
import excel_service as es
import payments
import admin_auth


# ----------------------------------------------------------------- helpers --
def make_pdf(lines):
    """A tiny valid text PDF (one page) - enough for pypdf to extract the lines."""
    def esc(t):
        return t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = "BT /F1 10 Tf 40 800 Td 14 TL " + " ".join(f"({esc(l)}) Tj T*" for l in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def cs(**over):
    base = {"id": "cs_test_bulk", "payment_status": "paid", "status": "complete", "currency": "aud",
            "amount_total": 3 * 2900,
            "metadata": {"kind": payments.KIND_JOB_BULK, "employer_id": "7", "job_ids": "11,12,13", "package": "standard"}}
    base.update(over)
    return base


# ------------------------------------------------------------------ pricing --
class PricingTests(unittest.TestCase):
    def test_flat_price_is_29_aud(self):
        self.assertEqual(data.JOB_POST_PRICE, 29)
        self.assertEqual(data.JOB_POST_CURRENCY, "AUD")
        self.assertEqual([p["id"] for p in data.PACKAGES], ["standard"])
        self.assertEqual(payments.JOB_CURRENCY, "aud")

    def test_bulk_total_is_count_times_price(self):
        self.assertEqual(payments.bulk_total(10), 290)
        self.assertEqual(payments._minor(payments.bulk_total(10)), 29000)

    def test_unknown_or_old_packages_are_refused(self):
        self.assertIsNone(payments.package("premium"))
        self.assertIs(payments.package(None), data.STANDARD_PACKAGE)

    def test_parse_job_ids(self):
        self.assertEqual(payments.parse_job_ids("3,4,3"), [3, 4])
        self.assertEqual(payments.parse_job_ids([1, "2"]), [1, 2])
        for bad in ("", "1,x", [-1], [0], list(range(1, 60)), None, {"a": 1}):
            self.assertEqual(payments.parse_job_ids(bad), [], bad)


class BulkFulfilmentTests(unittest.TestCase):
    def setUp(self):
        mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x", "STRIPE_CURRENCY": "usd"}).start()
        self.claim = mock.patch.object(payments, "_claim", return_value=True).start()
        self.publish = mock.patch.object(payments, "_publish_job", return_value=True).start()
        self.order = mock.patch.object(payments.job_store, "record_order").start()

    def tearDown(self):
        mock.patch.stopall()

    def test_paid_bulk_publishes_every_job(self):
        self.assertEqual(payments.fulfill(cs()), (True, payments.KIND_JOB_BULK))
        self.assertEqual(self.publish.call_count, 3)
        self.assertEqual(self.order.call_count, 3)
        self.assertEqual(float(self.claim.call_args[0][2]), 87.0)

    def test_job_posts_are_always_aud_even_if_premium_currency_differs(self):
        self.assertFalse(payments.fulfill(cs(currency="usd"))[0])

    def test_amount_must_match_job_count(self):
        self.assertFalse(payments.fulfill(cs(amount_total=2900))[0])            # paid for 1, asks for 3
        md = dict(cs()["metadata"], job_ids="11,12,13,14")
        self.assertFalse(payments.fulfill(cs(metadata=md))[0])                  # extra job slipped in
        self.publish.assert_not_called()

    def test_single_job_is_29(self):
        md = {"kind": payments.KIND_JOB, "employer_id": "7", "job_id": "11", "package": "standard"}
        self.assertTrue(payments.fulfill(cs(metadata=md, amount_total=2900))[0])
        self.assertFalse(payments.fulfill(cs(metadata=md, amount_total=3900))[0])

    def test_replayed_session_is_not_fulfilled_twice(self):
        self.claim.return_value = False
        self.assertTrue(payments.fulfill(cs())[0])
        self.publish.assert_not_called()


# ------------------------------------------------------------------ parsers --
class BulkParsingTests(unittest.TestCase):
    def test_every_template_round_trips(self):
        for fmt, (build, _, name) in es.TEMPLATES.items():
            with self.subTest(fmt=fmt):
                res = es.parse_upload(name, build().getvalue())
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["parsed_count"], 2)
                self.assertEqual(res["ready_count"], 2)
                self.assertEqual(res["valid_jobs"][0]["title"], "Senior Python Engineer")

    def test_pdf_with_field_lines(self):
        lines = []
        for title in ("Warehouse Lead", "Registered Nurse"):
            lines += [f"Job Title: {title}", "Job Description: Lead the night shift team.", "Location: Perth, WA",
                      "Industry: Logistics" if title.startswith("W") else "Industry: Healthcare",
                      "Job Type: Full time", "Work Mode: Onsite", "Salary Min: $75,000", "Salary Max: 90k", "---"]
        res = es.parse_upload("jobs.pdf", make_pdf(lines))
        self.assertTrue(res["ok"], res)
        self.assertEqual([j["title"] for j in res["valid_jobs"]], ["Warehouse Lead", "Registered Nurse"])
        job = res["valid_jobs"][0]
        self.assertEqual((job["type"], job["mode"], job["salary_min"], job["salary_max"]), ("Full-time", "On-site", 75000, 90000))
        self.assertEqual(job["issues"], [])

    def test_word_table(self):
        import zipfile
        from xml.sax.saxutils import escape
        rows = [["Job Title", "Job Description", "Location", "Industry", "Job Type", "Work Mode", "Salary Min", "Salary Max"],
                ["Chef", "Cook great food", "Hobart, TAS", "Retail", "Casual", "On-site", "60000", "70000"]]
        cell = lambda t: f"<w:tc><w:p><w:r><w:t>{escape(t)}</w:t></w:r></w:p></w:tc>"
        table = "<w:tbl>" + "".join("<w:tr>" + "".join(cell(c) for c in r) + "</w:tr>" for r in rows) + "</w:tbl>"
        doc = ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
               + table + "</w:body></w:document>")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("word/document.xml", doc)
        res = es.parse_upload("jobs.docx", buf.getvalue())
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["valid_jobs"][0]["title"], "Chef")
        self.assertEqual(res["valid_jobs"][0]["issues"], [])

    def test_missing_required_fields_are_reported_per_job(self):
        res = es.parse_upload("jobs.csv", b"Job Title,Location\nCleaner,Darwin NT\n")
        job = res["valid_jobs"][0]
        self.assertEqual(res["ready_count"], 0)
        joined = " ".join(job["issues"])
        for label in ("Job Description", "Industry", "Job Type", "Work Mode", "Salary Min", "Salary Max"):
            self.assertIn(label, joined)

    def test_bad_values_are_flagged_not_guessed(self):
        job, issues = es.normalize_job({"title": "X", "description": "d", "location": "l", "industry": "Space mining",
                                        "type": "Full-time", "mode": "Hybrid", "salary_min": "1", "salary_max": "2",
                                        "closing_date": "2001-01-01"})
        self.assertTrue(any("Industry" in i for i in issues))
        self.assertTrue(any("past" in i for i in issues))

    def test_rejects_wrong_or_fake_files(self):
        self.assertFalse(es.parse_upload("jobs.xls", b"anything")["ok"])
        self.assertFalse(es.parse_upload("jobs.exe", b"MZ")["ok"])
        self.assertFalse(es.parse_upload("jobs.pdf", b"PK\x03\x04 not a pdf")["ok"])
        self.assertFalse(es.parse_upload("jobs.xlsx", b"%PDF-1.4")["ok"])
        self.assertFalse(es.parse_upload("jobs.csv", b"x" * (es.MAX_FILE_BYTES + 1))["ok"])

    def test_upload_is_capped(self):
        body = "Job Title,Job Description\n" + "".join(f"Role {i},desc\n" for i in range(data.MAX_BULK_JOBS + 5))
        res = es.parse_upload("jobs.csv", body.encode())
        self.assertEqual(res["parsed_count"], data.MAX_BULK_JOBS)
        self.assertTrue(any("Maximum" in e for e in res["errors"]))

    def test_description_line_starting_with_role_is_not_a_new_job(self):
        text = ("Job Title: Barista\nJob Description: Make coffee.\nRole: you will also train staff\n"
                "Location: Sydney\nIndustry: Retail\nJob Type: Casual\nWork Mode: On-site\nSalary Min: 50000\nSalary Max: 55000\n")
        res = es.parse_upload("jobs.txt", text.encode())
        self.assertEqual(res["parsed_count"], 1)
        self.assertIn("train staff", res["valid_jobs"][0]["description"])


# ------------------------------------------------------------- HTTP routes --
class FakeQuery:
    def __init__(self, store, table):
        self.store, self.table, self.rows = store, table, None

    def insert(self, rows):
        rows = rows if isinstance(rows, list) else [rows]
        out = []
        for r in rows:
            self.store["next"] += 1
            out.append(dict(r, id=self.store["next"]))
        self.store.setdefault(self.table, []).extend(out)
        self.rows = out
        return self

    def delete(self):
        self.rows = []
        return self

    def eq(self, *a):
        return self

    def execute(self):
        return mock.Mock(data=self.rows)


class FakeDB:
    def __init__(self):
        self.store = {"next": 100}

    def table(self, name):
        return FakeQuery(self.store, name)


class BulkRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.app = app_module.app
        cls.app.config["TESTING"] = True

    def setUp(self):
        self.emp = {"id": 7, "email": "boss@example.com", "onboarding_complete": True}
        self.company = {"name": "Acme", "initials": "AC", "color": "#000"}
        mock.patch("employer_auth.current_employer", return_value=self.emp).start()
        mock.patch("app.current_employer", return_value=self.emp).start()
        mock.patch("app.current_company", return_value=self.company).start()
        mock.patch("employer_auth.current_company", return_value=self.company).start()
        mock.patch("job_store.jobs_for_employer", return_value=[]).start()
        self.db = FakeDB()
        mock.patch("job_store.get_db", return_value=self.db).start()
        self.c = self.app.test_client()
        with self.c.session_transaction() as s:
            s["employer_id"] = 7
            s["_csrf"] = "tok"
        self.h = {"X-CSRF-Token": "tok"}

    def tearDown(self):
        mock.patch.stopall()

    def _jobs(self, n):
        sample = dict(es.SAMPLE_JOBS[0])
        return [dict(sample, title=f"Role {i}") for i in range(n)]

    def test_template_downloads(self):
        for fmt in es.TEMPLATES:
            r = self.c.get(f"/employer/jobs/template.{fmt}")
            self.assertEqual(r.status_code, 200, fmt)
        self.assertEqual(self.c.get("/employer/jobs/template.exe").status_code, 404)

    def test_fields_endpoint_lists_required_fields(self):
        body = self.c.get("/api/employer/jobs/bulk-fields").get_json()
        self.assertEqual(body["unit_price"], 29)
        self.assertIn("Job Title", [f["label"] for f in body["fields"] if f["required"]])

    def test_parse_upload_endpoint(self):
        r = self.c.post("/api/employer/jobs/parse-upload", headers=self.h,
                        data={"file": (es.generate_csv_template(), "jobs.csv")}, content_type="multipart/form-data")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["ready_count"], 2)

    def test_bulk_upload_creates_unpaid_drafts_and_quotes_total(self):
        r = self.c.post("/api/employer/jobs/bulk-upload", json={"jobs": self._jobs(10)}, headers=self.h)
        body = r.get_json()
        self.assertEqual(r.status_code, 200, body)
        self.assertEqual(body["created_count"], 10)
        self.assertEqual(body["total"], 290.0)
        self.assertTrue(all(row["status"] == "Draft" for row in self.db.store["jobs"]))

    def test_bulk_upload_revalidates_on_server(self):
        bad = self._jobs(2)
        bad[1]["industry"] = "<script>"
        r = self.c.post("/api/employer/jobs/bulk-upload", json={"jobs": bad}, headers=self.h)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["invalid"][0]["index"], 2)
        self.assertNotIn("jobs", self.db.store)

    def test_bulk_upload_needs_csrf(self):
        r = self.c.post("/api/employer/jobs/bulk-upload", json={"jobs": self._jobs(1)})
        self.assertEqual(r.status_code, 403)

    def test_bulk_checkout_demo_mode_publishes(self):
        drafts = {i: {"id": i, "employer_id": 7, "status": "Draft", "title": f"R{i}"} for i in (1, 2, 3)}
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": ""}), \
                mock.patch("job_store.get_job", side_effect=lambda i: drafts.get(int(i))), \
                mock.patch.object(payments, "publish_paid_jobs", return_value=3) as pub:
            r = self.c.post("/api/payments/bulk-checkout", json={"job_ids": [1, 2, 3]}, headers=self.h)
        body = r.get_json()
        self.assertEqual((r.status_code, body["stripe"], body["total"], body["currency"]), (200, False, 87.0, "AUD"))
        pub.assert_called_once()

    def test_bulk_checkout_stripe_mode_charges_count_times_price(self):
        drafts = {i: {"id": i, "employer_id": 7, "status": "Draft", "title": f"R{i}"} for i in range(1, 11)}
        fake = mock.Mock(url="https://checkout.stripe.com/c/pay/x")
        with mock.patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_x"}), \
                mock.patch("job_store.get_job", side_effect=lambda i: drafts.get(int(i))), \
                mock.patch.object(payments, "_stripe") as stripe:
            stripe.return_value.checkout.Session.create.return_value = fake
            r = self.c.post("/api/payments/bulk-checkout", json={"job_ids": list(range(1, 11))}, headers=self.h)
            kwargs = stripe.return_value.checkout.Session.create.call_args.kwargs
        self.assertEqual(r.get_json()["url"], fake.url)
        item = kwargs["line_items"][0]
        self.assertEqual((item["quantity"], item["price_data"]["unit_amount"], item["price_data"]["currency"]), (10, 2900, "aud"))

    def test_bulk_checkout_refuses_live_or_foreign_jobs(self):
        jobs = {1: {"id": 1, "employer_id": 7, "status": "Approved", "title": "Live"},
                2: {"id": 2, "employer_id": 99, "status": "Draft", "title": "Theirs"}}
        with mock.patch("job_store.get_job", side_effect=lambda i: jobs.get(int(i))):
            self.assertEqual(self.c.post("/api/payments/bulk-checkout", json={"job_ids": [1]}, headers=self.h).status_code, 409)
            self.assertEqual(self.c.post("/api/payments/bulk-checkout", json={"job_ids": [2]}, headers=self.h).status_code, 404)


# -------------------------------------------------------------------- admin --
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"         # RFC 6238 test key "12345678901234567890"


class TotpTests(unittest.TestCase):
    def setUp(self):
        admin_auth._used_codes.clear()

    def test_rfc6238_vector(self):
        self.assertEqual(admin_auth.totp_at(RFC_SECRET, 59 // 30), "287082")
        self.assertTrue(admin_auth.verify_totp(RFC_SECRET, "287 082", email="a", now=59))

    def test_code_cannot_be_reused(self):
        self.assertTrue(admin_auth.verify_totp(RFC_SECRET, "287082", email="b", now=59))
        self.assertFalse(admin_auth.verify_totp(RFC_SECRET, "287082", email="b", now=60))

    def test_wrong_or_old_codes_fail(self):
        self.assertFalse(admin_auth.verify_totp(RFC_SECRET, "000000", email="c", now=59))
        self.assertFalse(admin_auth.verify_totp(RFC_SECRET, "287082", email="c", now=59 + 300))
        self.assertFalse(admin_auth.verify_totp("", "287082", email="c", now=59))


class AdminLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.mod = app_module
        cls.app = app_module.app
        cls.app.config["TESTING"] = True

    def setUp(self):
        from werkzeug.security import generate_password_hash
        import auth_common
        auth_common.failed_logins.clear()
        admin_auth._used_codes.clear()
        self.secret = admin_auth.new_totp_secret()
        self.env = mock.patch.dict(os.environ, {
            "ADMIN_ACCOUNTS": "", "ADMIN_EMAIL": "ops@example.com", "ADMIN_PASSWORD": "",
            "ADMIN_PASSWORD_HASH": generate_password_hash("correct horse battery"), "ADMIN_TOTP_SECRET": self.secret})
        self.env.start()
        self.c = self.app.test_client()
        self.base = "/" + self.mod.ADMIN_PATH

    def tearDown(self):
        self.env.stop()

    def _csrf(self):
        self.c.get(self.base + "/login")
        with self.c.session_transaction() as s:
            return s["_csrf"]

    def _login(self, password="correct horse battery"):
        return self.c.post(self.base + "/login", data={"email": "ops@example.com", "password": password,
                                                       "csrf_token": self._csrf()})

    def _code(self, code):
        return self.c.post(self.base + "/verify", data={"code": code, "csrf_token": self._csrf()})

    def test_secret_url_is_long_and_old_urls_are_gone(self):
        self.assertGreaterEqual(len(self.mod.ADMIN_PATH), 20)
        for url in ("/admin", "/admin/login", "/administrator", "/api/admin/jobs/1/delete"):
            r = self.c.get(url) if not url.startswith("/api") else self.c.post(url)
            self.assertEqual(r.status_code, 404, url)
        r = self.c.post("/api/demo-role", json={"role": "admin"})
        self.assertNotIn(self.mod.ADMIN_PATH, r.get_data(as_text=True))
        self.assertNotIn(self.mod.ADMIN_PATH, self.c.get("/").get_data(as_text=True))

    def test_full_login_needs_password_and_code(self):
        self.assertEqual(self.c.get(self.base).status_code, 302)
        self.assertEqual(self._login("wrong password").status_code, 401)
        r = self._login()
        self.assertEqual(r.status_code, 302)
        self.assertIn("/verify", r.headers["Location"])
        with self.c.session_transaction() as s:
            self.assertNotIn("is_admin", s)                  # password alone is not enough
        self.assertEqual(self._code("000000").status_code, 401)
        r = self._code(admin_auth.totp_at(self.secret, int(time.time() // 30)))
        self.assertEqual(r.status_code, 302)
        with self.c.session_transaction() as s:
            self.assertTrue(s.get("is_admin"))
            self.assertFalse(s.permanent)

    def test_no_totp_secret_means_no_login(self):
        with mock.patch.dict(os.environ, {"ADMIN_TOTP_SECRET": ""}):
            r = self._login()
        self.assertEqual(r.status_code, 401)

    def test_unknown_admin_cannot_log_in(self):
        r = self.c.post(self.base + "/login", data={"email": "intruder@example.com", "password": "correct horse battery",
                                                    "csrf_token": self._csrf()})
        self.assertEqual(r.status_code, 401)

    def test_lockout_after_five_failures(self):
        for _ in range(5):
            self._login("nope")
        self.assertEqual(self._login().status_code, 429)     # even the right password is blocked now

    def test_session_expires_when_idle(self):
        self._login()
        self._code(admin_auth.totp_at(self.secret, int(time.time() // 30)))
        with self.c.session_transaction() as s:
            s["admin_seen_at"] = int(time.time()) - admin_auth.IDLE_TIMEOUT - 5
        self.assertEqual(self.c.get(self.base).status_code, 302)
        self.assertEqual(self.c.post("/api/admin/jobs/1/delete").status_code, 404)

    def test_admin_ip_allow_list(self):
        with mock.patch.dict(os.environ, {"ADMIN_ALLOWED_IPS": "10.9.9.9"}):
            self.assertEqual(self.c.get(self.base + "/login").status_code, 404)

    def test_verify_without_password_step_goes_back_to_login(self):
        r = self.c.post(self.base + "/verify", data={"code": "123456", "csrf_token": self._csrf()})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/login"))


if __name__ == "__main__":
    unittest.main()
