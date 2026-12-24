"""What the admin pages show and change: payments, paid time, jobs, applications and job seekers' plans.

Only admin_manage.py calls this, after the permission checks. Input that is not valid raises FormError with a
sentence the admin can act on. Database errors are raised, never shown as an empty list.
"""
import logging
from datetime import date

import au_time
import data
import db
import encryption
import job_store
import seeker_store
import validators as v
from db import get_db, schema_missing

log = logging.getLogger(__name__)

PAGE_SIZE = 25
DUE_SOON_DAYS = 7


class FormError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def _in_batches(table, columns, key, ids):
    """Rows of `table` whose `key` is in ids. Ids travel in the address, so ask in short batches."""
    ids, rows = sorted({i for i in ids if i is not None}), []
    for start in range(0, len(ids), 150):
        rows += get_db().table(table).select(columns).in_(key, ids[start:start + 150]).execute().data or []
    return rows


def _employers(ids):
    """{employer_id: {"name", "email"}}"""
    people = {r["id"]: {"name": "", "email": r["email"]} for r in _in_batches("employers", "id,email", "id", ids)}
    for c in _in_batches("companies", "employer_id,name", "employer_id", list(people)):
        people[c["employer_id"]]["name"] = c["name"]
    return people


def _seekers(ids):
    rows = [encryption.decrypt_row("seekers", r) for r in _in_batches("seekers", "id,email,full_name", "id", ids)]
    return {r["id"]: {"name": (r.get("full_name") or "").strip(), "email": r["email"]} for r in rows}


