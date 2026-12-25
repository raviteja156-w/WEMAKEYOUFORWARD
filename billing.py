"""The employer's payments, with a printable invoice for each paid job (made from job_orders)."""
from flask import Blueprint, abort, render_template

import data
import job_store
import payments
from db import get_db
from employer_auth import current_company, current_employer, employer_required

bp = Blueprint("billing", __name__)


def _orders(employer_id):
    return job_store._all_rows(lambda: get_db().table("job_orders").select("*").eq("employer_id", employer_id)
                               .order("id", desc=True))


def _invoice(order):
    job = job_store.get_job(order["job_id"]) if order.get("job_id") else None
    return {"id": order["id"], "number": f"JF-{order['id']:06d}", "amount": float(order.get("amount") or 0),
            "date": str(order.get("created_at") or "")[:10], "job": job["title"] if job else "Deleted job",
            "job_id": job["id"] if job else None}


@bp.get("/employer/billing")
@employer_required
def overview():
    invoices = [_invoice(o) for o in _orders(current_employer()["id"])]
    drafts = [j for j in job_store.jobs_for_employer(current_employer()) if j["status"] in payments.PAYABLE]
    return render_template("account/billing.html", invoices=invoices, total=sum(i["amount"] for i in invoices),
                           unpaid=drafts, currency=data.JOB_POST_CURRENCY)


@bp.get("/employer/billing/<int:order_id>")
@employer_required
def invoice(order_id):
    order = next((o for o in _orders(current_employer()["id"]) if o["id"] == order_id), None)
    if not order:
        abort(404)
    return render_template("account/invoice.html", invoice=_invoice(order), company=current_company(),
                           currency=data.JOB_POST_CURRENCY)
