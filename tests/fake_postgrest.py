"""In-memory stand-in for the supabase-py / PostgREST query builder, used to run the admin auth tests against
admin_store.SupabaseStore without a network. It models what the real database guarantees for
public.admin_auth_entities (supabase/migration_006_admin_auth.sql):

  * primary key (tbl, pk, rk)      -> duplicate insert raises code 23505
  * UPDATE/DELETE ... WHERE ...    -> atomic, returns the affected rows (PostgREST "return=representation")
  * jsonb                          -> values must survive a JSON round trip
  * protect-init trigger           -> System/system/init can never be updated or deleted (code 42501)
  * unknown table                  -> code PGRST205 (as PostgREST reports a missing table)

It does not replace a test against a real Supabase project; see docs/ADMIN_AUTH.md ("Verifying on Supabase").
"""
import copy
import json
import threading

TABLE = "admin_auth_entities"


class FakeAPIError(Exception):
    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code


class FakeSupabase:
    def __init__(self):
        self.rows = {}
        self.lock = threading.Lock()
        self.tables_used = set()
        self.missing_table = False

    def table(self, name):
        self.tables_used.add(name)
        return _Query(self, name)


class _Query:
    def __init__(self, db, name):
        self.db, self.name = db, name
        self.op, self.payload, self.filters, self.order_col, self.max = "select", None, [], None, None
        self.on_conflict = None

    # builder ----------------------------------------------------------------------------------------
    def select(self, _cols="*"):
        self.op = "select"
        return self

    def insert(self, row):
        self.op, self.payload = "insert", row
        return self

    def upsert(self, row, on_conflict=None):
        self.op, self.payload, self.on_conflict = "upsert", row, on_conflict
        return self

    def update(self, values):
        self.op, self.payload = "update", values
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def order(self, col):
        self.order_col = col
        return self

    def limit(self, n):
        self.max = n
        return self

    # execution --------------------------------------------------------------------------------------
    def _match(self, row):
        return all(row.get(c) == v for c, v in self.filters)

    @staticmethod
    def _protected(row):
        return (row["tbl"], row["pk"], row["rk"]) == ("System", "system", "init")

    def execute(self):
        if self.name != TABLE or self.db.missing_table:
            raise FakeAPIError("PGRST205", "Could not find the table")
        with self.db.lock:
            data = self._run()
        return type("Resp", (), {"data": json.loads(json.dumps(data))})()

    def _run(self):
        rows = self.db.rows
        if self.payload is not None:
            self.payload = json.loads(json.dumps(self.payload))            # jsonb round trip
        if self.op == "insert":
            key = (self.payload["tbl"], self.payload["pk"], self.payload["rk"])
            if key in rows:
                raise FakeAPIError("23505", "duplicate key value violates unique constraint")
            rows[key] = dict(self.payload)
            return [copy.deepcopy(rows[key])]
        if self.op == "upsert":
            assert self.on_conflict == "tbl,pk,rk"
            key = (self.payload["tbl"], self.payload["pk"], self.payload["rk"])
            if key in rows and self._protected(rows[key]):
                raise FakeAPIError("42501", "admin initialization record is permanent")
            rows[key] = dict(self.payload)
            return [copy.deepcopy(rows[key])]
        hits = [k for k, r in rows.items() if self._match(r)]
        if self.op in ("update", "delete") and any(self._protected(rows[k]) for k in hits):
            raise FakeAPIError("42501", "admin initialization record is permanent")
        if self.op == "update":
            for k in hits:
                rows[k].update(self.payload)
            return [copy.deepcopy(rows[k]) for k in hits]
        if self.op == "delete":
            return [rows.pop(k) for k in hits]
        out = [copy.deepcopy(rows[k]) for k in hits]
        if self.order_col:
            out.sort(key=lambda r: r[self.order_col])
        return out[: self.max] if self.max else out
