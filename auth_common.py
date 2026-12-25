"""
Role-agnostic authentication helpers shared by the employer and job-seeker flows:
CSRF, safe redirects, login rate-limiting, reset tokens, email sending and Google OAuth.
"""
import hashlib
import hmac
import json
import logging
import os
import secrets
import smtplib
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage

from flask import current_app, flash, has_app_context, has_request_context, redirect, request, session, url_for
from werkzeug.security import generate_password_hash

import db
import login_throttle

# ------------------------------------------------------------------ CSRF --
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def csrf_failed():
    """True when a POST form is missing/has a wrong CSRF token."""
    sent = request.form.get("csrf_token", "")
    return not sent or not hmac.compare_digest(sent, session.get("_csrf", ""))


def csrf_bounce(fallback_endpoint):
    flash("Your session expired. Please try again.", "error")
    return redirect(request.referrer or url_for(fallback_endpoint))


# -------------------------------------------------------------- redirects --
def safe_next(target):
    """Only allow same-site relative redirects (blocks open-redirect attacks)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return None


def wants_json():
    return request.path.startswith("/api/")


# ------------------------------------------------------------- demo mode --
def demo_enabled():
    """Testing shortcuts: skip login, role switcher, demo accounts and sample data.
    JOBFLEX_DEMO_MODE=1 / 0 forces them on / off; otherwise they are on locally and off in production."""
    flag = os.environ.get("JOBFLEX_DEMO_MODE", "").strip()
    if flag in ("0", "1"):
        return flag == "1"
    import admin_store
    return not admin_store.is_production()


# --------------------------------------------------------- login throttling --
# Counted in the database so every server instance sees the same total (see login_throttle.py).
MAX_FAILED_LOGINS = login_throttle.MAX_FAILED
LOCKOUT_SECONDS = login_throttle.LOCKOUT_SECONDS
# Used to spend the same time hashing when an email doesn't exist (prevents timing leaks).
DUMMY_HASH = generate_password_hash("jobflex-dummy-password")
failed_logins = login_throttle.memory        # this process's copy; also the fallback if the table is missing


def lock_key(scope, email):
    return f"{scope}|{request.remote_addr}|{email}"


is_locked = login_throttle.is_locked
record_failure = login_throttle.record_failure
clear_failures = login_throttle.clear


# ------------------------------------------------------- forgot password --
# Passwords live in Supabase Auth. Supabase emails the link; it opens <role>.reset_password, which receives either
#   #access_token=...      Supabase's standard email template (the page's script moves it into the form), or
#   ?token_hash=...        a custom template linking straight to the page (safer against email link scanners).
# Both work when the email is opened on a different device from the one that asked for it.
class ResetError(Exception):
    """Message is safe to show to the visitor. access_token lets them try again (a token_hash works only once)."""

    def __init__(self, message, access_token=""):
        super().__init__(message)
        self.access_token = access_token


class ResetLinkExpired(ResetError):
    pass


def external_url(endpoint, **values):
    """Absolute link for emails. Uses PUBLIC_BASE_URL so a forged Host header can never end up in an email."""
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    return base + url_for(endpoint, **values) if base else url_for(endpoint, _external=True, **values)


def public_base():
    """Start of absolute links in emails to OTHER people (no "/" at the end). In production only PUBLIC_BASE_URL is
    used: a visitor with a forged Host header must never decide where someone else's email points."""
    import admin_store
    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    return base or (request.host_url.rstrip("/") if has_request_context() and not admin_store.is_production() else "")


# Emails and alerts are sent after the page has been answered, so a slow mail server never slows down a visitor.
_background = ThreadPoolExecutor(max_workers=2, thread_name_prefix="background")


def in_background(work, *args):
    """Never raises: the caller (for example a confirmed payment) must not fail because of an email."""
    if not has_app_context():
        logging.getLogger(__name__).error("Background task %s skipped: no application context", work.__name__)
        return
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            try:
                work(*args)
            except Exception as exc:        # details could contain addresses, so only the type is logged
                app.logger.error("Background task %s failed (%s)", work.__name__, type(exc).__name__)

    _background.submit(run)


