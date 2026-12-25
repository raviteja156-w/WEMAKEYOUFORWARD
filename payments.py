"""
Stripe payments (hosted Stripe Checkout).

Security model
* Card details never touch this server: the browser is redirected to Stripe's hosted Checkout page (PCI SAQ-A).
* Prices are taken ONLY from the server (price_plans.py, edited by the admin). The browser sends a plan id, never an
  amount; unknown ids are rejected. The agreed price and days are written into the Checkout Session itself, so an
  admin's later price change never affects a customer who is already paying.
* A purchase is fulfilled only after the server itself confirms it with Stripe:
    - the signed webhook  POST /stripe/webhook  (signature checked with STRIPE_WEBHOOK_SECRET), and/or
    - the success page, which re-fetches the Checkout Session from Stripe with the secret key.
  The ?session_id in the success URL is never trusted on its own; the session must be paid, complete, carry our
  metadata, match the signed-in account and have the exact expected amount + currency.
* The admin's payment list shows a payment as "Paid" only after the signed webhook reported it (confirmed_by =
  webhook). Failed payments and refunds are recorded from the same webhook.
* Fulfilment is idempotent: public.payments.stripe_session_id is UNIQUE, so the webhook and the success page can
  both run (or Stripe can retry) without publishing twice or double-counting revenue.
* A payment is "paid" in public.payments only once it has been applied. If anything fails before that, the webhook
  answers 500 so Stripe sends the event again, and the next attempt continues where the last one stopped.
* JSON endpoints require the CSRF token (X-CSRF-Token header) and a same-origin request.
* Secrets come only from the environment:  STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET  (+ optional
  STRIPE_PUBLISHABLE_KEY, PUBLIC_BASE_URL). Nothing is logged.

When STRIPE_SECRET_KEY is not set, jobs are published without payment in demo mode only (testing); a real site
answers "payments are not available" instead.
"""
import hmac
import logging
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse

from flask import Blueprint, abort, flash, jsonify, redirect, request, session, url_for

import au_time
import auth_common
import data
import job_alerts
import job_store
import price_plans
from db import get_db, schema_missing
from price_plans import PricesUnavailable, number

log = logging.getLogger(__name__)
bp = Blueprint("payments", __name__)

KIND_JOB = "job_package"
KIND_JOB_BULK = "job_bulk"
KINDS = (KIND_JOB, KIND_JOB_BULK)
JOB_CURRENCY = "aud"          # job posts are always charged in Australian dollars

# payments.status while a payment is being applied: "processing:<unix time>", then "paid" or "failed".
WAIT_SECONDS = 5              # the webhook and the success page usually arrive together: let the first one finish
STALE_SECONDS = 300           # "processing" for longer than this means that worker died; another may take over



# ------------------------------------------------------------------ config --
def secret_key():
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def enabled():
    key = secret_key()
    return key.startswith(("sk_live_", "sk_test_", "rk_live_", "rk_test_"))


def free_publishing():
    """Testing only: publish without payment. A real site with a missing or mistyped Stripe key must not give jobs away."""
    return not enabled() and auth_common.demo_enabled()


UNAVAILABLE = "Online payments are not available right now, so this job can't be published yet. It is saved as a draft."


