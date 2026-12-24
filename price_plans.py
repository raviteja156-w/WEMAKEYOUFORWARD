"""Prices and plans: the ONE place every page and every checkout reads them from.

* Employers buy a job ad: a price for a number of days online ("audience" = employer).
* Job seekers buy Premium: a price for a number of days, or with no end date ("audience" = seeker).

The admin creates, edits, switches off and deletes plans on the Prices page; they are stored in Supabase table
public.price_plans (supabase/migration_008_admin_control.sql). Until the admin saves something, the built-in prices
apply (JOB_POST_PRICE and SEEKER_PREMIUM_PRICE, or their defaults).

The browser only ever sends a plan id. A checkout reads the plan fresh from the database and writes the agreed price
and days into Stripe's own record of the sale, so a later price change never alters what a customer agreed to pay.
"""
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import data
import validators as v
from db import get_db, schema_missing

log = logging.getLogger(__name__)

EMPLOYER, SEEKER = "employer", "seeker"
AUDIENCES = {EMPLOYER: "Employers", SEEKER: "Job seekers"}
STANDARD_ID, PREMIUM_ID = "standard", "premium"
MIN_PRICE, MAX_PRICE = Decimal("0.50"), Decimal("10000")
MAX_DAYS = 3650
MAX_FEATURES, MAX_PLANS = 10, 12
SOON = "(coming soon)"                      # a feature line ending like this gets a "Coming soon" label
_COLUMNS = ("audience", "name", "tagline", "price", "days", "features", "featured", "active", "sort")
_TTL = 10
_lock = threading.Lock()
_cache = {"at": -1e9, "rows": None}


class PricesUnavailable(Exception):
    """The database could not be read, so the current price is unknown: never sell at a guessed price."""


class PriceError(ValueError):
    """The admin's input is not valid. `field` names the form field."""

    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


# ------------------------------------------------------------- numbers --
def number(value):
    """29 or 29.5 for JSON and templates (whole amounts stay whole numbers)."""
    value = Decimal(str(value))
    return int(value) if value == value.to_integral_value() else float(value)


def money(value):
    """'29', '29.50' or '1,290': how an amount is written everywhere on the site."""
    value = Decimal(str(value or 0)).quantize(Decimal("0.01"))
    return f"{value:,.0f}" if value == value.to_integral_value() else f"{value:,.2f}"


def period(days):
    return "no end date" if not days else ("1 day" if days == 1 else f"{days} days")


# ------------------------------------------------------ built-in prices --
def _env_premium_price():
    try:
        value = Decimal(os.environ.get("SEEKER_PREMIUM_PRICE") or "19")
        if not value.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        value = Decimal("19")
    return max(MIN_PRICE, min(value, MAX_PRICE))


def _defaults():
    return [data.STANDARD_PACKAGE, {
        "id": PREMIUM_ID, "audience": SEEKER, "name": "Premium", "price": number(_env_premium_price()), "days": None,
        "tagline": "See more, match better, get noticed.",
        "features": ["Show more job matches: every role that fits you", f"Higher match accuracy {SOON}",
                     f"AI recommendations {SOON}", f"Advanced filters {SOON}", f"Priority support {SOON}"],
        "featured": False, "active": True, "sort": 100,
    }]


def _shape(row):
    plan = {k: row.get(k) for k in ("id",) + _COLUMNS}
    plan["price"] = number(row["price"])
    plan["days"] = int(row["days"]) if row.get("days") else None
    plan["features"] = [str(f) for f in (row.get("features") or [])]
    plan["featured"], plan["active"] = bool(row.get("featured")), bool(row.get("active"))
    return plan


# ------------------------------------------------------------- reading --
def _read_rows():
    try:
        return get_db().table("price_plans").select("*").order("sort").order("created_at").execute().data or []
    except Exception as exc:
        if schema_missing(exc):              # migration_008 not run yet: the built-in prices are the real prices
            return []
        raise PricesUnavailable() from exc


def _rows(fresh=False):
    if not fresh and _cache["rows"] is not None and time.monotonic() - _cache["at"] < _TTL:
        return _cache["rows"]
    try:
        rows = _read_rows()
    except PricesUnavailable as exc:
        if fresh:
            raise
        log.warning("Prices not readable (%s); showing the last known ones", type(exc.__cause__).__name__)
        return _cache["rows"] or []
    with _lock:
        _cache.update(at=time.monotonic(), rows=rows)
    return rows


def clear_cache():
    _cache.update(at=-1e9, rows=None)


def plans(audience=None, include_off=False, fresh=False):
    """Plans that can be bought (or, for the admin page, also the ones switched off), in display order."""
    rows = _rows(fresh)
    stored = {r["id"] for r in rows}
    out = [d for d in _defaults() if d["id"] not in stored]
    out += [_shape(r) for r in rows if not r.get("deleted_at")]
    out = [p for p in out if (include_off or p["active"]) and audience in (None, p["audience"])]
    return sorted(out, key=lambda p: p["sort"])          # stable: same number keeps creation order


def get(plan_id, audience=None, fresh=False, include_off=False):
    return next((p for p in plans(audience, include_off, fresh) if p["id"] == plan_id), None)