def _auth_api(method, path, body, access_token=None):
    url, key = _supabase_public_config()
    headers = {"apikey": key, "Content-Type": "application/json", "Accept": "application/json"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return _http_json(urllib.request.Request(f"{url}/auth/v1/{path}", data=json.dumps(body).encode("utf-8"),
                                             headers=headers, method=method))


def request_password_reset(email, endpoint):
    """Ask Supabase to email a reset link. Never tells the caller whether the account exists."""
    target = os.environ.get("SUPABASE_PASSWORD_RESET_REDIRECT_URL", "").strip() or external_url(endpoint)
    try:
        _auth_api("POST", "recover?" + urllib.parse.urlencode({"redirect_to": target}), {"email": email})
    except Exception as exc:
        current_app.logger.error("Supabase password reset request failed (%s %s)", type(exc).__name__,
                                 getattr(exc, "code", ""))


def complete_password_reset(password, access_token="", token_hash=""):
    """Save the new password in Supabase Auth. Returns the account's email address; raises ResetError."""
    try:
        if not access_token:
            access_token = _auth_api("POST", "verify", {"type": "recovery", "token_hash": token_hash})["access_token"]
        user = _auth_api("PUT", "user", {"password": password}, access_token)
    except urllib.error.HTTPError as exc:
        try:
            code = json.loads(exc.read().decode("utf-8", errors="replace")).get("error_code", "")
        except (ValueError, AttributeError):
            code = ""
        if code == "same_password":
            raise ResetError("Choose a password you haven't used here before.", access_token) from None
        if code == "weak_password":
            raise ResetError("That password is too easy to guess. Choose a stronger one.", access_token) from None
        if exc.code in (400, 401, 403, 404, 422):
            raise ResetLinkExpired("This link has expired.") from None
        raise ResetError("We couldn't update your password right now. Please try again.", access_token) from None
    except Exception as exc:
        current_app.logger.error("Password reset could not be completed (%s)", type(exc).__name__)
        raise ResetError("We couldn't update your password right now. Please try again.", access_token) from None
    email = (user.get("email") or "").strip().lower()
    db.end_sessions(email)                          # whoever was signed in with the old password is signed out
    for scope in ("seeker", "employer"):
        clear_failures(lock_key(scope, email))
    return email


# ------------------------------------------------------- session validity --
def mark_login():
    session["auth_at"] = time.time()


def session_is_current(row):
    """False when this login is older than the account's last password reset."""
    valid_after = (row or {}).get("sessions_valid_after")
    if not valid_after:
        return True
    try:
        limit = datetime.fromisoformat(str(valid_after).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return True
    return session.get("auth_at", 0) >= limit - 5      # servers' clocks can differ by a moment


def send_email(to, subject, body):
    host = os.environ.get("SMTP_HOST")
    if not host:
        # Never log the address or the text: these emails can contain sign-in links.
        current_app.logger.warning("SMTP is not configured: an email was not sent (%s).", subject)
        return
    msg = EmailMessage()
    msg["From"] = os.environ.get("MAIL_FROM", "JOBFLEX <no-reply@jobflex.com.au>")
    msg["To"] = to
    msg["Subject"] = " ".join(subject.split())      # a line break would add its own email headers
    msg.set_content(body)
    try:
        port, security = smtp_settings()
        context = ssl.create_default_context()      # checks the server's certificate
        if security == "ssl":
            smtp = smtplib.SMTP_SSL(host, port, timeout=10, context=context)
        else:
            smtp = smtplib.SMTP(host, port, timeout=10)
        with smtp:
            if security == "starttls":
                smtp.starttls(context=context)
            if os.environ.get("SMTP_USER"):
                smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
    except Exception:  # never reveal mail failures to the visitor
        current_app.logger.exception("Failed to send an email (%s)", subject)


def smtp_settings():
    """(port, security) for outgoing mail.

    SMTP_SECURITY may be "ssl" (implicit TLS, usually port 465), "starttls"
    (usually 587) or empty: then port 465 means ssl and any other port starttls.
    Plain unencrypted SMTP is not offered, so passwords never cross the network in clear.
    """
    port = int(os.environ.get("SMTP_PORT") or "587")
    security = (os.environ.get("SMTP_SECURITY") or "").strip().lower()
    if security not in ("ssl", "starttls"):
        security = "ssl" if port == 465 else "starttls"
    return port, security


# -------------------------------------------------------- Supabase Google OAuth --
# OAuth is handled by Supabase Auth. Google Client ID/Secret belong in the
# Supabase dashboard, not in this Flask application's environment.
import base64


def google_configured():
    """True when the app has the public Supabase settings needed to start OAuth."""
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = (os.environ.get("SUPABASE_ANON_KEY") or
           os.environ.get("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    return bool(url and key and "YOUR_PROJECT_REF" not in url and
                "REPLACE_WITH" not in key and not key.startswith("sb_secret_"))


def _supabase_public_config():
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    key = (os.environ.get("SUPABASE_ANON_KEY") or
           os.environ.get("SUPABASE_PUBLISHABLE_KEY") or "").strip()
    if not url or not key or "YOUR_PROJECT_REF" in url or "REPLACE_WITH" in key:
        raise RuntimeError(
            "Supabase Google OAuth is not configured. Set SUPABASE_URL and "
            "SUPABASE_ANON_KEY (or SUPABASE_PUBLISHABLE_KEY) in .env."
        )
    if key.startswith("sb_secret_"):
        raise RuntimeError("Use the public Supabase anon/publishable key for Auth, not a secret key.")
    return url, key


def supabase_google_authorize_url(callback_endpoint, role, next_url=None):
    """Create a Supabase-hosted Google OAuth URL using PKCE and store verifier in session."""
    url, _key = _supabase_public_config()
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    callback_url = url_for(callback_endpoint, _external=True)      # must be the host that holds this session
    session["supabase_oauth_verifier"] = verifier
    session["supabase_oauth_role"] = role
    session["supabase_oauth_next"] = safe_next(next_url) or ""
    params = {
        "provider": "google",
        "redirect_to": callback_url,
        "code_challenge": challenge,
        "code_challenge_method": "s256",
    }
    return f"{url}/auth/v1/authorize?{urllib.parse.urlencode(params)}"


def supabase_exchange_oauth_code(code):
    """Exchange the code returned by Supabase for a Supabase Auth user/session."""
    url, key = _supabase_public_config()
    verifier = session.get("supabase_oauth_verifier")
    if not verifier or not code:
        raise ValueError("OAuth session expired. Start Google sign-in again.")
    # Supabase GoTrue's PKCE exchange expects a JSON body, not form-encoded data.
    payload = json.dumps({
        "auth_code": code,
        "code_verifier": verifier,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/auth/v1/token?grant_type=pkce",
        data=payload,
        headers={
            "apikey": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        result = _http_json(req)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Supabase OAuth code exchange failed (HTTP {exc.code})") from None
    user = result.get("user")
    if not isinstance(user, dict) or not user.get("email"):
        raise ValueError("Supabase did not return a user with an email address.")
    # Clear the PKCE verifier after a successful exchange; callback consumes role/next too.
    session.pop("supabase_oauth_verifier", None)
    return user


def google_identity_id(user):
    """Return the Google provider subject when Supabase includes it."""
    for identity in (user.get("identities") or []):
        if identity.get("provider") == "google":
            data = identity.get("identity_data") or {}
            return identity.get("provider_id") or data.get("sub") or identity.get("id")
    return None


def _http_json(req):
    with urllib.request.urlopen(req, timeout=20) as resp:  # nosec B310 - address is SUPABASE_URL, set by the operator
        return json.loads(resp.read().decode("utf-8") or "{}")
