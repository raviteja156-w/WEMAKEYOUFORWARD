import hmac
import json

import click
import os
import secrets
import time
from datetime import date, timedelta

from dotenv import load_dotenv
load_dotenv()

from flask import Flask, abort, render_template, session, jsonify, request, redirect, url_for, send_file, flash
from werkzeug.middleware.proxy_fix import ProxyFix

import data
import db
import job_store
import auth_common
import employer_auth
import seeker_auth
import seeker_portal
import chatbot
import encryption
import geo
import payments
import admin_auth
import settings_store
import validators as v
import excel_service
import security
import seeker_store as store
from employer_auth import current_company, current_employer, employer_required
from seeker_auth import current_seeker, seeker_required

app = Flask(__name__)

# --- Security / session config -------------------------------------------------
# Set SECRET_KEY in the environment for production. Without it a random key is used,
# which is fine locally but signs everyone out whenever the server restarts.
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Set SESSION_COOKIE_SECURE=1 on any https deployment (render.yaml does this).
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    MAX_CONTENT_LENGTH=16 * 1024 * 1024,
    # Browsers may reuse CSS/JS/images for an hour instead of re-downloading them on every page.
    SEND_FILE_MAX_AGE_DEFAULT=int(os.environ.get("STATIC_MAX_AGE", "3600")),
)
# Trust one proxy hop (Render, Heroku, nginx) so https URLs and client IPs are correct.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

db.init_app(app)
security.install_security(app)

# First run: copy the sample job board into Supabase so job search has test data.
if app.config.get("SUPABASE_CONFIGURED"):
    with app.app_context():
        try:
            added = job_store.seed_demo_jobs(data.build_seed_jobs, data.DEMO_REPORTS)
            if added:
                app.logger.warning("Seeded %s sample jobs into Supabase.", added)
        except Exception as exc:  # table missing -> tell the developer what to run
            app.logger.error("Jobs table not ready (%s). Run supabase/migration_002_jobs.sql in Supabase.", exc)
app.register_blueprint(employer_auth.bp)
app.register_blueprint(seeker_auth.bp)
app.register_blueprint(seeker_portal.api_bp)
app.register_blueprint(chatbot.bp)
app.register_blueprint(geo.bp)
app.register_blueprint(payments.bp)


ADMIN_PATH = admin_auth.url_path()      # secret admin URL prefix (see admin_auth.py)


def current_role():
    role = session.get("demo_role", "guest")
    # Admin needs a real admin login (password + 2FA). It can never be self-assigned or switched on by a demo flag.
    if role == "admin" and not admin_auth.is_admin():
        return "guest"
    return role


@app.context_processor
def inject_globals():
    employer = current_employer()
    seeker_row = None if employer else current_seeker()
    if employer:
        role = "employer"          # a real login always wins over the demo switcher
    elif seeker_row:
        role = "seeker"
    else:
        role = current_role()
        if role in ("employer", "seeker"):
            role = "guest"         # these views can no longer be faked
    return {
        "demo_role": role,
        "employer_user": employer,
        "employer_company": current_company(),
        "seeker_user": store.seeker_display(seeker_row) if seeker_row else None,
        "csrf_token": employer_auth.csrf_token,
        "saved_count": len(store.saved_job_ids(seeker_row["id"])) if seeker_row else 0,
        "stripe_enabled": payments.enabled(),
        "currency_label": payments.currency_label(),
        "job_price": data.JOB_POST_PRICE,
        "max_bulk_jobs": data.MAX_BULK_JOBS,
    }


@app.template_filter("posted_label")
def posted_label(days):
    if days <= 0:
        return "Today"
    if days < 30:
        return f"{days}d ago"
    return f"{days // 30}mo ago"


@app.before_request
def block_cross_site_posts():
    """Defence in depth against CSRF on the JSON API: a browser POST must come from this site.
    (Session cookies are SameSite=Lax too.) The Stripe webhook is server-to-server and signature-verified instead."""
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.path.startswith("/api/"):
        src = request.headers.get("Origin") or request.headers.get("Referer")
        if src and src != "null":
            from urllib.parse import urlparse
            if urlparse(src).netloc.lower() != request.host.lower():
                return jsonify({"ok": False, "error": "Cross-site request blocked."}), 403


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("X-XSS-Protection", "1; mode=block")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    if request.path.startswith(("/employer", "/dashboard/employer", "/seeker", "/dashboard/seeker")):
        resp.headers["Cache-Control"] = "no-store"  # don't cache account pages (back button after logout)
    if request.path.startswith((f"/{ADMIN_PATH}", "/api/admin/")):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        resp.headers["Referrer-Policy"] = "no-referrer"   # never leak the secret URL to other sites
    return resp


