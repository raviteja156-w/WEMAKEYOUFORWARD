"""Supabase-backed seeker accounts, profiles, resumes, applications and saved jobs."""
import json
import logging
from datetime import datetime, timedelta, timezone

import cv_files
import encryption as enc
from db import get_db, schema_missing

log = logging.getLogger(__name__)

APPLICATION_STATUSES = ["Applied", "Shortlisted", "Interview", "Rejected"]
RESUME_TEMPLATES = [
    {"id": "modern", "name": "Modern", "blurb": "Bold header with an indigo accent."},
    {"id": "classic", "name": "Classic", "blurb": "Traditional serif layout."},
    {"id": "minimal", "name": "Minimal", "blurb": "Clean, spacious and simple."},
]
PLANS = ("free", "premium")
PROFILE_SECTIONS = [
    {"key": "basic", "label": "Basic Information", "weight": 25, "icon": "user-round"},
    {"key": "education", "label": "Education Details", "weight": 20, "icon": "graduation-cap"},
    {"key": "skills", "label": "Skills & Interests", "weight": 25, "icon": "sparkles"},
    {"key": "experience", "label": "Work Experience", "weight": 20, "icon": "briefcase"},
    {"key": "additional", "label": "Additional Details", "weight": 10, "icon": "list-plus"},
]
_JSON_COLS = ("education", "experience", "skills", "interests")
_EMPTY_PROFILE = {
    "headline": "", "phone": "", "location": "", "education": [], "experience": [], "skills": [],
    "interests": [], "work_rights": "", "pref_job_type": "", "pref_work_mode": "", "pref_location": "",
}
_SEEKER_FIELDS = {"password_hash", "google_sub", "full_name", "plan", "plan_name", "plan_from", "plan_until"}
_PLAN_TIME = {"plan_name", "plan_from", "plan_until"}      # columns added by migration_008
_PROFILE_FIELDS = {
    "headline", "phone", "location", "education", "experience", "no_experience", "skills", "interests",
    "pref_job_type", "pref_work_mode", "pref_location", "work_rights", "linkedin", "portfolio",
    "visible_to_employers",
}


# ------------------------------------------------------------- helpers --
def _now():
    return datetime.now(timezone.utc).isoformat()


def _one(table, **filters):
    """First matching row (decrypted), or None. Database errors are logged, never raised."""
    try:
        q = get_db().table(table).select("*")
        for key, value in filters.items():
            q = q.eq(key, value)
        rows = q.limit(1).execute().data or []
        return enc.decrypt_row(table, rows[0]) if rows else None
    except Exception as exc:
        log.warning("Supabase query on %s failed: %s", table, exc)
        return None


def _decode_json_cols(profile):
    """List columns may come back as JSON text; normalise them to lists in place."""
    for col in _JSON_COLS:
        val = profile.get(col, [])
        if isinstance(val, str):
            try:
                val = json.loads(val or "[]")
            except ValueError:
                val = []
        profile[col] = val or []
    return profile


def _initials(parts, fallback):
    return ("".join(p[0] for p in parts[:2]) or fallback).upper()


# ------------------------------------------------------------ accounts --
def current_plan(row):
    """The row with today's plan: Premium that has reached its end date counts as Free everywhere."""
    if row and row.get("plan") == "premium" and row.get("plan_until"):
        try:
            ended = datetime.fromisoformat(str(row["plan_until"]).replace("Z", "+00:00")) <= datetime.now(timezone.utc)
        except (TypeError, ValueError):
            ended = False
        if ended:
            row["plan"], row["plan_ended"] = "free", True
    return row


def get_seeker(seeker_id):
    return current_plan(_one("seekers", id=seeker_id)) if seeker_id else None


def get_seeker_by_email(email):
    return current_plan(_one("seekers", email=(email or "").lower()))


def get_seeker_by_google_sub(sub):
    return current_plan(_one("seekers", google_sub=sub))


def create_seeker(email, full_name="", password_hash=None, google_sub=None, is_demo=False):
    row = get_db().table("seekers").insert(enc.encrypt_row("seekers", {
        "email": email.lower(), "full_name": full_name, "password_hash": password_hash,
        "google_sub": google_sub, "is_demo": bool(is_demo),
    })).execute().data[0]
    seeker_id = row["id"]
    get_db().table("seeker_profiles").upsert({"seeker_id": seeker_id}, on_conflict="seeker_id").execute()
    return seeker_id


