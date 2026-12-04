import json
import os
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import ratelimit
from ..auth import get_current_user
from ..db import get_db
from ..logging_config import get_logger, log_error
from ..notifications import notify_user
from ..payment.router import _is_admin
from .licence import _clean_image
from .vehicles import supabase

logger = get_logger(__name__)
router = APIRouter(prefix="/support", tags=["support"])

BUCKET = "support-evidence"  # private; reports and trip condition photos. Signed URLs only.
CATEGORIES = {"damage", "vehicle_problem", "safety", "payment", "owner_behaviour", "renter_behaviour", "other"}
MAX_PHOTOS_PER_REPORT = 4
MAX_CONDITION_PHOTOS = 8
MAX_BYTES = 8 * 1024 * 1024
SIGNED_SECONDS = 600
_bucket_ready = False


def _ensure_bucket() -> None:
    global _bucket_ready
    if _bucket_ready:
        return
    try:
        supabase.storage.create_bucket(BUCKET, options={"public": False})
    except Exception:
        pass
    _bucket_ready = True


async def _save(prefix: str, file: UploadFile) -> str:
    raw = await file.read()
    if len(raw) > MAX_BYTES:
        raise HTTPException(status_code=400, detail="A photo is too large. Use photos under 8 MB.")
    jpeg = _clean_image(raw, max_side=1800)
    _ensure_bucket()
    path = f"{prefix}/{uuid.uuid4().hex}.jpg"
    try:
        supabase.storage.from_(BUCKET).upload(path, jpeg, {"content-type": "image/jpeg"})
    except Exception as e:
        log_error(logger, e, {"prefix": prefix}, "support_upload_error")
        raise HTTPException(status_code=500, detail="Could not save the photo. Try again.")
    return path


