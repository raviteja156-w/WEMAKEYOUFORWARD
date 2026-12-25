"""Supabase-only persistence layer. No local SQLite database is created."""
import os
import unicodedata
import zlib
import logging
from functools import lru_cache
from flask import current_app
from supabase import create_client, Client
import encryption as enc

log = logging.getLogger(__name__)

def schema_missing(exc):
    """True when the error means "this table / column does not exist yet" (a supabase/migration file was not run)."""
    return getattr(exc, "code", "") in ("PGRST204", "PGRST205", "42P01", "42703")


BRAND_COLOURS = ["#5D4FE0", "#2DD9B8", "#0B1230", "#E0975D"]

@lru_cache(maxsize=1)
def _client_cached(url, key):
    return create_client(url, key)

def get_db() -> Client:
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SECRET_KEY") or "").strip()
    if not url or not key or "YOUR_PROJECT_REF" in url or "REPLACE_WITH" in key:
        raise RuntimeError("Supabase is not configured. Set SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY in .env")
    return _client_cached(url.rstrip("/"), key)


def get_auth_client():
    """Supabase Auth client using the public/publishable key (never the service key)."""
    url = os.environ.get("SUPABASE_URL", "").strip()
    key = (os.environ.get("SUPABASE_ANON_KEY") or os.environ.get("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    if not url or not key or "YOUR_PROJECT_REF" in url or "REPLACE_WITH" in key:
        raise RuntimeError("Supabase Auth is not configured. Set SUPABASE_URL and SUPABASE_ANON_KEY in .env")
    return create_client(url.rstrip("/"), key)

def init_app(app):
    # Fail fast rather than silently falling back to local storage.
    app.config["DATABASE_BACKEND"] = "supabase"
    app.config["SUPABASE_URL"] = os.environ.get("SUPABASE_URL", "")
    app.config["SUPABASE_CONFIGURED"] = bool(app.config["SUPABASE_URL"] and (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SECRET_KEY")))
    if app.config["SUPABASE_CONFIGURED"]:
        with app.app_context():
            get_db()

def _one(table, **filters):
    try:
        q = get_db().table(table).select("*")
        for k, v in filters.items(): q = q.eq(k, v)
        rows = q.limit(1).execute().data or []
        return enc.decrypt_row(table, rows[0]) if rows else None
    except Exception as exc:
        log.warning("Supabase query on %s failed: %s", table, exc)
        return None

def get_employer(employer_id):
    return _one("employers", id=employer_id) if employer_id else None

def get_employer_by_email(email): return _one("employers", email=(email or "").lower())
def get_employer_by_google_sub(sub): return _one("employers", google_sub=sub)

def create_employer(email, password_hash=None, google_sub=None, is_demo=False, onboarding_complete=False):
    row = get_db().table("employers").insert({"email": email.lower(), "password_hash": password_hash, "google_sub": google_sub, "is_demo": bool(is_demo), "onboarding_complete": bool(onboarding_complete)}).execute().data[0]
    return row["id"]

def update_employer(employer_id, **fields):
    allowed = {"password_hash", "google_sub", "onboarding_complete", "last_login_at"}
    values = {k: v for k, v in fields.items() if k in allowed}
    if values: get_db().table("employers").update(values).eq("id", employer_id).execute()

def touch_login(employer_id):
    from datetime import datetime, timezone
    get_db().table("employers").update({"last_login_at": datetime.now(timezone.utc).isoformat()}).eq("id", employer_id).execute()

def end_sessions(email):
    """Sign out every browser that logged in to this account before now (used after a password reset)."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    for table in ("seekers", "employers"):
        try:
            get_db().table(table).update({"sessions_valid_after": now}).eq("email", (email or "").lower()).execute()
        except Exception as exc:       # column missing until migration_007 has been run
            log.warning("Old sessions of %s not ended (%s). Run migration_007.", table, type(exc).__name__)

def get_company(employer_id):
    company = _one("companies", employer_id=employer_id)
    if not company: return None
    company["initials"], company["color"] = company_look(company["name"])
    return company

def company_look(name):
    """(initials, colour) of the small logo square shown for a company."""
    words = [w for w in name.split() if w[:1].isalnum()]
    return ("".join(w[0] for w in words[:2]).upper() or "?",
            BRAND_COLOURS[zlib.crc32(name.encode()) % len(BRAND_COLOURS)])

def same_name(a, b):
    """Company names that a reader would take for the same one: case, spaces and punctuation do not count."""
    a, b = ("".join(c for c in unicodedata.normalize("NFKC", x or "").casefold() if c.isalnum()) or (x or "").strip()
            for x in (a, b))
    return a == b

def company_name_taken(name, employer_id):
    """True if another employer uses this name: job seekers must be able to trust who posted a job."""
    start = 0
    while True:
        rows = get_db().table("companies").select("employer_id,name").order("employer_id") \
            .range(start, start + 999).execute().data or []
        if any(r["employer_id"] != employer_id and same_name(r["name"], name) for r in rows):
            return True
        if len(rows) < 1000:
            return False
        start += 1000

def save_company(employer_id, c):
    client = get_db()
    payload = enc.encrypt_row("companies", {**c, "employer_id": employer_id, "is_registered": bool(c.get("is_registered", True))})
    client.table("companies").upsert(payload, on_conflict="employer_id").execute()
    client.table("employers").update({"onboarding_complete": True}).eq("id", employer_id).execute()
