"""Persistent storage for the admin authentication system.

Production (default when SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY are set): Supabase / Postgres
    * ONE dedicated table public.admin_auth_entities (supabase/migration_006_admin_auth.sql) - RLS on, no policies,
      so only the server's service-role key can reach it. No existing JOBFLEX table is read or written.
    * atomic insert (primary key)  -> the one-time "system initialized" lock cannot be won twice
                                      (a database trigger also makes that row undeletable)
    * etag compare-and-swap         -> challenges, invitations, recovery codes and TOTP counters are single-use
    ADMIN_SUPABASE_URL / ADMIN_SUPABASE_SERVICE_ROLE_KEY  optional overrides (default: SUPABASE_URL / *_SERVICE_ROLE_KEY)

Alternative: Azure Table Storage
    * atomic insert-if-not-exists  -> the one-time "system initialized" lock cannot be won twice
    * ETag optimistic concurrency  -> challenges, invitations, recovery codes and TOTP counters are single-use
                                      even with several App Service instances / Gunicorn workers
    * survives restarts, redeployments, scale-out; access is controlled by Azure RBAC or the account key

    ADMIN_AZURE_TABLES_ENDPOINT           https://<account>.table.core.windows.net   (managed identity, preferred)
    or ADMIN_AZURE_TABLES_CONNECTION_STRING  (account key / SAS - keep it in Key Vault)
    ADMIN_TABLE_PREFIX                    optional, default "jfadmin"

Local development / automated tests only: a SQLite file (ADMIN_LOCAL_STORE_PATH, default instance/admin_auth_local.sqlite3).
It is REFUSED in production (Azure App Service or ADMIN_ENV=production): a file that disappears on redeploy must never
be able to make the system look "not initialized" again.

Every entity is (PartitionKey, RowKey) + one JSON "data" property, so all back ends behave identically.
The Supabase back end uses its own client and only ever touches SUPABASE_TABLE.
"""
import json
import logging
import os
import secrets
import sqlite3
import threading

log = logging.getLogger("jobflex.admin.store")

TABLES = ("System", "Admins", "Emails", "Credentials", "Challenges", "Invites", "Sessions", "Audit")


class StoreError(Exception):
    """Base class."""


class Conflict(StoreError):
    """Entity already exists, or it changed since it was read (ETag mismatch)."""


class NotFound(StoreError):
    pass


class StoreUnavailable(StoreError):
    """Storage is not configured or not reachable. Callers must FAIL CLOSED."""


def is_production():
    """Azure App Service always sets WEBSITE_SITE_NAME; ADMIN_ENV=production / SESSION_COOKIE_SECURE=1 also count."""
    return bool(os.environ.get("WEBSITE_SITE_NAME")) or \
        (os.environ.get("ADMIN_ENV") or "").strip().lower() == "production" or \
        os.environ.get("SESSION_COOKIE_SECURE") == "1"


