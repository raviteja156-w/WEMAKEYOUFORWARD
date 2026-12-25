"""Admin pages and APIs: payments, plans, jobs, applications, prices, website texts and company reviews.

Pages live under the secret admin address. APIs live under /api/admin/ and are protected in app.guard_admin_area():
signed-in admin, CSRF token, the permission in API_RULES and - where the second value is True - a fresh passkey check.
Every call is written to the audit log by app.audit_admin_api(); _note() adds ids and settings, never personal data.
"""
import logging
from functools import wraps

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException

import admin_auth as aa
import admin_records as rec
import auth_common
import data
import job_store
import payments
import price_plans
import questions
import reviews
import site_content
from db import schema_missing

log = logging.getLogger(__name__)

RUN_SQL = "The database update is missing. Run the newest files of the supabase folder in Supabase first (migration_008, 009)."

# endpoint -> (permission, fresh passkey check needed)
API_RULES = {
    "adminmanage.api_job_create": ("jobs.edit", False),
    "adminmanage.api_job_update": ("jobs.edit", False),
    "adminmanage.api_application_create": ("applications.manage", False),
    "adminmanage.api_application_stage": ("applications.manage", False),
    "adminmanage.api_price_create": ("prices.manage", True),
    "adminmanage.api_price_update": ("prices.manage", True),
    "adminmanage.api_price_active": ("prices.manage", True),
    "adminmanage.api_price_delete": ("prices.manage", True),
    "adminmanage.api_content_save": ("content.manage", True),
    "adminmanage.api_content_reset": ("content.manage", True),
    "adminmanage.api_review_status": ("reviews.manage", False),
    "adminmanage.api_review_delete": ("reviews.manage", True),
}


def _note(**details):
    g.audit_extra = details


def _page_number():
    return max(1, min(request.args.get("page", 1, type=int) or 1, 100_000))