def update_seeker(seeker_id, **fields):
    values = {k: v for k, v in fields.items() if k in _SEEKER_FIELDS}
    if not values:
        return
    values = enc.encrypt_row("seekers", values)
    try:
        get_db().table("seekers").update(values).eq("id", seeker_id).execute()
    except Exception as exc:
        if not schema_missing(exc) or not _PLAN_TIME & set(values):
            raise
        log.error("Premium dates not saved - run supabase/migration_008_admin_control.sql")
        values = {k: v for k, v in values.items() if k not in _PLAN_TIME}
        if values:
            get_db().table("seekers").update(values).eq("id", seeker_id).execute()


def grant_premium(seeker_id, name, days):
    """Premium was bought: `days` more (None = no end date). Time that is left is kept and added to."""
    row = get_seeker(seeker_id)
    if not row:
        return False
    now, active = datetime.now(timezone.utc), row.get("plan") == "premium"
    if active and not row.get("plan_until"):
        until = None                                    # already without an end date: never make it shorter
    elif not days:
        until = None
    else:
        start = datetime.fromisoformat(str(row["plan_until"]).replace("Z", "+00:00")) if active else now
        until = (max(now, start) + timedelta(days=days)).isoformat()
    update_seeker(seeker_id, plan="premium", plan_name=name, plan_until=until,
                  plan_from=(row.get("plan_from") if active else None) or now.isoformat())
    return True


def set_free(seeker_id):
    update_seeker(seeker_id, plan="free", plan_name=None, plan_from=None, plan_until=None)


def touch_login(seeker_id):
    get_db().table("seekers").update({"last_login_at": _now()}).eq("id", seeker_id).execute()


def seeker_display(row):
    name = (row["full_name"] or "").strip() or row["email"].split("@")[0]
    parts = [p for p in name.split() if p]
    return {
        "id": row["id"], "email": row["email"], "full_name": name,
        "first_name": parts[0] if parts else name, "initials": _initials(parts, name[:1]),
        "plan": row["plan"], "is_premium": row["plan"] == "premium",
        "plan_until": row.get("plan_until") if row["plan"] == "premium" else None,
    }


def delete_seeker_account(seeker_id):
    try:
        cv_files.delete(seeker_id)          # first: if the file cannot be removed, nothing else is
        db = get_db()
        for table in ("saved_jobs", "applications", "seeker_resumes", "seeker_profiles"):
            db.table(table).delete().eq("seeker_id", seeker_id).execute()
        db.table("seekers").delete().eq("id", seeker_id).execute()
        return True
    except Exception as exc:
        log.error("Failed to delete seeker %s: %s", seeker_id, exc)
        return False


# ------------------------------------------------------------- profile --
def get_profile(seeker_id):
    try:
        row = _one("seeker_profiles", seeker_id=seeker_id)
        if row is None:
            get_db().table("seeker_profiles").upsert({"seeker_id": seeker_id}, on_conflict="seeker_id").execute()
            row = _one("seeker_profiles", seeker_id=seeker_id)
    except Exception as exc:
        log.warning("get_profile db error for %s: %s", seeker_id, exc)
        row = None
    profile = _decode_json_cols(dict(row or {"seeker_id": seeker_id, **_EMPTY_PROFILE}))
    profile["no_experience"] = bool(profile.get("no_experience"))
    profile["visible_to_employers"] = profile.get("visible_to_employers", True) is not False
    return profile


def save_profile_fields(seeker_id, **fields):
    values = {k: v for k, v in fields.items() if k in _PROFILE_FIELDS}
    for key in _JSON_COLS:
        if key in values and isinstance(values[key], str):
            try:
                values[key] = json.loads(values[key])
            except ValueError:
                values[key] = []
    for key in ("no_experience", "visible_to_employers"):
        if key in values:
            values[key] = bool(values[key])
    if not values:
        return
    values["updated_at"] = _now()
    values = enc.encrypt_row("seeker_profiles", values)
    table = get_db().table("seeker_profiles")
    try:
        table.update(values).eq("seeker_id", seeker_id).execute()
    except Exception as exc:
        # Column missing until migration_004 has been run -> save everything else.
        if "visible_to_employers" not in values or "visible_to_employers" not in str(exc):
            raise
        values.pop("visible_to_employers")
        get_db().table("seeker_profiles").update(values).eq("seeker_id", seeker_id).execute()


