"""End-to-end tests for the admin authentication system (passkeys + mandatory TOTP, one-time setup, invitations,
roles, devices, recovery, audit, Supabase isolation).

WebAuthn is exercised with a software FIDO2 authenticator (real P-256 keys, real signatures, real CBOR) - the server
code path is exactly the one a phone / laptop authenticator hits. Biometric matching itself happens inside real
devices and cannot be unit-tested; see docs/ADMIN_AUTH.md for the manual device test checklist.

Back end: Supabase store (admin_store.SupabaseStore driving an in-memory PostgREST stand-in, tests/fake_postgrest.py)
by default. Other back ends:
    set JF_TEST_ADMIN_BACKEND=local   (SQLite dev store)
    set JF_TEST_ADMIN_BACKEND=azure   (Azurite table service on 127.0.0.1:10002)
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("SECRET_KEY", "t" * 40)
os.environ.setdefault("DATA_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")

import cbor2
import pyotp
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import admin_auth
import admin_crypto
import admin_store
import auth_common
import security
from tests.fake_postgrest import FakeSupabase

ORIGIN = "http://localhost"
RP_ID = "localhost"
AZURITE = ("DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;"
           "AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;"
           "TableEndpoint=http://127.0.0.1:10002/devstoreaccount1;")   # public, documented Azurite dev key


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class SoftAuthenticator:
    """A minimal platform authenticator: ES256 key, 'none' attestation, user verification flag (= biometric/PIN ok)."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = secrets.token_bytes(32)
        self.counter = 0
        self.user_handle = None

    def _cose(self):
        n = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})

    def create(self, options, origin=ORIGIN, uv=True):
        o = json.loads(options)
        self.user_handle = unb64(o["user"]["id"])
        cdata = json.dumps({"type": "webauthn.create", "challenge": o["challenge"], "origin": origin,
                            "crossOrigin": False}).encode()
        flags = 0x01 | 0x40 | (0x04 if uv else 0)
        auth = (hashlib.sha256(o["rp"]["id"].encode()).digest() + bytes([flags]) + struct.pack(">I", 0)
                + bytes(16) + struct.pack(">H", len(self.cred_id)) + self.cred_id + self._cose())
        att = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth})
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "authenticatorAttachment": "platform", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(cdata), "attestationObject": b64(att), "transports": ["internal"]}}

    def get(self, options, origin=ORIGIN, uv=True, key=None):
        o = json.loads(options)
        self.counter += 1
        cdata = json.dumps({"type": "webauthn.get", "challenge": o["challenge"], "origin": origin,
                            "crossOrigin": False}).encode()
        auth = hashlib.sha256(o["rpId"].encode()).digest() + bytes([0x01 | (0x04 if uv else 0)]) + struct.pack(">I", self.counter)
        sig = (key or self.key).sign(auth + hashlib.sha256(cdata).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.cred_id), "rawId": b64(self.cred_id), "type": "public-key",
                "authenticatorAttachment": "platform", "clientExtensionResults": {},
                "response": {"clientDataJSON": b64(cdata), "authenticatorData": b64(auth), "signature": b64(sig),
                             "userHandle": b64(self.user_handle)}}


def totp_now(secret, step_offset=0):
    return pyotp.TOTP(secret).at(time.time() + step_offset * 30)