# ------------------------------------------------------------------------------------------------ Azure --
class AzureTableStore:
    kind = "azure"

    def __init__(self, prefix):
        try:
            from azure.data.tables import TableServiceClient
        except ImportError as exc:  # pragma: no cover
            raise StoreUnavailable("azure-data-tables is not installed (pip install -r requirements.txt)") from exc
        conn = (os.environ.get("ADMIN_AZURE_TABLES_CONNECTION_STRING") or "").strip()
        endpoint = (os.environ.get("ADMIN_AZURE_TABLES_ENDPOINT") or "").strip()
        if conn:
            self._svc = TableServiceClient.from_connection_string(conn)
        elif endpoint:
            from azure.identity import DefaultAzureCredential
            self._svc = TableServiceClient(endpoint=endpoint, credential=DefaultAzureCredential())
        else:
            raise StoreUnavailable("Azure Table Storage is not configured.")
        self._prefix = prefix
        self._clients = {}
        self._lock = threading.Lock()

    def _t(self, table):
        with self._lock:
            client = self._clients.get(table)
            if client is None:
                name = self._prefix + table
                try:
                    self._svc.create_table_if_not_exists(name)
                except Exception as exc:
                    raise StoreUnavailable(f"Cannot open admin table {name}: {type(exc).__name__}") from exc
                client = self._svc.get_table_client(name)
                self._clients[table] = client
            return client

    @staticmethod
    def _out(entity):
        data = json.loads(entity.get("data") or "{}")
        data["_etag"] = entity.metadata.get("etag")
        data["_pk"], data["_rk"] = entity["PartitionKey"], entity["RowKey"]
        return data

    @staticmethod
    def _in(pk, rk, data):
        clean = {k: v for k, v in data.items() if not k.startswith("_")}
        return {"PartitionKey": pk, "RowKey": rk, "data": json.dumps(clean, separators=(",", ":"))}

    def _wrap(self, fn):
        from azure.core.exceptions import (ResourceExistsError, ResourceModifiedError, ResourceNotFoundError,
                                           ServiceRequestError, ServiceResponseError, ClientAuthenticationError)
        try:
            return fn()
        except ResourceExistsError as exc:
            raise Conflict(str(exc)[:200]) from exc
        except ResourceModifiedError as exc:
            raise Conflict(str(exc)[:200]) from exc
        except ResourceNotFoundError as exc:
            raise NotFound(str(exc)[:200]) from exc
        except (ServiceRequestError, ServiceResponseError, ClientAuthenticationError) as exc:
            raise StoreUnavailable(type(exc).__name__) from exc

    def get(self, table, pk, rk):
        try:
            return self._wrap(lambda: self._out(self._t(table).get_entity(pk, rk)))
        except NotFound:
            return None

    def insert(self, table, pk, rk, data):
        meta = self._wrap(lambda: self._t(table).create_entity(self._in(pk, rk, data)))
        return (meta or {}).get("etag")

    def replace(self, table, pk, rk, data, etag):
        from azure.data.tables import UpdateMode
        from azure.core import MatchConditions
        if not etag:
            raise Conflict("ETag required")
        meta = self._wrap(lambda: self._t(table).update_entity(
            self._in(pk, rk, data), mode=UpdateMode.REPLACE, etag=etag, match_condition=MatchConditions.IfNotModified))
        return (meta or {}).get("etag")

    def upsert(self, table, pk, rk, data):
        from azure.data.tables import UpdateMode
        meta = self._wrap(lambda: self._t(table).upsert_entity(self._in(pk, rk, data), mode=UpdateMode.REPLACE))
        return (meta or {}).get("etag")

    def delete(self, table, pk, rk, etag=None):
        """True if deleted, False if it did not exist. Raises Conflict when `etag` no longer matches."""
        from azure.core import MatchConditions
        if etag:
            if self.get(table, pk, rk) is None:
                return False
            self._wrap(lambda: self._t(table).delete_entity(pk, rk, etag=etag,
                                                            match_condition=MatchConditions.IfNotModified))
            return True
        existed = self.get(table, pk, rk) is not None
        self._wrap(lambda: self._t(table).delete_entity(pk, rk))
        return existed

    def list(self, table, pk, limit=None):
        def run():
            out = []
            for e in self._t(table).query_entities("PartitionKey eq @pk", parameters={"pk": pk}):
                out.append(self._out(e))
                if limit and len(out) >= limit:
                    break
            return out
        return self._wrap(run)

    def ping(self):
        self.get("System", "system", "ping")
        return True


# --------------------------------------------------------------------------------------------- Supabase --
SUPABASE_TABLE = "admin_auth_entities"
_MIGRATION_HINT = "run supabase/migration_006_admin_auth.sql in the Supabase SQL editor"


