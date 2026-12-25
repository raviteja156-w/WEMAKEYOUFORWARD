"""Saved searches and job alerts: one saved search is both. A frequency other than "off" turns it into an alert.

There is no separate scheduler: run_due() starts after jobs are published and, at most every 15 minutes per server
process, after an ordinary page view. Claiming each alert in the database stops two servers sending it twice.
"""
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from flask import Blueprint, current_app, jsonify, render_template, request
from itsdangerous import BadSignature, URLSafeSerializer

import auth_common
import data
import inbox
import job_store
import seeker_store as store
import validators as v
from db import get_db
from seeker_auth import bp as seeker_bp, current_seeker, seeker_required

log = logging.getLogger(__name__)
api_bp = Blueprint("job_alerts", __name__)

FREQUENCIES = {"instant": "As soon as a job is posted", "daily": "Daily", "weekly": "Weekly", "off": "No alerts"}
WAIT = {"instant": timedelta(0), "daily": timedelta(days=1), "weekly": timedelta(days=7)}
MAX_SEARCHES = 10
CHECK_EVERY = 15 * 60
CHOICES = {"industries": data.INDUSTRIES, "types": data.JOB_TYPES, "modes": data.WORK_MODES}
# Discover Jobs uses the same words (sent to the page), so an alert finds what the search shows.
SYNONYMS = {"dev": "developer", "developer": "engineer", "swe": "software engineer", "js": "javascript",
            "ml": "machine learning", "ai": "machine learning", "ux": "design", "ui": "design", "hr": "people",
            "infosec": "security", "cyber": "security"}


# ------------------------------------------------------------- matching --
def _norm(value):
    return " ".join(re.sub(r"[^a-z0-9+#.\s-]", " ", str(value or "").lower()).split())


def matches(search, job):
    """The same rules as the Discover Jobs page (discover-jobs-reference.js)."""
    f = search.get("filters") or {}
    text = " | ".join(_norm(x) for x in [job["title"], job["company"], " ".join(job.get("tags") or []), job["industry"],
                                         job["location"], job["type"], job["mode"], job["experience"]])
    if not all(w in text or (w in SYNONYMS and SYNONYMS[w] in text) for w in _norm(search.get("keywords")).split()):
        return False
    wanted = search.get("location") or ""
    if _norm(wanted):
        place, first = f"{_norm(job['location'])} {_norm(job['mode'])}", _norm(wanted.split(",")[0])
        if not (first and first in place) and not all(w in place for w in _norm(wanted).split()):
            return False
    for key, field in (("industries", "industry"), ("types", "type"), ("modes", "mode")):
        if f.get(key) and job[field] not in f[key]:
            return False
    if f.get("experience") and job["experience"] != f["experience"]:
        return False
    return job["salary_max"] >= (f.get("min_salary") or 0)


def clean(payload):
    """Only known values are kept. Returns the columns of a saved search."""
    raw = payload.get("filters") if isinstance(payload.get("filters"), dict) else {}
    filters = {}
    for key, allowed in CHOICES.items():
        chosen = raw.get(key) if isinstance(raw.get(key), list) else []
        if kept := [x for x in allowed if x in chosen]:
            filters[key] = kept
    if raw.get("experience") in data.EXPERIENCE_LEVELS:
        filters["experience"] = raw["experience"]
    try:
        salary = min(max(int(raw.get("min_salary") or 0), 0), 1_000_000)
    except (TypeError, ValueError):
        salary = 0
    if salary:
        filters["min_salary"] = salary
    frequency = payload.get("frequency")
    return {"keywords": v.clean_text(payload.get("keywords"), 100), "location": v.clean_text(payload.get("location"), 160),
            "filters": filters, "frequency": frequency if frequency in FREQUENCIES else "daily"}


def _view(row):
    """A saved search with its name, details and the address that opens it on Discover Jobs."""
    f = row.get("filters") or {}
    details = [row["location"], *f.get("types", []), *f.get("modes", []), f.get("experience"), *f.get("industries", []),
               f"A${f['min_salary']:,}+" if f.get("min_salary") else ""]
    query = {"q": row["keywords"], "location": row["location"], "type": f.get("types"), "mode": f.get("modes"),
             "industry": f.get("industries"), "experience": f.get("experience"), "salary": f.get("min_salary")}
    details = [d for d in details if d]
    return {**row, "name": row["keywords"] or (details.pop(0) if details else "All jobs"),
            "details": " · ".join(details), "url": "/jobs?" + urlencode({k: x for k, x in query.items() if x}, doseq=True)}


# ---------------------------------------------------------------- store --
def for_seeker(seeker_id):
    try:
        rows = get_db().table("saved_searches").select("*").eq("seeker_id", seeker_id).order("id", desc=True) \
            .execute().data or []
    except Exception as exc:            # table missing until migration_008 has been run
        log.info("Saved searches not available (%s)", type(exc).__name__)
        rows = []
    return [_view(r) for r in rows]


def recent_matches(seeker_id, days=7):
    """Jobs from the last days that match this person's own alerts and that they have not applied for yet."""
    searches = [s for s in for_seeker(seeker_id) if s["frequency"] != "off"]
    if not searches:
        return []
    applied, since = store.applied_job_ids(seeker_id), datetime.now(timezone.utc) - timedelta(days=days)
    return [j for j in data.live_jobs()
            if j["id"] not in applied and job_store.went_live_at(j) >= since and any(matches(s, j) for s in searches)]


