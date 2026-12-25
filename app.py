import click
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from flask import Flask, Response, abort, g, render_template, session, jsonify, request, redirect, url_for, send_file, flash
from markupsafe import escape
from werkzeug.middleware.proxy_fix import ProxyFix

import au_time
import data
import db
import job_store
import account
import auth_common
import billing
import employer_auth
import seeker_auth
import seeker_portal
import chatbot
import client_ip
import cv_files
import encryption
import geo
import inbox
import job_alerts
import payments
import price_plans
import questions
import reviews
import salary_guide
import admin_auth
import admin_manage
import admin_routes
import monitoring
import runtime_config
import settings_store
import site_content
import validators as v
import excel_service
import security
import seeker_store as store
from reviews import company_key as _slug
from employer_auth import current_company, current_employer, employer_required
from seeker_auth import current_seeker, seeker_required

runtime_config.check()          # production stops here, with a clear message, if a required setting is missing
app = Flask(__name__)
monitoring.start(app)           # Application Insights; does nothing without a connection string

# --- Security / session config -------------------------------------------------
# Without SECRET_KEY a random key is used: fine locally (everyone is signed out on restart), refused in production.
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
# Trust one proxy hop (Azure App Service, Render, nginx) so https URLs are correct, then replace Cloudflare's own
# address with the visitor's (see client_ip.py). ProxyFix is outermost, so it runs first.
app.wsgi_app = client_ip.ClientIPMiddleware(app.wsgi_app)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

db.init_app(app)
security.install_security(app, admin_prefix="/" + admin_auth.url_path())

# First run: copy the sample job board into Supabase so job search has test data (never in production).
if app.config.get("SUPABASE_CONFIGURED") and auth_common.demo_enabled():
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
app.register_blueprint(account.bp)
app.register_blueprint(billing.bp)
app.register_blueprint(inbox.bp)
app.register_blueprint(job_alerts.api_bp)
app.register_blueprint(reviews.bp)


ADMIN_PATH = admin_auth.url_path()      # secret admin URL prefix (see admin_auth.py)
# Admin sign-in (passkey + mandatory TOTP), one-time setup, invitations, devices, admin management, audit.
app.register_blueprint(admin_routes.create_blueprint(ADMIN_PATH))
# Payments, plans, jobs, applications, prices and website texts.
app.register_blueprint(admin_manage.create_blueprint(ADMIN_PATH))

# Permission (and fresh passkey re-check for critical actions) required by each existing /api/admin endpoint.
# Any /api/admin endpoint missing from this map is Super-Admin-only (fail safe).
ADMIN_API_RULES = {
    "api_admin_location_scope": ("settings.manage", True),
    "api_moderate": ("jobs.moderate", False),
    "api_resolve_report": ("jobs.moderate", False),
    "api_admin_delete_application": ("applications.manage", True),
    "api_admin_delete_resume": ("users.manage", True),
    "api_admin_delete_job": ("jobs.delete", True),
    "api_admin_delete_user": ("users.manage", True),
    **admin_manage.API_RULES,
}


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
    me = employer or seeker_row
    employer_plans = price_plans.plans()
    job_plan = payments.package() or data.STANDARD_PACKAGE
    contact_text = site_content.page("contact")
    return {
        "demo_role": role,
        "unread": inbox.unread_counts(role, me["id"]) if me else {"bell": 0, "messages": 0},
        "employer_user": employer,
        "employer_company": current_company(),
        "seeker_user": store.seeker_display(seeker_row) if seeker_row else None,
        "csrf_token": employer_auth.csrf_token,
        "saved_count": len(store.saved_job_ids(seeker_row["id"])) if seeker_row else 0,
        "stripe_enabled": payments.enabled(),
        "job_plans": employer_plans,
        "job_plan": job_plan,                               # the price shown first ("from A$..")
        "job_price": job_plan["price"],
        "max_bulk_jobs": data.MAX_BULK_JOBS,
        "contact_text": contact_text,
        "support_email": contact_text["support_email"],
        "site_text": site_content.page,                     # texts the admin can change
        "announcement": site_content.announcement,
        "demo_enabled": auth_common.demo_enabled(),
    }