def profile_completion(seeker, profile):
    done = {
        "basic": bool((seeker["full_name"] or "").strip() and profile["headline"]
                      and profile["phone"] and profile["location"]),
        "education": bool(profile["education"]),
        "skills": len(profile["skills"]) >= 3,
        "experience": bool(profile["experience"]) or profile["no_experience"],
        "additional": bool(profile["work_rights"] and (profile["pref_location"] or profile["pref_job_type"]
                                                       or profile["pref_work_mode"])),
    }
    sections = [{**s, "done": done[s["key"]]} for s in PROFILE_SECTIONS]
    return sum(s["weight"] for s in sections if s["done"]), sections


# -------------------------------------------------------------- resume --
def get_resume(seeker_id):
    return _one("seeker_resumes", seeker_id=seeker_id)


def save_resume(seeker_id, template, summary):
    get_db().table("seeker_resumes").upsert(enc.encrypt_row("seeker_resumes", {
        "seeker_id": seeker_id, "template": template, "summary": summary, "updated_at": _now(),
    }), on_conflict="seeker_id").execute()


def reset_resume(seeker_id):
    """Clear the resume text and delete the saved CV file."""
    try:
        cv_files.delete(seeker_id)
        get_db().table("seeker_resumes").update({"summary": "", "template": "modern", "updated_at": _now()}) \
            .eq("seeker_id", seeker_id).execute()
        return True
    except Exception as exc:
        log.error("Failed to reset resume for seeker %s: %s", seeker_id, exc)
        return False


# ------------------------------------------------------ interview plan --
# Stored in the database so it is the same on every server. Until migration_007 has been run it is kept in this
# process's memory, as before.
_plan_memory = {}


def get_interview_plan(seeker_id):
    try:
        rows = get_db().table("seeker_interview_plans").select("plan").eq("seeker_id", seeker_id).limit(1) \
            .execute().data or []
        return rows[0]["plan"] if rows else None
    except Exception as exc:
        log.info("Interview plan table not available (%s)", type(exc).__name__)
        return _plan_memory.get(seeker_id)


def save_interview_plan(seeker_id, plan):
    try:
        get_db().table("seeker_interview_plans").upsert(
            {"seeker_id": seeker_id, "plan": plan, "updated_at": _now()}, on_conflict="seeker_id").execute()
    except Exception as exc:
        log.info("Interview plan table not available (%s)", type(exc).__name__)
        if len(_plan_memory) > 1000:
            _plan_memory.clear()
        _plan_memory[seeker_id] = plan


def resume_requirements(seeker, profile, resume):
    return [
        {"label": "Professional summary (40+ characters)",
         "done": bool(resume and len(resume["summary"]) >= 40), "where": "resume"},
        {"label": "Headline & contact details",
         "done": bool(profile["headline"] and profile["phone"] and profile["location"]), "where": "basic"},
        {"label": "Education or work experience",
         "done": bool(profile["education"] or profile["experience"]), "where": "education"},
        {"label": "At least 3 skills", "done": len(profile["skills"]) >= 3, "where": "skills"},
    ]


def resume_status(seeker, profile, resume):
    if not resume:
        return "Not started"
    return "Completed" if all(r["done"] for r in resume_requirements(seeker, profile, resume)) else "In progress"


# -------------------------------------------------------- applications --
def get_applications(seeker_id):
    rows = get_db().table("applications").select("*").eq("seeker_id", seeker_id) \
        .order("applied_at", desc=True).order("id", desc=True).execute().data or []
    return [enc.decrypt_row("applications", r) for r in rows]


def applied_job_ids(seeker_id):
    rows = get_db().table("applications").select("job_id").eq("seeker_id", seeker_id).execute().data or []
    return {r["job_id"] for r in rows}