class AdminAuthBase(unittest.TestCase):
    backend = os.environ.get("JF_TEST_ADMIN_BACKEND", "supabase")

    @classmethod
    def setUpClass(cls):
        import app as app_module
        cls.mod = app_module
        cls.app = app_module.app
        cls.app.config["TESTING"] = True
        cls.base = "/" + app_module.ADMIN_PATH

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jfadm-")
        self.setup_token = secrets.token_urlsafe(40)
        env = {"ADMIN_ENCRYPTION_KEYS": Fernet.generate_key().decode(), "ADMIN_SETUP_TOKEN": self.setup_token,
               "ADMIN_WEBAUTHN_RP_ID": RP_ID, "ADMIN_WEBAUTHN_ORIGINS": ORIGIN, "ADMIN_ALLOWED_IPS": "",
               "WEBSITE_SITE_NAME": "", "ADMIN_ENV": "", "SESSION_COOKIE_SECURE": "0", "SMTP_HOST": ""}
        if self.backend == "azure":
            env.update(ADMIN_STORE_BACKEND="azure", ADMIN_AZURE_TABLES_CONNECTION_STRING=AZURITE,
                       ADMIN_TABLE_PREFIX="t" + secrets.token_hex(6))
        elif self.backend == "supabase":
            env.update(ADMIN_STORE_BACKEND="supabase", ADMIN_SUPABASE_URL="https://unit-test.supabase.invalid",
                       ADMIN_SUPABASE_SERVICE_ROLE_KEY="unit-test-service-role")
        else:
            env.update(ADMIN_STORE_BACKEND="local", ADMIN_LOCAL_STORE_PATH=os.path.join(self.tmp, "admin.sqlite3"))
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        self.fake_db = FakeSupabase()
        self.fake_patch = mock.patch.object(admin_store, "_make_supabase_client", lambda url, key: self.fake_db)
        self.fake_patch.start()
        admin_store.reset_cache()
        admin_auth.reset_ip_state()
        security._hits.clear()
        auth_common.failed_logins.clear()

    def tearDown(self):
        self.fake_patch.stop()
        self.env.stop()
        admin_store.reset_cache()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ----------------------------------------------------------------------------------- helpers --
    def client(self):
        return self.app.test_client()

    def csrf(self, c):
        with c.session_transaction() as s:
            s.setdefault("_csrf", secrets.token_urlsafe(16))
            return s["_csrf"]

    def api(self, c, path, body=None):
        return c.post(self.base + path, json=body or {}, headers={"X-CSRF-Token": self.csrf(c), "Origin": ORIGIN})

    def setup_super_admin(self, email="founder@jobflex.test", name="Founder"):
        """Runs the complete one-time setup. Returns (client, authenticator, totp_secret, recovery_codes)."""
        c = self.client()
        r = c.get(self.base + "/setup")
        self.assertEqual(r.status_code, 200)
        r = c.post(self.base + "/setup", data={"csrf_token": self.csrf(c), "setup_token": self.setup_token,
                                               "name": name, "email": email})
        self.assertEqual(r.status_code, 302, r.get_data(as_text=True)[:400])
        return (c, *self.enroll(c))

    def enroll(self, c, auth=None):
        auth = auth or SoftAuthenticator()
        page = c.get(self.base + "/enroll")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Create passkey", page.get_data(as_text=True))
        opts = self.api(c, "/api/enroll/passkey/options").get_json()
        self.assertTrue(opts["ok"], opts)
        r = self.api(c, "/api/enroll/passkey/verify", {"credential": auth.create(opts["options"]), "name": "Test laptop"})
        self.assertEqual(r.status_code, 200, r.get_json())
        page = c.get(self.base + "/enroll").get_data(as_text=True)
        secret = re.search(r'select-all">([A-Z2-7 ]+)<', page).group(1).replace(" ", "")
        bad = self.api(c, "/api/enroll/totp/verify", {"code": "000000" if totp_now(secret) != "000000" else "111111"})
        self.assertEqual(bad.status_code, 401)
        r = self.api(c, "/api/enroll/totp/verify", {"code": totp_now(secret)})
        self.assertEqual(r.status_code, 200, r.get_json())
        codes = r.get_json()["recovery_codes"]
        return auth, secret, codes

    def login(self, auth, secret, step=1, c=None):
        c = c or self.client()
        c.get(self.base + "/login")
        opts = self.api(c, "/api/login/options").get_json()
        r = self.api(c, "/api/login/passkey", {"credential": auth.get(opts["options"])})
        self.assertEqual(r.status_code, 200, r.get_json())
        r = self.api(c, "/api/login/totp", {"code": totp_now(secret, step)})
        self.assertEqual(r.status_code, 200, r.get_json())
        return c

    def reauth(self, c, auth):
        opts = self.api(c, "/api/reauth/options").get_json()
        r = self.api(c, "/api/reauth/verify", {"credential": auth.get(opts["options"])})
        self.assertEqual(r.status_code, 200, r.get_json())

    def invite(self, c, email="ops@jobflex.test", role="admin", permissions=("jobs.moderate",), **times):
        r = self.api(c, "/api/admins/invite", {"name": "Ops Person", "email": email, "role": role,
                                               "permissions": list(permissions), **times})
        self.assertEqual(r.status_code, 200, r.get_json())
        return r.get_json()["invite_url"]

    def open_link(self, c, link):
        """What the browser does: load the page (token stays after '#'), then send the token."""
        path, token = ("/" + link.split("/", 3)[3]).split("#")
        self.assertEqual(c.get(path).status_code, 200)
        return self.api(c, "/api/invite/open", {"token": token}).status_code

    def guest(self, boss, **kw):
        c = self.client()
        self.assertEqual(self.open_link(c, self.invite(boss, **kw)), 200)
        auth, secret, _ = self.enroll(c)
        return c, auth, secret, admin_auth.get_admin_by_email(kw.get("email", "ops@jobflex.test"))

    def passkey_status(self, auth):
        c = self.client()
        c.get(self.base + "/login")
        opts = self.api(c, "/api/login/options").get_json()
        return self.api(c, "/api/login/passkey", {"credential": auth.get(opts["options"])}).status_code

    def dashboard_status(self, c):
        return c.get(self.base).status_code

    def session_rec(self, c):
        st = admin_store.get_store()
        return st, st.get("Sessions", "s", admin_crypto.token_id(c.get_cookie("jf_admin").value))

    def time_passes(self, email="founder@jobflex.test"):
        """Simulate the next 30-second TOTP window (a code may only ever be used once)."""
        def mutate(a):
            a["totp_last_counter"] = int(a["totp_last_counter"]) - 3
        admin_auth.update_admin(admin_auth.get_admin_by_email(email)["id"], mutate)


# ======================================================================== initial registration ==
class InitialRegistrationTests(AdminAuthBase):
    def test_01_setup_available_on_fresh_install(self):
        self.assertFalse(admin_auth.is_initialized())
        self.assertEqual(self.client().get(self.base + "/setup").status_code, 200)

    def test_02_to_07_first_super_admin_full_flow(self):
        c, auth, secret, codes = self.setup_super_admin()
        self.assertEqual(len(codes), 10)
        self.assertEqual(self.dashboard_status(c), 200)                # dashboard after both factors
        admin = admin_auth.get_admin_by_email("founder@jobflex.test")
        self.assertEqual((admin["role"], admin["status"]), ("super_admin", "active"))
        self.assertEqual(len(admin_auth.list_credentials(admin["id"])), 1)
        self.assertIsNotNone(admin_auth.init_record())                 # initialization persisted
        self.assertTrue(admin_auth.is_initialized())

    def test_setup_requires_server_setup_token(self):
        c = self.client()
        c.get(self.base + "/setup")
        r = c.post(self.base + "/setup", data={"csrf_token": self.csrf(c), "setup_token": "wrong" * 10,
                                               "name": "X", "email": "x@y.test"})
        self.assertEqual(r.status_code, 400)
        self.assertIsNone(admin_auth.get_admin_by_email("x@y.test"))
        with mock.patch.dict(os.environ, {"ADMIN_SETUP_TOKEN": ""}):
            self.assertEqual(self.client().get(self.base + "/setup").status_code, 403)

    def test_setup_cannot_skip_passkey_or_totp(self):
        c = self.client()
        c.get(self.base + "/setup")
        c.post(self.base + "/setup", data={"csrf_token": self.csrf(c), "setup_token": self.setup_token,
                                           "name": "F", "email": "f@jobflex.test"})
        r = self.api(c, "/api/enroll/totp/verify", {"code": "123456"})
        self.assertEqual(r.status_code, 409)                           # passkey first
        self.assertEqual(self.dashboard_status(c), 302)
        self.assertFalse(admin_auth.is_initialized())