@app.before_request
def guard_admin_area():
    """Admin URL and admin APIs: optional IP allow-list, and non-admins get 404 on every admin API."""
    path = request.path
    if path.startswith((f"/{ADMIN_PATH}", "/api/admin/")) and not admin_auth.ip_allowed():
        abort(404)
    if path.startswith("/api/admin/"):
        admin_auth.require_admin()
        if request.method != "GET":
            payments.guard_json()            # admin actions need the CSRF token as well as the session


# -------------------------------------------------------- skip demo routes --
@app.route("/skip-seeker")
@app.route("/seeker/skip")
def skip_seeker():
    return redirect(url_for("seeker.skip"))


@app.route("/skip-employer")
@app.route("/employer/skip")
def skip_employer():
    return redirect(url_for("employer.skip"))


# ---------------------------------------------------------------- pages --
@app.route("/")
def index():
    live = data.live_jobs()
    featured_jobs = [j for j in live if j["featured"]][:6]
    categories = {}
    for j in live:
        categories.setdefault(j["industry"], 0)
        categories[j["industry"]] += 1
    return render_template("index.html", featured_jobs=featured_jobs, categories=categories,
                            salary_label=data.salary_label)


@app.route("/jobs")
def jobs():
    live_jobs = data.live_jobs()
    return render_template(
        "jobs.html",
        jobs_json=live_jobs,
        saved_ids=store.saved_job_ids(current_seeker()["id"]) if current_seeker() else [],
        applied_ids=list(store.applied_job_ids(current_seeker()["id"])) if current_seeker() else [],
        locations=data.LOCATIONS,
        industries=data.INDUSTRIES,
        job_types=data.JOB_TYPES,
        work_modes=data.WORK_MODES,
        experience_levels=data.EXPERIENCE_LEVELS,
        salary_label=data.salary_label,
    )


TOP_COMPANIES = [
    {"slug": "northlane-digital", "name": "Northlane Digital", "initials": "ND", "color": "#5D4FE0",
     "industry": "Technology", "location": "Melbourne, VIC", "employees": "250-500",
     "about": "A product engineering studio building web and mobile platforms for brands worldwide."},
    {"slug": "harbourfield-health", "name": "Harbourfield Health", "initials": "HH", "color": "#2DD9B8",
     "industry": "Healthcare", "location": "Brisbane, QLD", "employees": "1,000+",
     "about": "A leading healthcare network delivering compassionate, community-focused patient care."},
    {"slug": "ferro-cole-construction", "name": "Ferro & Cole Construction", "initials": "FC", "color": "#0B1230",
     "industry": "Construction", "location": "Perth, WA", "employees": "500-1,000",
     "about": "Commercial and civil construction specialists delivering landmark projects across the region."},
    {"slug": "bright-retail-co", "name": "Bright Retail Co.", "initials": "BR", "color": "#E0975D",
     "industry": "Retail", "location": "Adelaide, SA", "employees": "100-250",
     "about": "A fast-growing retail group with stores and online experiences across the region."},
]


@app.route("/companies")
def companies():
    items = []
    for c in TOP_COMPANIES:
        count = sum(1 for j in data.live_jobs() if j["company"] == c["name"])
        items.append({**c, "open_roles": count})
    return render_template("companies.html", companies=items)


@app.route("/companies/<slug>")
def company_jobs(slug):
    company = next((c for c in TOP_COMPANIES if c["slug"] == slug), None)
    if not company:
        return render_template("404.html"), 404
    posted = [j for j in data.live_jobs() if j["company"] == company["name"]]
    return render_template("company_jobs.html", company=company, jobs=posted, salary_label=data.salary_label)