def _supabase_credentials():
    url = (os.environ.get("ADMIN_SUPABASE_URL") or os.environ.get("SUPABASE_URL") or "").strip().rstrip("/")
    key = (os.environ.get("ADMIN_SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
           or os.environ.get("SUPABASE_SECRET_KEY") or "").strip()
    if not url or not key or "YOUR_PROJECT_REF" in url or "REPLACE_WITH" in key:
        return None, None
    return url, key


def _make_supabase_client(url, key):
    from supabase import create_client
    return create_client(url, key)


class SupabaseStore:
    """Postgres via PostgREST. Same semantics as Azure: atomic insert, etag compare-and-swap."""
    kind = "supabase"

    def __init__(self, client=None):
        if client is None:
            url, key = _supabase_credentials()
            if not url:
                raise StoreUnavailable("Supabase is not configured (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY).")
            try:
                client = _make_supabase_client(url, key)
            except Exception as exc:
                raise StoreUnavailable(f"Cannot create the Supabase client: {type(exc).__name__}") from exc
        self._client = client

    def _q(self):
        return self._client.table(SUPABASE_TABLE)

    @staticmethod
    def _clean(data):
        return {k: v for k, v in data.items() if not k.startswith("_")}

    @staticmethod
    def _out(row):
        data = dict(row.get("data") or {})
        data["_etag"], data["_pk"], data["_rk"] = row["etag"], row["pk"], row["rk"]
        return data

    @staticmethod
    def _now():
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).isoformat()

    def _run(self, query):
        try:
            return query.execute().data or []
        except StoreError:
            raise
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "")
            if code == "23505":
                raise Conflict("exists") from exc
            if code in ("PGRST205", "42P01", "PGRST202"):
                raise StoreUnavailable(f"Admin table {SUPABASE_TABLE} is missing - {_MIGRATION_HINT}.") from exc
            if code == "42501":
                raise StoreError("Refused by the database (protected admin record).") from exc
            raise StoreUnavailable(f"Supabase admin store error: {type(exc).__name__} {code}".strip()) from exc

    def _key(self, query, table, pk, rk):
        return query.eq("tbl", table).eq("pk", pk).eq("rk", rk)

    def get(self, table, pk, rk):
        rows = self._run(self._key(self._q().select("pk,rk,data,etag"), table, pk, rk).limit(1))
        return self._out(rows[0]) if rows else None

    def insert(self, table, pk, rk, data):
        etag = secrets.token_hex(8)
        self._run(self._q().insert({"tbl": table, "pk": pk, "rk": rk, "data": self._clean(data), "etag": etag,
                                    "updated_at": self._now()}))
        return etag

    def replace(self, table, pk, rk, data, etag):
        if not etag:
            raise Conflict("ETag required")
        new = secrets.token_hex(8)
        # UPDATE ... WHERE etag = <old>: Postgres re-checks the condition under the row lock, so of two
        # concurrent writers exactly one succeeds.
        rows = self._run(self._key(self._q().update({"data": self._clean(data), "etag": new,
                                                     "updated_at": self._now()}), table, pk, rk).eq("etag", etag))
        if not rows:
            raise Conflict("etag mismatch") if self.get(table, pk, rk) else NotFound("missing")
        return new

    def upsert(self, table, pk, rk, data):
        new = secrets.token_hex(8)
        self._run(self._q().upsert({"tbl": table, "pk": pk, "rk": rk, "data": self._clean(data), "etag": new,
                                    "updated_at": self._now()}, on_conflict="tbl,pk,rk"))
        return new

    def delete(self, table, pk, rk, etag=None):
        """True if deleted, False if it did not exist. Raises Conflict when `etag` no longer matches."""
        q = self._key(self._q().delete(), table, pk, rk)
        if etag:
            q = q.eq("etag", etag)
        rows = self._run(q)
        if rows:
            return True
        if etag and self.get(table, pk, rk) is not None:
            raise Conflict("etag mismatch")
        return False

    def list(self, table, pk, limit=None):
        q = self._q().select("pk,rk,data,etag").eq("tbl", table).eq("pk", pk).order("rk")
        if limit:
            q = q.limit(int(limit))
        return [self._out(r) for r in self._run(q)]

    def ping(self):
        self.get("System", "system", "ping")
        return True


