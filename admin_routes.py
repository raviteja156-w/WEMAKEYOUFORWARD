"""Admin authentication pages and APIs, mounted under the secret admin URL (/<ADMIN_URL_PATH>/...).

Pages                                   APIs (JSON POST, CSRF header + same-origin required)
  /setup     one-time first main admin   /api/login/{options,passkey,totp,recovery}
  /login     passkey + TOTP sign-in       /api/recover/lost-passkey
  /invite    access link (token after #)  /api/enroll/{passkey/options,passkey/verify,totp/verify}
  /enroll    enrollment wizard            /api/reauth/{options,verify}
  /recover   lost passkey                 /api/security/...    (own devices, recovery codes, sessions)
  /security  my devices                   /api/admins/...      (admin management - admins.manage)
  /admins    admin management
  /audit     audit log
Storage problems always FAIL CLOSED (503) - they can never make the system look uninitialized.
"""
import hmac
import time
from functools import wraps
from urllib.parse import urlparse

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, session, url_for

import admin_auth as aa
import admin_crypto
import auth_common
from admin_store import Conflict, StoreError, StoreUnavailable

ENROLL_KEY = "adm_enroll"


def _json_ok(**kw):
    return jsonify({"ok": True, **kw})


def _json_fail(message, status=400, **kw):
    return jsonify({"ok": False, "error": message, **kw}), status


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _closed_page():
    return render_template("admin_auth/closed.html"), 403