# ======================================================================== registration closure ==
class RegistrationClosureTests(AdminAuthBase):
    def test_08_to_14_setup_permanently_closed(self):
        c, *_ = self.setup_super_admin()
        for client in (c, self.client(), self.client()):              # same browser, new browser, cleared cache
            self.assertEqual(client.get(self.base + "/setup").status_code, 403)
            r = client.post(self.base + "/setup", data={"csrf_token": self.csrf(client), "setup_token": self.setup_token,
                                                        "name": "Evil", "email": "evil@x.test"})
            self.assertEqual(r.status_code, 403)
            for path in ("/api/enroll/passkey/options", "/api/enroll/passkey/verify", "/api/enroll/totp/verify"):
                self.assertIn(self.api(client, path).status_code, (403, 410))
        admin_store.reset_cache()                                       # "restart": no in-process state survives
        admin_auth.reset_ip_state()
        self.assertEqual(self.client().get(self.base + "/setup").status_code, 403)
        self.assertIsNone(admin_auth.get_admin_by_email("evil@x.test"))

    def test_14_redeploy_with_marker_but_no_admin_cache_stays_closed(self):
        self.setup_super_admin()
        # Even if every admin record were lost, the atomic init marker alone keeps setup closed.
        st = admin_store.get_store()
        for a in st.list("Admins", "admin"):
            st.delete("Admins", "admin", a["_rk"])
        self.assertEqual(self.client().get(self.base + "/setup").status_code, 403)

    def test_14_production_never_uses_ephemeral_store_and_fails_closed(self):
        with mock.patch.dict(os.environ, {"WEBSITE_SITE_NAME": "jobflex-prod", "ADMIN_STORE_BACKEND": "local"}):
            admin_store.reset_cache()
            with self.assertRaises(admin_store.StoreUnavailable):
                admin_store.get_store()
            c = self.client()
            self.assertEqual(c.get(self.base + "/setup", base_url="https://localhost").status_code, 503)
            c.get(self.base + "/login", base_url="https://localhost")
            r = c.post(self.base + "/api/login/options", json={}, base_url="https://localhost",
                       headers={"X-CSRF-Token": self.csrf(c), "Origin": "https://localhost"})
            self.assertEqual(r.status_code, 503)                            # fail closed, never "open"
        admin_store.reset_cache()

    def test_15_simultaneous_first_registrations_only_one_wins(self):
        clients = []
        for i in range(2):
            c = self.client()
            c.get(self.base + "/setup")
            c.post(self.base + "/setup", data={"csrf_token": self.csrf(c), "setup_token": self.setup_token,
                                               "name": f"Racer {i}", "email": f"racer{i}@jobflex.test"})
            auth = SoftAuthenticator()
            opts = self.api(c, "/api/enroll/passkey/options").get_json()
            self.api(c, "/api/enroll/passkey/verify", {"credential": auth.create(opts["options"])})
            page = c.get(self.base + "/enroll").get_data(as_text=True)
            secret = re.search(r'select-all">([A-Z2-7 ]+)<', page).group(1).replace(" ", "")
            clients.append((c, secret))
        results = [None, None]
        barrier = threading.Barrier(2)

        def finish(i):
            c, secret = clients[i]
            barrier.wait()
            results[i] = self.api(c, "/api/enroll/totp/verify", {"code": totp_now(secret)}).status_code
        threads = [threading.Thread(target=finish, args=(i,)) for i in range(2)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), [200, 403], results)
        supers = [a for a in admin_auth.list_admins() if a["role"] == "super_admin" and a["status"] == "active"]
        self.assertEqual(len(supers), 1)

    def test_15_store_level_atomic_marker(self):
        wins = []

        def attempt(i):
            try:
                admin_auth.mark_initialized({"id": f"{i:032x}", "email": f"a{i}@x.test"})
                wins.append(i)
            except admin_store.Conflict:
                pass
        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(wins), 1)


