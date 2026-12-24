"""Supabase-backed jobs, employer applicant pipeline, admin reports and job orders.

Replaces the old in-memory lists in data.py. Run supabase/migration_002_jobs.sql once in the
Supabase SQL editor before starting the app (fresh installs: supabase/schema.sql has everything).
"""
import logging
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from flask import g, has_app_context

import auth_common
import cv_files
from db import get_db, schema_missing
import encryption

log = logging.getLogger(__name__)

STAGES = ["New", "Shortlisted", "Interview", "Hired"]
# Employer pipeline stage -> what the job seeker sees in "My Applications"
STAGE_TO_STATUS = {"New": "Applied", "Shortlisted": "Shortlisted", "Interview": "Interview"}
DEMO_COMPANY = "Northlane Digital"   # seeded demo jobs from this company belong to the demo employer

JOB_COLUMNS = ("employer_id", "is_demo", "title", "company", "company_initials", "company_color", "location",
               "type", "mode", "experience", "industry", "salary_min", "salary_max", "tags", "closing_date",
               "featured", "urgent", "status", "views", "about_role", "responsibilities", "requirements",
               "benefits", "about_company", "package", "live_from", "live_until")
PAID_TIME = ("live_from", "live_until")     # columns added by migration_008; until then ads have no end date
DEFAULT_DAYS = 30                           # when an admin puts an ad online without a payment
RENEW_WINDOW_DAYS = 7                       # an employer can pay for more time in the last week, or after the end


def _now():
    return datetime.now(timezone.utc)