def create_blueprint(admin_path):
    bp = Blueprint("adminmanage", __name__)
    base = f"/{admin_path}"

    def page(rule, perm, **options):
        """A signed-in admin page: login first, then the permission; a database problem is said, not hidden."""
        def deco(fn):
            @bp.route(base + rule, **options)
            @wraps(fn)
            def wrapper(*args, **kw):
                admin = aa.current_admin()
                if not admin:
                    return redirect(url_for("adminauth.login"))
                g.admin_ctx = {"me": aa.public_admin(admin), "can": lambda p: aa.has_permission(p, admin), "admin_base": base}
                if perm and not aa.has_permission(perm, admin):
                    aa.audit("permission-denied", status="denied", permission=perm, endpoint=request.endpoint)
                    return _message("No access", "You do not have permission to open this page.", 403)
                try:
                    return fn(*args, **kw)
                except HTTPException:
                    raise
                except Exception as exc:
                    log.exception("Admin page %s failed", request.endpoint)
                    return _message("Not available", RUN_SQL if schema_missing(exc) else
                                    "The database did not answer. Try again in a minute.", 503)
            return wrapper
        return deco

    def show(template, **values):
        return render_template(f"admin_manage/{template}.html", **g.admin_ctx, **values)

    def _message(title, message, status):
        return render_template("admin_auth/message.html", title=title, message=message), status

    def api(rule):
        """A changing admin API. The access checks already ran in app.guard_admin_area()."""
        def deco(fn):
            @bp.post("/api/admin" + rule)
            @wraps(fn)
            def wrapper(*args, **kw):
                aa.require_admin()
                form = request.get_json(silent=True)
                try:
                    out = fn(form if isinstance(form, dict) else {}, *args, **kw)
                except (rec.FormError, price_plans.PriceError, site_content.ContentError) as exc:
                    return jsonify({"ok": False, "error": str(exc), "field": exc.field}), 400
                except HTTPException:
                    raise
                except Exception as exc:
                    log.exception("Admin action %s failed", request.endpoint)
                    return jsonify({"ok": False, "error": RUN_SQL if schema_missing(exc) else
                                    "Not saved: the database did not answer. Try again in a minute."}), 503
                if out is None or out is False:
                    return jsonify({"ok": False, "error": "This entry no longer exists. Reload the page."}), 404
                return jsonify({"ok": True, **out})
            return wrapper
        return deco

    # ------------------------------------------------------------- pages --
    @page("/payments", "payments.view")
    def payments_page():
        which, number = request.args.get("show", ""), _page_number()
        which = which if which in rec.PAYMENT_FILTERS else ""
        result = rec.payments_page(which, number)
        return show("payments", filters=rec.PAYMENT_FILTERS, which=which, page=number, pages=rec.pages(result["total"]),
                    totals=rec.payment_totals(), webhook_ready=payments.enabled() and bool(payments.webhook_secret()), **result)

    @page("/plans", "payments.view")
    def plans_page():
        which = request.args.get("show", "")
        which = which if which in rec.PLAN_FILTERS else ""
        jobs = rec.job_plans()
        counts = {k: sum(1 for r in jobs if not k or r["state"] == k) for k in rec.PLAN_FILTERS}
        return show("plans", filters=rec.PLAN_FILTERS, which=which, counts=counts,
                    jobs=[r for r in jobs if not which or r["state"] == which])

    @page("/find-seeker", "applications.manage", methods=["POST"])
    def find_seeker():
        """Looks an email address up without putting it in a web address (addresses end up in logs)."""
        target = "adminmanage.applications_page"
        if auth_common.csrf_failed():
            flash("Your session expired. Please try again.", "error")
            return redirect(url_for(target))
        person = rec.find_seeker(request.form.get("email"))
        if not person:
            flash("No job seeker has this email address.", "error")
            return redirect(url_for(target))
        return redirect(url_for(target, seeker=person["id"]))

    @page("/jobs", "jobs.edit")
    def jobs_page():
        query, which, number = request.args.get("q", "").strip()[:80], request.args.get("show", ""), _page_number()
        which = which if which in rec.JOB_FILTERS else ""
        rows, total = rec.jobs_page(query, which, number)
        return show("jobs", rows=rows, total=total, page=number, pages=rec.pages(total), query=query, which=which,
                    filters=rec.JOB_FILTERS, state=rec.job_state)

    def _job_form(job):
        return show("job_form", job=job or {}, employers=rec.employer_choices(), statuses=rec.JOB_STATUSES,
                    job_types=data.JOB_TYPES, work_modes=data.WORK_MODES, levels=data.EXPERIENCE_LEVELS,
                    industries=data.INDUSTRIES, default_days=job_store.DEFAULT_DAYS,
                    max_questions=questions.MAX_QUESTIONS)

    @page("/jobs/new", "jobs.edit")
    def job_new():
        return _job_form(None)

    @page("/jobs/<int:job_id>", "jobs.edit")
    def job_edit(job_id):
        job = job_store.get_job(job_id)
        return _job_form(job) if job else _message("Not found", "This job no longer exists.", 404)

    @page("/applications", "applications.manage")
    def applications_page():
        stage, number = request.args.get("show", ""), _page_number()
        stage = stage if stage in rec.APPLICATION_STAGES else ""
        job_id, seeker_id = request.args.get("job", type=int), request.args.get("seeker", type=int)
        rows, total = rec.applications_page(stage, seeker_id, job_id, number)
        return show("applications", rows=rows, total=total, page=number, pages=rec.pages(total), which=stage,
                    stages=rec.APPLICATION_STAGES, job_id=job_id, seeker_id=seeker_id)

    @page("/prices", "prices.manage")
    def prices_page():
        return show("prices", rows=price_plans.plans(include_off=True, fresh=True), max_days=price_plans.MAX_DAYS)

    @page("/reviews", "reviews.manage")
    def reviews_page():
        which, number = request.args.get("show", reviews.WAITING), _page_number()
        rows, total = reviews.admin_page(which, number)
        return show("reviews", rows=rows, total=total, page=number, pages=rec.pages(total), which=which,
                    filters={**reviews.STATUSES, "": "All"}, ratings=reviews.RATINGS)

    @page("/content", "content.manage")
    def content_page():
        return show("content", groups=site_content.GROUPS, changed=site_content.changed)

    @page("/content/<group>", "content.manage")
    def content_edit(group):
        if group not in site_content.GROUPS:
            return _message("Not found", "There is no such page.", 404)
        return show("content_form", group=group, spec=site_content.GROUPS[group], values=site_content.values(group),
                    changed=site_content.changed(group))

    # -------------------------------------------------------------- APIs --
    @api("/reviews/<int:review_id>/status")
    def api_review_status(form, review_id):
        status = form.get("status")
        if status not in (reviews.PUBLISHED, reviews.HIDDEN):
            raise rec.FormError("Choose Publish or Hide.", "status")
        _note(review_status=status)
        return reviews.set_status(review_id, status) and {
            "message": "The review is online." if status == reviews.PUBLISHED else "The review is hidden."}

    @api("/reviews/<int:review_id>/delete")
    def api_review_delete(form, review_id):
        return reviews.delete(review_id) and {"message": "Review deleted."}

    @api("/jobs")
    def api_job_create(form):
        job_id = rec.save_job(form)
        _note(job_id=job_id, job_status=form.get("status"))
        return {"message": "Job added.", "next": url_for("adminmanage.jobs_page"), "id": job_id}

    @api("/jobs/<int:job_id>")
    def api_job_update(form, job_id):
        saved = rec.save_job(form, job_id)
        _note(job_status=str(form.get("status"))[:20])
        return saved and {"message": "Job saved.", "next": url_for("adminmanage.jobs_page")}

    @api("/applications")
    def api_application_create(form):
        application_id = rec.add_application(form)
        _note(application_id=application_id)
        return {"message": "Application added.", "id": application_id}

    @api("/applications/<int:application_id>/stage")
    def api_application_stage(form, application_id):
        done = rec.set_stage(application_id, form.get("stage"))
        _note(stage=str(form.get("stage"))[:20])
        return done and {"message": "Stage saved."}

    @api("/prices")
    def api_price_create(form):
        price_id = price_plans.create(form)
        _note(price_id=price_id, price=str(form.get("price"))[:20])
        return {"message": "Price created.", "id": price_id}

    @api("/prices/<price_id>")
    def api_price_update(form, price_id):
        before = price_plans.get(price_id, include_off=True)
        done = price_plans.update(price_id, form)
        _note(old_price=before and before["price"], price=str(form.get("price"))[:20])
        return done and {"message": "Price saved."}

    @api("/prices/<price_id>/active")
    def api_price_active(form, price_id):
        on = form.get("active") in (True, "1")
        _note(active=on)
        return price_plans.set_active(price_id, on) and {"message": "Price is on sale." if on else "Price switched off."}

    @api("/prices/<price_id>/delete")
    def api_price_delete(form, price_id):
        return price_plans.delete(price_id) and {"message": "Price deleted."}

    @api("/content/<group>")
    def api_content_save(form, group):
        if group not in site_content.GROUPS:
            return None
        site_content.save(group, form)
        return {"message": "Saved. Visitors see it now."}

    @api("/content/<group>/reset")
    def api_content_reset(form, group):
        if group not in site_content.GROUPS:
            return None
        site_content.reset(group)
        return {"message": "The original texts are back."}

    return bp