app.add_template_filter(price_plans.money, "money")
app.add_template_filter(price_plans.period, "period")
app.add_template_filter(price_plans.split_soon, "split_soon")
app.add_template_filter(au_time.label, "nice_date")
app.add_template_filter(au_time.day, "date_input")
app.add_template_filter(_slug, "company_key")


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


@app.after_request
def send_due_alerts(resp):
    """Daily and weekly job alerts have no scheduler: ordinary page views start the check (see job_alerts.py)."""
    if request.method == "GET" and app.config["SUPABASE_CONFIGURED"] and request.endpoint not in ("static", "healthz"):
        job_alerts.check_soon()
    return resp


# Testing shortcuts. They answer 404 whenever demo mode is off (always in production unless JOBFLEX_DEMO_MODE=1).
DEMO_ENDPOINTS = {"seeker.skip", "seeker.skip_login", "employer.skip", "employer.skip_login",
                  "skip_seeker", "skip_employer", "api_demo_role"}


@app.before_request
def block_demo_shortcuts():
    if request.endpoint in DEMO_ENDPOINTS and not auth_common.demo_enabled():
        abort(404)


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
        perm, needs_reauth = ADMIN_API_RULES.get(request.endpoint, ("__super_admin__", True))
        allowed = (admin_auth.has_permission(perm) if perm != "__super_admin__"
                   else (admin_auth.current_admin() or {}).get("role") == "super_admin")
        if not allowed:
            admin_auth.audit("permission-denied", status="denied", endpoint=request.endpoint, permission=perm)
            return jsonify({"ok": False, "error": "You do not have permission for this action."}), 403
        if needs_reauth and request.method != "GET" and not admin_auth.reauth_fresh():
            return jsonify({"ok": False, "error": "Confirm it's you with your passkey to continue.",
                            "reauth_required": True}), 401


@app.after_request
def audit_admin_api(resp):
    """Every state-changing admin API call is written to the admin audit log (never request bodies)."""
    if request.path.startswith("/api/admin/") and request.method != "GET" and resp.status_code not in (401, 404):
        details = {k: v for k, v in (request.view_args or {}).items()}
        body = request.get_json(silent=True) if request.is_json else None
        if isinstance(body, dict):
            details.update({k: body[k] for k in ("action", "scope") if k in body})
        details.update(g.get("audit_extra") or {})
        admin_auth.audit(f"api:{request.endpoint}", status="success" if resp.status_code < 400 else "failure",
                         http_status=resp.status_code, **details)
    return resp


# -------------------------------------------------------- skip demo routes --
@app.route("/skip-seeker")
@app.route("/seeker/skip")
def skip_seeker():
    return redirect(url_for("seeker.skip"))


@app.route("/skip-employer")
@app.route("/employer/skip")
def skip_employer():
    return redirect(url_for("employer.skip"))


# ---------------------------------------------------------------- health --
@app.get("/healthz")
def healthz():
    """Liveness probe for the host's health check: answers instantly, touches no database or session."""
    resp = jsonify({"ok": True})
    resp.headers["Cache-Control"] = "no-store"
    return resp


_ready = {"at": -1e9, "ok": False}


@app.get("/readyz")
def readyz():
    """Can this server reach the database? For monitoring and the check after a deployment. The answer is reused
    for 5 seconds so the address cannot be used to flood the database. Do NOT use it as Azure's health check path:
    a short database outage would make Azure restart every healthy server (use /healthz there)."""
    if time.monotonic() - _ready["at"] > 5:
        try:
            db.get_db().table("jobs").select("id").limit(1).execute()
            _ready["ok"] = True
        except Exception as exc:
            app.logger.error("Readiness check: database not reachable (%s)", type(exc).__name__)
            _ready["ok"] = False
        _ready["at"] = time.monotonic()
    resp = jsonify({"ok": _ready["ok"]})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200 if _ready["ok"] else 503