def pages(total, size=PAGE_SIZE):
    return max(1, -(-total // size))


# ------------------------------------------------------------ payments --
PAYMENT_FILTERS = {"": "All", "paid": "Paid", "waiting": "Waiting for Stripe", "failed": "Failed",
                   "refunded": "Refunded", "older": "Older records"}
KINDS = {"job_package": "Job ad", "job_bulk": "Bulk job ads", "seeker_premium": "Premium plan"}


def payment_state(row):
    """(label, colour). "Paid" is only said when Stripe's signed webhook reported the payment."""
    status = row.get("status")
    if status == "failed":
        return "Failed", "rose"
    if status == "refunded":
        return "Refunded", "grey"
    if status == "part_refunded":
        return "Partly refunded", "amber"
    if row.get("confirmed_by") == "webhook" and status == "paid":
        return "Paid", "mint"
    if row.get("confirmed_by") or status == "processing":
        return "Waiting for Stripe", "amber"
    return "Older record", "grey"


def _payment_query(which, **select):
    q = get_db().table("payments").select("*", **select)
    if which == "paid":
        q = q.eq("status", "paid").eq("confirmed_by", "webhook")
    elif which == "waiting":
        q = q.in_("status", ["paid", "processing"]).eq("confirmed_by", "return_page")
    elif which == "failed":
        q = q.eq("status", "failed")
    elif which == "refunded":
        q = q.in_("status", ["refunded", "part_refunded"])
    elif which == "older":
        q = q.eq("status", "paid").is_("confirmed_by", "null")
    return q


def payments_page(which="", page=1):
    """{"rows", "total", "ready"}; ready is False until migration_008 has been run."""
    start = (page - 1) * PAGE_SIZE
    try:
        res = _payment_query(which, count="exact").order("created_at", desc=True).order("id", desc=True) \
            .range(start, start + PAGE_SIZE - 1).execute()
    except Exception as exc:
        if getattr(exc, "code", "") == "PGRST103":          # a page after the last one
            return {"rows": [], "total": 0, "ready": True}
        if not schema_missing(exc):
            raise
        return {"rows": [], "total": 0, "ready": False}
    rows = res.data or []
    who = {"employer": _employers(r.get("employer_id") for r in rows), "seeker": _seekers(r.get("seeker_id") for r in rows)}
    for r in rows:
        side = "seeker" if r.get("kind") == "seeker_premium" else "employer"
        person = who[side].get(r.get(f"{side}_id")) or {"name": "Deleted account", "email": ""}
        r["who"], r["email"] = person["name"] or person["email"], person["email"] if person["name"] else ""
        r["side"] = "Job seeker" if side == "seeker" else "Employer"
        r["what"] = r.get("description") or KINDS.get(r.get("kind"), "")
        r["kind_label"] = KINDS.get(r.get("kind"), r.get("kind"))
        r["state"], r["colour"] = payment_state(r)
        r["reference"] = r.get("payment_intent") or r.get("stripe_session_id")
    return {"rows": rows, "total": res.count or 0, "ready": True}


def payment_totals():
    """This month (Sydney time), confirmed by the webhook: [(currency, received minus refunds, number of payments)]."""
    try:
        rows = job_store._all_rows(lambda: get_db().table("payments").select("id,amount,refunded_amount,currency,status")
                                   .eq("confirmed_by", "webhook").gte("created_at", au_time.month_start()).order("id"))
    except Exception as exc:
        if not schema_missing(exc):
            raise
        return []
    out = {}
    for r in rows:
        if r["status"] in ("paid", "refunded", "part_refunded"):
            total, count = out.get(r["currency"], (0.0, 0))
            out[r["currency"]] = (total + float(r["amount"] or 0) - float(r.get("refunded_amount") or 0), count + 1)
    return [(cur.upper(), total, count) for cur, (total, count) in sorted(out.items())]


# ---------------------------------------------------- plans and end dates --
PLAN_FILTERS = {"": "All", "soon": "Due soon", "overdue": "Overdue", "ok": "On time", "none": "No end date"}


def _due(until):
    """(state, label, colour) for an end date. Nothing renews by itself: at the end the customer has to pay again."""
    left = job_store._days_left(until)
    if left is None:
        return "none", "No end date", "grey"
    if left == 0:
        return "overdue", "Overdue", "rose"
    return ("soon", "Due soon", "amber") if left <= DUE_SOON_DAYS else ("ok", "On time", "mint")


def _with_due(row):
    row["state"], row["state_label"], row["colour"] = _due(row["until"])
    row["days_left"] = job_store._days_left(row["until"])
    return row


def _by_end(rows):
    """Running out first; then what is already over (newest first); then without an end date."""
    order = {"soon": 0, "ok": 1, "overdue": 2, "none": 3}
    key = lambda r: au_time.parse(r["until"]).timestamp() if r["until"] else 0     # noqa: E731
    return sorted(rows, key=lambda r: (order[r["state"]], -key(r) if r["state"] == "overdue" else key(r)))


def job_plans():
    """Every paid job ad: who, since when, until when."""
    import price_plans
    jobs = [j for j in job_store.all_jobs() if j["status"] == "Approved" and not j.get("is_demo")]
    names = {p["id"]: p["name"] for p in price_plans.plans(include_off=True)}
    people = _employers(j.get("employer_id") for j in jobs)
    return _by_end([_with_due({
        "id": j["id"], "title": j["title"], "who": j["company"],
        "email": (people.get(j.get("employer_id")) or {}).get("email", ""),
        "plan": names.get(j.get("package"), "Job ad"), "since": j.get("live_from") or j.get("created_at"),
        "until": j.get("live_until")}) for j in jobs])


def seeker_plans():
    """Every job seeker with Premium, also when the paid time is over."""
    base = "id,email,full_name,created_at,plan"
    def read(columns):
        return job_store._all_rows(lambda: get_db().table("seekers").select(columns).eq("plan", "premium").order("id"))
    try:
        rows = read(base + ",plan_name,plan_from,plan_until")
    except Exception as exc:
        if not schema_missing(exc):
            raise
        rows = read(base)
    rows = [encryption.decrypt_row("seekers", r) for r in rows]
    return _by_end([_with_due({
        "id": r["id"], "who": (r.get("full_name") or "").strip() or r["email"], "email": r["email"],
        "plan": r.get("plan_name") or "Premium", "since": r.get("plan_from"), "until": r.get("plan_until")})
        for r in rows])


def _date(value, field, label):
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        when = date.fromisoformat(text)
    except ValueError:
        when = None
    if not when or not 2020 <= when.year <= date.today().year + 10:
        raise FormError(f"{label}: choose a real date.", field)
    return when.isoformat()


def save_seeker_plan(seeker_id, form):
    row = seeker_store._one("seekers", id=seeker_id)
    if not row:
        return None
    plan = form.get("plan")
    if plan == "free":
        seeker_store.set_free(seeker_id)
    elif plan == "premium":
        until = _date(form.get("until"), "until", "End date")
        had = row.get("plan") == "premium"
        if had and until and until == au_time.day(row.get("plan_until")):
            until = row["plan_until"]                                # same day: keep the exact time
        else:
            until = au_time.end_of_day(until) if until else None
        seeker_store.update_seeker(
            seeker_id, plan="premium", plan_until=until, plan_name=(row.get("plan_name") if had else None) or "Premium",
            plan_from=(row.get("plan_from") if had else None) or job_store._now().isoformat())
    else:
        raise FormError("Choose Free or Premium.", "plan")
    return plan


def find_seeker(email):
    return seeker_store.get_seeker_by_email(v.normalise_email(email))


# ---------------------------------------------------------------- jobs --
JOB_STATUSES = {"Draft": "Draft (not paid)", "Approved": "Live", "Paused": "Paused", "Closed": "Closed",
                "Pending": "Waiting for approval", "Review": "Being reviewed", "Rejected": "Rejected",
                "Suspended": "Suspended"}
JOB_FILTERS = {"": "All", "live": "Live now", "ended": "Ended", **{k: n for k, n in JOB_STATUSES.items() if k != "Approved"}}


def job_state(job):
    """(label, colour) of a job for the admin lists."""
    if job.get("ended"):
        return "Ended", "amber"
    colour = {"Approved": "mint", "Rejected": "rose", "Suspended": "rose", "Pending": "amber", "Review": "amber"}
    return ("Live" if job["status"] == "Approved" else JOB_STATUSES.get(job["status"], job["status"]),
            colour.get(job["status"], "grey"))


def jobs_page(query="", which="", page=1):
    words = query.lower().split()
    def wanted(j):
        if which == "live" and not job_store.is_live(j) or which == "ended" and not j.get("ended"):
            return False
        if which in JOB_STATUSES and j["status"] != which:
            return False
        text = f"{j['title']} {j['company']} {j['location']} {j['id']}".lower()
        return all(w in text for w in words)
    found = [j for j in job_store.all_jobs() if wanted(j)]
    return found[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], len(found)


def employer_choices():
    """[(id, "Company (email)")] for the job form."""
    rows = job_store._all_rows(lambda: get_db().table("employers").select("id,email").order("id"))
    people = _employers(r["id"] for r in rows)
    out = [(i, f"{p['name']} ({p['email']})" if p["name"] else p["email"], p["name"]) for i, p in people.items()]
    return sorted(out, key=lambda x: x[1].lower())


def _line(form, field, label, limit, required=False):
    text = v.clean_text(str(form.get(field) or ""), limit + 1)
    if len(text) > limit:
        raise FormError(f"{label}: use at most {limit} characters.", field)
    if required and len(text) < 2:
        raise FormError(f"{label} is needed.", field)
    return text


def _block(form, field, label, limit):
    text = str(form.get(field) or "").replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise FormError(f"{label}: use at most {limit} characters.", field)
    return text


def _lines(form, field, label, limit=20, width=300):
    out = [v.clean_text(x, width + 1) for x in str(form.get(field) or "").splitlines()]
    out = [x for x in out if x]
    if len(out) > limit or any(len(x) > width for x in out):
        raise FormError(f"{label}: use at most {limit} lines of {width} characters.", field)
    return out


def _pick(form, field, label, options, current):
    value = form.get(field)
    if value in options or (current and value == current.get(field)):     # an old job may carry an older option
        return value
    raise FormError(f"Choose the {label}.", field)


def _dollars(form, field, label):
    text = str(form.get(field) or "0").replace(",", "").replace("$", "").strip()
    try:
        value = int(float(text))
    except (ValueError, OverflowError):
        value = -1
    if not 0 <= value <= 10_000_000:
        raise FormError(f"{label}: enter a whole number, like 65000.", field)
    return value


def clean_job(form, current=None):
    """The job form -> database values."""
    low, high = _dollars(form, "salary_min", "Lowest salary"), _dollars(form, "salary_max", "Highest salary")
    if high < low:
        raise FormError("The highest salary must not be below the lowest salary.", "salary_max")
    employer_id = None
    if str(form.get("employer_id") or "").strip():
        try:
            employer_id = int(form["employer_id"])
        except (TypeError, ValueError):
            employer_id = 0
        if employer_id != (current or {}).get("employer_id") and not db.get_employer(employer_id):
            raise FormError("This employer was not found.", "employer_id")
    company = _line(form, "company", "Company name", 120, True)
    tags = [t for t in (v.clean_text(x, 40) for x in str(form.get("tags") or "").split(",")) if t][:12]
    values = {
        "title": _line(form, "title", "Job title", 120, True), "company": company, "employer_id": employer_id,
        "location": _line(form, "location", "Location", 160, True),
        "type": _pick(form, "type", "job type", data.JOB_TYPES, current),
        "mode": _pick(form, "mode", "work mode", data.WORK_MODES, current),
        "experience": _pick(form, "experience", "experience", data.EXPERIENCE_LEVELS, current),
        "industry": _pick(form, "industry", "industry", data.INDUSTRIES, current),
        "salary_min": low, "salary_max": high, "tags": tags,
        "closing_date": _date(form.get("closing_date"), "closing_date", "Closing date") or None,
        "featured": bool(form.get("featured")), "urgent": bool(form.get("urgent")),
        "about_role": _block(form, "about_role", "About the role", 5000),
        "responsibilities": _lines(form, "responsibilities", "Responsibilities"),
        "requirements": _lines(form, "requirements", "Requirements"),
        "benefits": _lines(form, "benefits", "Benefits"),
        "about_company": _block(form, "about_company", "About the company", 2000),
        "status": form.get("status"),
    }
    if values["status"] not in JOB_STATUSES:
        raise FormError("Choose the status.", "status")
    if not current or company != current.get("company"):
        values["company_initials"], values["company_color"] = db.company_look(company)
    _end_date(values, form, current or {})
    return values


def _end_date(values, form, current):
    until = _date(form.get("live_until"), "live_until", "Online until")
    if until and until == au_time.day(current.get("live_until")):
        return                                                       # not changed: keep the exact time
    if until:
        values["live_until"] = au_time.end_of_day(until)
        if values["status"] == "Approved" and not current.get("live_from"):
            values["live_from"] = job_store._now().isoformat()
    elif values["status"] == "Approved" and not (current.get("status") == "Approved" and not current.get("live_until")):
        values["live_from"], values["live_until"] = job_store.paid_until({}, job_store.DEFAULT_DAYS)


def save_job(form, job_id=None):
    """Returns the job id, or None when the job does not exist."""
    job_store.refresh()
    current = job_store.get_job(job_id) if job_id else None
    if job_id and not current:
        return None
    values = clean_job(form, current)
    if current:
        job_store.update_job(current["id"], **values)
        return current["id"]
    return job_store.create_job({**values, "is_demo": False, "views": 0, "package": data.STANDARD_PACKAGE["id"]})


# -------------------------------------------------------- applications --
APPLICATION_STAGES = job_store.STAGES + ["Rejected"]
STAGE_COLOURS = {"New": "indigo", "Shortlisted": "mint", "Interview": "amber", "Hired": "mint", "Rejected": "rose"}


def _stage(row):
    return "Rejected" if row.get("status") == "Rejected" else row.get("stage") or "New"


def _stage_values(stage):
    """What to store: the employer sees `stage` on their board, the job seeker sees `status`."""
    if stage == "Rejected":
        return {"status": "Rejected"}
    return {"stage": stage, "status": job_store.STAGE_TO_STATUS.get(stage, "Interview")}


def applications_page(stage="", seeker_id=None, job_id=None, page=1):
    q = get_db().table("applications").select("*", count="exact")
    if seeker_id:
        q = q.eq("seeker_id", seeker_id)
    if job_id:
        q = q.eq("job_id", job_id)
    if stage == "Rejected":
        q = q.eq("status", "Rejected")
    elif stage in APPLICATION_STAGES:
        q = q.eq("stage", stage).neq("status", "Rejected")
    start = (page - 1) * PAGE_SIZE
    try:
        res = q.order("applied_at", desc=True).order("id", desc=True).range(start, start + PAGE_SIZE - 1).execute()
    except Exception as exc:
        if getattr(exc, "code", "") == "PGRST103":
            return [], 0
        raise
    people = _seekers(r["seeker_id"] for r in res.data or [])
    out = []
    for r in res.data or []:
        row = encryption.decrypt_row("applications", r)
        person, job = people.get(r["seeker_id"]) or {"name": "", "email": ""}, job_store.get_job(r["job_id"]) or {}
        out.append({"id": r["id"], "who": person["name"] or person["email"], "email": person["email"],
                    "job_id": r["job_id"], "job": job.get("title") or f"Job {r['job_id']}", "company": job.get("company", ""),
                    "stage": _stage(r), "colour": STAGE_COLOURS.get(_stage(r), "grey"), "applied": r.get("applied_at"),
                    "cover_note": row.get("cover_note") or ""})
    return out, res.count or 0


def add_application(form):
    person = find_seeker(form.get("email"))
    if not person:
        raise FormError("No job seeker has this email address.", "email")
    try:
        job = job_store.get_job(int(str(form.get("job_id") or "").strip()))
    except ValueError:
        job = None
    if not job:
        raise FormError("There is no job with this number. You find it on the Jobs page.", "job_id")
    stage = form.get("stage") or "New"
    if stage not in APPLICATION_STAGES:
        raise FormError("Choose the stage.", "stage")
    if not seeker_store.add_application(person["id"], job["id"]):
        raise FormError("This person has already applied for this job.", "email")
    row = get_db().table("applications").select("id").eq("seeker_id", person["id"]).eq("job_id", job["id"]) \
        .limit(1).execute().data[0]
    if stage != "New":
        set_stage(row["id"], stage)
    job_store.refresh()
    return row["id"]


def set_stage(application_id, stage):
    if stage not in APPLICATION_STAGES:
        raise FormError("Choose the stage.", "stage")
    return bool(get_db().table("applications").update(
        {**_stage_values(stage), "updated_at": job_store._now().isoformat()}).eq("id", application_id).execute().data)
