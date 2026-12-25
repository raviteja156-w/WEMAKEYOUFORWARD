"""JOBFLEX admin authentication: passkeys (WebAuthn/FIDO2) + mandatory TOTP, roles, invitations, audit.

Nothing here reads or writes Supabase. All admin data lives in the separate admin store (admin_store.py:
Supabase table admin_auth_entities in production) and TOTP secrets are encrypted with a separate key (admin_crypto.py).

Factors
  1. Passkey - a discoverable WebAuthn credential created on the admin's own device. The device unlocks it locally
     with fingerprint, face or device PIN (user verification REQUIRED). The server only ever receives and verifies
     public-key signatures; no biometric data is captured, transmitted or stored.
  2. TOTP (RFC 6238, 6 digits, 30 s) from Google / Microsoft Authenticator or any compatible app. Each code works
     once (the last accepted time-step is stored with an ETag compare-and-swap, so replay fails on every instance).
  Both are required for every new admin session. There is no password login.

One-time initial registration
  /<ADMIN_URL_PATH>/setup works only while the store has no "System/init" marker and no active Super Admin, and only
  with ADMIN_SETUP_TOKEN. The marker is written with an atomic insert-if-not-exists when the first Super Admin
  finishes, so only one simultaneous attempt can win. After that every setup URL / API answers 403, regardless of
  browser, cache, restart or redeploy (the marker lives in the database, not in the app).

Secret URL (unchanged from before)
  ADMIN_URL_PATH, e.g. ops-7f3c9a1e5b2d4c6f8a0e1b3d5f7a9c2e. If unset it is derived from SECRET_KEY.
  Non-admins get 404 from admin pages and APIs. ADMIN_ALLOWED_IPS optionally restricts the whole admin area.
"""
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import struct
import threading
import time
import uuid
from collections import defaultdict, deque
from urllib.parse import quote, urlparse

from flask import abort, g, request, session

import admin_crypto
import admin_store
import auth_common
from admin_store import Conflict, NotFound, StoreError, StoreUnavailable

log = logging.getLogger("jobflex.admin")

# ---------------------------------------------------------------------------------------------- policy --
IDLE_TIMEOUT = 30 * 60
ABSOLUTE_TIMEOUT = 8 * 60 * 60
PENDING_TIMEOUT = 5 * 60            # passkey step -> TOTP step
CHALLENGE_TTL = 3 * 60              # WebAuthn challenge lifetime
REAUTH_WINDOW = 5 * 60              # sensitive actions need a passkey check within this window
ENROLL_TTL = 30 * 60
MAX_TOTP_ATTEMPTS = 5               # per pending login
MAX_ADMIN_FAILURES = 5              # per admin account, persisted -> lockout on every instance
ADMIN_LOCKOUT = 15 * 60
FAIL_WINDOW = 15 * 60
IP_MAX_FAILURES = 10
IP_RATE_PER_MINUTE = 30
TOTP_STEP = 30
TOTP_DIGITS = 6
RECOVERY_CODE_COUNT = 10


# Two main admins at most. Everyone else is a guest: they enter through a link made by a main admin, for a chosen time.
MAX_SUPER_ADMINS = 2
LINK_TIMES = {"5m": ("5 minutes", 5 * 60), "1d": ("1 day", 24 * 3600), "permanent": ("no time limit", None)}
ACCESS_TIMES = {"12h": ("12 hours", 12 * 3600), "24h": ("24 hours", 24 * 3600),
                "permanent": ("until a main admin ends it", None)}
PERMANENT_IDLE = 7 * 24 * 3600      # "permanent" sign-in ends after 7 days without any use

ROLES = {"super_admin": "Main admin", "admin": "Guest admin"}
PERMISSIONS = {
    "dashboard.view": "View the admin dashboard",
    "jobs.moderate": "Approve, reject, suspend jobs and resolve reports",
    "jobs.delete": "Delete job postings",
    "jobs.edit": "Add and edit job postings",
    "applications.manage": "Add, move and delete job applications",
    "users.manage": "View and delete job-seeker / employer accounts and resumes, change a job seeker's plan",
    "payments.view": "View payments, plans and revenue",
    "prices.manage": "Create, change and delete prices",
    "content.manage": "Change the texts on the website",
    "reviews.manage": "Publish, hide and delete company reviews",
    "settings.manage": "Change platform settings",
    "audit.view": "View the admin audit log",
    "admins.manage": "Create access links and manage administrators (main admins only)",
}
DEFAULT_ADMIN_PERMISSIONS = ["dashboard.view"]
MAIN_ADMIN_ONLY = {"admins.manage"}  # never granted to a guest: a timed guest could otherwise extend their own access