def job_plan(plan_id=None, fresh=False):
    """The employer price for this id; no id = the standard one (or the first one on sale). None = not on sale."""
    options = plans(EMPLOYER, fresh=fresh)
    if plan_id in (None, ""):
        return next((p for p in options if p["id"] == STANDARD_ID), options[0] if options else None)
    return next((p for p in options if p["id"] == plan_id), None)


def seeker_plan(plan_id=None, fresh=False):
    options = plans(SEEKER, fresh=fresh)
    if plan_id in (None, ""):
        return next((p for p in options if p["id"] == PREMIUM_ID), options[0] if options else None)
    return next((p for p in options if p["id"] == plan_id), None)


def split_soon(feature):
    """'AI tips (coming soon)' -> ('AI tips', True)"""
    text = feature.strip()
    return (text[:-len(SOON)].rstrip(), True) if text.lower().endswith(SOON) else (text, False)


# --------------------------------------------------------- admin changes --
def _text(value, limit, field, label, required=False):
    text = v.clean_text(str(value or ""), limit + 1)
    if len(text) > limit:
        raise PriceError(f"{label}: use at most {limit} characters.", field)
    if required and len(text) < 2:
        raise PriceError(f"{label} is needed.", field)
    return text


def validate(form):
    """Admin input -> values for the database. Raises PriceError with a sentence the admin can act on."""
    audience = form.get("audience")
    if audience not in AUDIENCES:
        raise PriceError("Choose who this price is for.", "audience")
    try:
        price = Decimal(str(form.get("price") if form.get("price") is not None else "").strip().lstrip("$").replace(",", ""))
        if not price.is_finite() or price != price.quantize(Decimal("0.01")):
            raise InvalidOperation
    except InvalidOperation:
        raise PriceError("Enter the price as a number, like 29 or 29.50.", "price") from None
    if not MIN_PRICE <= price <= MAX_PRICE:
        raise PriceError("The price must be between $0.50 and $10,000.", "price")
    raw_days = str(form.get("days") if form.get("days") is not None else "").strip()
    if not raw_days:
        if audience == EMPLOYER:
            raise PriceError("Enter how many days the job ad stays online.", "days")
        days = None
    else:
        if not re.fullmatch(r"[0-9]{1,4}", raw_days) or not 1 <= int(raw_days) <= MAX_DAYS:
            raise PriceError(f"Days must be a whole number from 1 to {MAX_DAYS}.", "days")
        days = int(raw_days)
    lines = form.get("features")
    lines = lines.splitlines() if isinstance(lines, str) else (lines if isinstance(lines, list) else [])
    features = [t for t in (_text(x, 120, "features", "Each line") for x in lines) if t]
    if len(features) > MAX_FEATURES:
        raise PriceError(f"Use at most {MAX_FEATURES} lines.", "features")
    try:
        sort = max(0, min(999, int(str(form.get("sort") or 100))))
    except ValueError:
        raise PriceError("The order must be a whole number.", "sort") from None
    return {"audience": audience, "name": _text(form.get("name"), 60, "name", "Name", True),
            "tagline": _text(form.get("tagline"), 160, "tagline", "Short text"), "price": float(price), "days": days,
            "features": features, "featured": audience == EMPLOYER and form.get("featured") in (True, "1", "on", "true"),
            "active": form.get("active") in (True, "1", "on", "true"), "sort": sort}


def _guard_last(plan):
    """There must always be a price for posting a job, or nobody could post one."""
    if plan and plan["audience"] == EMPLOYER and plan["active"]:
        if not [p for p in plans(EMPLOYER, fresh=True) if p["id"] != plan["id"]]:
            raise PriceError("This is the only price for posting a job. Create or switch on another one first.", "active")


def _write(plan_id, values, creating=False):
    values = {**values, "updated_at": datetime.now(timezone.utc).isoformat()}
    if creating:
        get_db().table("price_plans").insert({"id": plan_id, **values}).execute()
    else:                                     # also stores a built-in price the first time it is changed
        get_db().table("price_plans").upsert({"id": plan_id, **values}, on_conflict="id").execute()
    clear_cache()


def create(form):
    values = validate(form)
    if len(plans(values["audience"], include_off=True, fresh=True)) >= MAX_PLANS:
        raise PriceError(f"There can be at most {MAX_PLANS} prices here. Delete one first.")
    plan_id = f"{values['audience'][:3]}-{uuid.uuid4().hex[:10]}"
    _write(plan_id, values, creating=True)
    return plan_id


def update(plan_id, form):
    """False when the plan does not exist. The audience of a plan never changes."""
    plan = get(plan_id, fresh=True, include_off=True)
    if not plan:
        return False
    values = validate({**form, "audience": plan["audience"]})
    if not values["active"]:
        _guard_last(plan)
    _write(plan_id, values)
    return True


def set_active(plan_id, active):
    plan = get(plan_id, fresh=True, include_off=True)
    if not plan:
        return False
    if not active:
        _guard_last(plan)
    _write(plan_id, {**{k: plan[k] for k in _COLUMNS}, "active": bool(active)})
    return True


def delete(plan_id):
    """Take the plan off the website for good. The row is only marked, so old payments keep their meaning."""
    plan = get(plan_id, fresh=True, include_off=True)
    if not plan:
        return False
    _guard_last(plan)
    _write(plan_id, {**{k: plan[k] for k in _COLUMNS}, "active": False,
                     "deleted_at": datetime.now(timezone.utc).isoformat()})
    return True
