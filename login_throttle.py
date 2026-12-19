"""Login lockout shared by every worker and every server instance (table login_failures, migration_007).

One row is inserted per failed login and the recent rows are counted, so two servers can never overwrite each
other's count. Only a SHA-256 of "role|ip|email" is stored, never the address or email itself.

If the table is missing or the database is unreachable, the lockout continues in this process's memory: weaker on
several servers, but never switched off.
"""
import hashlib
import logging
import time
from datetime import datetime, timedelta, timezone

from db import get_db

log = logging.getLogger(__name__)

TABLE = "login_failures"
MAX_FAILED = 5
LOCKOUT_SECONDS = 15 * 60
MAX_KEYS = 5000

memory = {}                 # key -> [time of each failure], only read when the table cannot be
_warned = False


def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _cutoff():
    return (datetime.now(timezone.utc) - timedelta(seconds=LOCKOUT_SECONDS)).isoformat()


def _shared(action):
    """Run action(table query builder); None when the shared table cannot be used."""
    global _warned
    try:
        return action(get_db().table(TABLE))
    except Exception as exc:
        if not _warned:
            log.warning("Shared login lockout unavailable (%s); counting in this process only. "
                        "Run supabase/migration_007_storage_and_shared_state.sql.", type(exc).__name__)
            _warned = True
        return None


def _recent(key):
    now = time.time()
    return [t for t in memory.get(key, []) if now - t < LOCKOUT_SECONDS]


def is_locked(key):
    res = _shared(lambda t: t.select("id").eq("key_hash", _hash(key)).gte("failed_at", _cutoff())
                  .limit(MAX_FAILED).execute())
    return len(_recent(key) if res is None else res.data or []) >= MAX_FAILED


def record_failure(key):
    memory[key] = _recent(key) + [time.time()]
    if len(memory) > MAX_KEYS:                       # keep memory bounded
        for k in [k for k in list(memory) if not _recent(k)]:
            memory.pop(k, None)
    _shared(lambda t: t.insert({"key_hash": _hash(key)}).execute())
    _shared(lambda t: t.delete().lt("failed_at", _cutoff()).execute())     # old rows are useless: tidy as we go


def clear(key):
    memory.pop(key, None)
    _shared(lambda t: t.delete().eq("key_hash", _hash(key)).execute())
