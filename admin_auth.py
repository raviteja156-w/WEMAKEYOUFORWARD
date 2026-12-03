"""Admin authentication: secret URL + password + mandatory TOTP two-factor.

Who can log in
  Only the admins listed in the server environment. There is no admin sign-up and no other way to become admin
  (the old demo switcher / JOBFLEX_DEMO_MODE admin shortcut is gone).

    ADMIN_ACCOUNTS   JSON list, one entry per admin:
                     [{"email": "a@x.com", "password_hash": "scrypt:...", "totp_secret": "BASE32..."}, ...]
    or, for a single admin:
    ADMIN_EMAIL, ADMIN_PASSWORD_HASH (preferred) or ADMIN_PASSWORD, ADMIN_TOTP_SECRET

  Create the values with:   flask --app app admin-setup --email you@company.com
  An admin without a TOTP secret cannot log in at all (2FA is mandatory).

Secret URL
    ADMIN_URL_PATH   e.g. "ops-7f3c9a1e5b2d4c6f8a0e1b3d5f7a9c2e" -> https://site/ops-7f3c.../login
  If unset it is derived from SECRET_KEY (stable across restarts/workers as long as SECRET_KEY is). /admin and
  /admin/login do not exist (404), and every admin page/API answers 404 - not 403 - to anyone who is not a
  signed-in admin, so the URL cannot be discovered by probing. Print it with:  flask --app app admin-url

Other protections
  * password + 6-digit authenticator code (RFC 6238, 30 s steps, +-1 step clock drift); each code works once
  * lockout: 5 failed attempts per IP or per email -> 15 minutes
  * optional ADMIN_ALLOWED_IPS (comma separated) - everyone else gets 404 on the admin URL and admin APIs
  * admin session: browser-session cookie, 30 min idle timeout, 8 h absolute limit, bound to the browser's
    User-Agent, fresh session id on login (prevents session fixation)
  * login attempts are written to the server log (never passwords or codes)
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import struct
import time
from urllib.parse import quote

from flask import abort, request, session
from werkzeug.security import check_password_hash

import auth_common

log = logging.getLogger("jobflex.admin")

IDLE_TIMEOUT = 30 * 60
ABSOLUTE_TIMEOUT = 8 * 60 * 60
PENDING_TIMEOUT = 5 * 60          # time allowed between password step and 2FA step
TOTP_STEP = 30
TOTP_DIGITS = 6
_used_codes = {}                  # email -> last accepted TOTP counter (blocks replay of the same code)


# ------------------------------------------------------------------ TOTP --
def new_totp_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _b32(secret):
    s = (secret or "").replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp_at(secret, counter):
    digest = hmac.new(_b32(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def verify_totp(secret, code, email="", now=None, window=1):
    """True if `code` is valid for now +- window steps and has not been used before."""
    code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS or not secret:
        return False
    try:
        counter = int((now if now is not None else time.time()) // TOTP_STEP)
        for delta in range(-window, window + 1):
            if hmac.compare_digest(totp_at(secret, counter + delta), code):
                if _used_codes.get(email, -1) >= counter + delta:
                    return False                     # replay of an already-used code
                _used_codes[email] = counter + delta
                return True
    except Exception:
        return False
    return False


def otpauth_uri(email, secret, issuer="JOBFLEX Admin"):
    return (f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}"
            f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


# --------------------------------------------------------------- accounts --
def accounts():
    """{email: {"password_hash"|"password", "totp_secret"}} from the environment."""
    out = {}
    raw = (os.environ.get("ADMIN_ACCOUNTS") or "").strip()
    if raw:
        try:
            for item in json.loads(raw):
                email = str(item.get("email") or "").strip().lower()
                if email:
                    out[email] = {"password_hash": item.get("password_hash") or "",
                                  "password": item.get("password") or "",
                                  "totp_secret": item.get("totp_secret") or ""}
        except (ValueError, AttributeError, TypeError):
            log.error("ADMIN_ACCOUNTS is not valid JSON - no admin can log in until it is fixed.")
    email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
    if email and email not in out:
        out[email] = {"password_hash": os.environ.get("ADMIN_PASSWORD_HASH") or "",
                      "password": os.environ.get("ADMIN_PASSWORD") or "",
                      "totp_secret": os.environ.get("ADMIN_TOTP_SECRET") or ""}
    return out


def configured():
    return any(a.get("totp_secret") and (a.get("password_hash") or a.get("password")) for a in accounts().values())


def check_password(email, password):
    """Constant-time-ish: always does one hash/compare even for unknown emails."""
    acct = accounts().get((email or "").strip().lower())
    if not acct:
        check_password_hash(auth_common.DUMMY_HASH, password or "")
        return None
    ok = False
    if acct["password_hash"]:
        try:
            ok = check_password_hash(acct["password_hash"], password or "")
        except Exception:
            ok = False
    elif acct["password"]:
        check_password_hash(auth_common.DUMMY_HASH, password or "")
        ok = hmac.compare_digest((password or "").encode(), acct["password"].encode())
    return acct if ok else None


# ------------------------------------------------------------- secret URL --
def url_path():
    """The secret admin URL prefix, without slashes."""
    configured_path = (os.environ.get("ADMIN_URL_PATH") or "").strip().strip("/")
    if configured_path:
        if len(configured_path) < 16 or not all(c.isalnum() or c in "-_" for c in configured_path):
            raise RuntimeError("ADMIN_URL_PATH must be at least 16 characters of letters, digits, '-' or '_'.")
        return configured_path
    key = (os.environ.get("SECRET_KEY") or "").encode()
    if not key:
        # No SECRET_KEY: random per process. Fine for local runs; set ADMIN_URL_PATH or SECRET_KEY in production.
        key = _PROCESS_KEY
    return "ops-" + hmac.new(key, b"jobflex-admin-url-v1", hashlib.sha256).hexdigest()[:32]


_PROCESS_KEY = secrets.token_bytes(32)


def ip_allowed():
    allowed = [ip.strip() for ip in (os.environ.get("ADMIN_ALLOWED_IPS") or "").split(",") if ip.strip()]
    return not allowed or (request.remote_addr or "") in allowed


# ---------------------------------------------------------------- session --
def _ua_hash():
    return hashlib.sha256((request.headers.get("User-Agent") or "").encode()).hexdigest()[:24]


def start_session(email):
    session.clear()                                  # new session on login prevents session fixation
    now = int(time.time())
    session["is_admin"] = True
    session["admin_email"] = email
    session["admin_auth_at"] = now
    session["admin_seen_at"] = now
    session["admin_ua"] = _ua_hash()
    session["demo_role"] = "admin"
    session.permanent = False                        # cookie dies with the browser
    auth_common.csrf_token()


def is_admin():
    """True only for a valid, unexpired admin session that passed password + 2FA."""
    if session.get("is_admin") is not True or not session.get("admin_email"):
        return False
    now = int(time.time())
    if (now - int(session.get("admin_auth_at") or 0) > ABSOLUTE_TIMEOUT or
            now - int(session.get("admin_seen_at") or 0) > IDLE_TIMEOUT or
            session.get("admin_ua") != _ua_hash() or
            session.get("admin_email") not in accounts() or
            not ip_allowed()):
        end_session()
        return False
    if now - int(session.get("admin_seen_at") or 0) > 60:
        session["admin_seen_at"] = now               # sliding idle timeout (write at most once a minute)
    return True


def end_session():
    for key in ("is_admin", "admin_email", "admin_auth_at", "admin_seen_at", "admin_ua", "admin_pending"):
        session.pop(key, None)
    if session.get("demo_role") == "admin":
        session["demo_role"] = "guest"


def require_admin():
    """For admin pages and APIs: anyone else gets a plain 404 (the endpoint 'does not exist')."""
    if not is_admin():
        abort(404)


def audit(event, email=""):
    log.warning("ADMIN %s email=%s ip=%s ua=%s", event, (email or "-")[:120], request.remote_addr,
                (request.headers.get("User-Agent") or "-")[:80])