# ---------------------------------------------------------------- pages --
@app.route("/")
def index():
    live = data.live_jobs()
    latest_jobs = sorted(live, key=lambda j: not j["featured"])[:6]       # featured first, then the newest
    categories = {}
    for j in live:
        categories.setdefault(j["industry"], 0)
        categories[j["industry"]] += 1
    return render_template("index.html", latest_jobs=latest_jobs, categories=categories,
                            live_count=len(live), hiring_count=len({_slug(j["company"]) for j in live}),
                            salary_label=data.salary_label)


# What the job list in the browser needs. The rest (texts, view counts, internal ids) stays on the server.
LIST_FIELDS = ("id", "title", "company", "company_initials", "company_color", "location", "type", "mode", "experience",
               "industry", "salary_min", "salary_max", "tags", "featured", "urgent", "posted_days_ago")


@app.route("/jobs")
def jobs():
    live_jobs = [{k: j[k] for k in LIST_FIELDS} for j in data.live_jobs()]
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
        searches=job_alerts.for_seeker(current_seeker()["id"])[:3] if current_seeker() else [],
        frequencies=job_alerts.FREQUENCIES, synonyms=job_alerts.SYNONYMS,
    )


def _companies(jobs):
    """The companies behind these jobs, most open roles first."""
    found = {}
    for j in jobs:
        item = found.setdefault(_slug(j["company"]), {
            "slug": _slug(j["company"]), "name": j["company"], "initials": j["company_initials"],
            "color": j["company_color"], "industry": j["industry"], "location": j["location"], "jobs": []})
        item["jobs"].append(j)
    for item in found.values():
        item["open_roles"] = len(item["jobs"])
    return sorted(found.values(), key=lambda c: (-c["open_roles"], c["name"].lower()))


def hiring_companies():
    """Companies with at least one live job, most open roles first. Built from real jobs only."""
    return _companies(data.live_jobs())


@app.route("/companies")
def companies():
    return render_template("companies.html", companies=hiring_companies(), ratings=reviews.all_ratings())


@app.route("/companies/<slug>")
def company_jobs(slug):
    company = next((c for c in hiring_companies() if c["slug"] == slug), None)
    shown, me = reviews.published(slug), current_seeker()
    may_review = bool(me and shown is not None and reviews.applied_company(me["id"], slug))
    if not company and (shown or may_review):           # nothing open right now, but its reviews stay
        company = next(iter(_companies(j for j in data.all_jobs() if j["status"] == job_store.EXPIRED
                                       and _slug(j["company"]) == slug)), None)
    if not company:
        return render_template("404.html"), 404
    return render_template("company_jobs.html", company=company, jobs=[j for j in company["jobs"] if job_store.is_live(j)],
                           salary_label=data.salary_label, reviews=shown, rating=reviews.summary(shown),
                           may_review=may_review, my_review=reviews.own(me["id"], slug) if may_review else None,
                           ratings=reviews.RATINGS, limits=(reviews.MAX_TITLE, reviews.MIN_BODY, reviews.MAX_BODY))


@app.get("/salary-guide")
def salary_guide_page():
    words = v.clean_text(request.args.get("q"), 60)
    chosen = {key: request.args.get(key, "") for key in salary_guide.GROUPS}
    chosen = {key: value if value in salary_guide.GROUPS[key][1] else "" for key, value in chosen.items()}
    return render_template("salary_guide.html", guide=salary_guide.build(words, **chosen), words=words, chosen=chosen,
                           options=salary_guide.GROUPS, min_ads=salary_guide.MIN_ADS)


# ------------------------------------------- legal, contact, search engines --
@app.get("/privacy")
def privacy():
    return render_template("privacy.html")


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.get("/contact")
def contact():
    return render_template("contact.html")