# ----------------------------------------------------------------------------------------------- SQLite --
class LocalSqliteStore:
    """Development / test back end. Same semantics as Azure (atomic insert, ETag compare-and-swap)."""
    kind = "local"

    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._conn() as c:
            c.execute("CREATE TABLE IF NOT EXISTS entities (tbl TEXT NOT NULL, pk TEXT NOT NULL, rk TEXT NOT NULL, "
                      "data TEXT NOT NULL, etag TEXT NOT NULL, PRIMARY KEY (tbl, pk, rk))")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.execute("PRAGMA busy_timeout=15000")
        return _Closing(c)

    @staticmethod
    def _out(row, pk, rk):
        data = json.loads(row[0])
        data["_etag"], data["_pk"], data["_rk"] = row[1], pk, rk
        return data

    @staticmethod
    def _dump(data):
        return json.dumps({k: v for k, v in data.items() if not k.startswith("_")}, separators=(",", ":"))

    def get(self, table, pk, rk):
        with self._conn() as c:
            row = c.execute("SELECT data, etag FROM entities WHERE tbl=? AND pk=? AND rk=?", (table, pk, rk)).fetchone()
        return self._out(row, pk, rk) if row else None

    def insert(self, table, pk, rk, data):
        etag = secrets.token_hex(8)
        try:
            with self._conn() as c:
                c.execute("INSERT INTO entities (tbl, pk, rk, data, etag) VALUES (?,?,?,?,?)",
                          (table, pk, rk, self._dump(data), etag))
        except sqlite3.IntegrityError as exc:
            raise Conflict("exists") from exc
        return etag

    def replace(self, table, pk, rk, data, etag):
        new = secrets.token_hex(8)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            cur = c.execute("UPDATE entities SET data=?, etag=? WHERE tbl=? AND pk=? AND rk=? AND etag=?",
                            (self._dump(data), new, table, pk, rk, etag or ""))
            if cur.rowcount != 1:
                exists = c.execute("SELECT 1 FROM entities WHERE tbl=? AND pk=? AND rk=?", (table, pk, rk)).fetchone()
                c.execute("ROLLBACK")
                raise Conflict("etag mismatch") if exists else NotFound("missing")
            c.execute("COMMIT")
        return new

    def upsert(self, table, pk, rk, data):
        new = secrets.token_hex(8)
        with self._conn() as c:
            c.execute("INSERT INTO entities (tbl, pk, rk, data, etag) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(tbl, pk, rk) DO UPDATE SET data=excluded.data, etag=excluded.etag",
                      (table, pk, rk, self._dump(data), new))
        return new

    def delete(self, table, pk, rk, etag=None):
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT etag FROM entities WHERE tbl=? AND pk=? AND rk=?", (table, pk, rk)).fetchone()
            if not row:
                c.execute("ROLLBACK")
                return False
            if etag and row[0] != etag:
                c.execute("ROLLBACK")
                raise Conflict("etag mismatch")
            c.execute("DELETE FROM entities WHERE tbl=? AND pk=? AND rk=?", (table, pk, rk))
            c.execute("COMMIT")
        return True

    def list(self, table, pk, limit=None):
        with self._conn() as c:
            rows = c.execute("SELECT data, etag, rk FROM entities WHERE tbl=? AND pk=? ORDER BY rk"
                             + (" LIMIT %d" % int(limit) if limit else ""), (table, pk)).fetchall()  # nosec B608 - int() only
        return [self._out((r[0], r[1]), pk, r[2]) for r in rows]

    def ping(self):
        return True


class _Closing:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc):
        self.conn.close()
        return False


# --------------------------------------------------------------------------------------------- selection --
_store = {"sig": None, "obj": None}
_store_lock = threading.Lock()


def _config_signature():
    return tuple(os.environ.get(k, "") for k in (
        "ADMIN_STORE_BACKEND", "ADMIN_AZURE_TABLES_ENDPOINT", "ADMIN_AZURE_TABLES_CONNECTION_STRING",
        "ADMIN_TABLE_PREFIX", "ADMIN_LOCAL_STORE_PATH", "WEBSITE_SITE_NAME", "ADMIN_ENV", "SESSION_COOKIE_SECURE",
        "ADMIN_SUPABASE_URL", "ADMIN_SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY",
        "SUPABASE_SECRET_KEY"))


def backend_name():
    explicit = (os.environ.get("ADMIN_STORE_BACKEND") or "").strip().lower()
    if explicit in ("supabase", "azure", "local"):
        return explicit
    if os.environ.get("ADMIN_AZURE_TABLES_ENDPOINT") or os.environ.get("ADMIN_AZURE_TABLES_CONNECTION_STRING"):
        return "azure"
    if _supabase_credentials()[0]:
        return "supabase"
    return "local"


def get_store():
    """The configured store. Raises StoreUnavailable (fail closed) when production has no persistent store."""
    sig = _config_signature()
    with _store_lock:
        if _store["sig"] == sig and _store["obj"] is not None:
            return _store["obj"]
        name = backend_name()
        if name == "local":
            if is_production():
                raise StoreUnavailable("Production requires a persistent admin store (Supabase: set SUPABASE_URL + "
                                       "SUPABASE_SERVICE_ROLE_KEY and " + _MIGRATION_HINT + "). "
                                       "The local file store is refused.")
            path = os.environ.get("ADMIN_LOCAL_STORE_PATH") or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "instance", "admin_auth_local.sqlite3")
            obj = LocalSqliteStore(path)
        elif name == "supabase":
            obj = SupabaseStore()
        else:
            prefix = (os.environ.get("ADMIN_TABLE_PREFIX") or "jfadmin").strip()
            if not prefix.isalnum() or not prefix[:1].isalpha() or len(prefix) > 40:
                raise StoreUnavailable("ADMIN_TABLE_PREFIX must be letters/digits, starting with a letter.")
            obj = AzureTableStore(prefix)
        _store["sig"], _store["obj"] = sig, obj
        return obj


def reset_cache():
    with _store_lock:
        _store["sig"], _store["obj"] = None, None
