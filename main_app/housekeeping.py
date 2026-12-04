"""Cleans up bookings that never finished, so vehicles are not blocked and renters are not left paying for nothing.

Rules
  1. Unpaid bookings (pending) are cancelled after UNPAID_EXPIRY_MINUTES, or once their start time has passed.
  2. Paid bookings the owner never started are refunded in full once the pickup hold plus the owner's no-show
     decision window have passed (see lifecycle.hold_until). If the owner marks a no-show before then, the
     rental amount goes to the owner instead (routers/owner.py).
  3. Payments that arrived for an already-cancelled booking (a late payment) are refunded.

Trips still in progress past their end time are left alone; the owner sees them flagged as overdue.

Runs on a timer inside the API, opportunistically from the booking list endpoints, and from the
/internal/housekeeping endpoint for an external cron. It is safe to run concurrently: each booking is locked
with SKIP LOCKED and re-checked before it is changed.
"""
import asyncio
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Dict

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .db import SessionLocal
from .logging_config import get_logger, log_error
from .models import Booking
from .lifecycle import HOLD_MIN_MINUTES, NO_SHOW_DECISION_MINUTES, auto_cancel_at
from .payment.models import Payment
from .payment.service import CashfreeError, PaymentService
from .notifications import notify_booking_event

logger = get_logger(__name__)

UNPAID_EXPIRY_MINUTES = 60
BATCH = 25
LOOP_SECONDS = 300
THROTTLE_SECONDS = 60

_last_run = 0.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def expire_unpaid(db: Session) -> int:
    now = _now()
    stale = db.query(Booking).filter(
        Booking.status == "pending",
        Booking.payment_status == "pending",
        or_(Booking.created_at < now - timedelta(minutes=UNPAID_EXPIRY_MINUTES), Booking.start_time < now),
    ).with_for_update(skip_locked=True).limit(BATCH).all()
    for booking in stale:
        booking.status = "cancelled"
        booking.cancelled_at = now
        booking.cancellation_reason = "Payment not completed in time"
    if stale:
        ids = [b.id for b in stale]
        db.commit()
        for booking_id in ids:
            notify_booking_event(booking_id, "unpaid_expired")
    return len(stale)


def _order_missing(error: Exception) -> bool:
    """Cashfree has no such order, so a refund can never work (e.g. payments from before the Cashfree move)."""
    return isinstance(error, CashfreeError) and "(404)" in str(error)


def _park_unrefundable(db: Session, payment: Payment, reason: str) -> None:
    """Stop retrying a refund that cannot succeed: close the booking and flag the payment for a manual look."""
    booking = payment.booking
    payment.status = "refund_failed"
    payment.updated_at = _now()
    if booking.status != "cancelled":
        booking.status = "cancelled"
        booking.cancelled_at = _now()
        booking.cancellation_reason = reason
    db.commit()
    logger.warning(f"Housekeeping: payment {payment.id} cannot be refunded through Cashfree; marked refund_failed for manual handling")


def expire_no_shows(db: Session) -> int:
    """Paid, confirmed, never started, and the owner did not act within the decision window: refund in full."""
    now = _now()
    # Cheap superset first (the real deadline depends on length and extensions), then check each in Python.
    maybe = db.query(Booking.id, Booking.start_time, Booking.end_time, Booking.start_extension_minutes).filter(
        Booking.status == "confirmed",
        Booking.payment_status == "paid",
        Booking.start_time < now - timedelta(minutes=HOLD_MIN_MINUTES + NO_SHOW_DECISION_MINUTES),
    ).limit(200).all()
    due = [r.id for r in maybe if auto_cancel_at(r.start_time, r.end_time, r.start_extension_minutes) <= now]

    done = 0
    for booking_id in due[:BATCH]:
        booking = db.query(Booking).filter(Booking.id == booking_id, Booking.status == "confirmed").with_for_update(skip_locked=True).first()
        if not booking:
            continue
        payment = db.query(Payment).filter(Payment.booking_id == booking.id, Payment.status == "paid").first()
        if not payment:
            logger.warning(f"Housekeeping: booking {booking.id} is paid but has no paid payment record, skipping")
            db.rollback()
            continue
        try:
            PaymentService(db).process_refund(payment.id, None, "Owner did not start the trip")
            done += 1
            notify_booking_event(booking_id, "auto_refunded")
        except (CashfreeError, ValueError) as e:
            db.rollback()
            if _order_missing(e):
                _park_unrefundable(db, payment, "Owner did not start the trip (refund needs manual handling)")
                continue
            log_error(logger, e, {"booking_id": str(booking.id)}, "housekeeping_no_show_refund_error")
    return done