@app.get("/career-resources")
def career_resources():
    return render_template("career_resources.html")


def search_indexing():
    """Google may list the site only after launch, when SEARCH_INDEXING=1 is set. Until then it is a test site."""
    return os.environ.get("SEARCH_INDEXING", "").strip() == "1"


@app.get("/robots.txt")
def robots_txt():
    # Never name the private admin address here: this file is public.
    if search_indexing():
        lines = ["User-agent: *", "Disallow: /api/", "Disallow: /dashboard/", "Disallow: /checkout",
                 "Allow: /", f"Sitemap: {_public_base()}/sitemap.xml"]
    else:
        lines = ["User-agent: *", "Disallow: /"]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@app.get("/sitemap.xml")
def sitemap_xml():
    paths = [url_for(n) for n in ("index", "jobs", "companies", "salary_guide_page", "career_resources", "contact", "privacy", "terms")]
    live = data.live_jobs()
    paths += [url_for("company_jobs", slug=s) for s in sorted({_slug(j["company"]) for j in live})]
    paths += [url_for("job_details", job_id=j["id"]) for j in live]
    base = _public_base()
    urls = "".join(f"<url><loc>{escape(base + p)}</loc></url>" for p in paths[:50000])
    return Response('<?xml version="1.0" encoding="UTF-8"?>'
                    f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
                    mimetype="application/xml")


def _public_base():
    return (os.environ.get("PUBLIC_BASE_URL") or request.host_url).strip().rstrip("/")


@app.get("/favicon.ico")
def favicon():
    return app.send_static_file("images/favicon.ico")


@app.route("/jobs/<int:job_id>")
def job_details(job_id):
    job = data.get_job(job_id)
    employer = current_employer()
    if not job:
        return render_template("404.html"), 404
    is_owner = bool(employer and job_store._owns(employer, job))
    me = current_seeker()
    is_saved = bool(me and job_id in store.saved_job_ids(me["id"]))
    has_applied = bool(me and job_id in store.applied_job_ids(me["id"]))
    # A job that is not live is only for the employer who owns it. People who saved it or applied to it keep seeing
    # it after it has ended.
    ended = job["status"] == job_store.EXPIRED and (is_saved or has_applied)
    if job["status"] == job_store.EXPIRED and not (is_owner or ended):
        similar = [j for j in data.live_jobs() if j["industry"] == job["industry"]][:3]
        return render_template("job_ended.html", similar=similar, salary_label=data.salary_label), 410
    if job["status"] != "Approved" and not (is_owner or ended):
        return render_template("404.html"), 404
    if job["status"] == "Approved" and not is_owner:
        job_store.add_view(job_id)
    percent, cv = 0, None
    if me:
        percent = store.profile_completion(me, store.get_profile(me["id"]))[0]
        cv = seeker_portal._saved_cv(me["id"])
    similar = [j for j in data.live_jobs() if j["industry"] == job["industry"] and j["id"] != job_id][:3]
    return render_template("job_details.html", job=job, is_saved=is_saved, has_applied=has_applied,
                           similar=similar, profile_percent=percent, cv=cv, salary_label=data.salary_label,
                           closes=store.format_date(job["closing_date"]),
                           rating=reviews.summary(reviews.published(_slug(job["company"]))),
                           report_reasons=seeker_portal.REPORT_REASONS)


@app.route("/dashboard/seeker")
@seeker_required
def seeker_dashboard():
    ctx = seeker_portal.portal_context()
    apps = seeker_portal._applications_view(ctx["row"]["id"])
    counts = {st: sum(1 for a in apps if a["status"] == st) for st in store.APPLICATION_STATUSES}
    saved = [j for j in (data.get_job(i) for i in store.saved_job_ids(ctx["row"]["id"])) if j]
    matching_alerts = job_alerts.recent_matches(ctx["row"]["id"])
    return render_template("seeker_dashboard.html", **ctx, applications=apps, status_counts=counts,
                           saved=saved, statuses=store.APPLICATION_STATUSES,
                           matching_alerts=matching_alerts, interviews=seeker_portal.upcoming_interviews(apps),
                           resume_updated=store.format_date(ctx["resume"]["updated_at"]) if ctx["resume"] else "",
                           salary_label=data.salary_label)