def _parse_ts(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return _now()


def _as_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        import json
        try:
            return json.loads(value)
        except ValueError:
            return []
    return []


# ------------------------------------------------------------------ jobs --
def _shape(row, counts):
    job = dict(row)
    for key in ("tags", "responsibilities", "requirements", "benefits"):
        job[key] = _as_list(job.get(key))
    job["posted_days_ago"] = max(0, (_now() - _parse_ts(job.get("created_at"))).days)
    job["applications_count"] = counts.get(job["id"], 0)
    job["views"] = job.get("views") or 0
    job["salary_min"] = int(job.get("salary_min") or 0)
    job["salary_max"] = int(job.get("salary_max") or 0)
    job["closing_date"] = str(job.get("closing_date") or "")
    job["featured"] = bool(job.get("featured"))
    job["urgent"] = bool(job.get("urgent"))
    job["live_until"] = job.get("live_until") or None
    job["days_left"] = _days_left(job["live_until"])
    job["ended"] = job["status"] == "Approved" and job["days_left"] == 0
    return job


def _days_left(live_until):
    """Whole days until the end, rounded up (0 = ended). None = no end date."""
    if not live_until:
        return None
    seconds = (_parse_ts(live_until) - _now()).total_seconds()
    return max(0, -(-int(seconds) // 86400)) if seconds > 0 else 0


def is_live(job):
    """Visible to job seekers: approved, and the paid days are not over."""
    return bool(job) and job.get("status") == "Approved" and not job.get("ended")


def can_pay(job):
    """An employer can pay for a draft, or for more time on an ad that ended or ends within a week."""
    if job.get("status") == "Draft":
        return True
    left = job.get("days_left")
    return job.get("status") == "Approved" and left is not None and left <= RENEW_WINDOW_DAYS


# PostgREST returns at most 1,000 rows per response (Supabase default "Max rows"), silently dropping the rest.
PAGE_ROWS = 1000


def _all_rows(query):
    """Every row of query(), read in pages. query() must build a fresh request with a stable order each time."""
    rows = query().execute().data or []
    last = len(rows)
    while last == PAGE_ROWS:
        page = query().range(len(rows), len(rows) + PAGE_ROWS - 1).execute().data or []
        rows += page
        last = len(page)
    return rows


def _application_counts():
    rows = _all_rows(lambda: get_db().table("applications").select("id,job_id").order("id"))
    return Counter(r["job_id"] for r in rows)


# Process-wide cache of the job board. Every page (home, Find Jobs, dashboards, job details) needs the full job
# list; without this each request re-read every job AND every application row from Supabase, which does not
# survive hundreds of concurrent users. Writes made by this process clear it at once; changes made by other
# workers/servers show up within JOBS_CACHE_SECONDS.
import os as _os
import threading as _threading
import time as _time

_CACHE_TTL = max(0.0, float(_os.environ.get("JOBS_CACHE_SECONDS", "10") or 0))
_cache = {"at": -1e9, "jobs": None}
_cache_lock = _threading.Lock()


def _load_jobs():
    try:
        rows = _all_rows(lambda: get_db().table("jobs").select("*").order("created_at", desc=True).order("id"))
        if not auth_common.demo_enabled():           # sample jobs are never shown in production
            rows = [r for r in rows if not r.get("is_demo")]
        counts = _application_counts()
        return [_shape(r, counts) for r in rows]
    except Exception as exc:
        if not auth_common.demo_enabled():
            log.error("Supabase jobs table query failed (%s); showing no jobs.", exc)
            return []
        log.warning("Supabase jobs table query failed (%s); falling back to seed jobs.", exc)
        import data
        return data.build_seed_jobs()


def _copy(job):
    out = dict(job)
    for key in ("tags", "responsibilities", "requirements", "benefits"):
        if isinstance(out.get(key), list):
            out[key] = list(out[key])
    return out


def _shared_jobs():
    now = _time.monotonic()
    if _cache["jobs"] is not None and now - _cache["at"] < _CACHE_TTL:
        return _cache["jobs"]
    with _cache_lock:                    # only one thread reloads; the others wait and reuse its result
        if _cache["jobs"] is None or _time.monotonic() - _cache["at"] >= _CACHE_TTL:
            _cache["jobs"] = _load_jobs()
            _cache["at"] = _time.monotonic()
        return _cache["jobs"]


def all_jobs():
    """Every job (all statuses), newest first. Each request gets its own copies (safe to modify)."""
    if has_app_context() and "nx_jobs" in g:
        return g.nx_jobs
    jobs = [_copy(j) for j in _shared_jobs()]
    if has_app_context():
        g.nx_jobs = jobs
    return jobs


def _invalidate():
    if has_app_context():
        g.pop("nx_jobs", None)
    _cache["at"] = -1e9


def refresh():
    """Read the job board from the database again instead of the short-lived shared copy."""
    _invalidate()


def live_jobs():
    return [j for j in all_jobs() if is_live(j)]


def get_job(job_id):
    try:
        job_id = int(job_id)
    except (TypeError, ValueError):
        return None
    return next((j for j in all_jobs() if j["id"] == job_id), None)


def _owns(employer, job):
    if job.get("employer_id") == employer["id"]:
        return True
    return bool(employer.get("is_demo") and job.get("is_demo") and job.get("company") == DEMO_COMPANY)


def jobs_for_employer(employer):
    return [j for j in all_jobs() if _owns(employer, j)]


def _write_job(values, run):
    """run(values); once more without the end dates when migration_008 has not been run yet."""
    try:
        return run(values)
    except Exception as exc:
        if not schema_missing(exc) or not set(PAID_TIME) & set(values):
            raise
        log.error("Job end dates not saved - run supabase/migration_008_admin_control.sql")
        return run({k: v for k, v in values.items() if k not in PAID_TIME})


def create_job(fields):
    values = {k: v for k, v in fields.items() if k in JOB_COLUMNS}
    row = _write_job(values, lambda vals: get_db().table("jobs").insert(vals).execute().data[0])
    _invalidate()
    return row["id"]


def paid_until(job, days):
    """(live_from, live_until) after buying `days`: time still left on a live ad is kept and added to."""
    now = _now()
    start = _parse_ts(job["live_until"]) if job.get("live_until") else now
    return now.isoformat(), (max(now, start) + timedelta(days=days)).isoformat()


# An admin stopped or is still checking these: a payment adds the days, but only the admin puts the ad online.
HELD = ("Pending", "Review", "Rejected", "Suspended")


def go_live(job, days, **fields):
    """Give the ad `days` of online time and publish it (unless an admin is holding it back)."""
    live_from, live_until = paid_until(job, days)
    status = job["status"] if job["status"] in HELD else "Approved"
    update_job(job["id"], status=status, live_from=live_from, live_until=live_until, **fields)
    return status == "Approved"


def set_status(job, status):
    """Admin decision. An ad that is put online without any time left gets the default number of days."""
    if status == "Approved" and not job.get("is_demo") and (job.get("days_left") or 0) == 0:
        live_from, live_until = paid_until({}, DEFAULT_DAYS)
        update_job(job["id"], status=status, live_from=live_from, live_until=live_until)
    else:
        update_job(job["id"], status=status)


def update_job(job_id, **fields):
    values = {k: v for k, v in fields.items() if k in JOB_COLUMNS}
    if values:
        values["updated_at"] = _now().isoformat()
        _write_job(values, lambda vals: get_db().table("jobs").update(vals).eq("id", job_id).execute())
        _invalidate()


def delete_job(job_id, employer=None):
    """Permanently delete a job and all associated applications and saved jobs. Payment and order records stay
    (without the job), so the income history is complete. If employer is provided, verifies ownership."""
    job = get_job(job_id)
    if not job:
        return False, "Job not found."
    if employer and not _owns(employer, job):
        return False, "You do not have permission to delete this job."
    try:
        get_db().table("applications").delete().eq("job_id", job_id).execute()
        get_db().table("saved_jobs").delete().eq("job_id", job_id).execute()
        get_db().table("jobs").delete().eq("id", job_id).execute()
        _invalidate()
        return True, "Job deleted successfully."
    except Exception as exc:
        log.error("Failed to delete job %s: %s", job_id, exc)
        return False, "Could not delete the job. Please try again."


def bulk_create_jobs(employer, company, jobs_list, default_status="Draft"):
    """Insert reviewed bulk-upload jobs for an employer.

    Every job is validated again here (the browser copy is never trusted). Jobs are created as Draft and only go
    live after payment (payments.api_bulk_checkout / payments.fulfill). Unpaid drafts with the same title from an
    earlier, abandoned upload are replaced instead of being reported as duplicates.
    """
    import data
    import excel_service

    if not isinstance(jobs_list, list) or not jobs_list:
        return {"ok": False, "error": "No jobs provided.", "created_count": 0}
    if len(jobs_list) > data.MAX_BULK_JOBS:
        return {"ok": False, "error": f"Upload at most {data.MAX_BULK_JOBS} jobs at a time.", "created_count": 0}

    mine = jobs_for_employer(employer)
    live_titles = {j["title"].strip().lower() for j in mine if j["status"] != "Draft"}
    old_drafts = {j["title"].strip().lower(): j["id"] for j in mine
                  if j["status"] == "Draft" and j.get("employer_id") == employer["id"]}
    to_insert, skipped, invalid, seen, replace_ids = [], [], [], set(), []

    for position, raw in enumerate(jobs_list, start=1):
        job, issues = excel_service.normalize_job(raw)
        title = job["title"]
        if issues:
            invalid.append({"index": position, "title": title or "Untitled", "issues": issues})
            continue
        key = title.lower()
        if key in live_titles:
            skipped.append({"title": title, "reason": "A job with this title is already live or in review."})
            continue
        if key in seen:
            skipped.append({"title": title, "reason": "Duplicate title in this upload."})
            continue
        seen.add(key)
        if key in old_drafts:
            replace_ids.append(old_drafts[key])
        to_insert.append({
            "employer_id": employer["id"],
            "is_demo": False,
            "title": title,
            "company": company["name"],
            "company_initials": company.get("initials") or company["name"][:2].upper(),
            "company_color": company.get("color") or "#5D4FE0",
            "location": job["location"],
            "type": job["type"],
            "mode": job["mode"],
            "experience": job["experience"],
            "industry": job["industry"],
            "salary_min": job["salary_min"],
            "salary_max": job["salary_max"],
            "tags": job["skills"] or [job["industry"]],
            "closing_date": job["closing_date"],
            "featured": False,
            "urgent": False,
            "status": default_status,
            "package": data.STANDARD_PACKAGE["id"],
            "views": 0,
            "about_role": job["description"],
            "responsibilities": job["responsibilities"] or ["Deliver against role objectives", "Work closely with the team"],
            "requirements": job["requirements"] or [f"Experience level: {job['experience']}"],
            "benefits": job["benefits"] or ["Flexible working arrangements"],
            "about_company": f"{company['name']} is hiring through JOBFLEX.",
        })

    if invalid:
        return {"ok": False, "error": f"{len(invalid)} job(s) still have missing or invalid fields. Fix them and try again.",
                "invalid": invalid, "created_count": 0}
    if not to_insert:
        return {"ok": False, "error": "All jobs were duplicates of jobs you already have live.",
                "created_count": 0, "skipped_count": len(skipped), "skipped": skipped}
    try:
        for old_id in replace_ids:          # unpaid drafts from an abandoned upload
            get_db().table("jobs").delete().eq("id", old_id).eq("employer_id", employer["id"]).eq("status", "Draft").execute()
        res = get_db().table("jobs").insert(to_insert).execute()
        _invalidate()
    except Exception as exc:
        log.error("Bulk job insert failed (%s)", type(exc).__name__)
        return {"ok": False, "error": "Could not save the jobs. Please try again.", "created_count": 0}
    created = res.data or []
    return {
        "ok": True,
        "created_count": len(created),
        "created_ids": [r["id"] for r in created],
        "skipped_count": len(skipped),
        "skipped": skipped,
    }


def delete_employer_account(employer_id):
    """Permanently delete an employer, their company, jobs, and applications."""
    try:
        job_ids = [j["id"] for j in get_db().table("jobs").select("id").eq("employer_id", employer_id).execute().data or []]
        if job_ids:  # one query per table instead of two per job
            get_db().table("applications").delete().in_("job_id", job_ids).execute()
            get_db().table("saved_jobs").delete().in_("job_id", job_ids).execute()
        get_db().table("jobs").delete().eq("employer_id", employer_id).execute()
        get_db().table("job_orders").delete().eq("employer_id", employer_id).execute()
        get_db().table("companies").delete().eq("employer_id", employer_id).execute()
        get_db().table("employers").delete().eq("id", employer_id).execute()
        _invalidate()
        return True, "Employer account deleted."
    except Exception as exc:
        log.error("Failed to delete employer %s: %s", employer_id, exc)
        return False, "Could not delete the account. Please try again."


def admin_delete_user(user_type, user_id):
    """Admin tool to delete any seeker or employer account."""
    if user_type == "seeker":
        import seeker_store
        ok = seeker_store.delete_seeker_account(user_id)
        return ok, "Seeker deleted" if ok else "Failed to delete seeker"
    elif user_type == "employer":
        return delete_employer_account(user_id)
    return False, "Unknown user type"


def add_view(job_id):
    job = get_job(job_id)
    if job:
        shared = next((j for j in (_cache["jobs"] or []) if j.get("id") == job["id"]), None)
        with _cache_lock:                # keep the cached count in step so cached reads don't lose views
            base = max(job.get("views") or 0, (shared or {}).get("views") or 0)
            job["views"] = base + 1
            if shared is not None:
                shared["views"] = job["views"]
        try:
            get_db().table("jobs").update({"views": job["views"]}).eq("id", job["id"]).execute()
        except Exception:
            pass


def latest_draft(employer):
    drafts = [j for j in all_jobs() if j.get("employer_id") == employer["id"] and j["status"] == "Draft"]
    return drafts[0] if drafts else None


# ------------------------------------------------- employer applicants --
def candidates_for_employer(employer):
    """Real applications to this employer's jobs, shaped for the applicant board."""
    try:
        my_jobs = {j["id"]: j for j in jobs_for_employer(employer)}
        if not my_jobs:
            return []
        apps = [encryption.decrypt_row("applications", a) for a in _all_rows(
            lambda: get_db().table("applications").select("*").in_("job_id", list(my_jobs))
            .order("applied_at", desc=True).order("id"))]
        seeker_ids = list({a["seeker_id"] for a in apps})
        seekers, profiles = {}, {}
        for start in range(0, len(seeker_ids), 200):      # ids travel in the URL, so ask in short batches
            ids = seeker_ids[start:start + 200]
            for r in get_db().table("seekers").select("id,email,full_name").in_("id", ids).execute().data or []:
                seekers[r["id"]] = encryption.decrypt_row("seekers", r)
            for r in get_db().table("seeker_profiles").select("*").in_("seeker_id", ids).execute().data or []:
                profiles[r["seeker_id"]] = encryption.decrypt_row("seeker_profiles", r)
        with_cv = cv_files.owners(seeker_ids)
        out = []
        for a in apps:
            job, person, prof = my_jobs[a["job_id"]], seekers.get(a["seeker_id"], {}), profiles.get(a["seeker_id"], {})
            name = (person.get("full_name") or "").strip() or (person.get("email") or "Candidate").split("@")[0]
            skills = _as_list(prof.get("skills"))
            exp_rows = _as_list(prof.get("experience"))
            out.append({
                "id": a["id"],
                "job_id": job["id"],
                "job_title": job["title"],
                "name": name,
                "email": person.get("email", ""),
                "title": prof.get("headline") or job["title"],
                "location": prof.get("location", ""),
                "experience": f"{len(exp_rows)} role{'s' if len(exp_rows) != 1 else ''} listed" if exp_rows
                              else ("No experience yet" if prof.get("no_experience") else job["experience"]),
                "skills": skills[:6] or job["tags"][:3],
                "applied_date": str(a.get("applied_at") or "")[:10],
                "stage": a.get("stage") or "New",
                "cover_note": a.get("cover_note", ""),
                "has_cv": a["seeker_id"] in with_cv,
                "avatar_initials": "".join(p[0] for p in name.split()[:2]).upper() or "?",
            })
        return out
    except Exception as exc:
        log.warning("candidates_for_employer failed (%s); returning empty list.", exc)
        return []


def applicant_for_employer(employer, application_id):
    """The application row if it belongs to one of this employer's jobs, else None."""
    rows = get_db().table("applications").select("*").eq("id", application_id).limit(1).execute().data or []
    job = get_job(rows[0]["job_id"]) if rows else None
    return rows[0] if job and _owns(employer, job) else None


def move_stage(employer, application_id, new_stage):
    if new_stage not in STAGES or not applicant_for_employer(employer, application_id):
        return False
    values = {"stage": new_stage, "updated_at": _now().isoformat()}
    if new_stage in STAGE_TO_STATUS:
        values["status"] = STAGE_TO_STATUS[new_stage]
    get_db().table("applications").update(values).eq("id", application_id).execute()
    return True


# --------------------------------------------------------------- orders --
def record_order(employer_id, job_id, package):
    get_db().table("job_orders").insert({"employer_id": employer_id, "job_id": job_id, "package": package["id"],
                                         "amount": package["price"]}).execute()


def ordered_since(job_ids, since):
    """Which of these jobs got an order line at or after `since`."""
    rows = get_db().table("job_orders").select("job_id").in_("job_id", job_ids).gte("created_at", since).execute().data
    return {r["job_id"] for r in rows or []}


def _orders_since(day):
    return _all_rows(lambda: get_db().table("job_orders").select("id,amount,created_at").gte("created_at", day).order("id"))


# -------------------------------------------------------- admin / stats --
def platform_stats():
    try:
        db = get_db()
        # Let the database count rows instead of downloading every id.
        seekers = db.table("seekers").select("id", count="exact", head=True).execute().count or 0
        employers = db.table("employers").select("id", count="exact", head=True).execute().count or 0
        month_start = date.today().replace(day=1).isoformat()
        orders = _orders_since(month_start)
        return {"total_users": seekers + employers, "employers": employers,
                "revenue_month": int(sum(float(o.get("amount") or 0) for o in orders))}
    except Exception as exc:
        log.warning("platform_stats query failed (%s); using default values.", exc)
        if not auth_common.demo_enabled():
            return {"total_users": 0, "employers": 0, "revenue_month": 0}
        return {"total_users": 4, "employers": 2, "revenue_month": 0}


def revenue_by_month(months=6):
    """Job-posting revenue per calendar month, oldest first, ending with the current month: [(label, amount)].
    Same source as platform_stats()["revenue_month"], so the chart and the revenue card always agree."""
    today = date.today()
    keys = []
    for back in range(months - 1, -1, -1):
        total = today.year * 12 + today.month - 1 - back
        keys.append((total // 12, total % 12 + 1))
    sums = {k: 0.0 for k in keys}
    try:
        start = date(*keys[0], 1).isoformat()
        for o in _orders_since(start):
            stamp = str(o.get("created_at") or "")
            key = (int(stamp[:4]), int(stamp[5:7])) if len(stamp) >= 7 and stamp[:4].isdigit() else None
            if key in sums:
                sums[key] += float(o.get("amount") or 0)
    except Exception as exc:
        log.warning("revenue_by_month query failed (%s); showing zero revenue.", exc)
    return [(date(y, m, 1).strftime("%b"), int(sums[(y, m)])) for y, m in keys]


def reports():
    try:
        return get_db().table("admin_reports").select("*").order("id").execute().data or []
    except Exception as exc:
        if not auth_common.demo_enabled():
            log.error("admin_reports query failed (%s); showing no reports.", exc)
            return []
        log.warning("admin_reports query failed (%s); using seed reports.", exc)
        import data
        return data.DEMO_REPORTS


def resolve_report(report_id):
    rows = get_db().table("admin_reports").update({"status": "Resolved"}).eq("id", report_id).execute().data
    return bool(rows)


# --------------------------------------------------------------- seeding --
def seed_demo_jobs(build_jobs, demo_reports):
    """First run only: copy the sample job board into Supabase so job search has test data."""
    db = get_db()
    if db.table("jobs").select("id").eq("is_demo", True).limit(1).execute().data:
        return 0
    rows = []
    for job in build_jobs():
        row = {k: job[k] for k in JOB_COLUMNS if k in job}
        row["id"] = job["id"]                      # keep the old ids so existing saved jobs / applications still match
        row["is_demo"] = True
        row["employer_id"] = None
        row["views"] = job.get("views", 0)
        row["created_at"] = (_now() - timedelta(days=job["posted_days_ago"])).isoformat()
        rows.append(row)
    db.table("jobs").insert(rows).execute()
    if not db.table("admin_reports").select("id").limit(1).execute().data:
        db.table("admin_reports").insert(demo_reports).execute()
    _invalidate()
    return len(rows)


# ------------------------------------------------------------ deletion --
def log_deletion(entity, entity_id, actor_role, actor_id=None, detail=""):
    """Best-effort audit trail (table created by migration_004). Never blocks a deletion."""
    try:
        get_db().table("deletion_log").insert({"entity": entity, "entity_id": entity_id, "actor_role": actor_role,
                                               "actor_id": actor_id, "detail": (detail or "")[:300]}).execute()
    except Exception as exc:
        log.info("deletion_log not written (%s)", exc)


def delete_application(application_id, employer=None, admin=False):
    """Permanently delete ONE application (and the cover note stored with it).
    - employer: allowed only if the application belongs to one of that employer's jobs
    - admin:    allowed for any application
    Returns (ok, message)."""
    try:
        rows = get_db().table("applications").select("id,job_id,seeker_id").eq("id", application_id).limit(1).execute().data or []
        if not rows:
            return False, "Application not found."
        app_row = rows[0]
        if not admin:
            if not employer:
                return False, "Not allowed."
            job = get_job(app_row["job_id"])
            if not job or job.get("employer_id") != employer["id"]:
                return False, "You do not have permission to delete this application."
        get_db().table("applications").delete().eq("id", application_id).execute()
        log_deletion("application", application_id, "admin" if admin else "employer", None if admin else employer["id"],
                     f"job {app_row['job_id']} seeker {app_row['seeker_id']}")
        return True, "Application deleted."
    except Exception as exc:
        log.error("Failed to delete application %s: %s", application_id, exc)
        return False, "Failed to delete application."


def admin_applications(limit=60):
    """Recent applications across the platform for the admin record manager (names decrypted)."""
    try:
        apps = get_db().table("applications").select("*").order("applied_at", desc=True).limit(limit).execute().data or []
        if not apps:
            return []
        sids = list({a["seeker_id"] for a in apps})
        jids = list({a["job_id"] for a in apps})
        names = {r["id"]: encryption.decrypt_row("seekers", r) for r in get_db().table("seekers").select("id,email,full_name").in_("id", sids).execute().data or []}
        titles = {r["id"]: r for r in get_db().table("jobs").select("id,title,company").in_("id", jids).execute().data or []}
        out = []
        for a in apps:
            p, j = names.get(a["seeker_id"], {}), titles.get(a["job_id"], {})
            out.append({"id": a["id"], "seeker_id": a["seeker_id"], "seeker": (p.get("full_name") or "").strip() or p.get("email", "Seeker"),
                        "email": p.get("email", ""), "job": j.get("title", f"Job #{a['job_id']}"), "company": j.get("company", ""),
                        "status": a.get("stage") or a.get("status") or "", "applied": str(a.get("applied_at") or "")[:10]})
        return out
    except Exception as exc:
        log.warning("admin_applications failed: %s", exc)
        return []