@app.route("/jobs/<int:job_id>")
def job_details(job_id):
    job = data.get_job(job_id)
    employer = current_employer()
    # Drafts / pending / rejected jobs are only visible to the employer who owns them.
    if not job or (job["status"] != "Approved" and not (employer and job_store._owns(employer, job))):
        return render_template("404.html"), 404
    if not (employer and job_store._owns(employer, job)):
        job_store.add_view(job_id)
    me = current_seeker()
    is_saved = has_applied = False
    percent, resume_info = 0, None
    if me:
        is_saved = job_id in store.saved_job_ids(me["id"])
        has_applied = job_id in store.applied_job_ids(me["id"])
        profile = store.get_profile(me["id"])
        percent = store.profile_completion(me, profile)[0]
        resume_info = store.get_resume(me["id"])
        if resume_info:
            resume_info["updated_label"] = store.format_date(resume_info["updated_at"])
    similar = [j for j in data.live_jobs() if j["industry"] == job["industry"] and j["id"] != job_id][:3]
    return render_template("job_details.html", job=job, is_saved=is_saved, has_applied=has_applied,
                           similar=similar, profile_percent=percent, resume_info=resume_info,
                           salary_label=data.salary_label)


@app.route("/dashboard/seeker")
@seeker_required
def seeker_dashboard():
    ctx = seeker_portal.portal_context()
    apps = seeker_portal._applications_view(ctx["row"]["id"])
    counts = {st: sum(1 for a in apps if a["status"] == st) for st in store.APPLICATION_STATUSES}
    saved = [j for j in (data.get_job(i) for i in store.saved_job_ids(ctx["row"]["id"])) if j]
    matching_alerts = seeker_portal.matching_alerts_for_seeker(ctx["row"]["id"])
    return render_template("seeker_dashboard.html", **ctx, applications=apps, status_counts=counts,
                           saved=saved, statuses=store.APPLICATION_STATUSES,
                           matching_alerts=matching_alerts,
                           resume_updated=store.format_date(ctx["resume"]["updated_at"]) if ctx["resume"] else "",
                           salary_label=data.salary_label)


@app.route("/dashboard/employer")
@employer_required
def employer_dashboard():
    employer = current_employer()
    my_jobs = sorted(data.jobs_for_employer(employer), key=lambda j: j["posted_days_ago"])
    live_jobs = [j for j in my_jobs if j["status"] == "Approved"]
    my_candidates = data.candidates_for_employer(employer)
    shortlisted = sum(1 for c in my_candidates if c["stage"] in ("Shortlisted", "Interview", "Hired"))
    recent_applicants = sorted(my_candidates, key=lambda c: c["applied_date"], reverse=True)[:5]
    if request.args.get("bulk_cancelled") == "1":
        flash("Payment cancelled - you have not been charged. Your uploaded jobs are saved as drafts.", "info")
    bulk_options = {
        "fields": [{"label": f[0], "key": f[1], "required": f[2], "help": f[4]} for f in excel_service.BULK_FIELDS],
        "industries": data.INDUSTRIES, "job_types": data.JOB_TYPES, "work_modes": data.WORK_MODES,
        "experience_levels": data.EXPERIENCE_LEVELS, "unit_price": data.JOB_POST_PRICE,
        "currency": data.JOB_POST_CURRENCY, "max_jobs": data.MAX_BULK_JOBS,
        "formats": list(excel_service.ALLOWED_EXTENSIONS), "stripe": payments.enabled(),
    }
    return render_template(
        "employer_dashboard.html", company=current_company(), my_jobs=my_jobs,
        active_jobs=len(live_jobs),
        total_views=sum(j.get("views", 0) or 0 for j in my_jobs),
        total_apps=sum(j.get("applications_count", 0) or 0 for j in my_jobs),
        shortlisted=shortlisted, recent_applicants=recent_applicants, bulk_options=bulk_options)


@app.route("/post-job")
@employer_required
def post_job():
    return render_template("post_job.html", industries=data.INDUSTRIES, job_types=data.JOB_TYPES,
                            work_modes=data.WORK_MODES, experience_levels=data.EXPERIENCE_LEVELS,
                            locations=data.LOCATIONS)


# --- Worldwide candidate search (employers) -------------------------------------
@app.route("/employer/candidates")
@employer_required
def employer_candidates():
    return render_template("employer_candidates.html", company=current_company())