def _bulk_plans():
    return [{"id": p["id"], "name": p["name"], "price": p["price"], "days": p["days"]}
            for p in price_plans.plans()]


@app.route("/dashboard/employer")
@employer_required
def employer_dashboard():
    employer = current_employer()
    my_jobs = sorted(data.jobs_for_employer(employer), key=lambda j: j["posted_days_ago"])
    live_jobs = [j for j in my_jobs if job_store.is_live(j)]
    my_candidates = data.candidates_for_employer(employer)
    shortlisted = sum(1 for c in my_candidates if c["stage"] in ("Shortlisted", "Interview", "Offer", "Hired"))
    recent_applicants = sorted(my_candidates, key=lambda c: c["applied_date"], reverse=True)[:5]
    if request.args.get("bulk_cancelled") == "1":
        flash("Payment cancelled - you have not been charged. Your uploaded jobs are saved as drafts.", "info")
    bulk_options = {
        "fields": [{"label": f[0], "key": f[1], "required": f[2], "help": f[4]} for f in excel_service.BULK_FIELDS],
        "industries": data.INDUSTRIES, "job_types": data.JOB_TYPES, "work_modes": data.WORK_MODES,
        "experience_levels": data.EXPERIENCE_LEVELS, "unit_price": payments.job_price(),
        "plans": _bulk_plans(), "currency": data.JOB_POST_CURRENCY, "max_jobs": data.MAX_BULK_JOBS,
        "formats": list(excel_service.ALLOWED_EXTENSIONS), "stripe": payments.enabled(),
        "closing": [d.isoformat() for d in excel_service.closing_limits()],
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
                            locations=data.LOCATIONS, closing_limits=excel_service.closing_limits(),
                            max_questions=questions.MAX_QUESTIONS)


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
        return render_template("pricing.html")
    if current_seeker():
        return redirect(url_for("seeker_dashboard"))    # JOBFLEX is free for job seekers
    if current_role() == "admin":
        return render_template("pricing.html")
    return redirect(url_for("employer.login", next=url_for("pricing")))


@app.route("/checkout")
@employer_required
def checkout():
    employer = current_employer()
    package = payments.package(request.args.get("package")) or payments.package()
    if not package:
        flash("Job posts can't be bought right now. Please try again later.", "error")
        return redirect(url_for("employer_dashboard"))
    job = job_store.get_job(request.args.get("job")) if request.args.get("job") else job_store.latest_draft(employer)
    if job and (job.get("employer_id") != employer["id"] or not job_store.can_pay(job)):
        return render_template("404.html"), 404
    draft = {"job_id": job["id"], "title": job["title"], "renew": job["status"] != "Draft",
             "live_until": job.get("ends_at"), "ended": job.get("ended")} if job else {}
    return render_template("checkout.html", package=package, draft=draft,
                           cancelled=request.args.get("cancelled") == "1")


@app.route("/applicants")
@employer_required
def applicants():
    mine = data.candidates_for_employer(current_employer())
    job = data.get_job(request.args.get("job"))         # set when opened from a notification about one job
    if job:
        mine = [c for c in mine if c["job_id"] == job["id"]]
    grouped = {s: [c for c in mine if c["stage"] == s] for s in job_store.STAGES}
    return render_template("applicants.html", grouped=grouped, stages=job_store.STAGES, candidates=mine,
                           only_job=job if mine else None)