class AdminError(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.message, self.status, self.extra = message, status, extra


# ---------------------------------------------------------------------------- legacy TOTP helpers --
# Kept for backward compatibility (RFC 6238 vector tests). New code uses totp_match() + the persistent counter.
_used_codes = {}


def new_totp_secret():
    import pyotp
    return pyotp.random_base32(32)                     # 160-bit secret from the OS CSPRNG


def _b32(secret):
    s = (secret or "").replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp_at(secret, counter):
    digest = hmac.new(_b32(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def verify_totp(secret, code, email="", now=None, window=1):
    counter = totp_match(secret, code, now, window)
    if counter is None or _used_codes.get(email, -1) >= counter:
        return False
    _used_codes[email] = counter
    return True


def totp_match(secret, code, now=None, window=1):
    """The matching time-step for `code` (now +- window steps), or None. Uses pyotp (RFC 6238)."""
    import pyotp
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS or not secret:
        return None
    try:
        otp = pyotp.TOTP(secret, digits=TOTP_DIGITS, interval=TOTP_STEP)
        counter = int((now if now is not None else time.time()) // TOTP_STEP)
        for delta in range(-window, window + 1):
            if hmac.compare_digest(otp.generate_otp(counter + delta), code):
                return counter + delta
    except Exception:
        return None
    return None


def otpauth_uri(email, secret, issuer="JOBFLEX Admin"):
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


def totp_qr_svg(uri):
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------------------------------- config --
def url_path():
    """The secret admin URL prefix, without slashes."""
    configured_path = (os.environ.get("ADMIN_URL_PATH") or "").strip().strip("/")
    if configured_path:
        if len(configured_path) < 16 or not all(c.isalnum() or c in "-_" for c in configured_path):
            raise RuntimeError("ADMIN_URL_PATH must be at least 16 characters of letters, digits, '-' or '_'.")
        return configured_path
    key = (os.environ.get("SECRET_KEY") or "").encode() or _PROCESS_KEY
    return "ops-" + hmac.new(key, b"jobflex-admin-url-v1", hashlib.sha256).hexdigest()[:32]


_PROCESS_KEY = secrets.token_bytes(32)


def ip_allowed():
    allowed = [ip.strip() for ip in (os.environ.get("ADMIN_ALLOWED_IPS") or "").split(",") if ip.strip()]
    return not allowed or (request.remote_addr or "") in allowed


def is_production():
    return admin_store.is_production()


def rp_name():
    return (os.environ.get("ADMIN_WEBAUTHN_RP_NAME") or "JOBFLEX Admin").strip()[:64]


def rp_id():
    configured = (os.environ.get("ADMIN_WEBAUTHN_RP_ID") or "").strip().lower()
    if configured:
        return configured
    if is_production():
        raise AdminError("ADMIN_WEBAUTHN_RP_ID is not configured.", 503)
    return (urlparse(request.host_url).hostname or "localhost").lower()


def expected_origins():
    configured = [o.strip().rstrip("/") for o in (os.environ.get("ADMIN_WEBAUTHN_ORIGINS") or "").split(",") if o.strip()]
    if configured:
        return configured
    if is_production():
        raise AdminError("ADMIN_WEBAUTHN_ORIGINS is not configured.", 503)
    return [request.host_url.rstrip("/")]


def config_problems():
    """Human-readable list of configuration problems (empty = ready). Never includes secret values."""
    problems = []
    try:
        admin_store.get_store().ping()
    except StoreError as exc:
        problems.append(f"Admin store: {exc}")
    except Exception as exc:  # pragma: no cover
        problems.append(f"Admin store: {type(exc).__name__}")
    try:
        admin_crypto.check_config()
    except admin_crypto.KeyConfigError as exc:
        problems.append(f"Encryption key: {exc}")
    if is_production():
        rid = (os.environ.get("ADMIN_WEBAUTHN_RP_ID") or "").strip().lower()
        origins = [o.strip() for o in (os.environ.get("ADMIN_WEBAUTHN_ORIGINS") or "").split(",") if o.strip()]
        if not rid or not origins:
            problems.append("ADMIN_WEBAUTHN_RP_ID and ADMIN_WEBAUTHN_ORIGINS must be set in production.")
        for o in origins:
            host = (urlparse(o).hostname or "").lower()
            if urlparse(o).scheme != "https":
                problems.append(f"WebAuthn origin {o} must use https in production.")
            if rid and not (host == rid or host.endswith("." + rid)):
                problems.append(f"WebAuthn origin {o} does not belong to RP ID {rid}.")
        if not os.environ.get("ADMIN_URL_PATH"):
            problems.append("Set ADMIN_URL_PATH explicitly in production.")
    return problems


def setup_token_configured():
    return len((os.environ.get("ADMIN_SETUP_TOKEN") or "").strip()) >= 32


def check_setup_token(given):
    expected = (os.environ.get("ADMIN_SETUP_TOKEN") or "").strip()
    if len(expected) < 32:
        return False
    return hmac.compare_digest(hashlib.sha256((given or "").strip().encode()).digest(),
                               hashlib.sha256(expected.encode()).digest())


def store():
    return admin_store.get_store()


def now_ts():
    return int(time.time())


# ------------------------------------------------------------------------------- initialization --
def is_initialized():
    """True once the first Super Admin exists. Raises StoreUnavailable when unknown -> callers FAIL CLOSED."""
    st = store()
    if st.get("System", "system", "init"):
        return True
    return any(a.get("role") == "super_admin" and a.get("status") == "active" for a in st.list("Admins", "admin"))


def init_record():
    return store().get("System", "system", "init")


def mark_initialized(admin):
    """Atomic: exactly one caller can ever create the marker. Raises Conflict for everyone else."""
    store().insert("System", "system", "init", {"initialized_at": now_ts(), "super_admin_id": admin["id"],
                                                "email_hash": admin_crypto.token_id(admin["email"])})


# ----------------------------------------------------------------------------------------- admins --
def _email_key(email):
    return hashlib.sha256((email or "").strip().lower().encode()).hexdigest()


def normalise_email(email):
    email = (email or "").strip().lower()[:254]
    if "@" not in email or email.startswith("@") or email.endswith("@") or " " in email:
        raise AdminError("Enter a valid email address.")
    return email


def get_admin(admin_id):
    if not admin_id or not all(c in "0123456789abcdef" for c in str(admin_id)):
        return None
    return store().get("Admins", "admin", str(admin_id))


def get_admin_by_email(email):
    idx = store().get("Emails", "email", _email_key(email))
    return get_admin(idx.get("admin_id")) if idx else None


def list_admins():
    return sorted(store().list("Admins", "admin"), key=lambda a: a.get("created_at", 0))


def save_admin(admin):
    """Compare-and-swap on the ETag. Raises Conflict if someone else changed the record first."""
    admin["_etag"] = store().replace("Admins", "admin", admin["id"], admin, admin.get("_etag"))
    return admin


def update_admin(admin_id, mutate, attempts=4):
    """Read-modify-write with retry on ETag conflict. `mutate(admin)` may raise AdminError to abort."""
    for _ in range(attempts):
        admin = get_admin(admin_id)
        if not admin:
            raise AdminError("Administrator not found.", 404)
        result = mutate(admin)
        try:
            save_admin(admin)
            return admin if result is None else result
        except Conflict:
            continue
    raise AdminError("The record changed at the same time. Please try again.", 409)


def create_admin(email, name, role, permissions, status, created_by, access=None):
    email = normalise_email(email)
    name = " ".join((name or "").split())[:80]
    if not name:
        raise AdminError("Enter the administrator's name.")
    if role not in ROLES:
        raise AdminError("Unknown role.")
    perms = sorted(PERMISSIONS) if role == "super_admin" else clean_permissions(permissions)
    admin_id = uuid.uuid4().hex
    st = store()
    try:
        st.insert("Emails", "email", _email_key(email), {"admin_id": admin_id})
    except Conflict:
        raise AdminError("An administrator with that email already exists.", 409)
    admin = {"id": admin_id, "email": email, "name": name, "role": role, "permissions": perms, "status": status,
             "created_at": now_ts(), "created_by": created_by, "epoch": 0, "totp_enc": None,
             "totp_pending_enc": None, "totp_last_counter": -1, "recovery": [], "fail_times": [],
             "locked_until": 0, "last_login_at": None, "activated_at": None, "invite_id": None,
             "access": None if role == "super_admin" else (access or "12h"), "access_until": None}
    try:
        admin["_etag"] = st.insert("Admins", "admin", admin_id, admin)
    except StoreError:
        st.delete("Emails", "email", _email_key(email))
        raise
    return admin


def delete_admin_completely(admin):
    st = store()
    for cred in list_credentials(admin["id"]):
        st.delete("Credentials", admin["id"], cred["_rk"])
    if admin.get("invite_id"):
        st.delete("Invites", "i", admin["invite_id"])
    st.delete("Emails", "email", _email_key(admin["email"]))
    st.delete("Admins", "admin", admin["id"])


def clean_permissions(perms):
    return sorted(({p for p in (perms or []) if p in PERMISSIONS} - MAIN_ADMIN_ONLY) | set(DEFAULT_ADMIN_PERMISSIONS))


def effective_permissions(admin):
    if not admin:
        return set()
    if admin.get("role") == "super_admin":
        return set(PERMISSIONS)
    return (set(admin.get("permissions") or []) & set(PERMISSIONS)) - MAIN_ADMIN_ONLY


def access_mode(admin):
    """None for a main admin, otherwise '12h' / '24h' / 'permanent'."""
    if admin.get("role") == "super_admin":
        return None
    mode = admin.get("access")
    return mode if mode in ACCESS_TIMES else "permanent"


def start_access(admin, mode=None):
    """Start (or restart) a guest's access clock now."""
    mode = mode or access_mode(admin)
    admin["access"] = mode
    seconds = ACCESS_TIMES[mode][1] if mode else None
    admin["access_until"] = now_ts() + seconds if seconds else None


def access_ended(admin):
    """True when a guest's time is over: every session stops and signing in again is refused."""
    mode = access_mode(admin)
    if mode is None or ACCESS_TIMES[mode][1] is None:
        return False
    return now_ts() >= int(admin.get("access_until") or 0)       # no end time recorded -> closed


def session_live(rec, admin):
    """The one rule that decides whether a stored session still counts."""
    if not admin or admin.get("status") != "active" or int(admin.get("epoch") or 0) != rec.get("epoch"):
        return False
    if access_ended(admin):
        return False
    now, idle = now_ts(), now_ts() - int(rec.get("seen") or 0)
    mode = access_mode(admin)
    if mode is None:                                              # main admin: short, strict sessions
        return now < int(rec.get("abs_exp") or 0) and idle <= IDLE_TIMEOUT
    return ACCESS_TIMES[mode][1] is not None or idle <= PERMANENT_IDLE


def main_admins():
    return [a for a in list_admins() if a.get("role") == "super_admin" and a.get("status") != "setup_pending"]


def check_main_admin_slot():
    if len(main_admins()) >= MAX_SUPER_ADMINS:
        raise AdminError(f"There can only be {MAX_SUPER_ADMINS} main admins. Remove one first.", 409)


def session_counts(admins):
    """{admin_id: number of live sessions}. Also clears out sessions that are over."""
    by_id, counts = {a["id"]: a for a in admins}, {}
    for rec in store().list("Sessions", "s"):
        if session_live(rec, by_id.get(rec.get("admin_id"))):
            counts[rec["admin_id"]] = counts.get(rec["admin_id"], 0) + 1
        elif rec.get("admin_id") in by_id:
            store().delete("Sessions", "s", rec["_rk"])
    return counts


def active_super_admins(exclude=None):
    return [a for a in list_admins() if a.get("role") == "super_admin" and a.get("status") == "active"
            and a["id"] != exclude]


def public_admin(admin, with_credentials=False):
    """Safe view for templates/JSON - never includes secrets, hashes or ETags."""
    out = {k: admin.get(k) for k in ("id", "email", "name", "role", "status", "created_at", "last_login_at",
                                     "activated_at", "created_by")}
    out["permissions"] = sorted(effective_permissions(admin))
    out["role_label"] = ROLES.get(admin.get("role"), admin.get("role"))
    out["locked"] = int(admin.get("locked_until") or 0) > now_ts()
    out["recovery_left"] = sum(1 for r in admin.get("recovery") or [] if not r.get("used_at"))
    mode = access_mode(admin)
    out["access"], out["access_label"] = mode, ACCESS_TIMES[mode][0] if mode else ""
    out["access_until"] = admin.get("access_until")
    out["access_ended"] = admin.get("status") == "active" and access_ended(admin)
    if with_credentials:
        out["credentials"] = [public_credential(c) for c in list_credentials(admin["id"])]
    return out


# ----------------------------------------------------------------------------------- credentials --
def list_credentials(admin_id):
    return store().list("Credentials", admin_id)


def get_credential(admin_id, cred_id):
    if not cred_id or len(cred_id) > 1024 or any(c in cred_id for c in "/\\#?"):
        return None
    return store().get("Credentials", admin_id, cred_id)


def public_credential(c):
    return {"id": c["_rk"], "name": c.get("name") or "Passkey", "created_at": c.get("created_at"),
            "last_used_at": c.get("last_used_at"), "synced": bool(c.get("backed_up")),
            "device_type": c.get("device_type") or "", "transports": c.get("transports") or []}


def revoke_credential(admin_id, cred_id):
    return store().delete("Credentials", admin_id, cred_id)


# ------------------------------------------------------------------------------------ challenges --
def new_challenge(purpose, ttl=CHALLENGE_TTL, **data):
    """Server-side, single-use. Returns the opaque handle the browser session keeps."""
    handle = admin_crypto.token()
    store().insert("Challenges", "c", admin_crypto.token_id(handle),
                   {"purpose": purpose, "expires": now_ts() + ttl, **data})
    return handle


def peek_challenge(handle, purpose):
    if not handle:
        return None
    rec = store().get("Challenges", "c", admin_crypto.token_id(handle))
    if not rec or rec.get("purpose") != purpose:
        return None
    if int(rec.get("expires") or 0) < now_ts():
        store().delete("Challenges", "c", rec["_rk"])
        return None
    return rec


def consume_challenge(handle, purpose):
    """Atomically take a challenge. Returns None if missing, expired, wrong purpose or already used (replay)."""
    rec = peek_challenge(handle, purpose)
    if not rec:
        return None
    try:
        store().delete("Challenges", "c", rec["_rk"], etag=rec["_etag"])
    except Conflict:
        return None
    return rec


def update_challenge(rec):
    rec["_etag"] = store().replace("Challenges", "c", rec["_rk"], rec, rec["_etag"])
    return rec


def drop_challenge(handle):
    if handle:
        try:
            store().delete("Challenges", "c", admin_crypto.token_id(handle))
        except StoreError:
            pass


# -------------------------------------------------------------------------------------- WebAuthn --
def _wa():
    import webauthn
    from webauthn.helpers import structs
    return webauthn, structs


def registration_options(admin, purpose):
    """Returns (options_json, challenge_handle). Discoverable credential, user verification REQUIRED."""
    webauthn, s = _wa()
    exclude = [s.PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(c["_rk"]))
               for c in list_credentials(admin["id"])]
    opts = webauthn.generate_registration_options(
        rp_id=rp_id(), rp_name=rp_name(), user_id=admin["id"].encode(), user_name=admin["email"],
        user_display_name=admin.get("name") or admin["email"], timeout=120000,
        attestation=s.AttestationConveyancePreference.NONE,
        authenticator_selection=s.AuthenticatorSelectionCriteria(
            resident_key=s.ResidentKeyRequirement.REQUIRED, user_verification=s.UserVerificationRequirement.REQUIRED),
        exclude_credentials=exclude)
    handle = new_challenge(purpose, admin_id=admin["id"], challenge=webauthn.helpers.bytes_to_base64url(opts.challenge))
    return webauthn.options_to_json(opts), handle


def _credential_payload(credential):
    if isinstance(credential, str):
        if len(credential) > 20000:
            raise AdminError("Credential too large.")
        try:
            credential = json.loads(credential)
        except ValueError:
            raise AdminError("Malformed credential.")
    if not isinstance(credential, dict) or len(json.dumps(credential)) > 20000:
        raise AdminError("Malformed credential.")
    return credential


def verify_registration(admin, credential, handle, purpose, name=""):
    webauthn, _ = _wa()
    credential = _credential_payload(credential)
    ch = consume_challenge(handle, purpose)
    if not ch or ch.get("admin_id") != admin["id"]:
        raise AdminError("This passkey request expired or was already used. Please try again.", 400)
    try:
        v = webauthn.verify_registration_response(
            credential=credential, expected_challenge=webauthn.base64url_to_bytes(ch["challenge"]),
            expected_rp_id=rp_id(), expected_origin=expected_origins(), require_user_verification=True)
    except Exception as exc:
        log.warning("ADMIN passkey registration rejected: %s", type(exc).__name__)
        raise AdminError("The passkey could not be verified. Make sure you use your own device and try again.", 400)
    cred_id = webauthn.helpers.bytes_to_base64url(v.credential_id)
    transports = [t for t in ((credential.get("response") or {}).get("transports") or [])
                  if t in ("usb", "nfc", "ble", "internal", "hybrid", "smart-card", "cable")][:6]
    record = {"public_key": webauthn.helpers.bytes_to_base64url(v.credential_public_key), "sign_count": v.sign_count,
              "aaguid": str(v.aaguid or ""), "device_type": getattr(v.credential_device_type, "value", ""),
              "backed_up": bool(v.credential_backed_up), "transports": transports, "created_at": now_ts(),
              "last_used_at": None, "name": " ".join((name or "").split())[:60] or _default_device_name()}
    try:
        store().insert("Credentials", admin["id"], cred_id, record)
    except Conflict:
        raise AdminError("This passkey is already registered.", 409)
    return cred_id


def _default_device_name():
    ua = (request.headers.get("User-Agent") or "")
    for key, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android device"), ("Macintosh", "Mac"),
                       ("Windows", "Windows device"), ("CrOS", "Chromebook"), ("Linux", "Linux device")):
        if key in ua:
            return label + " passkey"
    return "Passkey"


def authentication_options(purpose, admin=None):
    """admin=None -> discoverable login (the passkey itself identifies the admin, so no email enumeration)."""
    webauthn, s = _wa()
    allow = None
    if admin:
        allow = [s.PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(c["_rk"]))
                 for c in list_credentials(admin["id"])]
        if not allow:
            raise AdminError("No passkey is registered for this account.", 400)
    opts = webauthn.generate_authentication_options(rp_id=rp_id(), timeout=120000, allow_credentials=allow,
                                                    user_verification=s.UserVerificationRequirement.REQUIRED)
    handle = new_challenge(purpose, admin_id=(admin or {}).get("id"),
                           challenge=webauthn.helpers.bytes_to_base64url(opts.challenge))
    return webauthn.options_to_json(opts), handle


def verify_authentication(credential, handle, purpose, expected_admin=None):
    """Returns (admin, credential_record). Raises AdminError. Replay: the challenge is consumed atomically first."""
    webauthn, _ = _wa()
    credential = _credential_payload(credential)
    ch = consume_challenge(handle, purpose)
    if not ch:
        raise AdminError("This sign-in request expired or was already used. Please try again.", 400, expired=True)
    try:
        parsed = webauthn.helpers.parse_authentication_credential_json(json.dumps(credential))
    except Exception:
        raise AdminError("Malformed passkey response.", 400)
    cred_id = webauthn.helpers.bytes_to_base64url(parsed.raw_id)
    user_handle = (parsed.response.user_handle or b"").decode("ascii", "replace")
    admin_id = (expected_admin or {}).get("id") or ch.get("admin_id") or user_handle
    if user_handle and user_handle != admin_id:
        raise AdminError("Passkey not recognised.", 401)
    admin = get_admin(admin_id) if admin_id else None
    cred = get_credential(admin_id, cred_id) if admin else None
    if not admin or not cred:
        raise AdminError("Passkey not recognised.", 401)
    try:
        v = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=webauthn.base64url_to_bytes(ch["challenge"]),
            expected_rp_id=rp_id(), expected_origin=expected_origins(),
            credential_public_key=webauthn.base64url_to_bytes(cred["public_key"]),
            credential_current_sign_count=int(cred.get("sign_count") or 0), require_user_verification=True)
    except Exception as exc:
        log.warning("ADMIN passkey assertion rejected: %s", type(exc).__name__)
        raise AdminError("Passkey verification failed.", 401, admin_id=admin["id"])
    cred["sign_count"] = v.new_sign_count
    cred["last_used_at"] = now_ts()
    cred["backed_up"] = bool(v.credential_backed_up)
    try:
        store().replace("Credentials", admin_id, cred_id, cred, cred["_etag"])
    except Conflict:
        raise AdminError("Passkey verification failed (concurrent use).", 401)
    return admin, cred


