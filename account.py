"""Pages that work the same way for both account types: the sign-in check and account settings.

Addresses start with the role (/seeker/... or /employer/...), so a link in an email always opens the right login.
"""
from functools import wraps

from flask import Blueprint, flash, redirect, render_template, request, url_for

import auth_common
from db import get_db
from employer_auth import current_employer
from seeker_auth import current_seeker

bp = Blueprint("account", __name__)
ROLES = "<any(seeker,employer):role>"


@bp.before_request
def _check_csrf():
    if request.method == "POST" and auth_common.csrf_failed():
        return auth_common.csrf_bounce("index")


def signed_in(view):
    """Pass the signed-in account's row to the view as `me`, or ask for the login that matches the address."""
    @wraps(view)
    def wrapped(role, **kwargs):
        me = current_employer() if role == "employer" else current_seeker()
        if not me:
            flash("Log in to continue.", "info")
            return redirect(url_for(f"{role}.login", next=request.full_path.rstrip("?") if request.method == "GET" else None))
        if role == "employer" and not me["onboarding_complete"]:
            return redirect(url_for("employer.setup", next=request.path))
        return view(role=role, me=me, **kwargs)
    return wrapped


# ------------------------------------------------------------- settings --
@bp.get(f"/{ROLES}/account")
@signed_in
def settings(role, me):
    return render_template("account/settings.html", role=role, me=me,
                           email_on=me.get("email_notifications") is not False)


@bp.post(f"/{ROLES}/account/emails")
@signed_in
def save_emails(role, me):
    on = request.form.get("email_notifications") == "on"
    try:
        get_db().table(f"{role}s").update({"email_notifications": on}).eq("id", me["id"]).execute()
        flash("Email notifications are on." if on else "Email notifications are off.", "success")
    except Exception:           # column missing until migration_008 has been run
        flash("We couldn't save that right now. Please try again later.", "error")
    return redirect(url_for("account.settings", role=role))


@bp.post(f"/{ROLES}/account/password/reset")
@signed_in
def send_password_link(role, me):
    auth_common.request_password_reset(me["email"], f"{role}.reset_password")
    flash("Check your email for a link to choose a new password.", "success")
    return redirect(url_for("account.settings", role=role))
