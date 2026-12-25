"""
Employer authentication and onboarding.

Routes (all under /employer):
    GET/POST  /register        Create an employer account
    GET/POST  /login           Sign in
    POST      /logout          Sign out
    GET/POST  /setup           Company profile (first-time setup and later edits)
    GET/POST  /forgot          Request a password-reset link
    GET/POST  /reset           Choose a new password (opened from the Supabase email)
    GET       /google          Start "Continue with Google"
    GET       /google/callback Finish "Continue with Google"
"""
import os
import secrets
from functools import wraps

from flask import (Blueprint, current_app, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import generate_password_hash

import auth_common as ac
import db
import validators as v
from auth_common import csrf_token, safe_next  # noqa: F401  (csrf_token is exported to templates)

bp = Blueprint("employer", __name__, url_prefix="/employer")


# Text + routing used by the shared templates in templates/auth/
CFG = {
    "bp": "employer",
    "page_label": "Employer",
    "ask_name": False,
    "register_title": "Create employer account",
    "register_sub": "Join employers around the world hiring great talent.",
    "login_page_title": "Employer login",
    "login_sub": "Sign in to manage your jobs, candidates and company profile.",
    "other_bp": "seeker",
    "other_prompt": "Looking for a job?",
    "other_label": "Create a job seeker account",
    "other_login_label": "Job seeker login",
    # Employer registration uses email/password only; Google is offered on login.
    "show_google_register": False,
}


# ------------------------------------------------------------- helpers --
def current_employer():
    """The signed-in employer row, or None. Cached for the request."""
    if "employer" not in g:
        g.employer = db.get_employer(session.get("employer_id"))
        if g.employer and not ac.session_is_current(g.employer):
            g.employer = None
        if g.employer is None:
            session.pop("employer_id", None)
    return g.employer


def current_company():
    emp = current_employer()
    if not emp:
        return None
    if "company" not in g:
        g.company = db.get_company(emp["id"])
    return g.company


def employer_login_required(view):
    """Require a signed-in employer (company setup may still be incomplete)."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_employer():
            if ac.wants_json():
                return jsonify({"ok": False, "error": "Please log in."}), 401
            flash("Log in to continue.", "info")
            return redirect(url_for("employer.login", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapped


def employer_required(view):
    """Require a signed-in employer who has finished company setup."""
    @wraps(view)
    @employer_login_required
    def wrapped(*args, **kwargs):
        if not current_employer()["onboarding_complete"]:
            if ac.wants_json():
                return jsonify({"ok": False, "error": "Complete your company profile first."}), 403
            return redirect(url_for("employer.setup", next=request.full_path.rstrip("?")))
        return view(*args, **kwargs)
    return wrapped


def _start_session(employer_id):
    session.clear()  # new session on login prevents session fixation
    session["employer_id"] = employer_id
    ac.mark_login()
    session.permanent = True
    db.touch_login(employer_id)


def _after_login(emp, next_url):
    if not emp["onboarding_complete"]:
        return redirect(url_for("employer.setup", next=next_url) if next_url else url_for("employer.setup"))
    return redirect(next_url or url_for("employer_dashboard"))


@bp.before_request
def _check_csrf():
    if request.method == "POST" and ac.csrf_failed():
        return ac.csrf_bounce("employer.login")


# ------------------------------------------------------------ register --
@bp.route("/register", methods=["GET", "POST"])
def register():
    """Create a Supabase Auth employer and send confirmation links to employer login."""
    if current_employer():
        return _after_login(current_employer(), None)

    errors, email = {}, ""
    if request.method == "POST":
        email = v.normalise_email(request.form.get("email"))
        password = request.form.get("password", "")

        if err := v.validate_email(email):
            errors["email"] = err
        if err := v.validate_new_password(password):
            errors["password"] = err

        if not errors:
            try:
                # Do not create another employer record for an email already registered
                # in the JOBFLEX employer table.
                if db.get_employer_by_email(email):
                    errors["email"] = "An employer account with this email already exists. Log in instead."
                else:
                    auth = db.get_auth_client()
                    redirect_to = (
                        os.environ.get("SUPABASE_EMPLOYER_CONFIRM_REDIRECT_URL", "").strip()
                        or ac.external_url("employer.login")
                    )
                    result = auth.auth.sign_up({
                        "email": email,
                        "password": password,
                        "options": {
                            "data": {"role": "employer"},
                            "email_redirect_to": redirect_to,
                        },
                    })
                    user = getattr(result, "user", None)
                    if not user:
                        errors["form"] = "Supabase did not create the account. Check Auth settings and try again."
                    elif getattr(user, "identities", None) == []:
                        # Supabase may return an obfuscated user for an existing Auth email.
                        errors["email"] = "An account with this email may already exist. Try logging in."
                    else:
                        # Create the matching application record so login can identify
                        # this account as an employer. Profile details are collected later.
                        db.create_employer(email, password_hash=None, onboarding_complete=False)
                        flash(
                            "Registration successful. Check your email to confirm your account, "
                            "then return here and log in.",
                            "success",
                        )
                        return redirect(url_for("employer.login"))
            except Exception:
                current_app.logger.exception("Supabase employer registration failed")
                errors["form"] = (
                    "Registration could not be completed. The email may already be registered, "
                    "or Supabase/database configuration needs checking."
                )

    return render_template(
        "auth/register.html", cfg=CFG, errors=errors, email=email, full_name="",
        google_enabled=ac.google_configured(),
    )


# --------------------------------------------------------------- skip demo --
@bp.route("/skip", methods=["GET", "POST"])
def skip():
    """Testing phase bypass: logs in directly as demo employer without credentials."""
    emp = db.get_employer_by_email(DEMO_EMAIL)
    if not emp or not emp.get("onboarding_complete"):
        eid = seed_demo("EmployerDemo123!")
        emp = db.get_employer(eid)
    if emp:
        _start_session(emp["id"])
        session["demo_role"] = "employer"
        flash("Entered as Employer (Test Demo Mode).", "info")
    return redirect(url_for("employer_dashboard"))


# --------------------------------------------------------------- login --
@bp.route("/login", methods=["GET", "POST"])
def login():
    next_url = safe_next(request.values.get("next"))
    existing_employer = current_employer()
    if existing_employer:
        # Even an already signed-in employer must complete setup before dashboard access.
        return _after_login(existing_employer, next_url)
    errors, email = {}, ""
    if request.method == "POST":
        email = v.normalise_email(request.form.get("email"))
        password = request.form.get("password", "")
        if err := v.validate_email(email):
            errors["email"] = err
        if not password:
            errors["password"] = "Enter your password."
        if not errors:
            key = ac.lock_key("employer", email)
            if ac.is_locked(key):
                errors["form"] = "Too many failed attempts. Try again in 15 minutes or reset your password."
            else:
                emp = db.get_employer_by_email(email)
                try:
                    auth = db.get_auth_client()
                    result = auth.auth.sign_in_with_password({"email": email, "password": password})
                    auth_user = getattr(result, "user", None)
                    if auth_user and emp:
                        ac.clear_failures(key)
                        _start_session(emp["id"])
                        return _after_login(emp, next_url)
                    if auth_user and not emp:
                        errors["form"] = "Your Supabase account is not enabled as a JOBFLEX employer. Contact the JOBFLEX administrator."
                    else:
                        errors["form"] = "Incorrect email or password."
                except Exception:
                    ac.record_failure(key)
                    errors["form"] = "Incorrect email or password, or email confirmation is still pending."
    return render_template("auth/login.html", cfg=CFG, errors=errors, email=email, next_url=next_url,
                           google_enabled=ac.google_configured())


@bp.post("/skip")
def skip_login():
    """TEMPORARY: skip login and enter the employer dashboard as the demo employer (remove before launch)."""
    try:
        eid = seed_demo(secrets.token_urlsafe(12) + "7")
    except Exception as exc:  # Supabase not configured / tables missing
        current_app.logger.warning("Employer skip-login failed: %s", exc)
        flash("Skip is unavailable right now. Check your Supabase configuration.", "error")
        return redirect(url_for("employer.login"))
    _start_session(eid)
    return redirect(url_for("employer_dashboard"))


@bp.post("/logout")
def logout():
    session.clear()
    flash("You've been signed out.", "info")
    return redirect(url_for("index"))


# --------------------------------------------------------------- setup --
@bp.route("/setup", methods=["GET", "POST"])
@employer_login_required
def setup():
    emp = current_employer()
    existing = db.get_company(emp["id"])
    editing = bool(emp["onboarding_complete"])
    next_url = safe_next(request.values.get("next"))
    errors = {}

    if request.method == "POST":
        form = request.form
        f = {
            "name": v.clean_text(form.get("company_name"), 100),
            "country": form.get("country", "AU"),
            "registered_name": v.clean_text(form.get("registered_name"), 150),
            "is_registered": form.get("is_registered", "yes") == "yes",
            "abn": (v.digits_only(form.get("abn")) if form.get("country", "AU") == "AU" else v.clean_text(form.get("abn"), 40)),
            "contact_first": v.clean_text(form.get("contact_first"), 50),
            "contact_last": v.clean_text(form.get("contact_last"), 50),
            "phone_country": form.get("phone_country", "AU"),
            "phone": form.get("phone", ""),
        }
        if len(f["name"]) < 2:
            errors["company_name"] = "Enter your company name."
        elif not (existing and db.same_name(existing["name"], f["name"])) and db.company_name_taken(f["name"], emp["id"]):
            errors["company_name"] = "Another employer already uses this company name. Contact us if it is your company."
        if f["country"] not in v.COUNTRY_BY_CODE:
            errors["country"] = "Choose a country."
        if len(f["registered_name"]) < 2:
            errors["registered_name"] = "Enter your registered business name."
        if f["is_registered"] and f["abn"] and f["country"] == "AU" and not v.is_valid_abn(f["abn"]):
            errors["abn"] = "That ABN doesn't look right. Check the 11 digits and try again."
        if not f["is_registered"]:
            f["abn"] = ""
        if not f["contact_first"]:
            errors["contact_first"] = "Enter a first name."
        if not f["contact_last"]:
            errors["contact_last"] = "Enter a last name."
        if f["phone_country"] not in v.COUNTRY_BY_CODE:
            errors["phone"] = "Choose a country code."
        else:
            digits, err = v.normalise_phone(f["phone_country"], f["phone"])
            if err:
                errors["phone"] = err
            f["phone"] = digits

        if not errors:
            db.save_company(emp["id"], {**f, "is_registered": int(f["is_registered"])})
            flash("Company profile saved." if editing else "You're all set. Welcome to JOBFLEX.", "success")
            return redirect(next_url or url_for("employer_dashboard"))
        values = {**f, "phone": form.get("phone", ""), "abn": form.get("abn", "")}
    else:
        values = {
            "name": existing["name"] if existing else "",
            "country": existing["country"] if existing else "AU",
            "registered_name": existing["registered_name"] if existing else "",
            "is_registered": bool(existing["is_registered"]) if existing else True,
            "abn": v.format_abn(existing["abn"]) if existing and existing["abn"] else "",
            "contact_first": existing["contact_first"] if existing else "",
            "contact_last": existing["contact_last"] if existing else "",
            "phone_country": existing["phone_country"] if existing else "AU",
            "phone": existing["phone"] if existing else "",
        }
    return render_template("employer/setup.html", errors=errors, values=values, editing=editing,
                           next_url=next_url, countries=v.COUNTRIES)


# ------------------------------------------------------ password reset --
@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    sent, errors, email = False, {}, ""
    if request.method == "POST":
        email = v.normalise_email(request.form.get("email"))
        if err := v.validate_email(email):
            errors["email"] = err
        else:
            # Employer accounts are provisioned by an administrator; Supabase handles reset email.
            ac.request_password_reset(email, "employer.reset_password")
            sent = True  # same response whether or not the account exists
    return render_template("auth/forgot.html", cfg=CFG, sent=sent, errors=errors, email=email)


@bp.route("/reset", methods=["GET", "POST"])
def reset_password():
    """Landing page of the Supabase reset email: choose a new password (see auth_common)."""
    errors, form = {}, request.form
    access_token = form.get("access_token", "").strip()
    token_hash = (form.get("token_hash") or request.args.get("token_hash") or "").strip()
    invalid = bool(request.args.get("error") or request.args.get("error_code"))
    if request.method == "POST" and not invalid:
        password = form.get("password", "")
        if not access_token and not token_hash:
            invalid = True
        elif err := v.validate_new_password(password):
            errors["password"] = err
        else:
            try:
                ac.complete_password_reset(password, access_token, token_hash)
                session.clear()
                flash("Password updated. Log in with your new password.", "success")
                return redirect(url_for("employer.login"))
            except ac.ResetLinkExpired:
                invalid = True
            except ac.ResetError as exc:
                errors["password"] = str(exc)
                access_token = exc.access_token or access_token
    return render_template("auth/reset.html", cfg=CFG, invalid=invalid, errors=errors, access_token=access_token,
                           token_hash=token_hash), 400 if invalid else 200


# -------------------------------------------------------------- Google --
@bp.get("/google")
def google_start():
    if not ac.google_configured():
        flash("Google sign-in is not configured yet. Check the Supabase URL and public Auth key.", "error")
        return redirect(url_for("employer.login"))
    try:
        target = ac.supabase_google_authorize_url(
            "employer.google_callback", "employer", request.args.get("next")
        )
        return redirect(target)
    except Exception:
        current_app.logger.exception("Could not start Supabase Google OAuth for employer")
        flash("Google sign-in could not start. Check your Supabase configuration and redirect URLs.", "error")
        return redirect(url_for("employer.login"))


@bp.get("/google/callback")
def google_callback():
    next_url = session.pop("supabase_oauth_next", "") or None
    role = session.pop("supabase_oauth_role", None)
    fail = lambda msg: (session.pop("supabase_oauth_verifier", None),
                        flash(msg, "error"), redirect(url_for("employer.login")))[-1]  # noqa: E731

    if request.args.get("error") or request.args.get("error_description"):
        return fail("Google sign-in was cancelled or denied.")
    if role != "employer":
        return fail("Google sign-in session expired. Please try again.")
    code = request.args.get("code", "")
    if not code:
        return fail("Supabase did not return an authorization code. Please try again.")
    try:
        user = ac.supabase_exchange_oauth_code(code)
    except Exception:
        current_app.logger.exception("Supabase Google OAuth callback failed for employer")
        return fail("Google sign-in failed. Check the Supabase provider and redirect URL settings, then try again.")

    email = v.normalise_email(user.get("email"))
    google_sub = ac.google_identity_id(user)
    if not email:
        return fail("Google did not provide an email address.")
    try:
        emp = db.get_employer_by_google_sub(google_sub) if google_sub else None
        emp = emp or db.get_employer_by_email(email)
        if emp:
            if google_sub and not emp.get("google_sub"):
                db.update_employer(emp["id"], google_sub=google_sub)
            employer_id = emp["id"]
        else:
            employer_id = db.create_employer(email, google_sub=google_sub, onboarding_complete=False)
        _start_session(employer_id)
        return _after_login(db.get_employer(employer_id), next_url)
    except Exception:
        current_app.logger.exception("Could not map Supabase OAuth user to a JOBFLEX employer")
        return fail("Google authentication succeeded, but JOBFLEX could not load your employer profile. Contact support.")


# ----------------------------------------------------------- demo seed --
DEMO_EMAIL = "demo@northlane.com.au"


def seed_demo(password):
    """Create (or reset) the Northlane Digital demo account used for client demos."""
    emp = db.get_employer_by_email(DEMO_EMAIL)
    if emp:
        db.update_employer(emp["id"], password_hash=generate_password_hash(password))
        return emp["id"]
    employer_id = db.create_employer(DEMO_EMAIL, password_hash=generate_password_hash(password),
                                     is_demo=True)
    db.save_company(employer_id, {
        "name": "Northlane Digital", "country": "AU", "registered_name": "Northlane Digital Pty Ltd",
        "is_registered": 1, "abn": "51824753556", "contact_first": "Sam", "contact_last": "Carter",
        "phone_country": "AU", "phone": "412345678",
    })
    return employer_id