# ------------------------------------------------------------------------------------------ TOTP --
def begin_totp_enrollment(admin):
    """Creates (or keeps) the pending secret for this enrollment. Returns the plaintext secret for the QR only."""
    def mutate(a):
        if not a.get("totp_pending_enc"):
            a["totp_pending_enc"] = admin_crypto.encrypt(new_totp_secret())
    admin = update_admin(admin["id"], mutate)
    return admin_crypto.decrypt(admin["totp_pending_enc"]), admin


def verify_admin_totp(admin, code, pending=False, now=None):
    """True if `code` is valid for the admin's (pending) secret and its time-step was never used before.
    The accepted step is written with ETag compare-and-swap -> the same code cannot be used twice anywhere."""
    field = "totp_pending_enc" if pending else "totp_enc"
    if not admin.get(field):
        return False
    try:
        secret = admin_crypto.decrypt(admin[field])
    except admin_crypto.KeyConfigError:
        log.error("ADMIN cannot decrypt TOTP secret for %s - check ADMIN_ENCRYPTION_KEYS.", admin["id"])
        return False
    counter = totp_match(secret, code, now)
    if counter is None:
        return False
    for _ in range(4):
        last = admin.get("totp_last_counter")
        if not pending and counter <= int(last if last is not None else -1):
            return False
        admin["totp_last_counter"] = counter
        try:
            save_admin(admin)
            return True
        except Conflict:
            fresh = get_admin(admin["id"])
            if not fresh:
                return False
            admin.clear()
            admin.update(fresh)
    return False


