"""Notifications (the bell) and messages between an employer and someone who applied to one of their jobs.

A conversation belongs to one application: only the applicant and the employer who owns the job can open it.
Needs supabase/migration_008; until it has been run both lists are simply empty.
"""
import logging
from datetime import datetime, timezone

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

import auth_common
import data
import encryption
import job_store
import security
import seeker_store
from account import ROLES, signed_in
from db import get_db

log = logging.getLogger(__name__)
bp = Blueprint("inbox", __name__)
MAX_MESSAGE = 2000


@bp.before_request
def _check_csrf():
    if request.method == "POST" and auth_common.csrf_failed():
        return auth_common.csrf_bounce("index")


def _now():
    return datetime.now(timezone.utc).isoformat()


# -------------------------------------------------------- notifications --
def _unread(role, account_id):
    return get_db().table("notifications").select("kind,link").eq(f"{role}_id", account_id).is_("read_at", "null")


def unread_counts(role, account_id):
    """{"bell": n, "messages": n} for the badges in the top bar."""
    try:
        kinds = [r["kind"] for r in _unread(role, account_id).limit(200).execute().data or []]
    except Exception as exc:
        log.info("Notifications not available (%s)", type(exc).__name__)
        kinds = []
    messages = kinds.count("message")
    return {"bell": len(kinds) - messages, "messages": messages}


def notify(role, account_id, kind, title, body="", link="", application_id=None, once=False,
           email_only=""):
    """Add a notification and email it. Never raises: the action it reports has already happened.
    once=True: skip it while an earlier one with the same link is still unread (no flood of emails).
    email_only: extra text for the email.
    Texts must not contain people's names or private details: they are stored unencrypted."""
    if not account_id:
        return                                              # sample jobs have no employer account
    try:
        if once and _unread(role, account_id).eq("link", link).limit(1).execute().data:
            return
        get_db().table("notifications").insert({
            f"{role}_id": account_id, "kind": kind, "title": title[:200], "body": body[:500], "link": link,
            "application_id": application_id}).execute()
    except Exception as exc:
        log.warning("Notification not saved (%s). Run supabase/migration_008.", type(exc).__name__)
    try:
        rows = get_db().table(f"{role}s").select("*").eq("id", account_id).limit(1).execute().data
        if rows and rows[0].get("email_notifications") is not False and not rows[0].get("is_demo"):
            base = auth_common.public_base()
            text = "\n\n".join(filter(None, [
                "Hello,", body or title, email_only,
                f"Open JOBFLEX: {base}{link}" if base else "Log in to JOBFLEX to see it.",
                "You can turn these emails off" + (f": {base}/{role}/account" if base else " in your account settings.")]))
            auth_common.in_background(auth_common.send_email, rows[0]["email"], title, text)
    except Exception as exc:
        log.warning("Notification email not sent (%s)", type(exc).__name__)


def _mark_read(role, account_id, **match):
    query = get_db().table("notifications").update({"read_at": _now()}).eq(f"{role}_id", account_id).is_("read_at", "null")
    for column, value in match.items():
        query = query.eq(column, value)
    query.execute()


@bp.get(f"/{ROLES}/notifications")
@signed_in
def notifications(role, me):
    try:
        rows = [r for r in get_db().table("notifications").select("*").eq(f"{role}_id", me["id"])
                .order("id", desc=True).limit(100).execute().data or [] if r["kind"] != "message"]
        for kind in {r["kind"] for r in rows if not r["read_at"]}:
            _mark_read(role, me["id"], kind=kind)
    except Exception as exc:
        log.warning("Notifications not available (%s)", type(exc).__name__)
        rows = []
    return render_template("inbox/notifications.html", role=role, rows=rows)


# ------------------------------------------------------------- messages --
def conversation_link(role, application_id):
    return f"/{role}/messages/{application_id}"


def _conversation(role, me, application_id):
    """(application, job) if this account is part of the conversation, else None."""
    if role == "seeker":
        application = seeker_store.get_application(me["id"], application_id)
    else:
        application = job_store.applicant_for_employer(me, application_id)
    job = data.get_job(application["job_id"]) if application else None
    return (application, job) if job else None


def _messages(application_ids):
    """Messages of these applications, oldest first."""
    out = []
    for start in range(0, len(application_ids), 200):       # ids travel in the URL, so ask in short batches
        ids = application_ids[start:start + 200]
        out += job_store._all_rows(lambda: get_db().table("messages").select("*").in_("application_id", ids).order("id"))
    return [encryption.decrypt_row("messages", m) for m in out]