# --- Admin dashboard (sign-in lives in admin_routes.py: passkey + mandatory TOTP) ----------
@app.route(f"/{ADMIN_PATH}")
def admin():
    if not admin_auth.is_admin():
        return redirect(url_for("adminauth.login"))
    me = admin_auth.current_admin()
    if not admin_auth.has_permission("dashboard.view", me):
        return render_template("404.html"), 404
    can = lambda perm: admin_auth.has_permission(perm, me)  # noqa: E731
    every_job = [j for j in data.all_jobs() if j["status"] != "Draft"]
    live_jobs = [j for j in every_job if job_store.is_live(j)]
    pending_jobs = [j for j in every_job if j["status"] == "Pending"]
    rejected_jobs = [j for j in every_job if j["status"] == "Rejected"]
    stats = job_store.platform_stats()
    seekers = []
    employers = []
    if can("users.manage"):                 # personal data is only loaded for admins allowed to manage users
        try:
            seekers = db.get_db().table("seekers").select("id, email, full_name, created_at").order("created_at", desc=True).limit(20).execute().data or []
            seekers = [encryption.decrypt_row("seekers", r) for r in seekers]
            employers = db.get_db().table("employers").select("id, email, created_at, companies(name, registered_name)").order("created_at", desc=True).limit(20).execute().data or []
        except Exception:
            pass
    return render_template("admin.html", stats=stats, live_jobs=live_jobs,
                            pending_jobs=pending_jobs, rejected_jobs=rejected_jobs,
                            all_jobs=every_job, reports=job_store.reports(), revenue=stats["revenue_month"],
                            revenue_trend=job_store.revenue_by_month() if can("payments.view") else [],
                            seekers=seekers, employers=employers,
                            applications=job_store.admin_applications(60) if can("applications.manage") else [],
                            location_scope=settings_store.location_scope(), location_scopes=settings_store.SCOPES,
                            me=admin_auth.public_admin(me), can=can, admin_base=f"/{ADMIN_PATH}")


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
            auth_common.mark_login()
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
            auth_common.mark_login()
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
    payload = request.get_json(silent=True) or {}
    # The same rules as a bulk upload: nothing the employer left out is filled in for them.
    job, issues = excel_service.normalize_job(payload)
    if issues:
        return jsonify({"ok": False, "error": " ".join(issues), "issues": issues}), 400
    row = job_store.draft_row(current_employer(), current_company(), job)
    try:
        asked = questions.clean(payload.get("questions") or [])
    except questions.QuestionError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if asked:
        row["questions"] = asked
    return jsonify({"ok": True, "job_id": job_store.create_job(row)})


@app.post("/api/checkout")
@employer_required
def api_checkout():
    if payments.enabled():
        # Real payments are on: a job can only go live after Stripe confirms payment (payments.fulfill).
        return jsonify({"ok": False, "error": "Payment required.", "stripe": True}), 402
    if not payments.free_publishing():
        return jsonify({"ok": False, "error": payments.UNAVAILABLE}), 503
    payload = request.get_json(silent=True) or {}
    employer = current_employer()
    package, problem = payments.plan_for_checkout(payload)
    if problem:
        return problem
    try:
        wanted = int(payload.get("job_id") or 0)
    except (TypeError, ValueError):
        wanted = 0
    job = job_store.get_job(wanted) if wanted else job_store.latest_draft(employer)
    if not job or job.get("employer_id") != employer["id"] or not job_store.can_pay(job):
        return jsonify({"ok": False, "error": "No draft job to publish."}), 404
    payments.publish_paid_jobs(employer["id"], [job["id"]], package)
    return jsonify({"ok": True, "job_id": job["id"]})


