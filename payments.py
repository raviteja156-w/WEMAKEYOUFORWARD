"""
Stripe payments (hosted Stripe Checkout).

Security model
* Card details never touch this server: the browser is redirected to Stripe's hosted Checkout page (PCI SAQ-A).
* Prices are taken ONLY from the server (data.PACKAGES / SEEKER_PREMIUM_PRICE). The browser sends a package id,
  never an amount; unknown ids are rejected.
* A purchase is fulfilled only after the server itself confirms it with Stripe:
    - the signed webhook  POST /stripe/webhook  (signature checked with STRIPE_WEBHOOK_SECRET), and/or
    - the success page, which re-fetches the Checkout Session from Stripe with the secret key.
  The ?session_id in the success URL is never trusted on its own; the session must be paid, complete, carry our
  metadata, match the signed-in account and have the exact expected amount + currency.
* Fulfilment is idempotent: public.payments.stripe_session_id is UNIQUE, so the webhook and the success page can
  both run (or Stripe can retry) without publishing twice or double-counting revenue.
* A payment is "paid" in public.payments only once it has been applied. If anything fails before that, the webhook
  answers 500 so Stripe sends the event again, and the next attempt continues where the last one stopped.
* JSON endpoints require the CSRF token (X-CSRF-Token header) and a same-origin request.
* Secrets come only from the environment:  STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET  (+ optional
  STRIPE_PUBLISHABLE_KEY, STRIPE_CURRENCY, SEEKER_PREMIUM_PRICE, PUBLIC_BASE_URL). Nothing is logged.

When STRIPE_SECRET_KEY is not set the app keeps its demo behaviour (no real payment), so it works locally.
"""
import hmac
import logging
import os
import time
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlparse

from flask import Blueprint, abort, flash, jsonify, redirect, request, session, url_for

import data
import job_store
from db import get_db

log = logging.getLogger(__name__)
bp = Blueprint("payments", __name__)

KIND_JOB = "job_package"
KIND_JOB_BULK = "job_bulk"
KIND_PREMIUM = "seeker_premium"
KINDS = (KIND_JOB, KIND_JOB_BULK, KIND_PREMIUM)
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