@app.get("/api/employer/candidates")
@employer_required
def api_employer_candidates():
    """Search job seekers in any country by keyword/skill and location (country, state, district, city)."""
    keyword = v.clean_text(request.args.get("q"), 100)
    location = v.clean_text(request.args.get("location"), 160)
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    size = 12
    rows, total = store.search_candidates(keyword, location, limit=size, offset=(page - 1) * size)
    return jsonify({"ok": True, "candidates": rows, "total": total, "page": page, "pages": max(1, -(-total // size))})


@app.route("/pricing")
def pricing():
    """Pricing is only visible after login, inside the respective dashboard."""
    if current_employer():
        return render_template("pricing.html", packages=data.PACKAGES)
    if current_seeker():
        return redirect(url_for("seeker.upgrade"))      # seekers see their own plans
    if current_role() == "admin":
        return render_template("pricing.html", packages=data.PACKAGES)
    return redirect(url_for("employer.login", next=url_for("pricing")))


@app.route("/checkout")
@employer_required
def checkout():
    package = data.STANDARD_PACKAGE
    latest = job_store.latest_draft(current_employer())
    draft = {"job_id": latest["id"], "title": latest["title"]} if latest else {}
    return render_template("checkout.html", package=package, draft=draft,
                           cancelled=request.args.get("cancelled") == "1")


@app.route("/applicants")
@employer_required
def applicants():
    mine = data.candidates_for_employer(current_employer())
    grouped = {s: [c for c in mine if c["stage"] == s] for s in data.STAGES}
    return render_template("applicants.html", grouped=grouped, stages=data.STAGES)


# --- Admin (secret URL, password + mandatory 2FA) -------------------------------
ADMIN_LOCK_MSG = "Too many attempts. Try again in 15 minutes."


def _admin_locked(email):
    return (auth_common.is_locked(auth_common.lock_key("admin", email)) or
            auth_common.is_locked(auth_common.lock_key("admin-ip", "*")))


def _admin_fail(email):
    auth_common.record_failure(auth_common.lock_key("admin", email))
    auth_common.record_failure(auth_common.lock_key("admin-ip", "*"))


@app.route(f"/{ADMIN_PATH}/login", methods=["GET", "POST"])
def admin_login():
    if admin_auth.is_admin():
        return redirect(url_for("admin"))
    status = 200
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()[:254]
        password = request.form.get("password") or ""
        status = 401
        if auth_common.csrf_failed():
            flash("Your session expired. Please try again.", "error")
        elif _admin_locked(email):
            admin_auth.audit("login-locked", email)
            flash(ADMIN_LOCK_MSG, "error")
            status = 429
        else:
            acct = admin_auth.check_password(email, password)
            if acct and acct.get("totp_secret"):
                session["admin_pending"] = {"email": email, "ts": int(time.time())}
                admin_auth.audit("password-ok", email)
                return redirect(url_for("admin_verify"))
            if acct:
                app.logger.error("Admin %s has no ADMIN_TOTP_SECRET - 2FA is mandatory, login refused.", email)
            _admin_fail(email)
            admin_auth.audit("login-failed", email)
            flash("Incorrect email or password.", "error")
    return render_template("admin_login.html", step="password"), status


@app.route(f"/{ADMIN_PATH}/verify", methods=["GET", "POST"])
def admin_verify():
    pending = session.get("admin_pending") or {}
    email = pending.get("email") or ""
    if not email or time.time() - int(pending.get("ts") or 0) > admin_auth.PENDING_TIMEOUT:
        session.pop("admin_pending", None)
        if request.method == "POST":
            flash("That took too long. Please sign in again.", "error")
        return redirect(url_for("admin_login"))
    status = 200
    if request.method == "POST":
        status = 401
        acct = admin_auth.accounts().get(email) or {}
        if auth_common.csrf_failed():
            flash("Your session expired. Please try again.", "error")
        elif _admin_locked(email):
            session.pop("admin_pending", None)
            admin_auth.audit("2fa-locked", email)
            flash(ADMIN_LOCK_MSG, "error")
            return redirect(url_for("admin_login"))
        elif admin_auth.verify_totp(acct.get("totp_secret"), request.form.get("code"), email=email):
            auth_common.clear_failures(auth_common.lock_key("admin", email))
            admin_auth.start_session(email)
            admin_auth.audit("login-success", email)
            return redirect(url_for("admin"))
        else:
            _admin_fail(email)
            admin_auth.audit("2fa-failed", email)
            flash("That code is not valid. Enter the current 6-digit code from your authenticator app.", "error")
    return render_template("admin_login.html", step="code", email=email), status


@app.post(f"/{ADMIN_PATH}/logout")
def admin_logout():
    if not auth_common.csrf_failed():
        admin_auth.audit("logout", session.get("admin_email"))
        session.clear()
    return redirect(url_for("index"))


@app.route(f"/{ADMIN_PATH}")
def admin():
    if not admin_auth.is_admin():
        return redirect(url_for("admin_login"))
    every_job = [j for j in data.all_jobs() if j["status"] != "Draft"]
    live_jobs = [j for j in every_job if j["status"] == "Approved"]
    pending_jobs = [j for j in every_job if j["status"] == "Pending"]
    rejected_jobs = [j for j in every_job if j["status"] == "Rejected"]
    stats = job_store.platform_stats()
    seekers = []
    employers = []
    try:
        seekers = db.get_db().table("seekers").select("id, email, full_name, plan, created_at").order("created_at", desc=True).limit(20).execute().data or []
        seekers = [encryption.decrypt_row("seekers", r) for r in seekers]
        employers = db.get_db().table("employers").select("id, email, created_at, companies(name, registered_name)").order("created_at", desc=True).limit(20).execute().data or []
    except Exception:
        pass
    return render_template("admin.html", stats=stats, live_jobs=live_jobs,
                            pending_jobs=pending_jobs, rejected_jobs=rejected_jobs,
                            all_jobs=every_job, reports=job_store.reports(), revenue=stats["revenue_month"],
                            seekers=seekers, employers=employers, applications=job_store.admin_applications(60),
                            location_scope=settings_store.location_scope(), location_scopes=settings_store.SCOPES)


@app.post("/api/admin/settings/location-scope")
def api_admin_location_scope():
    """Admin switch: location dropdowns + searches limited to Australia, or open worldwide."""
    admin_auth.require_admin()
    payments.guard_json()
    ok, msg = settings_store.set_location_scope((request.get_json(silent=True) or {}).get("scope"))
    return jsonify({"ok": ok, "message": msg, "scope": settings_store.location_scope()}), 200 if ok else 400


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Endpoint not found."}), 404
    return render_template("404.html"), 404


# --------------------------------------------------------------- API ----
@app.post("/api/demo-role")
def api_demo_role():
    role = (request.json or {}).get("role", "guest")
    if role not in ("guest", "seeker", "admin", "employer"):
        return jsonify({"ok": False}), 400
    # Testing phase: instant seeker/employer demo switching. Admin can never be reached from here, and the reply
    # must not reveal the secret admin URL.
    if role == "admin" and not admin_auth.is_admin():
        return jsonify({"ok": False, "error": "Not available."}), 403
    if role == "seeker":
        row = store.get_seeker_by_email(seeker_auth.DEMO_EMAIL)
        if not row:
            sid = seeker_auth.seed_demo("SeekerDemo123!")
            row = store.get_seeker(sid)
        if row:
            session.clear()
            session["seeker_id"] = row["id"]
            session["demo_role"] = "seeker"
            session.permanent = True
            return jsonify({"ok": True, "role": "seeker", "redirect": url_for("seeker_dashboard")})

    elif role == "employer":
        emp = db.get_employer_by_email(employer_auth.DEMO_EMAIL)
        if not emp or not emp.get("onboarding_complete"):
            eid = employer_auth.seed_demo("EmployerDemo123!")
            emp = db.get_employer(eid)
        if emp:
            session.clear()
            session["employer_id"] = emp["id"]
            session["demo_role"] = "employer"
            session.permanent = True
            return jsonify({"ok": True, "role": "employer", "redirect": url_for("employer_dashboard")})

    elif role == "guest":
        session.clear()
        session["demo_role"] = "guest"
        return jsonify({"ok": True, "role": "guest", "redirect": url_for("index")})

    elif role == "admin":
        session["demo_role"] = "admin"
        return jsonify({"ok": True, "role": "admin", "redirect": url_for("admin")})
    return jsonify({"ok": True, "role": role})


@app.post("/api/post-job")
@employer_required
def api_post_job():
    payload = request.json or {}
    employer, company = current_employer(), current_company()
    def money(key, default):
        try:
            return max(0, min(10_000_000, int(float(payload.get(key) or default))))
        except (TypeError, ValueError):
            return default

    def pick(key, options):
        value = payload.get(key)
        return value if value in options else options[0]

    title = (str(payload.get("title") or "").strip() or "Untitled role")[:120]
    salary_min, salary_max = money("salary_min", 60000), money("salary_max", 90000)
    if salary_max < salary_min:
        salary_min, salary_max = salary_max, salary_min
    closing = str(payload.get("closing_date") or "")[:10]
    try:
        closing = date.fromisoformat(closing).isoformat()
    except ValueError:
        closing = (date.today() + timedelta(days=30)).isoformat()
    experience = pick("experience", data.EXPERIENCE_LEVELS)
    job_id = job_store.create_job({
        "employer_id": employer["id"],
        "is_demo": False,
        "title": title,
        "company": company["name"],
        "company_initials": company["initials"],
        "company_color": company["color"],
        "location": (v.clean_text(payload.get("location"), 160) or "Remote"),
        "type": pick("type", data.JOB_TYPES),
        "mode": pick("mode", data.WORK_MODES),
        "experience": experience,
        "industry": pick("industry", data.INDUSTRIES),
        "salary_min": salary_min,
        "salary_max": salary_max,
        "tags": [t.strip()[:40] for t in str(payload.get("skills", "")).split(",") if t.strip()][:6] or ["General"],
        "closing_date": closing,
        "featured": False,
        "urgent": False,
        "status": "Draft",
        "views": 0,
        "about_role": (str(payload.get("description") or "").strip() or "Description coming soon.")[:5000],
        "responsibilities": ["Deliver against role objectives", "Work closely with the team"],
        "requirements": [f"Experience level: {experience}"],
        "benefits": ["Flexible working arrangements"],
        "about_company": f"{company['name']} is hiring through JOBFLEX.",
    })
    return jsonify({"ok": True, "job_id": job_id})


@app.post("/api/checkout")
@employer_required
def api_checkout():
    if payments.enabled():
        # Real payments are on: a job can only go live after Stripe confirms payment (payments.fulfill).
        return jsonify({"ok": False, "error": "Payment required.", "stripe": True}), 402
    payload = request.json or {}
    employer = current_employer()
    package = data.STANDARD_PACKAGE
    try:
        wanted = int(payload.get("job_id") or 0)
    except (TypeError, ValueError):
        wanted = 0
    job = job_store.get_job(wanted) if wanted else job_store.latest_draft(employer)
    if not job or job.get("employer_id") != employer["id"] or job.get("status") != "Draft":
        return jsonify({"ok": False, "error": "No draft job to publish."}), 404
    job_store.update_job(job["id"], status="Approved", package=package["id"], featured=False, urgent=False)
    job_store.record_order(employer["id"], job["id"], package)
    return jsonify({"ok": True, "job_id": job["id"]})


@app.post("/api/applicants/<int:candidate_id>/stage")
@employer_required
def api_move_stage(candidate_id):
    new_stage = (request.json or {}).get("stage")
    if job_store.move_stage(current_employer(), candidate_id, new_stage):
        return jsonify({"ok": True, "stage": new_stage})
    return jsonify({"ok": False}), 404


@app.post("/api/admin/jobs/<int:job_id>/moderate")
def api_moderate(job_id):
    admin_auth.require_admin()
    action = (request.json or {}).get("action")
    job = data.get_job(job_id)
    if not job:
        return jsonify({"ok": False}), 404
    mapping = {"approve": "Approved", "reject": "Rejected", "review": "Review", "suspend": "Suspended"}
    if action in mapping:
        job_store.update_job(job_id, status=mapping[action])
        return jsonify({"ok": True, "status": mapping[action]})
    return jsonify({"ok": False}), 400


@app.post("/api/admin/reports/<int:report_id>/resolve")
def api_resolve_report(report_id):
    admin_auth.require_admin()
    if job_store.resolve_report(report_id):
        return jsonify({"ok": True})
    return jsonify({"ok": False}), 404


@app.route("/interview")
@app.route("/interview-practice")
def top_interview_redirect():
    return redirect(url_for("seeker.interview_practice"))


@app.route("/resume")
def top_resume_redirect():
    return redirect(url_for("seeker.resume"))


@app.route("/alerts")
def top_alerts_redirect():
    return redirect(url_for("seeker.alerts"))


# --- Bulk Job Upload Through Excel --------------------------------------------
@app.get("/employer/jobs/template")
@app.get("/employer/jobs/template.<fmt>")
@employer_required
def download_job_template(fmt="xlsx"):
    """Download the bulk-upload template: xlsx (default), csv, docx (Word, also exportable to PDF) or txt."""
    if fmt not in excel_service.TEMPLATES:
        return render_template("404.html"), 404
    build, mimetype, name = excel_service.TEMPLATES[fmt]
    return send_file(build(), mimetype=mimetype, as_attachment=True, download_name=name)


@app.get("/api/employer/jobs/bulk-fields")
@employer_required
def api_bulk_fields():
    """The field names employers must use when preparing a bulk upload (shown before uploading)."""
    return jsonify({"ok": True, "unit_price": data.JOB_POST_PRICE, "currency": data.JOB_POST_CURRENCY,
                    "max_jobs": data.MAX_BULK_JOBS, "formats": list(excel_service.ALLOWED_EXTENSIONS),
                    "fields": [{"label": f[0], "key": f[1], "required": f[2], "example": str(f[3]), "help": f[4]}
                               for f in excel_service.BULK_FIELDS]})


@app.post("/api/employer/jobs/parse-excel")       # old name kept for existing clients
@app.post("/api/employer/jobs/parse-upload")
@employer_required
def api_parse_job_excel():
    """Read an uploaded Excel / CSV / Word / PDF / text file and return the jobs found, for review."""
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "No file uploaded."}), 400
    raw = f.stream.read(excel_service.MAX_FILE_BYTES + 1)
    res = excel_service.parse_upload(f.filename, raw)
    return jsonify(res), 200 if res.get("ok") else 400


@app.post("/api/employer/jobs/bulk-upload")
@employer_required
def api_bulk_upload_jobs():
    """Save the jobs the employer confirmed as unpaid drafts. They go live after /api/payments/bulk-checkout."""
    payments.guard_json()
    payload = request.get_json(silent=True) or {}
    jobs_list = payload.get("jobs")
    if not isinstance(jobs_list, list) or not jobs_list:
        return jsonify({"ok": False, "error": "No jobs provided for upload."}), 400
    res = job_store.bulk_create_jobs(current_employer(), current_company(), jobs_list, default_status="Draft")
    if res.get("ok"):
        res["unit_price"] = data.JOB_POST_PRICE
        res["currency"] = data.JOB_POST_CURRENCY
        res["total"] = float(payments.bulk_total(res["created_count"]))
    return jsonify(res), 200 if res.get("ok") else 400


# --- Complete Deletion Endpoints ----------------------------------------------
@app.post("/api/employer/jobs/<int:job_id>/delete")
@employer_required
def api_delete_employer_job(job_id):
    """Delete an employer's job posting and cascade associated applications."""
    ok, msg = job_store.delete_job(job_id, employer=current_employer())
    if not ok:
        return jsonify({"ok": False, "error": msg}), 403 if "permission" in msg.lower() else 404
    return jsonify({"ok": True, "message": msg})


@app.post("/api/employer/delete-account")
@employer_required
def api_delete_employer_account():
    """Permanently delete employer account, company, and all jobs."""
    emp = current_employer()
    ok, msg = job_store.delete_employer_account(emp["id"])
    if not ok:
        return jsonify({"ok": False, "error": msg}), 500
    session.clear()
    return jsonify({"ok": True, "redirect": url_for("index")})


@app.post("/api/seeker/delete-account")
@seeker_required
def api_delete_seeker_account():
    """Permanently delete seeker account, profile, resumes, and applications."""
    seeker = current_seeker()
    ok = store.delete_seeker_account(seeker["id"])
    if not ok:
        return jsonify({"ok": False, "error": "Failed to delete account."}), 500
    session.clear()
    return jsonify({"ok": True, "redirect": url_for("index")})


@app.post("/api/seeker/resume/reset")
@seeker_required
def api_reset_seeker_resume():
    """Clear seeker resume text and reset resume builder."""
    seeker = current_seeker()
    ok = store.reset_resume(seeker["id"])
    return jsonify({"ok": ok})


@app.post("/api/employer/applications/<int:application_id>/delete")
@employer_required
def api_employer_delete_application(application_id):
    """Employer removes an applicant's application from one of THEIR OWN jobs (backend-authorised)."""
    ok, msg = job_store.delete_application(application_id, employer=current_employer())
    return jsonify({"ok": ok, "message": msg, "error": None if ok else msg}), 200 if ok else 403


@app.post("/api/admin/applications/<int:application_id>/delete")
def api_admin_delete_application(application_id):
    admin_auth.require_admin()
    ok, msg = job_store.delete_application(application_id, admin=True)
    return jsonify({"ok": ok, "message": msg, "error": None if ok else msg}), 200 if ok else 404


@app.post("/api/admin/users/seeker/<int:user_id>/resume/delete")
def api_admin_delete_resume(user_id):
    """Admin removes a seeker's stored resume content (the uploaded resume text/summary)."""
    admin_auth.require_admin()
    ok = store.reset_resume(user_id)
    if ok:
        job_store.log_deletion("resume", user_id, "admin")
    return jsonify({"ok": ok, "message": "Resume content deleted." if ok else "Failed to delete resume."}), 200 if ok else 500


@app.post("/api/admin/jobs/<int:job_id>/delete")
def api_admin_delete_job(job_id):
    """Admin endpoint to permanently delete any job posting."""
    admin_auth.require_admin()
    ok, msg = job_store.delete_job(job_id)
    if ok:
        job_store.log_deletion("job", job_id, "admin")
    return jsonify({"ok": ok, "message": msg}), 200 if ok else 404


@app.post("/api/admin/users/<user_type>/<int:user_id>/delete")
def api_admin_delete_user(user_type, user_id):
    """Admin endpoint to delete any seeker or employer account."""
    admin_auth.require_admin()
    ok, msg = job_store.admin_delete_user(user_type, user_id)
    if ok:
        job_store.log_deletion(user_type, user_id, "admin")
    return jsonify({"ok": ok, "message": msg}), 200 if ok else 400


# ------------------------------------------------------------------ CLI --
@app.cli.command("seed-demo")
def seed_demo_command():
    """Create the demo employer (Northlane Digital) and demo job seeker (Jordan Reyes)."""
    import click
    password = os.environ.get("DEMO_EMPLOYER_PASSWORD") or secrets.token_urlsafe(9) + "7"
    employer_auth.seed_demo(password)
    seeker_auth.seed_demo(password)
    click.echo(f"Demo employer ready:   {employer_auth.DEMO_EMAIL} / {password}")
    click.echo(f"Demo job seeker ready: {seeker_auth.DEMO_EMAIL} / {password}")


@app.cli.command("admin-url")
def admin_url_command():
    """Print the secret admin sign-in URL. Share it only with admins."""
    import click
    base = (os.environ.get("PUBLIC_BASE_URL") or "http://127.0.0.1:5000").rstrip("/")
    click.echo(f"{base}/{ADMIN_PATH}/login")
    if not os.environ.get("ADMIN_URL_PATH") and not os.environ.get("SECRET_KEY"):
        click.echo("WARNING: neither ADMIN_URL_PATH nor SECRET_KEY is set, so this URL changes on every restart.")


@app.cli.command("admin-setup")
@click.option("--email", prompt=True, help="Admin email address")
def admin_setup_command(email):
    """Create the values for a new admin (password hash + 2FA secret). Nothing is stored by this command."""
    import click
    from werkzeug.security import generate_password_hash
    email = email.strip().lower()
    password = click.prompt("New admin password (min 14 characters)", hide_input=True, confirmation_prompt=True)
    if len(password) < 14:
        raise click.ClickException("Use at least 14 characters.")
    secret = admin_auth.new_totp_secret()
    entry = {"email": email, "password_hash": generate_password_hash(password), "totp_secret": secret}
    click.echo("\n1) Add this admin to the server environment (keep it secret), either as one entry of ADMIN_ACCOUNTS:")
    click.echo("   " + json.dumps(entry))
    click.echo("   or, for a single admin:")
    click.echo(f"   ADMIN_EMAIL={email}\n   ADMIN_PASSWORD_HASH={entry['password_hash']}\n   ADMIN_TOTP_SECRET={secret}")
    click.echo("\n2) In Google Authenticator / Microsoft Authenticator / Authy / 1Password choose 'Enter a setup key':")
    click.echo(f"   account: {email}   key: {secret}   (time based)")
    click.echo(f"   or open this link on the phone: {admin_auth.otpauth_uri(email, secret)}")
    click.echo("\n3) Sign in at the secret URL from:  flask --app app admin-url")


# Optional: auto-create the demo employer on boot (handy on hosts with an ephemeral database).
if (os.environ.get("JOBFLEX_SEED_DEMO") == "1" or os.environ.get("NEXORA_SEED_DEMO") == "1") and os.environ.get("DEMO_EMPLOYER_PASSWORD"):
    with app.app_context():
        employer_auth.seed_demo(os.environ["DEMO_EMPLOYER_PASSWORD"])
        seeker_auth.seed_demo(os.environ["DEMO_EMPLOYER_PASSWORD"])


if __name__ == "__main__":
    app.run(debug=True, port=5000)