@app.post("/api/applicants/<int:candidate_id>/stage")
@employer_required
def api_move_stage(candidate_id):
    payload = request.get_json(silent=True) or {}
    stage, details, extra = payload.get("stage"), {}, ""
    if stage == "Interview":
        when, error = _interview_time(payload.get("interview_at"))
        if error:
            return jsonify({"ok": False, "error": error}), 400
        details = {"interview_at": when.isoformat() if when else None,
                   "interview_details": _long_text(payload.get("interview_details"), 1000)}
        extra = f"Time: {_time_label(when, payload.get('timezone'))}." if when else "The time is still to be confirmed."
    elif stage == "Rejected":
        details = {"feedback": _long_text(payload.get("feedback"), 1000)}
        extra = "The employer left feedback for you." if details["feedback"] else ""
    try:
        before = job_store.move_stage(current_employer(), candidate_id, stage, **details)
    except Exception as exc:
        app.logger.error("Applicant %s not moved (%s). Has supabase/migration_008 been run?", candidate_id,
                         type(exc).__name__)
        return jsonify({"ok": False, "error": "This could not be saved right now. Please try again later."}), 503
    if not before:
        return jsonify({"ok": False, "error": "Applicant not found."}), 404
    changed = any((before.get(k) or "") != (value or "") for k, value in details.items())
    if before.get("stage") != stage or changed:
        inbox.stage_changed(before, data.get_job(before["job_id"]), stage, extra)
    return jsonify({"ok": True, "stage": stage, **details})


def _long_text(value, limit):
    return str(value or "").replace("\r\n", "\n").strip()[:limit]


def _interview_time(value):
    """(time or None, error). The browser sends the chosen local time as UTC."""
    if not value:
        return None, None
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None, "Enter a valid interview date and time."
    if not timedelta(0) < when - datetime.now(timezone.utc) < timedelta(days=366):
        return None, "The interview must be in the future, within one year."
    return when, None


def _time_label(when, zone_name):
    """For emails, in the employer's time zone. Pages show the reader's own local time."""
    try:
        local, name = when.astimezone(ZoneInfo(str(zone_name)[:60])), str(zone_name)[:60]
    except Exception:                       # unknown zone, or no time zone data on this computer
        local, name = when, "UTC"
    return f"{local:%A} {local.day} {local:%B %Y, %H:%M} ({name})"


@app.get("/employer/applicants/<int:application_id>/cv")
@employer_required
def employer_applicant_cv(application_id):
    """CV of someone who applied to one of THIS employer's jobs (anyone else's application answers 404)."""
    application = job_store.applicant_for_employer(current_employer(), application_id)
    try:
        target = cv_files.link(application["seeker_id"]) if application else None
    except cv_files.CVUnavailable as exc:
        flash(str(exc), "error")
        return redirect(url_for("applicants"))
    if not target:
        return render_template("404.html"), 404
    return redirect(target)