# -------------------------------------------------------------------------------- recovery codes --
def issue_recovery_codes(admin):
    codes, hashes = admin_crypto.new_recovery_codes(RECOVERY_CODE_COUNT)
    admin["recovery"] = [{"h": h, "used_at": None} for h in hashes]
    return codes


def use_recovery_code(admin_id, code):
    """Single-use: the code is marked used with ETag compare-and-swap. Returns the updated admin or None."""
    if len(admin_crypto.normalise_code(code)) != 12:
        return None
    for _ in range(4):
        admin = get_admin(admin_id)
        if not admin:
            return None
        hit = next((r for r in admin.get("recovery") or []
                    if not r.get("used_at") and admin_crypto.check_recovery_code(r["h"], code)), None)
        if not hit:
            return None
        hit["used_at"] = now_ts()
        try:
            return save_admin(admin)
        except Conflict:
            continue
    return None


# ------------------------------------------------------------------------------ lockout & limits --
_ip_hits = defaultdict(deque)
_ip_fails = defaultdict(deque)
_ip_lock = threading.Lock()


def _ip():
    return request.remote_addr or "unknown"


def ip_rate_ok(bucket, limit=IP_RATE_PER_MINUTE):
    now = time.time()
    with _ip_lock:
        q = _ip_hits[(_ip(), bucket)]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        if len(_ip_hits) > 20000:
            _ip_hits.clear()
    return True