def webhook_secret():
    return (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()


def currency():
    cur = (os.environ.get("STRIPE_CURRENCY") or "aud").strip().lower()
    return cur if len(cur) == 3 and cur.isalpha() else "aud"


def currency_label():
    return currency().upper()


def premium_price():
    try:
        value = Decimal(os.environ.get("SEEKER_PREMIUM_PRICE") or "19")
    except Exception:
        value = Decimal("19")
    return max(Decimal("0.50"), min(value, Decimal("10000")))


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


def package(package_id=None):
    """The job-post price list has a single flat-fee item. Missing id -> the standard post."""
    if package_id in (None, "", data.STANDARD_PACKAGE["id"]):
        return data.STANDARD_PACKAGE
    return None


def job_price():
    return data.STANDARD_PACKAGE["price"]


def bulk_total(count):
    """Total for `count` jobs, in dollars (Decimal-safe)."""
    return Decimal(str(job_price())) * int(count)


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


def _claim(session_id, kind, amount, cur, employer_id=None, seeker_id=None, job_id=None, package_id=None):
    """Reserve a paid session for this call. Returns the reservation, or None if it was already applied.
    Raises if it cannot be recorded or another worker is still applying it."""
    mine = f"processing:{int(time.time())}"
    try:
        get_db().table("payments").insert({
            "stripe_session_id": session_id, "status": mine,
            # A bulk order is several job packages; the table's check constraint has no separate kind for it.
            "kind": KIND_JOB if kind == KIND_JOB_BULK else kind,
            "amount": float(amount), "currency": cur, "employer_id": employer_id, "seeker_id": seeker_id,
            "job_id": job_id, "package": package_id,
        }).execute()
        return mine
    except Exception as exc:
        if getattr(exc, "code", None) != "23505":       # 23505 = this session already has a row
            raise
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        rows = get_db().table("payments").select("status").eq("stripe_session_id", session_id).limit(1).execute().data
        status = rows[0]["status"] if rows else ""
        if status == "paid":
            return None
        started = status.partition(":")[2]
        if status == "failed" or (started.isdigit() and time.time() - int(started) > STALE_SECONDS):
            if _set_status(session_id, status, mine):
                return mine
        if time.monotonic() >= deadline:
            raise NotApplied("another worker is applying this payment")
        time.sleep(0.5)


def _set_status(session_id, old, new):
    """Change the status only if nobody else changed it first. Returns True if this call made the change."""
    return bool(get_db().table("payments").update({"status": new})
                .eq("stripe_session_id", session_id).eq("status", old).execute().data)


def _apply(session_id, kind, amount, cur, action, **owner):
    """Run `action` once for this paid session. On failure the payment stays open for the next attempt."""
    claim = _claim(session_id, kind, amount, cur, **owner)
    if not claim:
        return
    try:
        action()
    except Exception:
        try:
            _set_status(session_id, claim, "failed")
        except Exception as exc:                        # still "processing": taken over after STALE_SECONDS
            log.error("Stripe session %s could not be marked as failed (%s)", session_id, type(exc).__name__)
        raise
    _set_status(session_id, claim, "paid")


def _ordered_job_ids(session_id, job_ids):
    """Jobs an earlier, interrupted attempt at this same payment already published and recorded."""
    rows = get_db().table("payments").select("created_at").eq("stripe_session_id", session_id).limit(1).execute().data
    if not rows:
        return set()
    orders = (get_db().table("job_orders").select("job_id").in_("job_id", job_ids)
              .gte("created_at", rows[0]["created_at"]).execute().data or [])
    return {o["job_id"] for o in orders}


def _publish_job(employer_id, job_id, pkg):
    job = job_store.get_job(job_id)
    if not job or job.get("employer_id") != employer_id:
        log.error("Paid session references a job that does not belong to the employer (job %s)", job_id)
        return False
    job_store.update_job(job_id, status="Approved", package=pkg["id"], featured=False, urgent=False)
    return True


def publish_paid_jobs(employer_id, job_ids, pkg):
    """Publish every job in a paid order and record one order line per job. Returns how many went live."""
    live = 0
    for job_id in job_ids:
        if _publish_job(employer_id, job_id, pkg):
            job_store.record_order(employer_id, job_id, pkg)
            live += 1
    return live


def _publish_order(session_id, employer_id, job_ids, pkg):
    done = _ordered_job_ids(session_id, job_ids)
    todo = [i for i in job_ids if i not in done]
    if publish_paid_jobs(employer_id, todo, pkg) != len(todo):
        raise NotApplied("a paid job was not found")


def _plain(obj):
    """StripeObject (not a dict in stripe-python >= 13) -> plain dict."""
    if hasattr(obj, "to_dict"):
        obj = obj.to_dict()
    return {k: (_plain(v) if hasattr(v, "to_dict") else v) for k, v in dict(obj or {}).items()}


def fulfill(cs):
    """Verify a Checkout Session object fetched from / signed by Stripe and apply it. Returns (ok, kind).
    ok is True only when the purchase has been applied, by this call or an earlier one."""
    cs = _plain(cs)
    md = dict(cs.get("metadata") or {})
    sid = cs.get("id")
    if cs.get("payment_status") != "paid" or cs.get("status") != "complete" or not sid:
        return False, None
    kind = md.get("kind")
    cur = (cs.get("currency") or "").lower()
    total = cs.get("amount_total")
    expected_cur = JOB_CURRENCY if kind in (KIND_JOB, KIND_JOB_BULK) else currency()
    if cur != expected_cur:
        log.error("Stripe session %s has unexpected currency", sid)
        return False, None
    try:
        if kind == KIND_JOB:
            pkg = package(md.get("package"))
            employer_id, job_id = int(md.get("employer_id")), int(md.get("job_id"))
            if not pkg or total != _minor(pkg["price"]):
                log.error("Stripe session %s amount/package mismatch", sid)
                return False, None
            _apply(sid, kind, pkg["price"], cur, lambda: _publish_order(sid, employer_id, [job_id], pkg),
                   employer_id=employer_id, job_id=job_id, package_id=pkg["id"])
            return True, kind
        if kind == KIND_JOB_BULK:
            pkg = package(md.get("package"))
            employer_id = int(md.get("employer_id"))
            job_ids = parse_job_ids(md.get("job_ids") or "")
            if not pkg or not job_ids or total != _minor(bulk_total(len(job_ids))):
                log.error("Stripe session %s bulk amount/job count mismatch", sid)
                return False, None
            _apply(sid, kind, bulk_total(len(job_ids)), cur, lambda: _publish_order(sid, employer_id, job_ids, pkg),
                   employer_id=employer_id, job_id=job_ids[0], package_id=pkg["id"])
            return True, kind
        if kind == KIND_PREMIUM:
            seeker_id = int(md.get("seeker_id"))
            if total != _minor(premium_price()):
                log.error("Stripe session %s premium amount mismatch", sid)
                return False, None
            import seeker_store
            _apply(sid, kind, premium_price(), cur, lambda: seeker_store.update_seeker(seeker_id, plan="premium"),
                   seeker_id=seeker_id, package_id="premium")
            return True, kind
    except (TypeError, ValueError):
        log.error("Stripe session %s has malformed metadata", sid)
    except Exception as exc:
        log.error("Stripe session %s is paid but was not applied (%s, code %s)", sid, type(exc).__name__,
                  getattr(exc, "code", None))
    return False, None


# --------------------------------------------------------- create sessions --
def create_job_session(employer, job_id, pkg):
    stripe = _stripe()
    base = _base_url()
    return stripe.checkout.Session.create(
        mode="payment",
        line_items=[{"quantity": 1, "price_data": {
            "currency": JOB_CURRENCY, "unit_amount": _minor(pkg["price"]),
            "product_data": {"name": "JOBFLEX job post", "description": "30-day job listing"}}}],
        customer_email=employer.get("email") or None,
        client_reference_id=f"employer-{employer['id']}",
        metadata={"kind": KIND_JOB, "employer_id": str(employer["id"]), "job_id": str(job_id), "package": pkg["id"]},
        payment_intent_data={"metadata": {"kind": KIND_JOB, "job_id": str(job_id)}},
        success_url=base + url_for("payments.success") + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=base + url_for("checkout", package=pkg["id"]) + "&cancelled=1",
        idempotency_key=f"job-{employer['id']}-{job_id}-{pkg['id']}-{session.get('_csrf', '')[:12]}",
    )


def create_bulk_session(employer, job_ids, pkg):
    """One Checkout for a bulk upload: quantity = number of jobs, unit price = the per-job fee."""
    import hashlib
    stripe = _stripe()
    base = _base_url()
    ids = ",".join(str(i) for i in job_ids)
    digest = hashlib.sha256(ids.encode()).hexdigest()[:16]
    return stripe.checkout.Session.create(
        mode="payment",
        line_items=[{"quantity": len(job_ids), "price_data": {
            "currency": JOB_CURRENCY, "unit_amount": _minor(pkg["price"]),
            "product_data": {"name": "JOBFLEX job post (bulk upload)", "description": "30-day job listing, per job"}}}],
        customer_email=employer.get("email") or None,
        client_reference_id=f"employer-{employer['id']}",
        metadata={"kind": KIND_JOB_BULK, "employer_id": str(employer["id"]), "job_ids": ids, "package": pkg["id"]},
        payment_intent_data={"metadata": {"kind": KIND_JOB_BULK, "jobs": str(len(job_ids))}},
        success_url=base + url_for("payments.success") + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=base + url_for("employer_dashboard") + "?bulk_cancelled=1",
        idempotency_key=f"bulk-{employer['id']}-{digest}-{session.get('_csrf', '')[:12]}",
    )


def create_premium_session(seeker):
    stripe = _stripe()
    base = _base_url()
    return stripe.checkout.Session.create(
        mode="payment",
        line_items=[{"quantity": 1, "price_data": {
            "currency": currency(), "unit_amount": _minor(premium_price()),
            "product_data": {"name": "JOBFLEX Premium (job seeker)"}}}],
        customer_email=seeker.get("email") or None,
        client_reference_id=f"seeker-{seeker['id']}",
        metadata={"kind": KIND_PREMIUM, "seeker_id": str(seeker["id"])},
        success_url=base + url_for("payments.success") + "?session_id={CHECKOUT_SESSION_ID}",
        cancel_url=base + url_for("seeker.upgrade") + "?cancelled=1",
    )


# ------------------------------------------------------------------ routes --
@bp.post("/api/payments/job-checkout")
def api_job_checkout():
    from employer_auth import current_employer
    employer = current_employer()
    if not employer:
        return jsonify({"ok": False, "error": "Please log in as an employer."}), 401
    guard_json()
    if not enabled():
        return jsonify({"ok": True, "stripe": False})          # demo mode: caller falls back to /api/checkout
    payload = request.get_json(silent=True) or {}
    pkg = package(payload.get("package"))
    if not pkg:
        return jsonify({"ok": False, "error": "Unknown package."}), 400
    if payload.get("job_ids"):
        return jsonify({"ok": False, "error": "Use the bulk checkout for several jobs."}), 400
    try:
        job_id = int(payload.get("job_id") or 0)
    except (TypeError, ValueError):
        job_id = 0
    job = job_store.get_job(job_id) if job_id else job_store.latest_draft(employer)
    if not job or job.get("employer_id") != employer["id"]:
        return jsonify({"ok": False, "error": "No draft job to publish."}), 404
    if job.get("status") == "Approved":
        return jsonify({"ok": False, "error": "This job is already live."}), 409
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
    pkg = package()
    total = bulk_total(len(job_ids))
    summary = {"count": len(job_ids), "unit_price": job_price(), "total": float(total), "currency": JOB_CURRENCY.upper()}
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
    from seeker_auth import current_seeker
    sid = (request.args.get("session_id") or "").strip()
    if not enabled() or not sid.startswith("cs_") or len(sid) > 255:
        return redirect(url_for("index"))
    try:
        cs = _plain(_stripe().checkout.Session.retrieve(sid))
    except Exception:
        flash("We couldn't confirm that payment. If you were charged, it will be applied automatically.", "error")
        return redirect(url_for("index"))
    md = dict(cs.get("metadata") or {})
    employer, seeker = current_employer(), current_seeker()
    owner_ok = ((md.get("kind") in (KIND_JOB, KIND_JOB_BULK) and employer and str(employer["id"]) == md.get("employer_id")) or
                (md.get("kind") == KIND_PREMIUM and seeker and str(seeker["id"]) == md.get("seeker_id")))
    if not owner_ok:
        abort(403)
    ok, kind = fulfill(cs)
    if not ok:
        flash("Your payment is still processing. We'll apply it as soon as Stripe confirms it.", "info")
        return redirect(url_for("employer_dashboard" if md.get("kind") in (KIND_JOB, KIND_JOB_BULK) else "seeker.upgrade"))
    if kind == KIND_JOB:
        flash("Payment received - your job is live.", "success")
        return redirect(url_for("employer_dashboard"))
    if kind == KIND_JOB_BULK:
        count = len(parse_job_ids(md.get("job_ids") or ""))
        flash(f"Payment received - your {count} jobs are live.", "success")
        return redirect(url_for("employer_dashboard"))
    flash("Payment received - you're on Premium. All your matching jobs are unlocked.", "success")
    return redirect(url_for("seeker.matches"))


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
    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        cs = _plain(event["data"]["object"])
        ours = (cs.get("metadata") or {}).get("kind") in KINDS
        if not fulfill(cs)[0] and ours and cs.get("payment_status") == "paid":
            return jsonify({"ok": False}), 500          # Stripe keeps the event and sends it again later
    return jsonify({"ok": True})