@app.post("/api/admin/jobs/<int:job_id>/moderate")
def api_moderate(job_id):
    admin_auth.require_admin()
    action = (request.json or {}).get("action")
    job = data.get_job(job_id)
    if not job:
        return jsonify({"ok": False}), 404
    mapping = {"approve": "Approved", "reject": "Rejected", "review": "Review", "suspend": "Suspended"}
    if action == "approve" and job["status"] in (job_store.EXPIRED, "Draft"):
        return jsonify({"ok": False, "error": "This job's paid time is over or not paid yet. The employer has to pay "
                                              "for it before it can go live."}), 409
    if action in mapping:
        job_store.set_status(job, mapping[action])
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
    return jsonify({"ok": True, "unit_price": payments.job_price(), "plans": _bulk_plans(),
                    "currency": data.JOB_POST_CURRENCY, "max_jobs": data.MAX_BULK_JOBS, "formats": list(excel_service.ALLOWED_EXTENSIONS),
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
    res = job_store.bulk_create_jobs(current_employer(), current_company(), jobs_list)
    if res.get("ok"):
        plan = payments.package(payload.get("package")) or payments.package() or data.STANDARD_PACKAGE
        res["unit_price"], res["package"] = plan["price"], plan["id"]
        res["currency"] = data.JOB_POST_CURRENCY
        res["total"] = float(payments.bulk_total(res["created_count"], plan))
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


def _cli_request_context():
    base = (os.environ.get("PUBLIC_BASE_URL") or "http://localhost:5000").rstrip("/")
    return app.test_request_context("/", base_url=base, environ_base={"REMOTE_ADDR": "cli"})


@app.cli.command("admin-status")
def admin_status_command():
    """Check the admin authentication configuration (store, key, WebAuthn) and whether setup is closed."""
    import admin_store
    with _cli_request_context():
        click.echo(f"Admin store backend : {admin_store.backend_name()}  (production={admin_store.is_production()})")
        problems = admin_auth.config_problems()
        for p in problems:
            click.echo(f"PROBLEM: {p}")
        if not problems:
            click.echo("Configuration       : OK")
        try:
            init = admin_auth.init_record()
            click.echo("Initial setup       : " + ("CLOSED (initialized " +
                       time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(init["initialized_at"])) + ")"
                       if init else ("CLOSED (active Super Admin exists)" if admin_auth.is_initialized() else "OPEN")))
            admins = admin_auth.list_admins()
            click.echo(f"Administrators      : {sum(1 for a in admins if a.get('status') == 'active')} active, {len(admins)} total")
        except Exception as exc:
            click.echo(f"Store not reachable : {type(exc).__name__} - admin sign-in fails closed until fixed.")
        click.echo(f"Setup token set     : {admin_auth.setup_token_configured()}")


@app.cli.command("admin-setup-token")
def admin_setup_token_command():
    """Print a new random value for ADMIN_SETUP_TOKEN (store it as an App Service setting, never in git)."""
    click.echo(secrets.token_urlsafe(36))


@app.cli.command("admin-emergency-reset")
@click.option("--email", prompt=True, help="Email of the administrator who lost every passkey AND authenticator")
def admin_emergency_reset_command(email):
    """BREAK-GLASS: reset one admin's passkeys + TOTP and print a 1-hour single-use re-enrollment link.

    Works only from a shell on the server (Render Shell / App Service SSH), protected by the hosting account.
    It never reopens the initial registration and is always written to the audit log."""
    with _cli_request_context():
        target = admin_auth.get_admin_by_email(email)
        if not target or target.get("status") in ("setup_pending",):
            raise click.ClickException("No registered administrator with that email.")
        click.echo(f"About to RESET {target['email']} ({admin_auth.ROLES.get(target.get('role'))}): all passkeys, "
                   "the authenticator secret and recovery codes will be removed.")
        if click.prompt("Type RESET to continue") != "RESET":
            raise click.ClickException("Cancelled.")
        target, token = admin_auth.reset_enrollment(target["id"], "cli-emergency", seconds=3600)
        admin_auth.audit("emergency-reset", email="cli-emergency", target=target["email"])
        admin_auth.notify(target, "Emergency reset of your JOBFLEX admin sign-in",
                          "Your passkeys and authenticator app were reset from the server console.")
        admin_auth.notify_super_admins("JOBFLEX admin emergency reset",
                                       f"An emergency reset was run for {target['email']} from the server console.",
                                       exclude=target["id"])
        click.echo("\nSingle-use re-enrollment link (valid 1 hour - open it on the admin's own device):")
        click.echo(admin_auth.invite_url(token))


# Optional: auto-create the demo employer on boot (handy on hosts with an ephemeral database).
if (os.environ.get("JOBFLEX_SEED_DEMO") == "1" or os.environ.get("NEXORA_SEED_DEMO") == "1") and os.environ.get("DEMO_EMPLOYER_PASSWORD"):
    with app.app_context():
        employer_auth.seed_demo(os.environ["DEMO_EMPLOYER_PASSWORD"])
        seeker_auth.seed_demo(os.environ["DEMO_EMPLOYER_PASSWORD"])


if __name__ == "__main__":
    app.run(debug=True, port=5000)  # nosec B201 - developer's own computer only; servers start with gunicorn