def add_application(seeker_id, job_id, cover_note=""):
    apps = get_db().table("applications")
    if apps.select("id").eq("seeker_id", seeker_id).eq("job_id", job_id).limit(1).execute().data:
        return False
    get_db().table("applications").insert(enc.encrypt_row("applications", {
        "seeker_id": seeker_id, "job_id": job_id, "cover_note": cover_note,
    })).execute()
    return True


def get_application(seeker_id, application_id):
    return _one("applications", id=application_id, seeker_id=seeker_id)


def set_application_status(seeker_id, application_id, status):
    if not get_application(seeker_id, application_id):
        return False
    get_db().table("applications").update({"status": status, "updated_at": _now()}) \
        .eq("id", application_id).eq("seeker_id", seeker_id).execute()
    return True


def remove_application(seeker_id, application_id):
    if not get_application(seeker_id, application_id):
        return False
    get_db().table("applications").delete().eq("id", application_id).eq("seeker_id", seeker_id).execute()
    return True


# ---------------------------------------------------------- saved jobs --
def saved_job_ids(seeker_id):
    rows = get_db().table("saved_jobs").select("job_id").eq("seeker_id", seeker_id) \
        .order("saved_at", desc=True).execute().data or []
    return [r["job_id"] for r in rows]


def toggle_saved(seeker_id, job_id):
    if _one("saved_jobs", seeker_id=seeker_id, job_id=job_id):
        get_db().table("saved_jobs").delete().eq("seeker_id", seeker_id).eq("job_id", job_id).execute()
        return False
    get_db().table("saved_jobs").insert({"seeker_id": seeker_id, "job_id": job_id}).execute()
    return True


def format_date(value):
    try:
        d = datetime.strptime(value[:10], "%Y-%m-%d")
        return f"{d.day} {d:%b %Y}"
    except (ValueError, TypeError):
        return value or ""


# ---------------------------------------------------- candidate search --
def search_candidates(keyword="", location="", limit=12, offset=0):
    """Employer-side candidate search across all countries. Only profiles that opted in (visible_to_employers)
    are returned and no contact details are exposed (email / phone stay private)."""
    import geo
    try:
        q = get_db().table("seeker_profiles").select("*").order("updated_at", desc=True).limit(1500)
        try:
            rows = q.eq("visible_to_employers", True).execute().data or []
        except Exception:  # migration_004 not applied yet: everyone is treated as visible
            rows = q.execute().data or []
    except Exception as exc:
        log.warning("candidate search failed: %s", exc)
        return [], 0

    words = [w for w in (keyword or "").lower().replace(",", " ").split() if w]
    hits = []
    for r in rows:
        if r.get("visible_to_employers") is False:
            continue
        p = _decode_json_cols(enc.decrypt_row("seeker_profiles", r))
        if not (p.get("headline") or p["skills"]):
            continue  # empty profiles are not useful to employers
        if location and not geo.location_matches(
                location, (p.get("location") or "") + ", " + (p.get("pref_location") or "")):
            continue
        hay = " ".join([p.get("headline") or "", p.get("location") or "",
                        *[str(s) for s in p["skills"]], *[str(s) for s in p["interests"]]]).lower()
        if words and not all(w in hay for w in words):
            continue
        hits.append(p)

    total = len(hits)
    page = hits[offset:offset + limit]
    if not page:
        return [], total
    ids = [p["seeker_id"] for p in page]
    try:  # only the name is shown, so never load password hashes or contact details
        rows = get_db().table("seekers").select("id,full_name").in_("id", ids).execute().data or []
        names = {s["id"]: enc.decrypt_row("seekers", s) for s in rows}
    except Exception:
        names = {}

    out = []
    for p in page:
        name = ((names.get(p["seeker_id"]) or {}).get("full_name") or "").strip() or "Job seeker"
        parts = [x for x in name.split() if x]
        out.append({
            "id": p["seeker_id"], "name": name, "initials": _initials(parts, "?"),
            "headline": p.get("headline") or "", "location": p.get("location") or "",
            "skills": [str(x) for x in p["skills"]][:8], "work_rights": p.get("work_rights") or "",
            "pref_work_mode": p.get("pref_work_mode") or "", "pref_job_type": p.get("pref_job_type") or "",
            "experience_count": len(p["experience"]), "no_experience": bool(p.get("no_experience")),
            "updated": (p.get("updated_at") or "")[:10],
        })
    return out, total