# ============================================================================ future admins ==
class FutureAdministratorTests(AdminAuthBase):
    def test_16_to_20_invite_register_own_devices_and_login(self):
        boss, boss_auth, boss_secret, _ = self.setup_super_admin()
        link = self.invite(boss)
        new = self.client()
        self.assertEqual(self.open_link(new, link), 200)
        ops_auth, ops_secret, ops_codes = self.enroll(new)             # their own passkey + their own TOTP
        self.assertNotEqual(ops_secret, boss_secret)
        ops = admin_auth.get_admin_by_email("ops@jobflex.test")
        boss_rec = admin_auth.get_admin_by_email("founder@jobflex.test")
        self.assertEqual(ops["status"], "active")
        ops_cred = admin_auth.list_credentials(ops["id"])[0]["_rk"]
        self.assertNotIn(ops_cred, [c["_rk"] for c in admin_auth.list_credentials(boss_rec["id"])])
        self.assertEqual(self.dashboard_status(new), 200)
        # Both factors on a fresh login
        c = self.client()
        c.get(self.base + "/login")
        opts = self.api(c, "/api/login/options").get_json()
        self.api(c, "/api/login/passkey", {"credential": ops_auth.get(opts["options"])})
        self.assertEqual(self.dashboard_status(c), 302)                # passkey alone is not enough
        self.assertEqual(self.api(c, "/api/login/totp", {"code": totp_now(ops_secret, 1)}).status_code, 200)
        self.assertEqual(self.dashboard_status(c), 200)

    def test_17_invitation_single_use_bound_and_time_limited(self):
        boss, *_ = self.setup_super_admin()
        link = self.invite(boss)
        first = self.client()
        self.assertEqual(self.open_link(first, link), 200)
        self.assertEqual(self.open_link(self.client(), link), 410)     # opened elsewhere -> refused
        self.enroll(first)
        self.assertEqual(self.open_link(self.client(), link), 410)     # used
        link2 = self.invite(boss, email="late@jobflex.test")
        st = admin_store.get_store()
        rec = st.list("Invites", "i")[0]
        rec["expires"] = int(time.time()) - 1
        st.replace("Invites", "i", rec["_rk"], rec, rec["_etag"])
        self.assertEqual(self.open_link(self.client(), link2), 410)    # expired

    def test_21_deactivate_and_revoke_devices(self):
        boss, boss_auth, *_ = self.setup_super_admin()
        new = self.client()
        self.open_link(new, self.invite(boss))
        ops_auth, ops_secret, _ = self.enroll(new)
        ops = admin_auth.get_admin_by_email("ops@jobflex.test")
        self.assertEqual(self.api(boss, f"/api/admins/{ops['id']}/status", {"active": False}).status_code, 200)
        self.assertEqual(self.dashboard_status(new), 302)              # their session ended immediately
        c = self.client()
        c.get(self.base + "/login")
        opts = self.api(c, "/api/login/options").get_json()
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": ops_auth.get(opts["options"])}).status_code, 403)
        self.api(boss, f"/api/admins/{ops['id']}/status", {"active": True})
        cred = admin_auth.list_credentials(ops["id"])[0]["_rk"]
        self.assertEqual(self.api(boss, f"/api/admins/{ops['id']}/passkeys/{cred}/revoke").status_code, 200)
        c = self.client()
        c.get(self.base + "/login")
        opts = self.api(c, "/api/login/options").get_json()
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": ops_auth.get(opts["options"])}).status_code, 401)

    def test_22_public_registration_stays_closed_after_invites(self):
        boss, *_ = self.setup_super_admin()
        self.open_link(self.client(), self.invite(boss))
        self.assertEqual(self.client().get(self.base + "/setup").status_code, 403)

    def test_roles_and_privilege_escalation(self):
        boss, *_ = self.setup_super_admin()
        new = self.client()
        self.open_link(new, self.invite(boss, permissions=["jobs.moderate"]))
        self.enroll(new)
        # Normal admin: no admin management, no deletions, no settings - enforced on the backend.
        self.assertEqual(new.get(self.base + "/admins").status_code, 403)
        self.assertEqual(self.api(new, "/api/admins/invite", {"name": "x", "email": "x@x.test"}).status_code, 403)
        h = {"X-CSRF-Token": self.csrf(new), "Origin": ORIGIN}
        with mock.patch("job_store.admin_delete_user", return_value=(True, "ok")) as deleted:
            self.assertEqual(new.post("/api/admin/users/seeker/1/delete", headers=h).status_code, 403)
            deleted.assert_not_called()
        self.assertEqual(new.post("/api/admin/settings/location-scope", json={"scope": "WORLD"}, headers=h).status_code, 403)
        with mock.patch("data.get_job", return_value={"id": 5, "status": "Review"}), mock.patch("job_store.update_job"):
            self.assertEqual(new.post("/api/admin/jobs/5/moderate", json={"action": "approve"}, headers=h).status_code, 200)
        # Managing admins can never be handed to a guest, not even by a main admin.
        for path in ("/api/admins/invite", f"/api/admins/{admin_auth.get_admin_by_email('ops@jobflex.test')['id']}/access"):
            r = self.api(boss, path, {"name": "S", "email": "s@x.test", "permissions": ["admins.manage"]})
            self.assertEqual(r.status_code, 403)
        founder = admin_auth.get_admin_by_email("founder@jobflex.test")
        # Nobody can remove / demote / deactivate the last Super Admin.
        self.assertEqual(self.api(boss, f"/api/admins/{founder['id']}/remove").status_code, 403)   # self

    def test_reset_enrollment_issues_new_invite_and_kills_old_factors(self):
        boss, *_ = self.setup_super_admin()
        new = self.client()
        self.open_link(new, self.invite(boss))
        old_auth, old_secret, _ = self.enroll(new)
        ops = admin_auth.get_admin_by_email("ops@jobflex.test")
        r = self.api(boss, f"/api/admins/{ops['id']}/reset")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.dashboard_status(new), 302)
        self.assertEqual(admin_auth.list_credentials(ops["id"]), [])
        fresh = self.client()
        self.assertEqual(self.open_link(fresh, r.get_json()["invite_url"]), 200)
        self.enroll(fresh)


