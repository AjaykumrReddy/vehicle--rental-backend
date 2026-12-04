import os
import re
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..db import get_db
from ..lifecycle import NO_SHOW_OWNER_SHARE
from ..logging_config import get_logger
from ..notifications import notify_user
from ..payment.router import _is_admin

logger = get_logger(__name__)
router = APIRouter(prefix="/payouts", tags=["payouts"])

HOLD_HOURS = int(os.getenv("PAYOUT_HOLD_HOURS", "24"))  # after a trip ends, before the owner's share can be paid out

UPI_RE = re.compile(r"^[A-Za-z0-9.\-_]{2,60}@[A-Za-z]{2,40}$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
ACCOUNT_RE = re.compile(r"^\d{9,18}$")

# What the owner earns on a finished booking: the rental amount (deposit and platform fee are not theirs).
# A no-show pays the share set in lifecycle. Bookings already settled in a payout are excluded.
EARNED_SQL = """
    SELECT b.id AS booking_id, v.owner_id, v.brand, v.model, b.status,
           COALESCE(b.completed_at, b.end_time) AS done_at,
           ROUND(b.base_amount * CASE WHEN b.status = 'no_show' THEN :share ELSE 1 END, 2) AS amount,
           (COALESCE(b.completed_at, b.end_time) + make_interval(hours => :hold) <= now()) AS releasable
    FROM bookings b JOIN vehicles v ON v.id = b.vehicle_id
    WHERE b.status IN ('completed', 'no_show') AND b.payment_status <> 'refunded'
      AND NOT EXISTS (SELECT 1 FROM payout_items pi WHERE pi.booking_id = b.id)
"""


def _mask_account(row) -> Optional[dict]:
    if not row:
        return None
    if row["method"] == "upi":
        name, _, handle = row["upi_id"].partition("@")
        return {"method": "upi", "label": f"{name[:2]}{'•' * max(len(name) - 2, 2)}@{handle}", "holder": None}
    return {"method": "bank", "label": f"••••{row['account_number'][-4:]} · {row['ifsc']}", "holder": row["account_holder"]}


def _account(db: Session, user_id: str):
    return db.execute(text("SELECT * FROM owner_payout_accounts WHERE user_id::text = :u"), {"u": user_id}).mappings().first()


class AccountBody(BaseModel):
    method: str  # upi | bank
    upi_id: Optional[str] = None
    account_holder: Optional[str] = None
    account_number: Optional[str] = None
    ifsc: Optional[str] = None


@router.put("/account")
def save_account(body: AccountBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    if body.method == "upi":
        upi = (body.upi_id or "").strip()
        if not UPI_RE.match(upi):
            raise HTTPException(status_code=400, detail="Enter a valid UPI ID, like name@bank.")
        values = {"upi": upi, "holder": None, "acct": None, "ifsc": None}
    elif body.method == "bank":
        holder = (body.account_holder or "").strip()
        acct = re.sub(r"\s", "", body.account_number or "")
        ifsc = (body.ifsc or "").strip().upper()
        if len(holder) < 2 or len(holder) > 80:
            raise HTTPException(status_code=400, detail="Enter the account holder name as it is at the bank.")
        if not ACCOUNT_RE.match(acct):
            raise HTTPException(status_code=400, detail="Enter a valid account number (9 to 18 digits).")
        if not IFSC_RE.match(ifsc):
            raise HTTPException(status_code=400, detail="Enter a valid IFSC code, like HDFC0001234.")
        values = {"upi": None, "holder": holder, "acct": acct, "ifsc": ifsc}
    else:
        raise HTTPException(status_code=400, detail="Choose UPI or bank account.")
    db.execute(text("""
        INSERT INTO owner_payout_accounts (user_id, method, upi_id, account_holder, account_number, ifsc, updated_at)
        VALUES (:u, :m, :upi, :holder, :acct, :ifsc, now())
        ON CONFLICT (user_id) DO UPDATE SET method = :m, upi_id = :upi, account_holder = :holder,
            account_number = :acct, ifsc = :ifsc, updated_at = now()
    """), {"u": uid, "m": body.method, **values})
    db.commit()
    logger.info("Payout account saved", extra={"user_id": uid, "method": body.method})
    return {"account": _mask_account(_account(db, uid))}


@router.get("/me")
def my_payouts(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    rows = db.execute(text(EARNED_SQL + " AND v.owner_id::text = :owner ORDER BY done_at DESC LIMIT 200"),
                      {"share": NO_SHOW_OWNER_SHARE, "hold": HOLD_HOURS, "owner": uid}).mappings().all()
    available = sum((r["amount"] for r in rows if r["releasable"]), Decimal("0"))
    on_hold = sum((r["amount"] for r in rows if not r["releasable"]), Decimal("0"))
    history = db.execute(text("""
        SELECT id, amount, destination, reference, booking_count, paid_at FROM payouts
        WHERE owner_id::text = :u ORDER BY paid_at DESC LIMIT 50
    """), {"u": uid}).mappings().all()
    paid_total = db.execute(text("SELECT COALESCE(SUM(amount), 0) FROM payouts WHERE owner_id::text = :u"), {"u": uid}).scalar()
    return {
        "account": _mask_account(_account(db, uid)),
        "available": float(available),
        "on_hold": float(on_hold),
        "paid_total": float(paid_total),
        "hold_hours": HOLD_HOURS,
        "trips": [{
            "booking_id": str(r["booking_id"]), "vehicle": f"{r['brand']} {r['model']}", "status": r["status"],
            "amount": float(r["amount"]), "done_at": r["done_at"].isoformat(), "released": bool(r["releasable"]),
        } for r in rows[:30]],
        "history": [{
            "id": str(h["id"]), "amount": float(h["amount"]), "destination": h["destination"], "reference": h["reference"],
            "trips": h["booking_count"], "paid_at": h["paid_at"].isoformat(),
        } for h in history],
    }


def _require_admin(current_user: dict) -> None:
    if not _is_admin(str(current_user["user_id"])):
        raise HTTPException(status_code=403, detail="Not allowed")


@router.get("/admin/due")
def payouts_due(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    rows = db.execute(text(f"""
        SELECT e.owner_id, u.full_name, u.phone_number, COUNT(*) AS trips, SUM(e.amount) AS amount
        FROM ({EARNED_SQL}) e JOIN users u ON u.id = e.owner_id
        WHERE e.releasable GROUP BY e.owner_id, u.full_name, u.phone_number ORDER BY SUM(e.amount) DESC
    """), {"share": NO_SHOW_OWNER_SHARE, "hold": HOLD_HOURS}).mappings().all()
    items = []
    for r in rows:
        acct = _account(db, str(r["owner_id"]))
        items.append({
            "owner_id": str(r["owner_id"]), "name": r["full_name"], "phone": r["phone_number"],
            "trips": r["trips"], "amount": float(r["amount"]),
            "account": None if not acct else {
                "method": acct["method"], "upi_id": acct["upi_id"], "holder": acct["account_holder"],
                "account_number": acct["account_number"], "ifsc": acct["ifsc"],
            },
        })
    return {"items": items}


class PaidBody(BaseModel):
    reference: str
    expected_amount: float


@router.post("/admin/{owner_id}/mark-paid")
def mark_paid(owner_id: str, body: PaidBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Record that the owner has been paid everything that is currently releasable. Safe against double-clicks."""
    _require_admin(current_user)
    reference = body.reference.strip()
    if len(reference) < 4:
        raise HTTPException(status_code=400, detail="Enter the UPI reference or UTR of the transfer.")
    acct = _account(db, owner_id)
    if not acct:
        raise HTTPException(status_code=400, detail="This owner has not added payout details yet.")
    masked = _mask_account(acct)
    payout_id = db.execute(text("""
        INSERT INTO payouts (owner_id, amount, destination, reference, paid_by, booking_count)
        VALUES (:o, 0, :d, :r, :by, 0) RETURNING id
    """), {"o": owner_id, "d": f"{masked['method'].upper()} {masked['label']}", "r": reference, "by": str(current_user["user_id"])}).scalar()
    items = db.execute(text(f"""
        INSERT INTO payout_items (booking_id, payout_id, amount)
        SELECT e.booking_id, :p, e.amount FROM ({EARNED_SQL}) e WHERE e.owner_id::text = :o AND e.releasable
        ON CONFLICT (booking_id) DO NOTHING RETURNING amount
    """), {"p": payout_id, "o": owner_id, "share": NO_SHOW_OWNER_SHARE, "hold": HOLD_HOURS}).all()
    total = sum((i[0] for i in items), Decimal("0"))
    if not items or abs(float(total) - body.expected_amount) > 0.009:
        db.rollback()
        raise HTTPException(status_code=409, detail="The amount due changed. Refresh the list and check it again.")
    db.execute(text("UPDATE payouts SET amount = :a, booking_count = :n WHERE id = :p"), {"a": total, "n": len(items), "p": payout_id})
    db.commit()
    notify_user(owner_id, "Payout sent", f"₹{total:.0f} was sent to your {masked['method'].upper()}. Reference {reference}.", {"type": "payout_paid", "role": "owner"})
    logger.info("Payout recorded", extra={"owner_id": owner_id, "amount": float(total), "trips": len(items)})
    return {"success": True, "amount": float(total), "trips": len(items)}