# --------------------------------------------------------------- sending --
def run_due():
    """Send every alert that is due and has new jobs. Safe to run on several servers at the same time."""
    now = datetime.now(timezone.utc)
    job_store._invalidate()
    jobs = data.live_jobs()
    rows = job_store._all_rows(lambda: get_db().table("saved_searches").select("*")
                               .in_("frequency", list(WAIT)).order("id"))
    for row in rows:
        last = job_store._parse_ts(row["last_run_at"])
        if now - last < WAIT[row["frequency"]]:
            continue
        found = [j for j in jobs if job_store.went_live_at(j) > last and matches(row, j)]
        if not found or not get_db().table("saved_searches").update({"last_run_at": now.isoformat()}) \
                .eq("id", row["id"]).eq("last_run_at", row["last_run_at"]).execute().data:
            continue                                        # nothing new, or another server has just sent it
        search = _view(row)
        lines = [f"- {j['title']}, {j['company']} ({j['location']})" for j in found[:5]]
        if len(found) > 5:
            lines.append(f"- and {len(found) - 5} more")
        base = auth_common.public_base()
        inbox.notify("seeker", row["seeker_id"], "alert",
                     f"{len(found)} new job{'s' if len(found) != 1 else ''} for \"{search['name']}\"",
                     "\n".join(lines), search["url"],
                     email_only=f"Stop this alert: {base}/alerts/stop/{_signer().dumps(row['id'])}" if base else "")


_last_check = {"at": 0.0}


def check_soon(resp=None):
    """After a page view: look for due alerts now and then (daily and weekly ones). Costs nothing in between."""
    if time.monotonic() - _last_check["at"] > CHECK_EVERY:
        start()
    return resp


def start():
    _last_check["at"] = time.monotonic()
    auth_common.in_background(run_due)


# ---------------------------------------------------------------- pages --
@seeker_bp.get("/alerts")
@seeker_required
def alerts():
    seeker_id = current_seeker()["id"]
    return render_template("seeker/alerts.html", searches=for_seeker(seeker_id), matching=recent_matches(seeker_id)[:4],
                           frequencies=FREQUENCIES, max_searches=MAX_SEARCHES, industries=data.INDUSTRIES,
                           job_types=data.JOB_TYPES, work_modes=data.WORK_MODES, salary_label=data.salary_label)


@api_bp.post("/api/seeker/searches")
@seeker_required
def api_create():
    values = clean(request.get_json(silent=True) or {})
    if not (values["keywords"] or values["location"] or values["filters"]):
        return jsonify({"ok": False, "error": "Enter a keyword, a location or a filter first."}), 400
    seeker_id = current_seeker()["id"]
    have = for_seeker(seeker_id)
    if any(all(h[k] == values[k] for k in ("keywords", "location", "filters")) for h in have):
        return jsonify({"ok": False, "error": "You have already saved this search."}), 409
    if len(have) >= MAX_SEARCHES:
        return jsonify({"ok": False, "error": f"You can save up to {MAX_SEARCHES} searches. Delete one first."}), 409
    try:
        row = get_db().table("saved_searches").insert({
            **values, "seeker_id": seeker_id, "last_run_at": datetime.now(timezone.utc).isoformat()}).execute().data[0]
    except Exception as exc:
        log.error("Saved search not stored (%s). Run supabase/migration_008.", type(exc).__name__)
        return jsonify({"ok": False, "error": "Saved searches are not available right now."}), 503
    search = _view(row)
    return jsonify({"ok": True, "search": {k: search[k] for k in ("id", "name", "details", "url", "frequency")}})


@api_bp.post("/api/seeker/searches/<int:search_id>/frequency")
@seeker_required
def api_frequency(search_id):
    frequency = (request.get_json(silent=True) or {}).get("frequency")
    if frequency not in FREQUENCIES:
        return jsonify({"ok": False, "error": "Choose how often you want this alert."}), 400
    done = get_db().table("saved_searches").update({
        "frequency": frequency, "last_run_at": datetime.now(timezone.utc).isoformat()}) \
        .eq("id", search_id).eq("seeker_id", current_seeker()["id"]).execute().data
    return (jsonify({"ok": True}), 200) if done else (jsonify({"ok": False, "error": "Search not found."}), 404)


@api_bp.post("/api/seeker/searches/<int:search_id>/delete")
@seeker_required
def api_delete(search_id):
    done = get_db().table("saved_searches").delete().eq("id", search_id).eq("seeker_id", current_seeker()["id"]) \
        .execute().data
    return (jsonify({"ok": True}), 200) if done else (jsonify({"ok": False, "error": "Search not found."}), 404)


# ---------------------------------------------------- link in the emails --
def _signer():
    return URLSafeSerializer(current_app.secret_key, salt="stop-job-alert")


@api_bp.route("/alerts/stop/<token>", methods=["GET", "POST"])
def stop(token):
    """Works without logging in. The change needs a button press: email scanners open every link they see."""
    try:
        search_id = _signer().loads(token)
    except BadSignature:
        return render_template("404.html"), 404
    if request.method == "POST":
        get_db().table("saved_searches").update({"frequency": "off"}).eq("id", search_id).execute()
    return render_template("seeker/alert_stopped.html", done=request.method == "POST")