# ===================================================================== timed links and access ==
class TimedAccessTests(AdminAuthBase):
    def setUp(self):
        super().setUp()
        self.boss, self.boss_auth, self.boss_secret, _ = self.setup_super_admin()

    def at(self, seconds):
        real = time.time
        return mock.patch.object(admin_auth, "now_ts", lambda: int(real()) + int(seconds))

    def test_link_time_choices(self):
        for choice, ok_after, dead_after in (("5m", 290, 301), ("1d", 86000, 86401)):
            with self.subTest(choice):
                link = self.invite(self.boss, email=f"a{choice}@x.test", link_time=choice)
                with self.at(dead_after):
                    self.assertEqual(self.open_link(self.client(), link), 410)
                with self.at(ok_after):
                    self.assertEqual(self.open_link(self.client(), link), 200)
        link = self.invite(self.boss, email="p@x.test", link_time="permanent")
        with self.at(400 * 86400):
            self.assertEqual(self.open_link(self.client(), link), 200)
            self.assertEqual(self.open_link(self.client(), link), 410)         # no time limit, but still one use

    def test_default_is_5_minutes_and_12_hours_and_unknown_times_are_refused(self):
        link = self.invite(self.boss)
        self.assertEqual(admin_auth.get_admin_by_email("ops@jobflex.test")["access"], "12h")
        with self.at(301):
            self.assertEqual(self.open_link(self.client(), link), 410)
        for bad in ({"link_time": "10y"}, {"access_time": "forever"}, {"access_time": 5}):
            r = self.api(self.boss, "/api/admins/invite", {"name": "x", "email": "bad@x.test", **bad})
            self.assertEqual(r.status_code, 400)
        self.assertIsNone(admin_auth.get_admin_by_email("bad@x.test"))

    def test_opened_link_gives_30_minutes_to_finish_2fa(self):
        c = self.client()
        self.open_link(c, self.invite(self.boss))
        self.assertEqual(self.dashboard_status(c), 302)                        # the link alone gives no access
        with self.at(10 * 60):
            self.assertEqual(c.get(self.base + "/enroll").status_code, 200)
        with self.at(31 * 60):
            self.assertEqual(c.get(self.base + "/enroll").status_code, 410)

    def test_guest_logged_out_after_12_or_24_hours_and_cannot_return(self):
        for mode, hours in (("12h", 12), ("24h", 24)):
            with self.subTest(mode):
                c, auth, secret, _ = self.guest(self.boss, email=f"g{mode}@x.test", access_time=mode)
                with self.at(hours * 3600 - 60):
                    self.assertEqual(self.dashboard_status(c), 200)            # no idle logout inside their time
                    self.assertEqual(self.passkey_status(auth), 200)
                with self.at(hours * 3600 + 5):
                    self.assertEqual(self.passkey_status(auth), 403)
                    self.assertEqual(self.dashboard_status(c), 302)

    def test_logging_in_again_does_not_extend_the_time(self):
        _, auth, secret, guest = self.guest(self.boss)
        until = guest["access_until"]
        self.time_passes("ops@jobflex.test")
        c = self.login(auth, secret)
        self.assertEqual(admin_auth.get_admin(guest["id"])["access_until"], until)
        with self.at(12 * 3600 + 5):
            self.assertEqual(self.dashboard_status(c), 302)

    def test_permanent_guest_ends_after_7_unused_days(self):
        c, auth, *_ = self.guest(self.boss, access_time="permanent")
        with self.at(6 * 86400):
            self.assertEqual(self.dashboard_status(c), 200)
        with self.at(14 * 86400):
            self.assertEqual(self.dashboard_status(c), 302)
            self.assertEqual(self.passkey_status(auth), 200)                   # can sign in again with both factors

    def test_missing_end_time_fails_closed(self):
        c, _, _, guest = self.guest(self.boss)
        admin_auth.update_admin(guest["id"], lambda a: a.update(access_until=None))
        self.assertEqual(self.dashboard_status(c), 302)

    def test_main_admin_expires_link_at_any_time(self):
        for opened in (False, True):
            with self.subTest(opened=opened):
                email = f"c{opened}@x.test".lower()
                link, c = self.invite(self.boss, email=email, link_time="permanent"), self.client()
                if opened:
                    self.assertEqual(self.open_link(c, link), 200)
                target = admin_auth.get_admin_by_email(email)
                self.assertEqual(self.api(self.boss, f"/api/admins/{target['id']}/cancel-link").status_code, 200)
                self.assertEqual(self.open_link(self.client(), link), 410)
                self.assertEqual(self.api(c, "/api/enroll/passkey/options").status_code, 410)

    def test_main_admin_logs_out_or_ends_access_now(self):
        c, auth, secret, guest = self.guest(self.boss)
        url = f"/api/admins/{guest['id']}"
        self.assertEqual(self.api(self.boss, url + "/sign-out").status_code, 200)
        self.assertEqual(self.dashboard_status(c), 302)
        self.time_passes("ops@jobflex.test")
        c = self.login(auth, secret)
        self.assertEqual(self.api(self.boss, url + "/status", {"active": False}).status_code, 200)
        self.assertEqual(self.dashboard_status(c), 302)
        self.assertEqual(self.passkey_status(auth), 403)

    def test_change_login_time(self):
        c, _, _, guest = self.guest(self.boss)
        url = f"/api/admins/{guest['id']}/access-time"
        self.assertEqual(self.api(self.boss, url, {"access_time": "99h"}).status_code, 400)
        self.assertEqual(self.api(self.boss, url, {"access_time": "24h"}).status_code, 200)
        with self.at(13 * 3600):
            self.assertEqual(self.dashboard_status(c), 200)
        with self.at(24 * 3600 + 5):
            self.assertEqual(self.dashboard_status(c), 302)

    def test_guest_cannot_use_any_admin_management(self):
        c, _, _, guest = self.guest(self.boss, permissions=[p for p in admin_auth.PERMISSIONS if p != "admins.manage"])
        admin_auth.update_admin(guest["id"], lambda a: a["permissions"].append("admins.manage"))   # even if it got stored
        self.assertEqual(c.get(self.base + "/admins").status_code, 403)
        for path in ("invite", f"{guest['id']}/access-time", f"{guest['id']}/access", f"{guest['id']}/status"):
            self.assertEqual(self.api(c, "/api/admins/" + path, {"access_time": "permanent"}).status_code, 403)

    def test_two_main_admins_at_most(self):
        r = self.api(self.boss, "/api/admins/invite", {"name": "B", "email": "b@x.test", "role": "super_admin",
                                                       "link_time": "permanent"})
        self.assertEqual(r.status_code, 400)
        second, _, _, rec = self.guest(self.boss, email="b@x.test", role="super_admin")
        self.assertEqual((rec["role"], rec["access"], rec["access_until"]), ("super_admin", None, None))
        self.assertEqual(second.get(self.base + "/admins").status_code, 200)
        for c in (self.boss, second):
            r = self.api(c, "/api/admins/invite", {"name": "C", "email": "c@x.test", "role": "super_admin"})
            self.assertEqual(r.status_code, 409)
        self.assertIsNone(admin_auth.get_admin_by_email("c@x.test"))
        *_, guest = self.guest(second)                                         # both can create guest links
        r = self.api(self.boss, f"/api/admins/{guest['id']}/access", {"role": "super_admin"})
        self.assertEqual(r.status_code, 409)                                   # a guest can never be promoted
        with self.at(31 * 60):
            self.assertEqual(self.dashboard_status(second), 302)               # main admins keep the short idle limit

    def test_creating_and_cancelling_links_needs_fresh_passkey(self):
        *_, guest = self.guest(self.boss)
        st, rec = self.session_rec(self.boss)
        rec["reauth_at"] = 0
        st.replace("Sessions", "s", rec["_rk"], rec, rec["_etag"])
        for path in ("invite", "x/cancel-link", f"{guest['id']}/sign-out", f"{guest['id']}/access-time"):
            self.assertTrue(self.api(self.boss, "/api/admins/" + path).get_json().get("reauth_required"), path)

    def test_token_stays_out_of_server_urls_and_pages_are_not_cached(self):
        link = self.invite(self.boss)
        path, token = link.split("#")
        self.assertTrue(path.endswith("/invite"))
        self.assertGreaterEqual(len(token), 43)
        dump = json.dumps(admin_store.get_store().list("Invites", "i"))
        self.assertNotIn(token, dump)
        r = self.boss.get(self.base + "/admins")
        self.assertEqual((r.headers["Cache-Control"], r.headers["Referrer-Policy"]), ("no-store", "same-origin"))
        self.assertNotIn(token, r.get_data(as_text=True))

    def test_guest_cookie_ends_with_the_access_time(self):
        c, *_ = self.guest(self.boss)
        cookie = c.get_cookie("jf_admin")
        self.assertTrue(0 < cookie.max_age <= 12 * 3600)
        self.assertTrue(cookie.http_only)
        self.assertIsNone(self.boss.get_cookie("jf_admin").max_age)

    def test_admins_page_shows_state_and_buttons(self):
        self.guest(self.boss)
        self.invite(self.boss, email="late@x.test")
        page = self.boss.get(self.base + "/admins").get_data(as_text=True)
        for text in ("Logged in", "Log out now", "End access now", "Link open", "Expire link now"):
            self.assertIn(text, page)
        with self.at(301):
            self.assertIn("Link expired", self.boss.get(self.base + "/admins").get_data(as_text=True))


