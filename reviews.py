"""Company reviews (table company_reviews, supabase/migration_009_questions_reviews.sql).

Only job seekers who applied to a company through JOBFLEX can review it, once each. A review is shown after an admin has
published it; changing it sends it back to the admin. The writer's name is never shown, not even to the employer.
Companies are known by the web address part of their name (company_key), like the company pages.
"""
import hashlib
import logging
import re
import unicodedata
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

import job_store
import seeker_store
import validators as v
from db import get_db, schema_missing
from employer_auth import current_employer
from seeker_auth import current_seeker, seeker_required

log = logging.getLogger(__name__)
bp = Blueprint("reviews", __name__)

WAITING, PUBLISHED, HIDDEN = "Waiting", "Published", "Hidden"
STATUSES = {WAITING: "Waiting for you", PUBLISHED: "Published", HIDDEN: "Hidden"}
RATINGS = {5: "Excellent", 4: "Good", 3: "Okay", 2: "Poor", 1: "Very poor"}
MAX_TITLE, MIN_BODY, MAX_BODY = 100, 30, 2000
PAGE_SIZE = 25
NOT_READY = "Reviews are not available yet."


def company_key(name):
    """Company name -> web address part. Names without Latin letters get a short stable code instead."""
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return slug or "company-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]


def _table():
    return get_db().table("company_reviews")


def _average(values):
    return {"average": round(sum(values) / len(values), 1), "count": len(values)} if values else None


# ------------------------------------------------------------- reading --
def published(key):
    """The published reviews of a company, newest first. None when they cannot be read (the page then leaves them out)."""
    try:
        return _table().select("id,rating,title,body,created_at").eq("company_key", key).eq("status", PUBLISHED) \
            .order("id", desc=True).limit(200).execute().data or []
    except Exception as exc:
        log.warning("Company reviews not readable (%s)", type(exc).__name__)
        return None


def summary(rows):
    return _average([r["rating"] for r in rows or []])


def all_ratings():
    """{company_key: {"average", "count"}} for the list of companies."""
    try:
        rows = job_store._all_rows(lambda: _table().select("id,company_key,rating").eq("status", PUBLISHED).order("id"))
    except Exception as exc:
        log.warning("Company ratings not readable (%s)", type(exc).__name__)
        return {}
    found = {}
    for r in rows:
        found.setdefault(r["company_key"], []).append(r["rating"])
    return {key: _average(values) for key, values in found.items()}


def applied_company(seeker_id, key):
    """The company's name if this person applied to one of its jobs, else None."""
    jobs = (job_store.get_job(i) for i in seeker_store.applied_job_ids(seeker_id))
    return next((j["company"] for j in jobs if j and company_key(j["company"]) == key), None)


def own(seeker_id, key):
    rows = _table().select("*").eq("seeker_id", seeker_id).eq("company_key", key).limit(1).execute().data
    return rows[0] if rows else None


# ----------------------------------------------------- job seekers' API --
def _refused(message, status=400):
    return jsonify({"ok": False, "error": message}), status


@bp.post("/api/companies/<key>/review")
@seeker_required
def api_save(key):
    form, me = request.get_json(silent=True), current_seeker()
    form = form if isinstance(form, dict) else {}
    company = applied_company(me["id"], key)
    if not company:
        return _refused("Only people who applied to this company through JOBFLEX can review it.", 403)
    try:
        rating = int(form.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    if rating not in RATINGS:
        return _refused("Choose a rating.")
    title = v.clean_text(str(form.get("title") or ""), MAX_TITLE + 1)
    body = str(form.get("body") or "").replace("\r\n", "\n").strip()
    if not 3 <= len(title) <= MAX_TITLE:
        return _refused(f"Write a title of 3 to {MAX_TITLE} characters.")
    if not MIN_BODY <= len(body) <= MAX_BODY:
        return _refused(f"Write {MIN_BODY} to {MAX_BODY} characters about the company.")
    try:
        _table().upsert({"seeker_id": me["id"], "company_key": key, "company": company, "rating": rating, "title": title,
                         "body": body, "status": WAITING, "updated_at": datetime.now(timezone.utc).isoformat()},
                        on_conflict="seeker_id,company_key").execute()
    except Exception as exc:
        if not schema_missing(exc):
            raise
        return _refused(NOT_READY, 503)
    return jsonify({"ok": True, "message": "Thank you. We check each review before it is shown."})


@bp.post("/api/companies/<key>/review/delete")
@seeker_required
def api_delete(key):
    _table().delete().eq("seeker_id", current_seeker()["id"]).eq("company_key", key).execute()
    return jsonify({"ok": True, "message": "Your review is deleted."})


@bp.post("/api/reviews/<int:review_id>/report")
def api_report(review_id):
    """Someone signed in says a review breaks the rules. It joins the reports on the admin dashboard."""
    if not (current_seeker() or current_employer()):
        return _refused("Please log in first.", 401)
    form = request.get_json(silent=True)
    reason = v.clean_text(str((form if isinstance(form, dict) else {}).get("reason") or ""), 500)
    if len(reason) < 5:
        return _refused("Say what is wrong with this review.")
    rows = _table().select("id,company").eq("id", review_id).eq("status", PUBLISHED).limit(1).execute().data
    if not rows:
        return _refused("This review is no longer shown.", 404)
    reports, target = get_db().table("admin_reports"), f"Review no. {review_id} — {rows[0]['company']}"
    if not reports.select("id").eq("target", target).eq("status", "Open").limit(1).execute().data:
        get_db().table("admin_reports").insert({"type": "Company review", "reason": reason, "target": target}).execute()
    return jsonify({"ok": True, "message": "Thank you. Our team will look at this review."})


# --------------------------------------------------------------- admin --
def admin_page(status="", page=1):
    query = _table().select("*", count="exact")
    if status in STATUSES:
        query = query.eq("status", status)
    start = (page - 1) * PAGE_SIZE
    try:
        res = query.order("id", desc=True).range(start, start + PAGE_SIZE - 1).execute()
    except Exception as exc:
        if getattr(exc, "code", "") == "PGRST103":           # a page after the last one
            return [], 0
        raise
    return res.data or [], res.count or 0


def set_status(review_id, status):
    return bool(_table().update({"status": status}).eq("id", review_id).execute().data)


def delete(review_id):
    return bool(_table().delete().eq("id", review_id).execute().data)
