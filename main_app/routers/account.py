from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..auth import forget_user, get_current_user
from ..db import get_db
from ..lifecycle import NO_SHOW_OWNER_SHARE
from ..logging_config import get_logger
from .licence import LICENCE_BUCKET
from .payouts import EARNED_SQL, HOLD_HOURS
from .vehicle_verification import DOCS_BUCKET
from .vehicles import supabase

logger = get_logger(__name__)
router = APIRouter(prefix="/account", tags=["account"])


@router.delete("/me")
def delete_my_account(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete the account: personal details and documents are removed. Bookings and payments stay (without a name) because
    money records must be kept, and the other party still needs their history."""
    uid = str(current_user["user_id"])

    open_trips = db.execute(text("""
        SELECT COUNT(*) FROM bookings b JOIN vehicles v ON v.id = b.vehicle_id
        WHERE (b.renter_id::text = :u OR v.owner_id::text = :u) AND b.status IN ('confirmed', 'active')
    """), {"u": uid}).scalar()
    if open_trips:
        raise HTTPException(status_code=409, detail="You have bookings that are confirmed or in progress. Finish or cancel them first.")
    unpaid = db.execute(text(f"SELECT COALESCE(SUM(amount), 0) FROM ({EARNED_SQL}) e WHERE e.owner_id::text = :owner"),
                        {"share": NO_SHOW_OWNER_SHARE, "hold": HOLD_HOURS, "owner": uid}).scalar()
    if unpaid and float(unpaid) > 0:
        raise HTTPException(status_code=409, detail="You still have earnings that have not been paid out. Wait for the payout, then delete your account.")

    licence = db.execute(text("SELECT photo_path FROM driving_licences WHERE user_id::text = :u"), {"u": uid}).scalar()
    docs = [p for r in db.execute(text("SELECT rc_path, insurance_path FROM vehicles WHERE owner_id::text = :u"), {"u": uid}) for p in r if p]

    # Requests nobody has paid for yet are closed; their other side is told by the normal cancelled state
    db.execute(text("""
        UPDATE bookings SET status = 'cancelled', cancelled_at = now(), cancellation_reason = 'Account deleted'
        WHERE status = 'pending' AND (renter_id::text = :u OR vehicle_id IN (SELECT id FROM vehicles WHERE owner_id::text = :u))
    """), {"u": uid})
    db.execute(text("UPDATE vehicles SET deleted_at = now(), available = false, rc_path = NULL, insurance_path = NULL WHERE owner_id::text = :u AND deleted_at IS NULL"), {"u": uid})
    db.execute(text("DELETE FROM push_tokens WHERE user_id::text = :u"), {"u": uid})
    db.execute(text("DELETE FROM notifications WHERE user_id::text = :u"), {"u": uid})
    db.execute(text("DELETE FROM owner_payout_accounts WHERE user_id::text = :u"), {"u": uid})
    db.execute(text("DELETE FROM driving_licences WHERE user_id::text = :u"), {"u": uid})
    db.execute(text("""
        UPDATE users SET full_name = 'Deleted user', email = NULL, phone_number = 'deleted_' || id::text, profile_image = NULL,
            address = NULL, otp_code = NULL, otp_expires_at = NULL, is_active = false, deleted_at = now()
        WHERE id::text = :u
    """), {"u": uid})
    db.commit()
    forget_user(uid)

    for bucket, paths in ((LICENCE_BUCKET, [licence] if licence else []), (DOCS_BUCKET, docs)):
        if paths:
            try:
                supabase.storage.from_(bucket).remove(paths)
            except Exception as e:  # the account is gone either way; files can be swept later
                logger.warning(f"Could not remove stored files for a deleted account: {e}")
    logger.info("Account deleted", extra={"user_id": uid})
    return {"success": True}