def create_blueprint(admin_path):
    bp = Blueprint("adminauth", __name__, url_prefix=f"/{admin_path}")

    @bp.context_processor
    def _ctx():
        return {"admin_base": f"/{admin_path}"}

    @bp.app_template_filter("admin_dt")
    def _admin_dt(ts):
        return time.strftime("%d %b %Y %H:%M UTC", time.gmtime(int(ts or 0))) if ts else "—"

    # ------------------------------------------------------------------------------ guards & errors --
    @bp.before_request
    def _guards():
        if not aa.ip_allowed():
            return _not_found()
        if aa.is_production() and not request.is_secure:
            if request.method == "GET":
                return redirect(request.url.replace("http://", "https://", 1), 301)
            return _json_fail("HTTPS is required.", 403)
        if request.method == "POST" and "/api/" in request.path:
            src = request.headers.get("Origin") or request.headers.get("Referer")
            if src and urlparse(src).netloc.lower() != request.host.lower():
                return _json_fail("Cross-site request blocked.", 403)
            sent = request.headers.get("X-CSRF-Token") or ""
            if not sent or not hmac.compare_digest(sent, session.get("_csrf", "")):
                return _json_fail("Your session expired. Reload the page and try again.", 403, csrf=True)
            if not aa.ip_rate_ok(request.endpoint or "admin"):
                return _json_fail("Too many requests. Wait a minute and try again.", 429)

    @bp.errorhandler(StoreError)
    def _store_down(exc):
        aa.log.error("ADMIN store unavailable - failing closed: %s", type(exc).__name__)
        return _unavailable()

    @bp.errorhandler(admin_crypto.KeyConfigError)
    def _key_down(exc):
        aa.log.error("ADMIN encryption key problem - failing closed: %s", exc)
        return _unavailable()

    @bp.errorhandler(aa.AdminError)
    def _admin_error(exc):
        if "/api/" in request.path:
            return _json_fail(exc.message, exc.status)
        flash(exc.message, "error")
        return render_template("admin_auth/message.html", title="Not available", message=exc.message), exc.status

    def _unavailable():
        msg = "Admin sign-in is temporarily unavailable. Try again shortly."
        if "/api/" in request.path:
            return _json_fail(msg, 503)
        return render_template("admin_auth/message.html", title="Unavailable", message=msg), 503

    def _not_found():
        if "/api/" in request.path:
            return _json_fail("Endpoint not found.", 404)
        return render_template("404.html"), 404

    def admin_api(perm=None, reauth=False):
        """JSON API guard: signed-in admin (else 404), optional permission (403) and fresh passkey re-check (401)."""
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                admin = aa.current_admin()
                if not admin:
                    return _not_found()
                if perm and not aa.has_permission(perm, admin):
                    aa.audit("permission-denied", status="denied", permission=perm, endpoint=request.endpoint)
                    return _json_fail("You do not have permission for this action.", 403)
                if reauth and not aa.reauth_fresh():
                    return _json_fail("Confirm it's you with your passkey to continue.", 401, reauth_required=True)
                return fn(admin, *a, **kw)
            return wrapper
        return deco

    def admin_page(perm=None):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                admin = aa.current_admin()
                if not admin:
                    return redirect(url_for("adminauth.login"))
                if perm and not aa.has_permission(perm, admin):
                    aa.audit("permission-denied", status="denied", permission=perm, endpoint=request.endpoint)
                    return render_template("admin_auth/message.html", title="No access",
                                           message="You do not have permission to open this page."), 403
                return fn(admin, *a, **kw)
            return wrapper
        return deco

    def _page_ctx(admin):
        return {"me": aa.public_admin(admin), "can": lambda p: aa.has_permission(p, admin),
                "admin_base": f"/{admin_path}"}

    # ------------------------------------------------------------------------- one-time setup ----
    @bp.route("/setup", methods=["GET", "POST"])
    def setup():
        if aa.is_initialized():
            aa.audit("setup-blocked", status="denied", method=request.method)
            return _closed_page()
        if not aa.setup_token_configured():
            return render_template("admin_auth/message.html", title="Setup not enabled",
                                   message="Initial setup is disabled until ADMIN_SETUP_TOKEN (32+ characters) is set "
                                           "in the server environment."), 403
        problems = aa.config_problems()
        if problems:
            return render_template("admin_auth/message.html", title="Configuration required",
                                   message="Admin authentication is not fully configured. Run "
                                           "'flask --app app admin-status' on the server for details."), 503
        if request.method == "POST":
            if auth_common.csrf_failed():
                flash("Your session expired. Please try again.", "error")
            elif aa.ip_locked() or not aa.ip_rate_ok("setup", 10):
                flash("Too many attempts. Try again in 15 minutes.", "error")
                return render_template("admin_auth/setup.html"), 429
            elif not aa.check_setup_token(request.form.get("setup_token")):
                aa.ip_fail()
                aa.audit("setup-token-invalid", status="failure")
                flash("The setup token is not correct.", "error")
            else:
                try:
                    admin = _start_setup_admin(request.form.get("email"), request.form.get("name"))
                except aa.AdminError as exc:
                    flash(exc.message, "error")
                    return render_template("admin_auth/setup.html"), exc.status
                session[ENROLL_KEY] = {"mode": "setup", "need": "both", "admin_id": admin["id"],
                                       "exp": aa.now_ts() + aa.ENROLL_TTL}
                aa.audit("setup-started", admin=admin)
                return redirect(url_for("adminauth.enroll"))
            return render_template("admin_auth/setup.html"), 400
        return render_template("admin_auth/setup.html")

    def _start_setup_admin(email, name):
        email = aa.normalise_email(email)
        existing = aa.get_admin_by_email(email)
        if existing:
            if existing.get("status") != "setup_pending":
                raise aa.AdminError("This email cannot be used for setup.", 409)
            aa.delete_admin_completely(existing)            # abandoned earlier setup attempt
        return aa.create_admin(email, name, "super_admin", [], "setup_pending", "initial-setup")

    # ---------------------------------------------------------------------------- invitations ----
    @bp.get("/invite")
    def invite():
        """The token is after '#', so this page never sees it. The browser sends it only when the person continues."""
        return render_template("admin_auth/invite.html")

    @bp.post("/api/invite/open")
    def invite_open():
        rec, admin = aa.get_invite_by_token(str(_body().get("token") or ""))
        if not rec or not admin:
            aa.ip_fail()
            aa.audit("invite-invalid", status="failure")
            return _json_fail("This link is invalid, expired, cancelled or already used. Ask a main admin for a new one.", 410)
        state = session.get(ENROLL_KEY) or {}
        mine = (state.get("mode") == "invite" and state.get("invite_id") == rec["_rk"] and
                rec.get("claim") and hmac.compare_digest(rec["claim"], admin_crypto.token_id(state.get("claim", ""))))
        if not mine:
            if rec.get("claim"):
                aa.audit("invite-reuse-blocked", admin=admin, status="denied")
                aa.notify_super_admins("JOBFLEX admin link opened twice",
                                       f"Someone tried to open the access link for {admin['email']} in a second browser. "
                                       "It was blocked. If the right person did not open it first, cancel the link.")
                return _json_fail("This link was already opened in another browser. For security it works once. "
                                  "Ask a main admin for a new one.", 410)
            claim = admin_crypto.token()
            rec["claim"], rec["enroll_until"] = admin_crypto.token_id(claim), aa.now_ts() + aa.ENROLL_TTL
            try:
                aa.store().replace("Invites", "i", rec["_rk"], rec, rec["_etag"])
            except StoreError as exc:
                if isinstance(exc, StoreUnavailable):
                    raise
                return _json_fail("This link is being used elsewhere.", 410)
            session[ENROLL_KEY] = {"mode": "invite", "need": "both", "admin_id": admin["id"],
                                   "invite_id": rec["_rk"], "claim": claim, "exp": aa.now_ts() + aa.ENROLL_TTL}
            aa.audit("invite-opened", admin=admin)
        return _json_ok(redirect=url_for("adminauth.enroll"))

    # ----------------------------------------------------------------------------- enrollment ----
    def _enroll_state():
        """(state, admin) for the browser's current enrollment, or raises AdminError."""
        state = session.get(ENROLL_KEY) or {}
        if not state or int(state.get("exp") or 0) < aa.now_ts():
            session.pop(ENROLL_KEY, None)
            raise aa.AdminError("This registration session expired. Start again from your link.", 410)
        admin = aa.get_admin(state.get("admin_id"))
        mode = state.get("mode")
        if not admin:
            session.pop(ENROLL_KEY, None)
            raise aa.AdminError("This registration is no longer valid.", 410)
        if mode == "setup":
            if aa.is_initialized() or admin.get("status") != "setup_pending":
                session.pop(ENROLL_KEY, None)
                raise aa.AdminError("Initial registration is permanently closed.", 403)
        elif mode == "invite":
            rec = aa.store().get("Invites", "i", state.get("invite_id") or "-")
            if (not rec or admin.get("status") != "invited" or admin.get("invite_id") != rec["_rk"]
                    or not aa.invite_live(rec)
                    or not hmac.compare_digest(rec.get("claim") or "", admin_crypto.token_id(state.get("claim", "")))):
                session.pop(ENROLL_KEY, None)
                raise aa.AdminError("This invitation is no longer valid. Ask the main admin for a new one.", 410)
        elif mode == "recover":
            if admin.get("status") != "active" or aa.access_ended(admin):
                session.pop(ENROLL_KEY, None)
                raise aa.AdminError("This account is not active.", 403)
        else:
            raise aa.AdminError("Unknown registration.", 400)
        return state, admin

    def _enroll_step(state, admin):
        need = state.get("need")
        if need == "passkey":
            return "passkey"
        if need == "totp":
            return "totp"
        return "totp" if aa.list_credentials(admin["id"]) else "passkey"

    @bp.get("/enroll")
    def enroll():
        state, admin = _enroll_state()
        step = _enroll_step(state, admin)
        ctx = {"mode": state["mode"], "step": step, "who": aa.public_admin(admin), "qr": None, "manual_key": None,
               "steps": ["Your details", "Passkey", "Authenticator app", "Recovery codes"]}
        if step == "totp":
            secret, admin = aa.begin_totp_enrollment(admin)
            ctx["qr"] = aa.totp_qr_svg(aa.otpauth_uri(admin["email"], secret))
            ctx["manual_key"] = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
        return render_template("admin_auth/enroll.html", **ctx)

    @bp.post("/api/enroll/passkey/options")
    def enroll_passkey_options():
        state, admin = _enroll_state()
        if _enroll_step(state, admin) != "passkey":
            return _json_fail("Passkey already registered.", 409)
        options, handle = aa.registration_options(admin, "enroll")
        session["adm_enroll_ch"] = handle
        return _json_ok(options=options)

    @bp.post("/api/enroll/passkey/verify")
    def enroll_passkey_verify():
        state, admin = _enroll_state()
        if _enroll_step(state, admin) != "passkey":
            return _json_fail("Passkey already registered.", 409)
        body = _body()
        cred_id = aa.verify_registration(admin, body.get("credential"), session.pop("adm_enroll_ch", None), "enroll",
                                         body.get("name"))
        aa.audit("passkey-registered", admin=admin, flow=state["mode"])
        if state["mode"] == "recover":                       # lost-passkey recovery ends here
            revoked = 0
            if body.get("revoke_others", True):
                for c in aa.list_credentials(admin["id"]):
                    if c["_rk"] != cred_id:
                        aa.revoke_credential(admin["id"], c["_rk"])
                        revoked += 1
            admin = aa.revoke_all_sessions(admin["id"])
            aa.start_admin_session(admin, "recovery-passkey")
            aa.audit("recovery-completed", admin=admin, replaced="passkey", revoked_passkeys=revoked)
            aa.notify(admin, "New passkey registered on your JOBFLEX admin account",
                      "A new passkey was registered through account recovery"
                      + (f" and {revoked} old passkey(s) were revoked." if revoked else "."))
            return _json_ok(redirect=url_for("admin"))
        state["passkey_done"] = True
        session[ENROLL_KEY] = state
        return _json_ok(next="totp")

    @bp.post("/api/enroll/totp/verify")
    def enroll_totp_verify():
        state, admin = _enroll_state()
        if _enroll_step(state, admin) != "totp":
            return _json_fail("Register your passkey first.", 409)
        if not aa.ip_rate_ok("enroll-totp", 10):
            return _json_fail("Too many attempts. Wait a minute.", 429)
        code = _body().get("code")
        counter_ok = aa.verify_admin_totp(admin, code, pending=True)
        if not counter_ok:
            aa.audit("totp-enroll-failed", admin=admin, status="failure")
            return _json_fail("That code is not valid. Enter the current 6-digit code from your authenticator app.", 401)
        mode = state["mode"]
        if mode == "setup":
            try:
                aa.mark_initialized(admin)                 # ATOMIC - only one first registration can ever win
            except Conflict:
                aa.delete_admin_completely(admin)
                session.pop(ENROLL_KEY, None)
                aa.audit("setup-race-lost", status="denied", email=admin["email"])
                return _json_fail("Initial registration is permanently closed.", 403)
        elif mode == "invite":
            rec = aa.store().get("Invites", "i", state.get("invite_id") or "-")
            try:
                if not rec:
                    raise Conflict("gone")
                aa.store().delete("Invites", "i", rec["_rk"], etag=rec["_etag"])
            except Conflict:
                session.pop(ENROLL_KEY, None)
                return _json_fail("This invitation was already used.", 410)
        holder = {}

        def mutate(a):
            a["totp_enc"] = a.get("totp_pending_enc") or admin["totp_pending_enc"]
            a["totp_pending_enc"] = None
            a["totp_last_counter"] = admin.get("totp_last_counter", -1)
            if mode in ("setup", "invite"):
                a["status"] = "active"
                a["activated_at"] = aa.now_ts()
                a["invite_id"] = None
                aa.start_access(a)                          # a guest's 12 / 24 hours start now
                holder["codes"] = aa.issue_recovery_codes(a)
        admin = aa.update_admin(admin["id"], mutate)
        if mode == "recover":
            admin = aa.revoke_all_sessions(admin["id"])
        aa.start_admin_session(admin, f"{mode}-enrollment")
        if mode == "setup":
            aa.audit("initial-setup-completed", admin=admin, role="super_admin")
            aa.audit("totp-enrolled", admin=admin)
        elif mode == "invite":
            aa.audit("admin-activated", admin=admin, role=admin.get("role"), access=admin.get("access"))
            aa.notify_super_admins("JOBFLEX admin access started",
                                   f"{admin['email']} finished 2FA setup and is now signed in to the admin area.",
                                   exclude=admin["id"])
            aa.audit("totp-enrolled", admin=admin)
        else:
            aa.audit("recovery-completed", admin=admin, replaced="totp")
            aa.notify(admin, "Authenticator app replaced on your JOBFLEX admin account",
                      "Your authenticator app was re-enrolled through account recovery.")
        return _json_ok(recovery_codes=holder.get("codes"), redirect=url_for("admin"))

    # ---------------------------------------------------------------------------------- login ----
    @bp.get("/login")
    def login():
        if aa.is_admin():
            return redirect(url_for("admin"))
        return render_template("admin_auth/login.html")

    @bp.post("/api/login/options")
    def login_options():
        if aa.ip_locked():
            return _json_fail("Too many failed attempts. Try again in 15 minutes.", 429)
        options, handle = aa.authentication_options("login")
        aa.drop_challenge(session.get("adm_login"))
        session["adm_login"] = handle
        return _json_ok(options=options)

    @bp.post("/api/login/passkey")
    def login_passkey():
        if aa.ip_locked():
            return _json_fail("Too many failed attempts. Try again in 15 minutes.", 429)
        try:
            admin, cred = aa.verify_authentication(_body().get("credential"), session.pop("adm_login", None), "login")
        except aa.AdminError as exc:
            if exc.extra.get("admin_id"):
                aa.record_admin_failure(exc.extra["admin_id"], "passkey")
            else:
                aa.ip_fail()
                aa.audit("login-failed", status="failure", factor="passkey", reason=exc.message)
            return _json_fail(exc.message, exc.status, restart=True)
        if admin.get("status") != "active":
            aa.audit("login-blocked", admin=admin, status="denied", reason=f"status={admin.get('status')}")
            return _json_fail("This administrator account is not active.", 403, restart=True)
        if aa.access_ended(admin):
            aa.audit("login-blocked", admin=admin, status="denied", reason="access time over")
            return _json_fail(aa.ACCESS_OVER, 403, restart=True)
        if aa.admin_locked(admin):
            aa.audit("login-locked", admin=admin, status="denied")
            return _json_fail("This account is temporarily locked. Try again later.", 429, restart=True)
        aa.drop_challenge(session.get("adm_pending"))
        session["adm_pending"] = aa.new_challenge("login-2fa", ttl=aa.PENDING_TIMEOUT, admin_id=admin["id"],
                                                  cred_id=cred["_rk"], attempts=0)
        aa.audit("login-passkey-ok", admin=admin, passkey=cred.get("name"))
        return _json_ok(next="totp", name=admin.get("name"))

    def _pending():
        rec = aa.peek_challenge(session.get("adm_pending"), "login-2fa")
        if not rec:
            session.pop("adm_pending", None)
            raise aa.AdminError("That took too long. Start again with your passkey.", 401)
        admin = aa.get_admin(rec.get("admin_id"))
        if not admin or admin.get("status") != "active" or aa.access_ended(admin):
            aa.drop_challenge(session.pop("adm_pending", None))
            raise aa.AdminError("This administrator account is not active.", 403)
        if aa.admin_locked(admin):
            aa.drop_challenge(session.pop("adm_pending", None))
            raise aa.AdminError("This account is temporarily locked. Try again later.", 429)
        return rec, admin

    def _second_factor_failed(rec, admin, factor):
        rec["attempts"] = int(rec.get("attempts") or 0) + 1
        try:
            aa.update_challenge(rec)
        except StoreError:
            pass
        aa.record_admin_failure(admin["id"], factor)
        if rec["attempts"] >= aa.MAX_TOTP_ATTEMPTS:
            aa.drop_challenge(session.pop("adm_pending", None))
            return _json_fail("Too many wrong codes. Start again with your passkey.", 401, restart=True)
        return None

    @bp.post("/api/login/totp")
    def login_totp():
        try:
            rec, admin = _pending()
        except aa.AdminError as exc:
            return _json_fail(exc.message, exc.status, restart=True)
        if aa.verify_admin_totp(admin, _body().get("code")):
            if not aa.consume_challenge(session.pop("adm_pending", None), "login-2fa"):
                return _json_fail("That took too long. Start again with your passkey.", 401, restart=True)
            aa.start_admin_session(admin, "passkey+totp")
            aa.audit("login-success", admin=admin)
            return _json_ok(redirect=url_for("admin"))
        aa.audit("login-totp-failed", admin=admin, status="failure")
        return _second_factor_failed(rec, admin, "totp") or \
            _json_fail("That code is not valid. Enter the current 6-digit code from your authenticator app.", 401)

    @bp.post("/api/login/recovery")
    def login_recovery():
        """Lost authenticator app: passkey (already verified) + one recovery code -> re-enroll TOTP."""
        try:
            rec, admin = _pending()
        except aa.AdminError as exc:
            return _json_fail(exc.message, exc.status, restart=True)
        updated = aa.use_recovery_code(admin["id"], _body().get("code"))
        if not updated:
            aa.audit("recovery-code-failed", admin=admin, status="failure")
            return _second_factor_failed(rec, admin, "recovery-code") or _json_fail("That recovery code is not valid.", 401)
        aa.consume_challenge(session.pop("adm_pending", None), "login-2fa")
        session[ENROLL_KEY] = {"mode": "recover", "need": "totp", "admin_id": admin["id"],
                               "exp": aa.now_ts() + 10 * 60}
        updated["totp_pending_enc"] = None
        aa.save_admin(updated)
        aa.audit("recovery-code-used", admin=updated, flow="lost-authenticator",
                 remaining=aa.public_admin(updated)["recovery_left"])
        aa.notify(updated, "Recovery code used on your JOBFLEX admin account",
                  "A recovery code was used to replace your authenticator app. If this was not you, contact the "
                  "main admin immediately.")
        aa.notify_super_admins("JOBFLEX admin recovery", f"{updated['email']} used a recovery code (lost authenticator).",
                               exclude=updated["id"])
        return _json_ok(redirect=url_for("adminauth.enroll"))

    @bp.get("/recover")
    def recover():
        return render_template("admin_auth/recover.html")

    @bp.post("/api/recover/lost-passkey")
    def recover_lost_passkey():
        """Lost passkey device: email + current TOTP + one recovery code -> register a new passkey."""
        if aa.ip_locked():
            return _json_fail("Too many failed attempts. Try again in 15 minutes.", 429)
        body = _body()
        generic = "Those details are not correct."
        try:
            email = aa.normalise_email(body.get("email"))
        except aa.AdminError:
            aa.ip_fail()
            return _json_fail(generic, 401)
        admin = aa.get_admin_by_email(email)
        if not admin or admin.get("status") != "active" or aa.access_ended(admin):
            admin_crypto.check_recovery_code(auth_common.DUMMY_HASH, "x" * 12)   # same work as a real check
            aa.ip_fail()
            aa.audit("recovery-failed", status="failure", email=email, reason="unknown-or-inactive")
            return _json_fail(generic, 401)
        if aa.admin_locked(admin):
            return _json_fail("This account is temporarily locked. Try again later.", 429)
        if not aa.verify_admin_totp(admin, body.get("totp")):
            aa.record_admin_failure(admin["id"], "recovery-totp")
            return _json_fail(generic, 401)
        updated = aa.use_recovery_code(admin["id"], body.get("recovery_code"))
        if not updated:
            aa.record_admin_failure(admin["id"], "recovery-code")
            return _json_fail(generic, 401)
        session[ENROLL_KEY] = {"mode": "recover", "need": "passkey", "admin_id": admin["id"],
                               "exp": aa.now_ts() + 10 * 60}
        aa.audit("recovery-code-used", admin=updated, flow="lost-passkey",
                 remaining=aa.public_admin(updated)["recovery_left"])
        aa.notify(updated, "Recovery code used on your JOBFLEX admin account",
                  "A recovery code was used to register a new passkey. If this was not you, contact the main admin "
                  "immediately.")
        aa.notify_super_admins("JOBFLEX admin recovery", f"{updated['email']} used a recovery code (lost passkey).",
                               exclude=updated["id"])
        return _json_ok(redirect=url_for("adminauth.enroll"))

    @bp.post("/logout")
    def logout():
        admin = aa.current_admin()
        if not auth_common.csrf_failed() and admin:
            aa.audit("logout", admin=admin)
            aa.end_session()
            session.clear()
        return redirect(url_for("index"))

    # ----------------------------------------------------------------------------------- reauth ----
    @bp.post("/api/reauth/options")
    @admin_api()
    def reauth_options(admin):
        options, handle = aa.authentication_options("reauth", admin)
        session["adm_reauth"] = handle
        return _json_ok(options=options)

    @bp.post("/api/reauth/verify")
    @admin_api()
    def reauth_verify(admin):
        try:
            aa.verify_authentication(_body().get("credential"), session.pop("adm_reauth", None), "reauth",
                                     expected_admin=admin)
        except aa.AdminError as exc:
            aa.record_admin_failure(admin["id"], "reauth")
            return _json_fail(exc.message, exc.status)
        aa.mark_reauth()
        aa.audit("reauthenticated", admin=admin)
        return _json_ok()

    # --------------------------------------------------------------------------- my security ----
    @bp.get("/security")
    @admin_page()
    def security(admin):
        return render_template("admin_auth/security.html", **_page_ctx(admin),
                               creds=[aa.public_credential(c) for c in aa.list_credentials(admin["id"])])

    @bp.post("/api/security/passkeys/options")
    @admin_api(reauth=True)
    def add_passkey_options(admin):
        options, handle = aa.registration_options(admin, "add-passkey")
        session["adm_add"] = handle
        return _json_ok(options=options)

    @bp.post("/api/security/passkeys/verify")
    @admin_api(reauth=True)
    def add_passkey_verify(admin):
        body = _body()
        aa.verify_registration(admin, body.get("credential"), session.pop("adm_add", None), "add-passkey",
                               body.get("name"))
        aa.audit("passkey-registered", admin=admin, flow="add-device")
        aa.notify(admin, "New passkey added to your JOBFLEX admin account",
                  "A new passkey was added to your account. If this was not you, revoke it and contact the main admin.")
        return _json_ok()

    @bp.post("/api/security/passkeys/<cred_id>/revoke")
    @admin_api(reauth=True)
    def revoke_own_passkey(admin, cred_id):
        creds = aa.list_credentials(admin["id"])
        if not any(c["_rk"] == cred_id for c in creds):
            return _json_fail("Passkey not found.", 404)
        if len(creds) <= 1:
            return _json_fail("Add another passkey before revoking your last one.", 409)
        aa.revoke_credential(admin["id"], cred_id)
        aa.audit("passkey-revoked", admin=admin, target=admin["email"])
        aa.notify(admin, "Passkey revoked on your JOBFLEX admin account", "A passkey was removed from your account.")
        return _json_ok()

    @bp.post("/api/security/recovery-codes")
    @admin_api(reauth=True)
    def regenerate_codes(admin):
        holder = {}

        def mutate(a):
            holder["codes"] = aa.issue_recovery_codes(a)
        aa.update_admin(admin["id"], mutate)
        aa.audit("recovery-codes-regenerated", admin=admin)
        aa.notify(admin, "New recovery codes generated", "Your previous JOBFLEX admin recovery codes no longer work.")
        return _json_ok(recovery_codes=holder["codes"])

    @bp.post("/api/security/sessions/revoke-all")
    @admin_api(reauth=True)
    def revoke_sessions(admin):
        admin = aa.revoke_all_sessions(admin["id"])
        aa.start_admin_session(admin, "session-rotation")
        aa.audit("sessions-revoked", admin=admin)
        return _json_ok()

    # ---------------------------------------------------------------------- admin management ----
    @bp.get("/admins")
    @admin_page("admins.manage")
    def admins(admin):
        everyone = [a for a in aa.list_admins() if a.get("status") != "setup_pending"]
        live, rows = aa.session_counts(everyone), []
        for a in everyone:
            row = aa.public_admin(a, with_credentials=True)
            row["sessions"] = live.get(a["id"], 0)
            rec = aa.store().get("Invites", "i", a["invite_id"]) if a.get("invite_id") else None
            row["link"] = None
            if rec and aa.invite_live(rec):
                row["link"] = {"opened": bool(rec.get("claim")), "expires": rec.get("expires")}
            rows.append(row)
        assignable = sorted(set(aa.PERMISSIONS) - aa.MAIN_ADMIN_ONLY)
        return render_template("admin_auth/admins.html", **_page_ctx(admin), admins=rows, roles=aa.ROLES,
                               permissions=aa.PERMISSIONS, assignable=assignable,
                               link_times=aa.LINK_TIMES, access_times=aa.ACCESS_TIMES, max_main=aa.MAX_SUPER_ADMINS,
                               main_count=sum(1 for r in rows if r["role"] == "super_admin"))

    def _target(actor, admin_id):
        target = aa.get_admin(admin_id)
        if not target or target.get("status") == "setup_pending":
            raise aa.AdminError("Administrator not found.", 404)
        if target["id"] == actor["id"]:
            raise aa.AdminError("Use the Security page to manage your own account.", 403)
        if target.get("role") == "super_admin" and actor.get("role") != "super_admin":
            raise aa.AdminError("Only a main admin can manage another main admin.", 403)
        if actor.get("role") != "super_admin" and not aa.effective_permissions(target) <= aa.effective_permissions(actor):
            raise aa.AdminError("This administrator has permissions you do not have. Ask a main admin.", 403)
        return target

    def _checked_access(actor, role, permissions):
        if role not in aa.ROLES:
            raise aa.AdminError("Unknown role.")
        wanted = permissions if isinstance(permissions, list) else []
        if role != "super_admin" and aa.MAIN_ADMIN_ONLY & {p for p in wanted if isinstance(p, str)}:
            raise aa.AdminError("Only main admins can manage administrators.", 403)
        return aa.clean_permissions([p for p in wanted if isinstance(p, str)])

    def _times(body, role, access_default="12h"):
        """(link time, access time) chosen by the main admin. Unknown values are refused, never guessed."""
        link, access = body.get("link_time") or "5m", body.get("access_time") or access_default
        if link not in aa.LINK_TIMES or access not in aa.ACCESS_TIMES:
            raise aa.AdminError("Choose one of the listed times.")
        if role == "super_admin" and link == "permanent":
            raise aa.AdminError("A main admin link must have a time limit. Choose 5 minutes or 1 day.")
        return link, access

    def _link_result(target, token, actor, link):
        url, label = aa.invite_url(token), aa.LINK_TIMES[link][0]
        mode = aa.access_mode(target)
        access = aa.ACCESS_TIMES[mode][0] if mode else "main admin"
        emailed = aa._send(target["email"], "Your JOBFLEX admin access link",
                           f"Hello {target.get('name')},\n\n{actor.get('name')} gave you access to the JOBFLEX admin "
                           f"area.\nLink time limit: {label}\nAccess time: {access}\n\nOpen this link on your own "
                           f"device. It works once:\n\n{url}\n\nYou will set up your own passkey and authenticator "
                           "app. If you were not expecting this, ignore this email.")
        aa.notify_super_admins("JOBFLEX admin link created",
                               f"{actor['email']} created an admin link for {target['email']} (link: {label}, access: "
                               f"{access}). If you did not expect this, cancel it on the Administrators page.",
                               exclude=actor["id"])
        return _json_ok(invite_url=url, emailed=emailed, link_label=label, access_label=access,
                        main_admin=mode is None)

    @bp.post("/api/admins/invite")
    @admin_api("admins.manage", reauth=True)
    def invite_admin(admin):
        body = _body()
        role = body.get("role") or "admin"
        perms = _checked_access(admin, role, body.get("permissions"))
        link, access = _times(body, role)
        if role == "super_admin":
            aa.check_main_admin_slot()
        target = aa.create_admin(body.get("email"), body.get("name"), role, perms, "invited", admin["id"], access)
        if role == "super_admin" and len(aa.main_admins()) > aa.MAX_SUPER_ADMINS:      # two requests at once
            aa.delete_admin_completely(target)
            raise aa.AdminError(f"There can only be {aa.MAX_SUPER_ADMINS} main admins.", 409)
        token = aa.create_invite(target, admin["id"], aa.LINK_TIMES[link][1])
        aa.save_admin(target)
        aa.audit("admin-invited", admin=admin, target=target["email"], role=role, permissions=",".join(perms),
                 link_time=link, access_time=target.get("access") or "main admin")
        return _link_result(target, token, admin, link)

    @bp.post("/api/admins/<admin_id>/resend-invite")
    @admin_api("admins.manage", reauth=True)
    def resend_invite(admin, admin_id):
        target = _target(admin, admin_id)
        if target.get("status") != "invited":
            return _json_fail("This administrator has already registered. Use Reset sign-in instead.", 409)
        link, access = _times(_body(), target.get("role"), aa.access_mode(target))
        holder = {}

        def mutate(a):
            if a.get("role") != "super_admin":
                a["access"] = access
            holder["token"] = aa.create_invite(a, admin["id"], aa.LINK_TIMES[link][1])
        target = aa.update_admin(target["id"], mutate)
        aa.audit("admin-invite-resent", admin=admin, target=target["email"], link_time=link)
        return _link_result(target, holder["token"], admin, link)

    @bp.post("/api/admins/<admin_id>/cancel-link")
    @admin_api("admins.manage", reauth=True)
    def cancel_link(admin, admin_id):
        target = _target(admin, admin_id)
        if target.get("status") != "invited":
            return _json_fail("This person has no open link.", 409)
        aa.update_admin(target["id"], aa.cancel_invite)
        aa.audit("admin-link-cancelled", admin=admin, target=target["email"])
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/sign-out")
    @admin_api("admins.manage", reauth=True)
    def sign_out_admin(admin, admin_id):
        target = _target(admin, admin_id)
        aa.revoke_all_sessions(target["id"])
        aa.audit("admin-signed-out", admin=admin, target=target["email"])
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/access-time")
    @admin_api("admins.manage", reauth=True)
    def set_access_time(admin, admin_id):
        """Give a registered guest a new 12 h / 24 h / permanent period, counted from now."""
        target = _target(admin, admin_id)
        mode = _body().get("access_time")
        if mode not in aa.ACCESS_TIMES:
            return _json_fail("Choose one of the listed times.")
        if target.get("role") == "super_admin" or target.get("status") != "active":
            return _json_fail("Only active guest admins have an access time.", 409)
        aa.update_admin(target["id"], lambda a: aa.start_access(a, mode))
        aa.audit("admin-access-time-changed", admin=admin, target=target["email"], access_time=mode)
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/status")
    @admin_api("admins.manage", reauth=True)
    def set_status(admin, admin_id):
        target = _target(admin, admin_id)
        active = bool(_body().get("active"))
        if target.get("status") not in ("active", "disabled"):
            return _json_fail("Only registered administrators can be activated or deactivated.", 409)
        if not active and target.get("role") == "super_admin" and not aa.active_super_admins(exclude=target["id"]):
            return _json_fail("The last active main admin cannot be deactivated.", 409)

        def mutate(a):
            a["status"] = "active" if active else "disabled"
            a["epoch"] = int(a.get("epoch") or 0) + 1              # ends every session immediately
        aa.update_admin(target["id"], mutate)
        aa.audit("admin-activated" if active else "admin-deactivated", admin=admin, target=target["email"])
        aa.notify(target, "Your JOBFLEX admin access changed",
                  f"Your administrator account was {'re-activated' if active else 'deactivated'} by {admin.get('name')}.")
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/access")
    @admin_api("admins.manage", reauth=True)
    def set_access(admin, admin_id):
        """Change what a guest may do. Roles never change here: a second main admin gets their own link."""
        target = _target(admin, admin_id)
        if target.get("role") == "super_admin":
            return _json_fail("Main admins always have full access.", 409)
        body = _body()
        if body.get("role") not in (None, "admin"):
            return _json_fail("Create a main admin link instead of changing a guest into a main admin.", 409)
        perms = _checked_access(admin, "admin", body.get("permissions"))
        before = ",".join(sorted(aa.effective_permissions(target)))

        def mutate(a):
            a["permissions"] = perms
        target = aa.update_admin(target["id"], mutate)
        aa.audit("admin-permissions-changed", admin=admin, target=target["email"], old_permissions=before,
                 new_permissions=",".join(sorted(aa.effective_permissions(target))))
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/reset")
    @admin_api("admins.manage", reauth=True)
    def reset_admin(admin, admin_id):
        target = _target(admin, admin_id)
        link, access = _times(_body(), target.get("role"), aa.access_mode(target))
        target, token = aa.reset_enrollment(target["id"], admin["id"], aa.LINK_TIMES[link][1], access)
        aa.audit("admin-enrollment-reset", admin=admin, target=target["email"], link_time=link)
        aa.notify(target, "Your JOBFLEX admin sign-in was reset",
                  "All your passkeys, your authenticator app and recovery codes were removed by "
                  f"{admin.get('name')}. Use the new link to register again.")
        return _link_result(target, token, admin, link)

    @bp.post("/api/admins/<admin_id>/passkeys/<cred_id>/revoke")
    @admin_api("admins.manage", reauth=True)
    def revoke_admin_passkey(admin, admin_id, cred_id):
        target = _target(admin, admin_id)
        if not aa.revoke_credential(target["id"], cred_id):
            return _json_fail("Passkey not found.", 404)
        aa.revoke_all_sessions(target["id"])
        aa.audit("passkey-revoked", admin=admin, target=target["email"])
        aa.notify(target, "A passkey was revoked on your JOBFLEX admin account",
                  f"{admin.get('name')} revoked one of your passkeys and signed you out everywhere.")
        return _json_ok()

    @bp.post("/api/admins/<admin_id>/remove")
    @admin_api("admins.manage", reauth=True)
    def remove_admin(admin, admin_id):
        target = _target(admin, admin_id)
        if target.get("role") == "super_admin" and not aa.active_super_admins(exclude=target["id"]):
            return _json_fail("The last main admin cannot be removed.", 409)
        aa.delete_admin_completely(target)
        aa.audit("admin-removed", admin=admin, target=target["email"], role=target.get("role"))
        return _json_ok()

    # ------------------------------------------------------------------------------------ audit ----
    @bp.get("/audit")
    @admin_page("audit.view")
    def audit_log(admin):
        action = (request.args.get("action") or "").strip()[:80]
        events = aa.list_audit(months=3, limit=1000)
        if action:
            events = [e for e in events if e.get("action") == action]
        return render_template("admin_auth/audit.html", **_page_ctx(admin), events=events[:500], action=action,
                               actions=sorted({e.get("action") for e in events if e.get("action")}),
                               fmt=lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(float(ts or 0))))

    # --------------------------------------------------------------- response hooks (whole app) ----
    @bp.after_app_request
    def _cookie(resp):
        if request.path.startswith(f"/{admin_path}"):
            resp.headers["Cache-Control"] = "no-store"            # nothing left behind in browser or proxy caches
            resp.headers["Referrer-Policy"] = "same-origin"       # the private address is never sent to other sites
        return aa.apply_cookie(resp)

    return bp