def _people(role, me):
    """{application id: who the conversation is with} for this account."""
    if role == "employer":
        return {c["id"]: {"name": c["name"], "job": c["job_title"], "initials": c["avatar_initials"]}
                for c in job_store.candidates_for_employer(me)}
    out = {}
    for application in seeker_store.get_applications(me["id"]):
        if job := data.get_job(application["job_id"]):
            out[application["id"]] = {"name": job["company"], "job": job["title"], "initials": job["company_initials"]}
    return out


@bp.get(f"/{ROLES}/messages")
@signed_in
def messages(role, me):
    people = _people(role, me)
    try:
        latest = {m["application_id"]: m for m in _messages(list(people))}
        unread = {r["link"] for r in _unread(role, me["id"]).eq("kind", "message").execute().data or []}
    except Exception as exc:
        log.warning("Messages not available (%s)", type(exc).__name__)
        latest, unread = {}, set()
    rows = [{**people[i], "id": i, "last": m, "unread": conversation_link(role, i) in unread}
            for i, m in sorted(latest.items(), key=lambda item: -item[1]["id"])]
    return render_template("inbox/messages.html", role=role, rows=rows)


@bp.route(f"/{ROLES}/messages/<int:application_id>", methods=["GET", "POST"])
@signed_in
def conversation(role, me, application_id):
    found = _conversation(role, me, application_id)
    if not found:
        abort(404)
    application, job = found
    here = url_for("inbox.conversation", role=role, application_id=application_id)
    draft = ""
    if request.method == "POST":
        draft = (request.form.get("body") or "").replace("\r\n", "\n").strip()
        if not draft:
            flash("Write a message first.", "error")
        elif len(draft) > MAX_MESSAGE:
            flash(f"Messages can have up to {MAX_MESSAGE:,} characters.", "error")
        elif security.too_often(("message", role, me["id"]), 20):
            flash("You're sending messages too quickly. Please wait a minute.", "error")
        else:
            try:
                get_db().table("messages").insert(encryption.encrypt_row("messages", {
                    "application_id": application_id, "sender": role, "body": draft})).execute()
            except Exception as exc:
                log.error("Message not saved (%s)", type(exc).__name__)
                flash("Your message was not sent. Please try again.", "error")
            else:
                other = "seeker" if role == "employer" else "employer"
                notify(other, application["seeker_id"] if other == "seeker" else job.get("employer_id"), "message",
                       f"New message about {job['title']}", f"You have a new message about the {job['title']} job.",
                       conversation_link(other, application_id), application_id, once=True)
                return redirect(here)
    try:
        thread = _messages([application_id])
        _mark_read(role, me["id"], link=conversation_link(role, application_id))
    except Exception as exc:
        log.warning("Messages not available (%s)", type(exc).__name__)
        thread = []
    person = _people(role, me).get(application_id) or {"name": "Conversation", "job": job["title"], "initials": "?"}
    return render_template("inbox/conversation.html", role=role, thread=thread, person=person, job=job, draft=draft,
                           max_message=MAX_MESSAGE)


# --------------------------------------------- what happened to an application --
def new_application(job):
    notify("employer", job.get("employer_id"), "application", f"New applicant for {job['title']}",
           f"Someone applied for your {job['title']} job. Open your applicants board to see their profile.",
           f"/applicants?job={job['id']}", once=True)


STAGE_NEWS = {
    "Shortlisted": ("You've been shortlisted", "{company} shortlisted you for the {title} job."),
    "Interview": ("Interview invitation", "{company} wants to interview you for the {title} job."),
    "Offer": ("You have a job offer", "{company} wants to offer you the {title} job. Expect to hear from them about "
                                      "the details."),
    "Hired": ("You got the job", "{company} marked you as hired for the {title} job. Congratulations!"),
    "Rejected": ("Update on your application", "{company} has decided not to continue with your application for the "
                                               "{title} job."),
}


def stage_changed(application, job, stage, extra=""):
    """Tell the applicant. Moving someone back to "New" is only the employer tidying their board."""
    if stage in STAGE_NEWS:
        title, body = STAGE_NEWS[stage]
        body = body.format(company=job["company"], title=job["title"])
        notify("seeker", application["seeker_id"], "stage", f"{title}: {job['title']}", f"{body} {extra}".strip(),
               f"/seeker/applications#application-{application['id']}", application["id"])