# ============================================================================ login security ==
class LoginSecurityTests(AdminAuthBase):
    def setUp(self):
        super().setUp()
        _, self.auth, self.secret, self.codes = self.setup_super_admin()

    def start(self):
        c = self.client()
        c.get(self.base + "/login")
        return c, self.api(c, "/api/login/options").get_json()["options"]

    def test_23_correct_passkey_and_otp(self):
        self.assertEqual(self.dashboard_status(self.login(self.auth, self.secret)), 200)

    def test_24_incorrect_passkey(self):
        c, opts = self.start()
        forged = self.auth.get(opts, key=ec.generate_private_key(ec.SECP256R1()))
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": forged}).status_code, 401)
        c, opts = self.start()
        stranger = SoftAuthenticator()
        stranger.user_handle = self.auth.user_handle
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": stranger.get(opts)}).status_code, 401)
        c, opts = self.start()
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts, origin="https://evil.test")}).status_code, 401)
        c, opts = self.start()
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts, uv=False)}).status_code, 401)

    def test_25_26_incorrect_or_missing_otp(self):
        c, opts = self.start()
        self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts)})
        self.assertEqual(self.api(c, "/api/login/totp", {"code": "12345"}).status_code, 401)
        wrong = "000000" if totp_now(self.secret, 1) != "000000" else "111111"
        self.assertEqual(self.api(c, "/api/login/totp", {"code": wrong}).status_code, 401)
        self.assertEqual(self.dashboard_status(c), 302)
        self.assertEqual(c.post("/api/admin/jobs/1/delete").status_code, 404)

    def test_27_expired_challenge(self):
        c, opts = self.start()
        st = admin_store.get_store()
        for rec in st.list("Challenges", "c"):
            rec["expires"] = int(time.time()) - 1
            st.replace("Challenges", "c", rec["_rk"], rec, rec["_etag"])
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts)}).status_code, 400)

    def test_28_replayed_assertion_and_otp(self):
        c, opts = self.start()
        assertion = self.auth.get(opts)
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": assertion}).status_code, 200)
        # Same browser: its challenge was consumed -> the replay finds no challenge.
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": assertion}).status_code, 400)
        # Another browser with a fresh challenge: the replayed signature is over the OLD challenge -> rejected.
        c2 = self.client()
        c2.get(self.base + "/login")
        self.api(c2, "/api/login/options")
        self.assertEqual(self.api(c2, "/api/login/passkey", {"credential": assertion}).status_code, 401)
        self.assertEqual(self.dashboard_status(c2), 302)
        code = totp_now(self.secret, 1)
        self.assertEqual(self.api(c, "/api/login/totp", {"code": code}).status_code, 200)
        c3, opts = self.start()
        self.api(c3, "/api/login/passkey", {"credential": self.auth.get(opts)})
        self.assertEqual(self.api(c3, "/api/login/totp", {"code": code}).status_code, 401)    # OTP replay

    def test_29_lockout_after_repeated_failures(self):
        c, opts = self.start()
        self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts)})
        wrong = "000000" if totp_now(self.secret, 1) != "000000" else "111111"
        for _ in range(admin_auth.MAX_TOTP_ATTEMPTS):
            self.api(c, "/api/login/totp", {"code": wrong})
        self.assertTrue(admin_auth.admin_locked(admin_auth.get_admin_by_email("founder@jobflex.test")))
        c, opts = self.start()
        self.assertEqual(self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts)}).status_code, 429)
        events = [e["action"] for e in admin_auth.list_audit()]
        self.assertIn("account-locked", events)

    def test_30_unauthorised_users_cannot_reach_admin_apis(self):
        c = self.client()
        h = {"X-CSRF-Token": self.csrf(c), "Origin": ORIGIN}
        for path in ("/api/admin/jobs/1/delete", "/api/admin/users/seeker/1/delete", "/api/admin/settings/location-scope"):
            self.assertEqual(c.post(path, json={}, headers=h).status_code, 404)
        for path in ("/api/admins/invite", "/api/security/recovery-codes", "/api/reauth/options"):
            self.assertEqual(self.api(c, path).status_code, 404)
        for path in ("/admins", "/security", "/audit", ""):
            self.assertEqual(c.get(self.base + path).status_code, 302)
        with c.session_transaction() as s:                               # forging the old flags gets nothing
            s["is_admin"], s["admin_email"], s["demo_role"] = True, "founder@jobflex.test", "admin"
        self.assertEqual(self.dashboard_status(c), 302)
        c.set_cookie("jf_admin", "forged-session-id")
        self.assertEqual(self.dashboard_status(c), 302)

    def test_31_session_idle_and_absolute_expiry_and_logout(self):
        c = self.login(self.auth, self.secret)
        st, rec = self.session_rec(c)
        rec["seen"] = int(time.time()) - admin_auth.IDLE_TIMEOUT - 5
        st.replace("Sessions", "s", rec["_rk"], rec, rec["_etag"])
        self.assertEqual(self.dashboard_status(c), 302)                 # idle timeout
        self.time_passes()
        c = self.login(self.auth, self.secret)
        st, rec = self.session_rec(c)
        rec["abs_exp"] = int(time.time()) - 1
        st.replace("Sessions", "s", rec["_rk"], rec, rec["_etag"])
        self.assertEqual(self.dashboard_status(c), 302)                 # absolute lifetime
        self.time_passes()
        c = self.login(self.auth, self.secret)
        cookie = c.get_cookie("jf_admin").value
        c.post(self.base + "/logout", data={"csrf_token": self.csrf(c)})
        thief = self.client()
        thief.set_cookie("jf_admin", cookie)                            # stolen cookie after logout
        self.assertEqual(self.dashboard_status(thief), 302)

    def test_32_recovery_codes_single_use(self):
        c, opts = self.start()
        self.api(c, "/api/login/passkey", {"credential": self.auth.get(opts)})
        r = self.api(c, "/api/login/recovery", {"code": self.codes[0]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.dashboard_status(c), 302)                 # must re-enroll TOTP first
        page = c.get(self.base + "/enroll").get_data(as_text=True)
        new_secret = re.search(r'select-all">([A-Z2-7 ]+)<', page).group(1).replace(" ", "")
        self.assertEqual(self.api(c, "/api/enroll/totp/verify", {"code": totp_now(new_secret)}).status_code, 200)
        self.assertEqual(self.dashboard_status(c), 200)
        c2, opts = self.start()
        self.api(c2, "/api/login/passkey", {"credential": self.auth.get(opts)})
        self.assertEqual(self.api(c2, "/api/login/recovery", {"code": self.codes[0]}).status_code, 401)
        # Lost-passkey path: email + TOTP + a different recovery code -> new passkey, old ones revoked.
        c3 = self.client()
        c3.get(self.base + "/recover")
        r = self.api(c3, "/api/recover/lost-passkey", {"email": "founder@jobflex.test", "totp": totp_now(new_secret, 1),
                                                       "recovery_code": self.codes[1]})
        self.assertEqual(r.status_code, 200, r.get_json())
        replacement = SoftAuthenticator()
        opts = self.api(c3, "/api/enroll/passkey/options").get_json()
        self.assertEqual(self.api(c3, "/api/enroll/passkey/verify", {"credential": replacement.create(opts["options"]),
                                                                     "revoke_others": True}).status_code, 200)
        self.assertEqual(self.dashboard_status(c3), 200)
        c4, opts = self.start()
        self.assertEqual(self.api(c4, "/api/login/passkey", {"credential": self.auth.get(opts)}).status_code, 401)

    def test_33_sensitive_actions_require_fresh_passkey(self):
        c = self.login(self.auth, self.secret)
        st, rec = self.session_rec(c)
        rec["reauth_at"] = int(time.time()) - admin_auth.REAUTH_WINDOW - 5
        st.replace("Sessions", "s", rec["_rk"], rec, rec["_etag"])
        h = {"X-CSRF-Token": self.csrf(c), "Origin": ORIGIN}
        with mock.patch("job_store.admin_delete_user", return_value=(True, "ok")) as deleted, \
                mock.patch("job_store.log_deletion"):
            r = c.post("/api/admin/users/seeker/9/delete", headers=h)
            self.assertEqual((r.status_code, r.get_json().get("reauth_required")), (401, True))
            deleted.assert_not_called()
            self.assertEqual(self.api(c, "/api/admins/invite", {"name": "a", "email": "a@b.test"}).status_code, 401)
            self.reauth(c, self.auth)
            self.assertEqual(c.post("/api/admin/users/seeker/9/delete", headers=h).status_code, 200)
            deleted.assert_called_once()
        actions = [e["action"] for e in admin_auth.list_audit()]
        self.assertIn("api:api_admin_delete_user", actions)
        self.assertIn("reauthenticated", actions)

    def test_devices_add_and_revoke_own_passkey(self):
        c = self.login(self.auth, self.secret)
        phone = SoftAuthenticator()
        opts = self.api(c, "/api/security/passkeys/options").get_json()
        self.assertEqual(self.api(c, "/api/security/passkeys/verify", {"credential": phone.create(opts["options"]),
                                                                       "name": "Phone"}).status_code, 200)
        admin = admin_auth.get_admin_by_email("founder@jobflex.test")
        self.assertEqual(len(admin_auth.list_credentials(admin["id"])), 2)
        self.time_passes()
        self.assertEqual(self.dashboard_status(self.login(phone, self.secret)), 200)   # second device works
        laptop_id = b64(self.auth.cred_id)
        self.assertEqual(self.api(c, f"/api/security/passkeys/{laptop_id}/revoke").status_code, 200)
        phone_id = b64(phone.cred_id)
        self.assertEqual(self.api(c, f"/api/security/passkeys/{phone_id}/revoke").status_code, 409)   # last one kept


# ===================================================================== secrets and Supabase ==
class SecretAndDatabaseIsolationTests(AdminAuthBase):
    def test_secrets_never_stored_or_logged_in_plaintext(self):
        with self.assertLogs("jobflex.admin", level="INFO") as logs:
            c, auth, secret, codes = self.setup_super_admin()
            self.login(auth, secret)
        log_text = "\n".join(logs.output)
        st = admin_store.get_store()
        dump = json.dumps([st.list(t, p) for t, p in (("Admins", "admin"), ("Audit", time.strftime("%Y%m", time.gmtime())),
                                                       ("Sessions", "s"), ("Challenges", "c"))])
        for needle in [secret] + codes + [c.replace("-", "") for c in codes]:
            self.assertNotIn(needle, dump)
            self.assertNotIn(needle, log_text)
        admin = admin_auth.get_admin_by_email("founder@jobflex.test")
        self.assertTrue(admin["totp_enc"].startswith("akv1:"))
        self.assertEqual(admin_crypto.decrypt(admin["totp_enc"]), secret)
        self.assertNotIn(secret, c.get(self.base + "/security").get_data(as_text=True))

    def test_34_to_36_supabase_is_never_touched_by_admin_auth(self):
        import db
        calls = []
        with mock.patch.object(db, "get_db", side_effect=lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(RuntimeError("no"))):
            c, auth, secret, _ = self.setup_super_admin()
            self.login(auth, secret)
            c.get(self.base + "/security")
            c.get(self.base + "/admins")
            self.invite(c)
        # The app's data client (db.get_db) is never used by the admin auth system.
        self.assertEqual(calls, [])
        # The Supabase back end only ever touches its own table - never seekers / employers / jobs / ...
        if self.backend == "supabase":
            self.assertEqual(self.fake_db.tables_used, {"admin_auth_entities"})
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("admin_auth.py", "admin_crypto.py", "admin_routes.py"):
            src = open(os.path.join(here, name), encoding="utf-8").read()
            for forbidden in ("get_db", "import db", "supabase", "create_client", ".rpc(", "execute()", ".table("):
                self.assertNotIn(forbidden, src.replace("Supabase", ""), f"{forbidden} in {name}")
        store_src = open(os.path.join(here, "admin_store.py"), encoding="utf-8").read()
        self.assertNotIn("get_db", store_src)
        self.assertNotIn("import db", store_src)
        self.assertNotIn(".rpc(", store_src)
        self.assertEqual(re.findall(r"\.table\(([^)]*)\)", store_src), ["SUPABASE_TABLE"])
        migration = open(os.path.join(here, "supabase", "migration_006_admin_auth.sql"), encoding="utf-8").read()
        statements = [m.group(0) for m in re.finditer(
            r"^\s*(?:create|alter|drop|insert|update|delete|truncate|grant|revoke)\b[^;]*", migration, flags=re.I | re.M)]
        self.assertGreaterEqual(len(statements), 5)
        for stmt in statements:
            self.assertRegex(stmt.lower(), r"admin_auth_", f"migration statement touches another object: {stmt[:80]}")


class SupabaseBackendTests(AdminAuthBase):
    backend = "supabase"

    def test_backend_is_supabase_and_lock_is_permanent(self):
        st = admin_store.get_store()
        self.assertEqual(st.kind, "supabase")
        self.setup_super_admin()
        init = st.get("System", "system", "init")
        self.assertIsNotNone(init)
        with self.assertRaises(admin_store.Conflict):
            st.insert("System", "system", "init", {"x": 1})
        with self.assertRaises(admin_store.StoreError):               # database trigger: undeletable
            st.delete("System", "system", "init")
        self.assertTrue(admin_auth.is_initialized())

    def test_compare_and_swap_is_single_use(self):
        st = admin_store.get_store()
        etag = st.insert("Challenges", "c", "x", {"n": 1})
        st.replace("Challenges", "c", "x", {"n": 2}, etag)
        with self.assertRaises(admin_store.Conflict):
            st.replace("Challenges", "c", "x", {"n": 3}, etag)          # stale etag
        with self.assertRaises(admin_store.Conflict):
            st.delete("Challenges", "c", "x", etag=etag)
        self.assertEqual(st.get("Challenges", "c", "x")["n"], 2)
        with self.assertRaises(admin_store.NotFound):
            st.replace("Challenges", "c", "missing", {}, "abc")

    def test_missing_table_fails_closed(self):
        self.fake_db.missing_table = True
        r = self.client().get(self.base + "/setup")
        self.assertEqual(r.status_code, 503)
        self.assertNotIn("unit-test-service-role", r.get_data(as_text=True))

    def test_production_default_is_supabase_and_local_is_refused(self):
        with mock.patch.dict(os.environ, {"ADMIN_STORE_BACKEND": "", "WEBSITE_SITE_NAME": "jobflex-prod"}):
            admin_store.reset_cache()
            self.assertEqual(admin_store.backend_name(), "supabase")
            self.assertEqual(admin_store.get_store().kind, "supabase")
        with mock.patch.dict(os.environ, {"ADMIN_STORE_BACKEND": "", "ADMIN_SUPABASE_URL": "", "SUPABASE_URL": "",
                                          "WEBSITE_SITE_NAME": "jobflex-prod"}):
            admin_store.reset_cache()
            with self.assertRaises(admin_store.StoreUnavailable):
                admin_store.get_store()


@unittest.skipUnless(os.environ.get("JF_TEST_ADMIN_BACKEND") == "azure", "Azurite not requested")
class AzureBackendSmokeTest(AdminAuthBase):
    backend = "azure"

    def test_backend_is_azure(self):
        self.assertEqual(admin_store.get_store().kind, "azure")


if __name__ == "__main__":
    unittest.main()