def _sign(path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        res = supabase.storage.from_(BUCKET).create_signed_url(path, SIGNED_SECONDS)
        return res.get("signedURL") or res.get("signedUrl")
    except Exception as e:
        log_error(logger, e, {"path": path}, "support_sign_error")
        return None


def _admins() -> List[str]:
    return [a.strip() for a in os.getenv("ADMIN_USER_IDS", "").split(",") if a.strip()]


def _participant(db: Session, booking_id: str, user_id: str):
    """The booking, with which side this user is on. 404 for strangers, so IDs cannot be probed."""
    row = db.execute(text("""
        SELECT b.id, b.status, b.renter_id, v.owner_id, v.brand, v.model, COALESCE(b.completed_at, b.end_time) AS done_at
        FROM bookings b JOIN vehicles v ON v.id = b.vehicle_id WHERE b.id::text = :b
    """), {"b": booking_id}).mappings().first()
    if not row or user_id not in (str(row["renter_id"]), str(row["owner_id"])):
        raise HTTPException(status_code=404, detail="Booking not found")
    return row, ("renter" if user_id == str(row["renter_id"]) else "owner")


@router.get("/info")
def support_info():
    """How to reach you. Set SUPPORT_EMAIL (and optionally SUPPORT_PHONE, SUPPORT_HOURS) on the server."""
    return {"email": os.getenv("SUPPORT_EMAIL") or None, "phone": os.getenv("SUPPORT_PHONE") or None, "hours": os.getenv("SUPPORT_HOURS") or None}


# ---------- reports ----------

@router.post("/reports")
async def create_report(
    category: str = Form(...),
    message: str = Form(...),
    booking_id: Optional[str] = Form(None),
    photos: List[UploadFile] = File(default=[]),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    uid = str(current_user["user_id"])
    ratelimit.limit(f"report:{uid}", 5, 3600, "You have sent several reports. Please wait a while before sending more.")
    if category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="Choose what the problem is about.")
    message = message.strip()
    if len(message) < 10 or len(message) > 1500:
        raise HTTPException(status_code=400, detail="Describe the problem in 10 to 1500 characters.")
    if len(photos) > MAX_PHOTOS_PER_REPORT:
        raise HTTPException(status_code=400, detail=f"Add up to {MAX_PHOTOS_PER_REPORT} photos.")
    if booking_id:
        _participant(db, booking_id, uid)
    paths = [await _save(f"reports/{uid}", p) for p in photos if p.filename]
    report_id = db.execute(text("""
        INSERT INTO reports (reporter_id, booking_id, category, message, photo_paths)
        VALUES (CAST(:u AS uuid), CAST(:b AS uuid), :c, :m, CAST(:p AS jsonb)) RETURNING id
    """), {"u": uid, "b": booking_id, "c": category, "m": message, "p": json.dumps(paths)}).scalar()
    db.commit()
    for admin_id in _admins():
        notify_user(admin_id, "New problem report", message[:90], {"type": "report_submitted"})
    logger.info("Report created", extra={"report_id": str(report_id), "category": category})
    return {"id": str(report_id), "status": "open"}


@router.get("/reports/me")
def my_reports(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT id, category, message, status, admin_note, created_at, resolved_at FROM reports
        WHERE reporter_id::text = :u ORDER BY created_at DESC LIMIT 50
    """), {"u": str(current_user["user_id"])}).mappings().all()
    return {"items": [{
        "id": str(r["id"]), "category": r["category"], "message": r["message"], "status": r["status"],
        "admin_note": r["admin_note"], "created_at": r["created_at"].isoformat(),
        "resolved_at": r["resolved_at"].isoformat() if r["resolved_at"] else None,
    } for r in rows]}


def _require_admin(current_user: dict) -> None:
    if not _is_admin(str(current_user["user_id"])):
        raise HTTPException(status_code=403, detail="Not allowed")


def _condition(db: Session, booking_id: str, viewer: str):
    rows = db.execute(text("""
        SELECT id, stage, path, uploader_id FROM condition_photos WHERE booking_id::text = :b ORDER BY created_at
    """), {"b": booking_id}).mappings().all()
    out = {"pickup": [], "return": []}
    for r in rows:
        out[r["stage"]].append({"id": str(r["id"]), "url": _sign(r["path"]), "mine": str(r["uploader_id"]) == viewer})
    return out


@router.get("/admin/open")
def open_reports(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    rows = db.execute(text("""
        SELECT r.id, r.category, r.message, r.photo_paths, r.created_at, r.booking_id,
               u.full_name AS reporter, u.phone_number AS phone
        FROM reports r JOIN users u ON u.id = r.reporter_id WHERE r.status = 'open' ORDER BY r.created_at
    """)).mappings().all()
    items = []
    for r in rows:
        booking = None
        if r["booking_id"]:
            b = db.execute(text("""
                SELECT v.brand, v.model, v.license_plate, b.status, b.deposit_status, ru.full_name AS renter, ou.full_name AS owner
                FROM bookings b JOIN vehicles v ON v.id = b.vehicle_id
                JOIN users ru ON ru.id = b.renter_id JOIN users ou ON ou.id = v.owner_id WHERE b.id = :b
            """), {"b": r["booking_id"]}).mappings().first()
            if b:
                booking = {"vehicle": f"{b['brand']} {b['model']} {b['license_plate']}", "status": b["status"], "deposit": b["deposit_status"],
                           "renter": b["renter"], "owner": b["owner"], "photos": _condition(db, str(r["booking_id"]), "")}
        items.append({
            "id": str(r["id"]), "category": r["category"], "message": r["message"], "reporter": r["reporter"], "phone": r["phone"],
            "created_at": r["created_at"].isoformat(), "photos": [u for u in (_sign(p) for p in (r["photo_paths"] or [])) if u],
            "booking": booking,
        })
    return {"items": items}


class ResolveBody(BaseModel):
    note: str


@router.post("/admin/{report_id}/resolve")
def resolve_report(report_id: str, body: ResolveBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    note = body.note.strip()
    if len(note) < 3:
        raise HTTPException(status_code=400, detail="Write what was done, so the reporter knows.")
    row = db.execute(text("""
        UPDATE reports SET status = 'resolved', admin_note = :n, resolved_at = now()
        WHERE id::text = :r AND status = 'open' RETURNING reporter_id
    """), {"n": note, "r": report_id}).first()
    db.commit()
    if not row:
        raise HTTPException(status_code=404, detail="No open report with this ID")
    notify_user(str(row.reporter_id), "Your report was reviewed", note[:120], {"type": "report_resolved"})
    return {"success": True}


# ---------- trip condition photos ----------

@router.post("/bookings/{booking_id}/condition-photos")
async def add_condition_photo(
    booking_id: str,
    stage: str = Form(...),
    photo: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Either side can photograph the vehicle at pickup and at return. These settle damage disputes."""
    uid = str(current_user["user_id"])
    if stage not in ("pickup", "return"):
        raise HTTPException(status_code=400, detail="Stage must be pickup or return.")
    booking, _ = _participant(db, booking_id, uid)
    if booking["status"] not in ("confirmed", "active", "completed"):
        raise HTTPException(status_code=400, detail="Photos can be added while the booking is confirmed, in progress, or just finished.")
    have = db.execute(text("SELECT COUNT(*) FROM condition_photos WHERE booking_id::text = :b AND uploader_id::text = :u AND stage = :s"),
                      {"b": booking_id, "u": uid, "s": stage}).scalar()
    if have >= MAX_CONDITION_PHOTOS:
        raise HTTPException(status_code=400, detail=f"You can add up to {MAX_CONDITION_PHOTOS} photos for this step.")
    path = await _save(f"trips/{booking_id}", photo)
    db.execute(text("INSERT INTO condition_photos (booking_id, uploader_id, stage, path) VALUES (CAST(:b AS uuid), CAST(:u AS uuid), :s, :p)"),
               {"b": booking_id, "u": uid, "s": stage, "p": path})
    db.commit()
    return {"success": True}


@router.get("/bookings/{booking_id}/condition-photos")
def condition_photos(booking_id: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    _participant(db, booking_id, uid)
    return _condition(db, booking_id, uid)
