import io
import re
import uuid
from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from PIL import Image, ImageOps
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..db import get_db
from ..logging_config import get_logger, log_error
from ..notifications import notify_user
from ..payment.router import _is_admin
from .vehicles import supabase

logger = get_logger(__name__)
router = APIRouter(prefix="/licence", tags=["licence"])

LICENCE_BUCKET = "driving-licences"  # private: only reachable through short-lived signed URLs
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
SIGNED_URL_SECONDS = 600
NUMBER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 \-/]{6,24}$")
_bucket_ready = False


def licence_status(row) -> str:
    """none | pending | approved | rejected | expired"""
    if not row:
        return "none"
    if row["status"] == "approved" and row["expiry_date"] < date.today():
        return "expired"
    return row["status"]


def _get(db: Session, user_id: str):
    return db.execute(text("SELECT * FROM driving_licences WHERE user_id::text = :u"), {"u": str(user_id)}).mappings().first()


def check_can_rent(db: Session, user_id: str, trip_end: datetime) -> Optional[str]:
    """None when the renter may book; otherwise the message to show them."""
    row = _get(db, user_id)
    state = licence_status(row)
    if state == "approved":
        end_day = (trip_end.astimezone(timezone.utc) if trip_end.tzinfo else trip_end).date()
        if row["expiry_date"] < end_day:
            return "Your driving licence expires before this trip ends. Add your renewed licence to book."
        return None
    return {
        "none": "Add your driving licence to book a vehicle.",
        "pending": "Your driving licence is being checked. You can book once it is approved.",
        "rejected": "Your driving licence was not accepted. Add it again to book a vehicle.",
        "expired": "Your driving licence has expired. Add your renewed licence to book a vehicle.",
    }[state]


def _ensure_bucket() -> None:
    global _bucket_ready
    if _bucket_ready:
        return
    try:
        supabase.storage.create_bucket(LICENCE_BUCKET, options={"public": False})
    except Exception:
        pass  # already exists
    _bucket_ready = True


def _clean_image(data: bytes, max_side: int = 1600) -> bytes:
    """Re-encode as JPEG (drops EXIF/GPS) and cap the size."""
    try:
        img = Image.open(io.BytesIO(data))
        img.draft("RGB", (max_side, max_side))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That file is not a readable photo.")
    img.thumbnail((max_side, max_side))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85)
    return out.getvalue()


def _mask(number: str) -> str:
    compact = re.sub(r"[\s\-/]", "", number)
    return "•" * max(len(compact) - 4, 0) + compact[-4:]


@router.get("/me")
def my_licence(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    row = _get(db, uid)
    return {
        "status": licence_status(row),
        "number": _mask(row["licence_number"]) if row else None,
        "expiry_date": row["expiry_date"].isoformat() if row else None,
        "rejection_reason": row["rejection_reason"] if row and row["status"] == "rejected" else None,
        "is_admin": _is_admin(uid),
    }


@router.post("/me")
async def submit_licence(
    licence_number: str = Form(...),
    expiry_date: str = Form(...),
    photo: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    uid = str(current_user["user_id"])
    number = licence_number.strip().upper()
    if not NUMBER_RE.match(number):
        raise HTTPException(status_code=400, detail="Enter your licence number as printed on the card.")
    try:
        expiry = date.fromisoformat(expiry_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Enter the expiry date as YYYY-MM-DD.")
    if expiry <= date.today():
        raise HTTPException(status_code=400, detail="This licence has expired. Add a valid one.")

    raw = await photo.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="The photo is too large. Use one under 8 MB.")
    jpeg = _clean_image(raw)

    _ensure_bucket()
    path = f"{uid}/{uuid.uuid4().hex}.jpg"
    try:
        supabase.storage.from_(LICENCE_BUCKET).upload(path, jpeg, {"content-type": "image/jpeg"})
    except Exception as e:
        log_error(logger, e, {"user_id": uid}, "licence_upload_error")
        raise HTTPException(status_code=500, detail="Could not save the photo. Try again.")

    old = _get(db, uid)
    db.execute(text("""
        INSERT INTO driving_licences (user_id, licence_number, expiry_date, photo_path, status, submitted_at)
        VALUES (:u, :n, :e, :p, 'pending', now())
        ON CONFLICT (user_id) DO UPDATE SET licence_number = :n, expiry_date = :e, photo_path = :p, status = 'pending',
            rejection_reason = NULL, reviewed_at = NULL, reviewed_by = NULL, submitted_at = now()
    """), {"u": uid, "n": number, "e": expiry, "p": path})
    db.commit()

    if old and old["photo_path"]:
        try:
            supabase.storage.from_(LICENCE_BUCKET).remove([old["photo_path"]])
        except Exception:
            pass

    admins = [a.strip() for a in __import__("os").getenv("ADMIN_USER_IDS", "").split(",") if a.strip()]
    for admin_id in admins:
        notify_user(admin_id, "Licence to review", "A renter submitted a driving licence.", {"type": "licence_submitted"})
    logger.info("Licence submitted", extra={"user_id": uid})
    return {"status": "pending"}


def _require_admin(current_user: dict) -> None:
    if not _is_admin(str(current_user["user_id"])):
        raise HTTPException(status_code=403, detail="Not allowed")


@router.get("/admin/pending")
def pending_licences(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    rows = db.execute(text("""
        SELECT l.user_id, l.licence_number, l.expiry_date, l.photo_path, l.submitted_at, u.full_name, u.phone_number
        FROM driving_licences l JOIN users u ON u.id = l.user_id
        WHERE l.status = 'pending' ORDER BY l.submitted_at
    """)).mappings().all()
    items = []
    for r in rows:
        try:
            res = supabase.storage.from_(LICENCE_BUCKET).create_signed_url(r["photo_path"], SIGNED_URL_SECONDS)
            url = res.get("signedURL") or res.get("signedUrl")
        except Exception as e:
            log_error(logger, e, {"user_id": str(r["user_id"])}, "licence_sign_error")
            url = None
        items.append({
            "user_id": str(r["user_id"]), "name": r["full_name"], "phone": r["phone_number"],
            "licence_number": r["licence_number"], "expiry_date": r["expiry_date"].isoformat(),
            "submitted_at": r["submitted_at"].isoformat(), "photo_url": url,
        })
    return {"items": items}


class ReviewBody(BaseModel):
    approve: bool
    reason: Optional[str] = None


@router.post("/admin/{user_id}/review")
def review_licence(user_id: str, body: ReviewBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    reason = (body.reason or "").strip()
    if not body.approve and not reason:
        raise HTTPException(status_code=400, detail="Tell the renter why the licence was not accepted.")
    result = db.execute(text("""
        UPDATE driving_licences SET status = :s, rejection_reason = :r, reviewed_at = now(), reviewed_by = :admin
        WHERE user_id::text = :u AND status = 'pending'
    """), {"s": "approved" if body.approve else "rejected", "r": None if body.approve else reason,
           "u": user_id, "admin": str(current_user["user_id"])})
    db.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="No pending licence for this user")
    if body.approve:
        notify_user(user_id, "Licence approved", "You can now book vehicles.", {"type": "licence_reviewed"})
    else:
        notify_user(user_id, "Licence not accepted", reason, {"type": "licence_reviewed"})
    logger.info("Licence reviewed", extra={"user_id": user_id, "approved": body.approve})
    return {"success": True}
