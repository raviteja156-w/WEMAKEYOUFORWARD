"""
Platform settings that the admin can change at runtime (stored in Supabase table public.app_settings,
created by supabase/migration_005_stripe_and_settings.sql).

location_scope
    "AU"     - Australia only (default). Location dropdowns, job search and candidate search only offer
               Australian states / regions / cities.
    "WORLD"  - every country in data/geo.
    The default can be changed with the LOCATION_SCOPE environment variable.
"""
import logging
import os
import threading
import time

from db import get_db

log = logging.getLogger(__name__)

SCOPES = {"AU": "Australia only", "WORLD": "Worldwide"}
DEFAULT_COUNTRY = "AU"
_TTL = 30                                   # seconds; keeps every worker in sync within half a minute
_lock = threading.Lock()
_cache = {}                                 # key -> (value, fetched_at)
_local = {}                                 # fallback when the table does not exist yet


def _default_scope():
    raw = (os.environ.get("LOCATION_SCOPE") or "AU").strip().upper()
    return raw if raw in SCOPES else "AU"


def get(key, default=None):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[1] < _TTL:
            return hit[0]
    value = None
    try:
        rows = get_db().table("app_settings").select("value").eq("key", key).limit(1).execute().data or []
        if rows:
            value = rows[0].get("value")
    except Exception as exc:                # DB not configured / migration 005 not run yet
        log.debug("app_settings read failed (%s)", exc)
        value = _local.get(key)
    if value is None:
        value = default
    with _lock:
        _cache[key] = (value, now)
    return value


def set(key, value):
    """Returns (ok, message). Falls back to process memory if the table is missing (single-worker only)."""
    with _lock:
        _cache[key] = (value, time.time())
        _local[key] = value
    try:
        get_db().table("app_settings").upsert({"key": key, "value": value}, on_conflict="key").execute()
        return True, "Saved."
    except Exception as exc:
        log.warning("app_settings write failed (%s) - kept in memory only", exc)
        return True, ("Saved for this server process only. Run supabase/migration_005_stripe_and_settings.sql "
                      "so the setting survives restarts.")


def forget(key):
    """Read this setting from the database again next time."""
    with _lock:
        _cache.pop(key, None)


def location_scope():
    value = str(get("location_scope", _default_scope()) or "").upper()
    return value if value in SCOPES else _default_scope()


def set_location_scope(scope):
    scope = (scope or "").upper()
    if scope not in SCOPES:
        return False, "Unknown scope."
    return set("location_scope", scope)


def allowed_country(code):
    """True if the country code may be offered in location pickers under the current scope."""
    return location_scope() == "WORLD" or (code or "").upper() == DEFAULT_COUNTRY