def refund_late_payments(db: Session) -> int:
    """A payment that landed after its booking was auto-cancelled must not be kept."""
    done, skipped = 0, []
    for _ in range(BATCH):
        query = db.query(Payment).join(Booking, Booking.id == Payment.booking_id).filter(
            Payment.status == "paid",
            Payment.refund_amount.is_(None),
            Booking.status == "cancelled",
        )
        if skipped:
            query = query.filter(Payment.id.notin_(skipped))
        payment = query.with_for_update(skip_locked=True, of=Payment).first()
        if not payment:
            break
        try:
            PaymentService(db).process_refund(payment.id, None, "Booking was cancelled before payment arrived")
            done += 1
        except (CashfreeError, ValueError) as e:
            skipped.append(payment.id)
            db.rollback()
            if _order_missing(e):
                _park_unrefundable(db, payment, "Booking was cancelled before payment arrived")
                continue
            log_error(logger, e, {"payment_id": str(payment.id)}, "housekeeping_late_payment_refund_error")
    return done


def send_reminders(db: Session) -> int:
    """Pickup reminder an hour before, and one nudge when a trip is overdue. Each is sent once."""
    now = _now()
    sent = 0
    due_pickup = db.query(Booking).filter(
        Booking.status == "confirmed", Booking.payment_status == "paid", Booking.reminder_sent_at.is_(None),
        Booking.start_time <= now + timedelta(hours=1), Booking.start_time > now - timedelta(hours=1),
    ).with_for_update(skip_locked=True).limit(BATCH).all()
    for booking in due_pickup:
        booking.reminder_sent_at = now
        sent += 1
    overdue = db.query(Booking).filter(
        Booking.status == "active", Booking.overdue_notified_at.is_(None), Booking.end_time < now,
    ).with_for_update(skip_locked=True).limit(BATCH).all()
    for booking in overdue:
        booking.overdue_notified_at = now
        sent += 1
    pickup_ids, overdue_ids = [b.id for b in due_pickup], [b.id for b in overdue]
    if sent:
        db.commit()
        for booking_id in pickup_ids:
            notify_booking_event(booking_id, "pickup_reminder")
        for booking_id in overdue_ids:
            notify_booking_event(booking_id, "return_overdue")
    return sent


def run_housekeeping() -> Dict[str, int]:
    """One full pass with its own session."""
    global _last_run
    _last_run = time.monotonic()
    result = {"unpaid_cancelled": 0, "no_shows_refunded": 0, "late_payments_refunded": 0, "reminders_sent": 0}
    db = SessionLocal()
    try:
        result["unpaid_cancelled"] = expire_unpaid(db)
        result["no_shows_refunded"] = expire_no_shows(db)
        result["late_payments_refunded"] = refund_late_payments(db)
        result["reminders_sent"] = send_reminders(db)
        if any(result.values()):
            logger.info(f"Housekeeping: {result}")
    except Exception as e:
        db.rollback()
        log_error(logger, e, {}, "housekeeping_error")
    finally:
        db.close()
    return result


def run_if_due() -> None:
    """Cheap hook for request handlers: at most one pass a minute per process, in the background."""
    global _last_run
    if time.monotonic() - _last_run >= THROTTLE_SECONDS:
        _last_run = time.monotonic()
        threading.Thread(target=run_housekeeping, daemon=True).start()


async def housekeeping_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(run_housekeeping)
        except Exception as e:  # never let the timer die
            logger.error(f"Housekeeping loop error: {e}")
        await asyncio.sleep(LOOP_SECONDS)


def cron_secret_ok(provided: str) -> bool:
    secret = os.getenv("CRON_SECRET", "")
    import hmac
    return bool(secret) and hmac.compare_digest(provided or "", secret)