def webhook_secret():
    return (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()


def _minor(amount):
    """Dollars -> cents (Stripe minor units). Zero-decimal currencies are not used by this app."""
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _stripe():
    import stripe                       # imported lazily so the app still starts without the package
    stripe.api_key = secret_key()
    stripe.max_network_retries = 2
    return stripe


def _base_url():
    base = (os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    return base or request.host_url.rstrip("/")


def package(package_id=None, fresh=False):
    """The employer price for this id (missing id -> the standard job post). None = not on sale."""
    return price_plans.job_plan(package_id, fresh=fresh)


def job_price():
    pkg = package()
    return pkg["price"] if pkg else data.JOB_POST_PRICE


def bulk_total(count, pkg=None):
    """Total for `count` jobs, in dollars (Decimal-safe)."""
    return Decimal(str(pkg["price"] if pkg else job_price())) * int(count)


def parse_job_ids(raw, limit=None):
    """Turn a list / comma string of ids into unique positive ints (order kept). Invalid input -> []."""
    limit = limit or data.MAX_BULK_JOBS
    items = raw.split(",") if isinstance(raw, str) else (raw if isinstance(raw, (list, tuple)) else [])
    out = []
    for item in items:
        try:
            value = int(str(item).strip())
        except (TypeError, ValueError):
            return []
        if value <= 0:
            return []
        if value not in out:
            out.append(value)
    return out if 0 < len(out) <= limit else []


# ----------------------------------------------------------- request guards --
def _csrf_ok():
    sent = request.headers.get("X-CSRF-Token") or (request.get_json(silent=True) or {}).get("csrf_token") or ""
    expected = session.get("_csrf", "")
    return bool(sent and expected and hmac.compare_digest(str(sent), expected))


def _same_origin():
    """Reject cross-site POSTs (Origin / Referer must match this host when the browser sends them)."""
    src = request.headers.get("Origin") or request.headers.get("Referer")
    if not src:
        return True
    return urlparse(src).netloc.lower() == request.host.lower()


def guard_json():
    if not _same_origin() or not _csrf_ok():
        abort(403)


# ------------------------------------------------------------ persistence --
class NotApplied(Exception):
    """A paid session could not be applied (yet). Stripe must send it again."""


APPLIED = ("paid", "refunded", "part_refunded")
_DETAILS = ("payment_intent", "confirmed_by", "description", "quantity", "updated_at")     # migration_008_admin_control


def _now():
    return datetime.now(timezone.utc)


def _claim(session_id, kind, amount, cur, employer_id=None, job_id=None, package_id=None, **details):
    """Reserve a paid session for this call. Returns (reservation, None), or (reservation, time) to continue an attempt
    that started then and did not finish, or None if the session was already applied.
    Raises if it cannot be recorded or another worker is still applying it."""
    mine = f"processing:{int(time.time())}"
    row = {
        "stripe_session_id": session_id, "status": mine,
        # A bulk order is several job packages; older databases have no separate kind for it. See "quantity".
        "kind": KIND_JOB if kind == KIND_JOB_BULK else kind,
        "amount": float(amount), "currency": cur, "employer_id": employer_id,
        "job_id": job_id, "package": package_id, "created_at": _now().isoformat(),
    }
    try:
        _insert_payment(row, {**details, "updated_at": _now().isoformat()})
        return mine, None
    except Exception as exc:
        if getattr(exc, "code", None) != "23505":       # 23505 = this session already has a row
            raise
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        rows = get_db().table("payments").select("status,created_at").eq("stripe_session_id", session_id) \
            .limit(1).execute().data
        status = rows[0]["status"] if rows else ""
        if status in APPLIED:
            return None
        started = status.partition(":")[2]
        if status == "failed" or (started.isdigit() and time.time() - int(started) > STALE_SECONDS):
            if _set_status(session_id, status, mine):
                return mine, str(rows[0]["created_at"])
        if time.monotonic() >= deadline:
            raise NotApplied("another worker is applying this payment")
        time.sleep(0.5)


def _insert_payment(row, details):
    try:
        get_db().table("payments").insert({**row, **details}).execute()
    except Exception as exc:
        if not schema_missing(exc):
            raise
        log.error("Payment details not saved in full - run supabase/migration_008_admin_control.sql")
        get_db().table("payments").insert(row).execute()


def _set_status(session_id, old, new):
    """Change the status only if nobody else changed it first. Returns True if this call made the change."""
    return bool(get_db().table("payments").update({"status": new})
                .eq("stripe_session_id", session_id).eq("status", old).execute().data)


def _apply(session_id, kind, amount, cur, action, **details):
    """Run `action(since)` once for this paid session. On failure the payment stays open for the next attempt.
    `since` is when an interrupted earlier attempt started, or None. Returns False if it was already applied."""
    claim = _claim(session_id, kind, amount, cur, **details)
    if not claim:
        return False
    mine, since = claim
    try:
        action(since)
    except Exception:
        try:
            _set_status(session_id, mine, "failed")
        except Exception as exc:                        # still "processing": taken over after STALE_SECONDS
            log.error("Stripe session %s could not be marked as failed (%s)", session_id, type(exc).__name__)
        raise
    _set_status(session_id, mine, "paid")
    return True


def _payment_row(session_id):
    rows = get_db().table("payments").select("*").eq("stripe_session_id", session_id).limit(1).execute().data or []
    return rows[0] if rows else None


def _update_payment(session_id, **values):
    """Details for the admin's payment list; they never decide whether a purchase is applied."""
    try:
        get_db().table("payments").update({**values, "updated_at": _now().isoformat()}) \
            .eq("stripe_session_id", session_id).execute()
    except Exception as exc:
        if not schema_missing(exc):
            raise


def _publish_job(employer_id, job_id, pkg):
    job = job_store.get_job(job_id)
    if not job or job.get("employer_id") != employer_id:
        log.error("Paid session references a job that does not belong to the employer (job %s)", job_id)
        return False
    job_store.go_live(job, pkg.get("days") or 30, package=pkg["id"], featured=bool(pkg.get("featured")), urgent=False)
    return True


def publish_paid_jobs(employer_id, job_ids, pkg, since=None):
    """Publish every job in a paid order and record one order line per job. Returns how many went live.
    since: when an earlier attempt at this same payment started; its jobs do not get the days (or the order) twice."""
    ordered = job_store.ordered_since(job_ids, since) if since else set()
    live = 0
    for job_id in job_ids:
        job = job_store.get_job(job_id) if since else None
        published = bool(job and job.get("employer_id") == employer_id and
                         _at_or_after(job.get("live_from") or job.get("published_at"), since))
        if published or _publish_job(employer_id, job_id, pkg):
            if job_id not in ordered:
                job_store.record_order(employer_id, job_id, pkg)
            live += 1
    if live:
        job_alerts.start()
    return live


def _at_or_after(value, since):
    value, since = au_time.parse(value), au_time.parse(since)
    return bool(value and since and value >= since)


def _plain(obj):
    """StripeObject (not a dict in stripe-python >= 13) -> plain dict."""
    if hasattr(obj, "to_dict"):
        obj = obj.to_dict()
    return {k: (_plain(v) if hasattr(v, "to_dict") else v) for k, v in dict(obj or {}).items()}


def _agreed(md):
    """What the customer agreed to buy: {"id", "name", "price", "days", "featured"}, from the Checkout Session itself.
    Sessions created before prices were editable carry no price; they are held to the built-in one."""
    if md.get("unit"):
        cents, days = int(md["unit"]), int(md.get("days") or 0)
        if cents <= 0 or not md.get("package"):
            return None
        return {"id": md["package"], "name": md.get("plan_name") or "", "price": number(Decimal(cents) / 100),
                "days": days or None, "featured": md.get("featured") == "1"}
    return data.STANDARD_PACKAGE if md.get("package") in (None, "", data.STANDARD_PACKAGE["id"]) else None


def _title(job_id):
    job = job_store.get_job(job_id)
    return job["title"] if job else "job ad that was deleted"


def fulfill(cs, source="return_page"):
    """Verify a Checkout Session object fetched from / signed by Stripe and apply it. Returns (ok, kind).
    ok is True only when the purchase has been applied, by this call or an earlier one.
    source: "webhook" (signature checked) or "return_page"."""
    cs = _plain(cs)
    md = dict(cs.get("metadata") or {})
    sid, kind = cs.get("id"), md.get("kind")
    if cs.get("payment_status") != "paid" or cs.get("status") != "complete" or not sid or kind not in KINDS:
        return False, None
    cur = (cs.get("currency") or "").lower()
    if cur != JOB_CURRENCY:
        log.error("Stripe session %s has unexpected currency", sid)
        return False, None
    try:
        pkg, employer_id = _agreed(md), int(md.get("employer_id"))
        job_ids = parse_job_ids(md.get("job_id" if kind == KIND_JOB else "job_ids") or "")
    except (TypeError, ValueError, ArithmeticError):
        log.error("Stripe session %s has malformed metadata", sid)
        return False, None
    count = len(job_ids)
    if not pkg or not count or cs.get("amount_total") != _minor(pkg["price"]) * count:
        log.error("Stripe session %s amount/plan mismatch", sid)
        return False, None

    def publish(since):
        if publish_paid_jobs(employer_id, job_ids, pkg, since) != count:
            raise NotApplied("a paid job was not found")

    pi = _intent_id(cs)
    try:
        job_store.refresh()                          # the job may have been created on another server a moment ago
        _apply(sid, kind, Decimal(str(pkg["price"])) * count, cur, publish, employer_id=employer_id,
               job_id=job_ids[0] if job_store.get_job(job_ids[0]) else None, package_id=pkg["id"],
               payment_intent=pi, confirmed_by=source, quantity=count,
               description=_title(job_ids[0]) if count == 1 else f"{count} job ads (bulk upload)")
        if source == "webhook":                      # also when the return page or an earlier attempt came first
            _update_payment(sid, confirmed_by=source, payment_intent=pi)
        _forget_failure(pi)
    except Exception as exc:
        log.error("Stripe session %s is paid but was not applied (%s, code %s)", sid, type(exc).__name__,
                  getattr(exc, "code", None))
        return False, None
    return True, kind


# ------------------------------------------- failed payments and refunds --
def _intent_id(obj):
    """The PaymentIntent id of a Checkout Session or charge (Stripe sends the id, or the whole object)."""
    pi = obj.get("payment_intent")
    return (pi.get("id") if isinstance(pi, dict) else pi) or None


def _forget_failure(pi):
    """The customer tried again and it worked: the failed attempt is no longer a problem to show."""
    if not pi:
        return
    try:
        get_db().table("payments").delete().eq("stripe_session_id", pi).eq("status", "failed").execute()
    except Exception as exc:
        log.warning("Old failed payment not removed (%s)", type(exc).__name__)


def _by_intent(pi):
    rows = get_db().table("payments").select("*").eq("payment_intent", pi).order("id").execute().data or []
    return next((r for r in rows if r["status"] != "failed"), None)


def record_failure(pi, md, cents, cur):
    """A payment that did not go through (webhook only). One row per purchase attempt, keyed by the PaymentIntent."""
    kind = (md or {}).get("kind")
    if not pi or kind not in KINDS or _by_intent(pi):
        return
    def whole(key):
        try:
            return int(md.get(key) or 0) or None
        except (TypeError, ValueError):
            return None
    employer_id = whole("employer_id")
    if employer_id:
        from db import get_employer
        employer_id = employer_id if get_employer(employer_id) else None
    job_ids = parse_job_ids(md.get("job_id") or md.get("job_ids") or "")
    job = job_store.get_job(job_ids[0]) if job_ids else None
    row = {"stripe_session_id": pi, "payment_intent": pi, "kind": KIND_JOB, "status": "failed",
           "amount": float(Decimal(int(cents or 0)) / 100), "currency": (cur or "").lower() or JOB_CURRENCY,
           "employer_id": employer_id, "job_id": job["id"] if job else None,
           "package": md.get("package"), "confirmed_by": "webhook", "quantity": max(1, len(job_ids)),
           "description": f"{len(job_ids)} job ads (bulk upload)" if len(job_ids) > 1 else
           _title(job_ids[0]) if job_ids else "Job ad",
           "updated_at": _now().isoformat()}
    try:
        get_db().table("payments").upsert(row, on_conflict="stripe_session_id").execute()
    except Exception as exc:
        if not schema_missing(exc) and getattr(exc, "code", "") != "23514":
            raise
        log.error("Failed payment not recorded - run supabase/migration_008_admin_control.sql")


def record_refund(charge):
    """Stripe reported a refund: mark the payment. (The job ad itself is left for the admin to decide.)"""
    pi, back, total = _intent_id(charge), int(charge.get("amount_refunded") or 0), int(charge.get("amount") or 0)
    if not pi or back <= 0:
        return
    try:
        row = _by_intent(pi)
        if not row:                            # paid before payment_intent was stored: ask Stripe which sale it was
            found = _plain(_stripe().checkout.Session.list(payment_intent=pi, limit=1)).get("data") or []
            row = _payment_row(_plain(found[0])["id"]) if found else None
        if not row:
            log.warning("Refund for a payment that is not in the list")
            return
        back = max(back, _minor(row.get("refunded_amount") or 0))      # events can arrive in any order
        _update_payment(row["stripe_session_id"], payment_intent=pi, refunded_amount=float(Decimal(back) / 100),
                        status="refunded" if back >= total else "part_refunded")
    except Exception as exc:
        if not schema_missing(exc):
            raise
        log.error("Refund not recorded - run supabase/migration_008_admin_control.sql")


# --------------------------------------------------------- create sessions --
def _terms(kind, pkg, cur, **owner):
    """Metadata for Checkout: who buys what, at the price and for the days shown now. Read back by fulfill()."""
    return {"kind": kind, "package": pkg["id"], "plan_name": pkg["name"][:60], "unit": str(_minor(pkg["price"])),
            "days": str(pkg.get("days") or 0), "featured": "1" if pkg.get("featured") else "0", "currency": cur,
            **{k: str(val) for k, val in owner.items()}}


def _create(customer, who, terms, count, name, description, cancel_url, salt=""):
    """One Checkout Session. The idempotency key covers every agreed term: a double click gives the same page, a new
    price (or another month for the same job) gives a new one."""
    import hashlib
    base = _base_url()
    product = {"name": name, **({"description": description} if description else {})}
    digest = hashlib.sha256(repr((sorted(terms.items()), count, name, description, customer.get("email"), salt)).encode())
    return _stripe().checkout.Session.create(
        mode="payment",
        line_items=[{"quantity": count, "price_data": {
            "currency": terms["currency"], "unit_amount": int(terms["unit"]), "product_data": product}}],
        customer_email=customer.get("email") or None,
        client_reference_id=f"{who}-{customer['id']}",
        metadata=terms,
        payment_intent_data={"metadata": terms},       # failed payments are reported with the PaymentIntent only
        success_url=base + url_for("payments.success") + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=base + cancel_url,
        idempotency_key=f"{who}-{customer['id']}-{digest.hexdigest()[:32]}-{session.get('_csrf', '')[:12]}",
    )


def _listing(pkg):
    days = pkg.get("days") or 30
    return f"{days}-day job listing"


def create_job_session(employer, job_id, pkg):
    job = job_store.get_job(job_id) or {}
    return _create(employer, "employer", _terms(KIND_JOB, pkg, JOB_CURRENCY, employer_id=employer["id"], job_id=job_id),
                   1, "JOBFLEX job post", _listing(pkg),
                   url_for("checkout", package=pkg["id"], job=job_id) + "&cancelled=1",
                   salt=job.get("live_until") or job.get("published_at") or "")


def create_bulk_session(employer, job_ids, pkg):
    """One Checkout for a bulk upload: quantity = number of jobs, unit price = the per-job fee."""
    ids = ",".join(str(i) for i in job_ids)
    return _create(employer, "employer", _terms(KIND_JOB_BULK, pkg, JOB_CURRENCY, employer_id=employer["id"], job_ids=ids),
                   len(job_ids), "JOBFLEX job post (bulk upload)", _listing(pkg) + ", per job",
                   url_for("employer_dashboard") + "?bulk_cancelled=1")


# ------------------------------------------------------------------ routes --
def plan_for_checkout(payload):
    """(plan, None) with the price read fresh from the database, or (None, error response)."""
    try:
        pkg = package(payload.get("package"), fresh=True)
    except PricesUnavailable:
        return None, (jsonify({"ok": False, "error": "Prices can't be loaded right now. Please try again shortly."}), 503)
    if not pkg:
        return None, (jsonify({"ok": False, "error": "This price is no longer available. Please reload the page and "
                                                     "choose again."}), 400)
    return pkg, None


def cannot_pay(job):
    """Why an employer cannot pay for this job now, or None."""
    if job_store.can_pay(job):
        return None
    if job.get("status") == "Approved":
        return "This job is already live. You can add more days in its last week."
    return "This job was stopped or is being checked by JOBFLEX, so it can't be paid for right now. Please contact us."


@bp.post("/api/payments/job-checkout")
def api_job_checkout():
    from employer_auth import current_employer
    employer = current_employer()
    if not employer:
        return jsonify({"ok": False, "error": "Please log in as an employer."}), 401
    guard_json()
    if free_publishing():
        return jsonify({"ok": True, "stripe": False})          # demo mode: caller falls back to /api/checkout
    if not enabled():
        return jsonify({"ok": False, "error": UNAVAILABLE}), 503
    payload = request.get_json(silent=True) or {}
    pkg, problem = plan_for_checkout(payload)
    if problem:
        return problem
    if payload.get("job_ids"):
        return jsonify({"ok": False, "error": "Use the bulk checkout for several jobs."}), 400
    try:
        job_id = int(payload.get("job_id") or 0)
    except (TypeError, ValueError):
        job_id = 0
    job = job_store.get_job(job_id) if job_id else job_store.latest_draft(employer)
    if not job or job.get("employer_id") != employer["id"]:
        return jsonify({"ok": False, "error": "No draft job to publish."}), 404
    refused = cannot_pay(job)
    if refused:
        return jsonify({"ok": False, "error": refused}), 409
    try:
        cs = create_job_session(employer, job["id"], pkg)
    except Exception as exc:
        log.error("Stripe Checkout could not be created (%s)", type(exc).__name__)
        return jsonify({"ok": False, "error": "Payment service is unavailable. Please try again."}), 502
    return jsonify({"ok": True, "stripe": True, "url": cs.url})


@bp.post("/api/payments/bulk-checkout")
def api_bulk_checkout():
    """Pay for a reviewed bulk upload: N draft jobs x the per-job fee (AUD). Prices come from the server only."""
    from employer_auth import current_employer
    employer = current_employer()
    if not employer:
        return jsonify({"ok": False, "error": "Please log in as an employer."}), 401
    guard_json()
    payload = request.get_json(silent=True) or {}
    job_ids = parse_job_ids(payload.get("job_ids"))
    if not job_ids:
        return jsonify({"ok": False, "error": f"Choose between 1 and {data.MAX_BULK_JOBS} jobs to pay for."}), 400
    for job_id in job_ids:
        job = job_store.get_job(job_id)
        if not job or job.get("employer_id") != employer["id"]:
            return jsonify({"ok": False, "error": "One of these jobs was not found."}), 404
        if job.get("status") != "Draft":
            return jsonify({"ok": False, "error": f"'{job['title']}' is already live or under review."}), 409
    pkg, problem = plan_for_checkout(payload)
    if problem:
        return problem
    total = bulk_total(len(job_ids), pkg)
    summary = {"count": len(job_ids), "unit_price": pkg["price"], "total": float(total), "currency": JOB_CURRENCY.upper()}
    if not enabled() and not free_publishing():
        return jsonify({"ok": False, "error": UNAVAILABLE}), 503
    if not enabled():
        # Demo mode (no Stripe key on this server): publish straight away, exactly like the single-job demo checkout.
        live = publish_paid_jobs(employer["id"], job_ids, pkg)
        return jsonify({"ok": True, "stripe": False, "published": live, **summary})
    try:
        cs = create_bulk_session(employer, job_ids, pkg)
    except Exception as exc:
        log.error("Stripe bulk Checkout could not be created (%s)", type(exc).__name__)
        return jsonify({"ok": False, "error": "Payment service is unavailable. Please try again."}), 502
    return jsonify({"ok": True, "stripe": True, "url": cs.url, **summary})


@bp.get("/payments/success")
def success():
    from employer_auth import current_employer
    sid = (request.args.get("session_id") or "").strip()
    if not enabled() or not sid.startswith("cs_") or len(sid) > 255:
        return redirect(url_for("index"))
    try:
        cs = _plain(_stripe().checkout.Session.retrieve(sid))
    except Exception:
        flash("We couldn't confirm that payment. If you were charged, it will be applied automatically.", "error")
        return redirect(url_for("index"))
    md = dict(cs.get("metadata") or {})
    employer = current_employer()
    if md.get("kind") not in KINDS or not employer or str(employer["id"]) != md.get("employer_id"):
        abort(403)
    ok, kind = fulfill(cs)
    if not ok:
        flash("Your payment is still processing. We'll apply it as soon as Stripe confirms it.", "info")
        return redirect(url_for("employer_dashboard"))
    if kind == KIND_JOB:
        job = job_store.get_job(md.get("job_id"))
        if job and not job_store.is_live(job):
            flash("Payment received. JOBFLEX is still checking this job, so it is not online yet.", "info")
        else:
            flash("Payment received - your job is live.", "success")
        return redirect(url_for("employer_dashboard"))
    count = len(parse_job_ids(md.get("job_ids") or ""))
    flash(f"Payment received - your {count} jobs are live.", "success")
    return redirect(url_for("employer_dashboard"))


@bp.post("/stripe/webhook")
def webhook():
    secret = webhook_secret()
    if not enabled() or not secret:
        return jsonify({"ok": False}), 404
    payload = request.get_data(cache=False)
    sig = request.headers.get("Stripe-Signature", "")
    if not sig or len(payload) > 512 * 1024:
        return jsonify({"ok": False}), 400
    try:
        event = _stripe().Webhook.construct_event(payload, sig, secret)     # verifies HMAC + timestamp tolerance
    except Exception:
        return jsonify({"ok": False}), 400
    try:
        _handle_event(event["type"], _plain(event["data"]["object"]))
    except Exception as exc:                    # not applied: a 500 makes Stripe send the event again later
        log.error("Stripe event %s not applied (%s)", event["type"], type(exc).__name__)
        return jsonify({"ok": False}), 500
    return jsonify({"ok": True})


# Events to tick in Stripe -> Developers -> Webhooks (docs/ADMIN_CONTROL.md)
WEBHOOK_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded",
                  "checkout.session.async_payment_failed", "payment_intent.payment_failed", "charge.refunded")


def _handle_event(kind, obj):
    if kind in WEBHOOK_EVENTS[:2]:
        ours = (obj.get("metadata") or {}).get("kind") in KINDS
        if not fulfill(obj, source="webhook")[0] and ours and obj.get("payment_status") == "paid":
            raise NotApplied("paid, but not applied")
    elif kind == "checkout.session.async_payment_failed":
        record_failure(_intent_id(obj), obj.get("metadata") or {}, obj.get("amount_total"), obj.get("currency"))
    elif kind == "payment_intent.payment_failed":
        record_failure(obj.get("id"), obj.get("metadata") or {}, obj.get("amount"), obj.get("currency"))
    elif kind == "charge.refunded":
        record_refund(obj)