def ip_locked():
    now = time.time()
    with _ip_lock:
        q = _ip_fails[_ip()]
        while q and now - q[0] > FAIL_WINDOW:
            q.popleft()
        return len(q) >= IP_MAX_FAILURES


def ip_fail():
    with _ip_lock:
        _ip_fails[_ip()].append(time.time())
        if len(_ip_fails) > 20000:
            _ip_fails.clear()


def reset_ip_state():
    with _ip_lock:
        _ip_hits.clear()
        _ip_fails.clear()


def admin_locked(admin):
    return int((admin or {}).get("locked_until") or 0) > now_ts()


def record_admin_failure(admin_id, reason):
    """Persistent per-account failure counter -> lockout on every instance. Alerts the admin on lockout."""
    ip_fail()
    state = {"locked": False}

    def mutate(a):
        now = now_ts()
        fails = [t for t in (a.get("fail_times") or []) if now - t < FAIL_WINDOW] + [now]
        a["fail_times"] = fails[-20:]
        if len(fails) >= MAX_ADMIN_FAILURES and not admin_locked(a):
            a["locked_until"] = now + ADMIN_LOCKOUT
            state["locked"] = True
    try:
        admin = update_admin(admin_id, mutate)
    except (AdminError, StoreError):
        return
    audit("auth-failure", admin=admin, status="failure", reason=reason)
    if state["locked"]:
        audit("account-locked", admin=admin, status="failure", reason=reason, minutes=ADMIN_LOCKOUT // 60)
        notify(admin, "JOBFLEX admin account temporarily locked",
               f"Your JOBFLEX admin account was locked for {ADMIN_LOCKOUT // 60} minutes after repeated failed "
               f"sign-in attempts (last reason: {reason}). If this was not you, contact the Super Admin immediately.")
        notify_super_admins("JOBFLEX admin lockout", f"Admin account {admin['email']} was locked after repeated "
                            f"failed sign-in attempts from IP {_ip()}.", exclude=admin["id"])


def clear_admin_failures(admin):
    if admin.get("fail_times") or admin.get("locked_until"):
        admin["fail_times"], admin["locked_until"] = [], 0


# -------------------------------------------------------------------------------------- sessions --
def cookie_name():
    return "__Host-jf_admin" if _secure() else "jf_admin"


def _secure():
    return is_production() or request.is_secure or os.environ.get("SESSION_COOKIE_SECURE") == "1"


def _ua_hash():
    return hashlib.sha256((request.headers.get("User-Agent") or "").encode()).hexdigest()[:24]


ACCESS_OVER = "Your admin access time is over. Ask a main admin for a new link."


def _cookie_age(admin):
    """Main admins: the cookie dies with the browser. Guests stay signed in for the time they were given."""
    mode = access_mode(admin)
    if mode is None:
        return None
    if ACCESS_TIMES[mode][1] is None:
        return PERMANENT_IDLE
    return max(1, int(admin.get("access_until") or 0) - now_ts())


def start_admin_session(admin, method):
    """New server-side session (fresh id -> no session fixation). Both factors must already be verified."""
    if access_ended(admin):
        raise AdminError(ACCESS_OVER, 403)
    sid = admin_crypto.token()
    now = now_ts()
    rec = {"admin_id": admin["id"], "created": now, "seen": now, "abs_exp": now + ABSOLUTE_TIMEOUT,
           "epoch": int(admin.get("epoch") or 0), "ua": _ua_hash(), "ip": _ip(), "reauth_at": now, "method": method}
    rec["_etag"] = store().insert("Sessions", "s", admin_crypto.token_id(sid), rec)
    rec["_rk"] = admin_crypto.token_id(sid)
    old = request.cookies.get(cookie_name())
    if old:
        try:
            store().delete("Sessions", "s", admin_crypto.token_id(old))
        except StoreError:
            pass
    session.clear()
    session["demo_role"] = "admin"
    session.permanent = False
    auth_common.csrf_token()
    g._adm_cookie = ("set", sid)
    g._adm_cookie_age = _cookie_age(admin)
    g._adm_ctx = (rec, admin)

    def mutate(a):
        a["last_login_at"] = now
        clear_admin_failures(a)
    try:
        update_admin(admin["id"], mutate)
    except (AdminError, StoreError):
        pass
    return sid


def _load_ctx():
    if "_adm_ctx" in g:
        return g._adm_ctx
    ctx = (None, None)
    sid = request.cookies.get(cookie_name())
    if sid and len(sid) < 200 and ip_allowed():
        try:
            st = store()
            rid = admin_crypto.token_id(sid)
            rec = st.get("Sessions", "s", rid)
            now = now_ts()
            if rec:
                admin = get_admin(rec.get("admin_id"))
                if session_live(rec, admin) and rec.get("ua") == _ua_hash():
                    if "demo_role" not in session:                # guest came back after closing the browser
                        session["demo_role"] = "admin"
                    if now - int(rec.get("seen") or 0) > 60:
                        rec["seen"] = now
                        if access_mode(admin):
                            g._adm_cookie, g._adm_cookie_age = ("set", sid), _cookie_age(admin)
                        try:
                            rec["_etag"] = st.replace("Sessions", "s", rid, rec, rec["_etag"])
                        except StoreError:
                            pass
                    ctx = (rec, admin)
                else:
                    st.delete("Sessions", "s", rid)
                    g._adm_cookie = ("clear", None)
        except StoreError as exc:
            log.error("ADMIN session check failed closed: %s", type(exc).__name__)
    g._adm_ctx = ctx
    return ctx


def current_admin():
    return _load_ctx()[1]


def current_session():
    return _load_ctx()[0]


def is_admin():
    """True only for a valid, unexpired, server-side admin session created after passkey + TOTP."""
    return current_admin() is not None


def has_permission(perm, admin=None):
    admin = admin or current_admin()
    return perm in effective_permissions(admin)


def require_admin():
    """For admin pages and APIs: anyone else gets a plain 404 (the endpoint 'does not exist')."""
    if not is_admin():
        abort(404)


def reauth_fresh():
    rec = current_session()
    return bool(rec) and now_ts() - int(rec.get("reauth_at") or 0) <= REAUTH_WINDOW


def mark_reauth():
    rec = current_session()
    if not rec:
        return
    rec["reauth_at"] = now_ts()
    rec["_etag"] = store().replace("Sessions", "s", rec["_rk"], rec, rec["_etag"])


def end_session():
    sid = request.cookies.get(cookie_name())
    if sid:
        try:
            store().delete("Sessions", "s", admin_crypto.token_id(sid))
        except StoreError:
            pass
    g._adm_cookie = ("clear", None)
    g._adm_ctx = (None, None)
    for key in ("is_admin", "admin_email", "admin_pending", "adm_login", "adm_enroll", "adm_reauth", "adm_add"):
        session.pop(key, None)
    if session.get("demo_role") == "admin":
        session["demo_role"] = "guest"


def revoke_all_sessions(admin_id):
    """Every existing session of this admin stops working immediately (epoch bump)."""
    def mutate(a):
        a["epoch"] = int(a.get("epoch") or 0) + 1
    return update_admin(admin_id, mutate)


def apply_cookie(response):
    action = g.get("_adm_cookie")
    if not action:
        return response
    kind, value = action
    if kind == "set":
        response.set_cookie(cookie_name(), value, httponly=True, secure=_secure(), samesite="Strict", path="/",
                            max_age=g.get("_adm_cookie_age"))
    else:
        response.delete_cookie(cookie_name(), path="/", secure=_secure(), samesite="Strict", httponly=True)
    return response


# ------------------------------------------------------------------------------------- invitations --
def create_invite(admin, created_by, seconds=5 * 60):
    """Returns the one-time token (only its hash is stored). Replaces any earlier link for this admin.
    seconds=None: the link has no time limit, but it still works for one person, once."""
    tok = admin_crypto.token()
    tid = admin_crypto.token_id(tok)
    if admin.get("invite_id"):
        store().delete("Invites", "i", admin["invite_id"])
    store().insert("Invites", "i", tid, {"admin_id": admin["id"], "created": now_ts(), "created_by": created_by,
                                         "expires": now_ts() + int(seconds) if seconds else None, "claim": None})
    admin["invite_id"] = tid
    return tok


def invite_live(rec):
    """Unopened: until the link's own time limit. Opened in time: that browser has 30 minutes to finish its 2FA setup."""
    if rec.get("claim"):
        return now_ts() < int(rec.get("enroll_until") or 0)
    if "expires" not in rec:
        return False
    return rec["expires"] is None or now_ts() < int(rec["expires"])


def cancel_invite(admin):
    """The link, and any 2FA setup already started from it, stops working at once."""
    if admin.get("invite_id"):
        store().delete("Invites", "i", admin["invite_id"])
    admin["invite_id"] = None


def get_invite_by_token(tok):
    if not tok or len(tok) > 200:
        return None, None
    rec = store().get("Invites", "i", admin_crypto.token_id(tok))
    if not rec:
        return None, None
    if not invite_live(rec):
        return rec, None
    admin = get_admin(rec.get("admin_id"))
    if not admin or admin.get("status") != "invited" or admin.get("invite_id") != rec["_rk"]:
        return rec, None
    return rec, admin


def invite_url(tok):
    base = (os.environ.get("PUBLIC_BASE_URL") or request.host_url).rstrip("/")
    # After '#': browsers never send that part to a server, so the token stays out of access logs, and a chat app
    # that opens links to make a preview cannot use the invitation up.
    return f"{base}/{url_path()}/invite#{tok}"


def reset_enrollment(admin_id, actor_label, seconds=5 * 60, access=None):
    """Removes every passkey, the TOTP secret and recovery codes; the admin must re-enroll from a new invitation.
    Returns (admin, invite_token). A deactivated admin must be re-activated first (a reset never re-enables)."""
    current = get_admin(admin_id)
    if not current or current.get("status") not in ("active", "invited"):
        raise AdminError("Only active or invited administrators can be reset. Activate the account first.", 409)
    for cred in list_credentials(admin_id):
        store().delete("Credentials", admin_id, cred["_rk"])
    holder = {}

    def mutate(a):
        a.update(status="invited", totp_enc=None, totp_pending_enc=None, totp_last_counter=-1, recovery=[],
                 fail_times=[], locked_until=0, epoch=int(a.get("epoch") or 0) + 1, access_until=None)
        if access and a.get("role") != "super_admin":
            a["access"] = access
        holder["token"] = create_invite(a, actor_label, seconds)
    admin = update_admin(admin_id, mutate)
    return admin, holder["token"]


# ------------------------------------------------------------------------------------------ audit --
_SENSITIVE = ("code", "secret", "token", "password", "credential", "otp", "key", "hash")


def audit(event, email="", status="success", admin=None, **details):
    """Writes an audit event (admin store + server log). Secrets are never recorded."""
    try:
        actor = admin or current_admin()
    except Exception:
        actor = None
    clean = {}
    for k, v in details.items():
        if any(s in k.lower() for s in _SENSITIVE):
            continue
        clean[k] = v if isinstance(v, (int, float, bool)) or v is None else str(v)[:200]
    try:
        ip, ua = _ip(), (request.headers.get("User-Agent") or "-")[:160]
    except RuntimeError:
        ip, ua = "cli", "cli"
    entry = {"ts": time.time(), "action": event[:80], "status": status, "admin_id": (actor or {}).get("id"),
             "admin_email": ((actor or {}).get("email") or email or "")[:254], "ip": ip, "ua": ua, "details": clean}
    log.warning("ADMIN-AUDIT %s status=%s admin=%s ip=%s %s", entry["action"], status, entry["admin_email"] or "-",
                ip, json.dumps(clean, default=str)[:400])
    try:
        ms = int(entry["ts"] * 1000)
        store().insert("Audit", time.strftime("%Y%m", time.gmtime(entry["ts"])),
                       f"{10 ** 13 - ms:013d}-{secrets.token_hex(4)}", entry)
    except Exception as exc:
        log.error("ADMIN audit write failed: %s", type(exc).__name__)


def list_audit(months=3, limit=500):
    out = []
    t = time.gmtime()
    year, month = t.tm_year, t.tm_mon
    for _ in range(months):
        out.extend(store().list("Audit", f"{year:04d}{month:02d}", limit=limit - len(out)))
        if len(out) >= limit:
            break
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in out]


# --------------------------------------------------------------------------------- notifications --
def mail_configured():
    return bool(os.environ.get("SMTP_HOST"))


def _send(to, subject, body):
    if not mail_configured() or not to:
        return False                                   # never log message bodies when mail is not configured
    try:
        auth_common.send_email(to, subject, body)
        return True
    except Exception:
        return False


def notify(admin, subject, body):
    ip = "-"
    try:
        ip = _ip()
    except RuntimeError:
        pass
    return _send((admin or {}).get("email"), subject,
                 body + f"\n\nTime (UTC): {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}\nIP: {ip}\n\n"
                        "This is an automated JOBFLEX security alert.")


def notify_super_admins(subject, body, exclude=None):
    try:
        for a in active_super_admins(exclude=exclude):
            notify(a, subject, body)
    except StoreError:
        pass
