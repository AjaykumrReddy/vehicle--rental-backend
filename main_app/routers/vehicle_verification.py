import json
import os
import uuid
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import plate_ocr
from ..auth import get_current_user
from ..db import get_db
from ..logging_config import get_logger, log_error
from ..notifications import notify_user
from ..payment.router import _is_admin
from .licence import _clean_image
from .vehicles import PRIVATE_PHOTO_BUCKET, supabase

logger = get_logger(__name__)
router = APIRouter(prefix="/vehicle-verification", tags=["vehicle-verification"])

DOCS_BUCKET = "vehicle-documents"  # private: signed URLs for admins only
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
SIGNED_URL_SECONDS = 600
_bucket_ready = False


def _ensure_bucket() -> None:
    global _bucket_ready
    if _bucket_ready:
        return
    try:
        supabase.storage.create_bucket(DOCS_BUCKET, options={"public": False})
    except Exception:
        pass  # already exists
    _bucket_ready = True


def _vehicle(db: Session, vehicle_id: str, user_id: str):
    row = db.execute(text("""
        SELECT id, brand, model, year, license_plate, owner_id, verification_status, rejection_reason,
               rc_path, insurance_path, insurance_expiry
        FROM vehicles WHERE id::text = :v AND owner_id::text = :u AND deleted_at IS NULL
    """), {"v": vehicle_id, "u": str(user_id)}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    return row


def _plate_photo_paths(db: Session, vehicle_id: str) -> List[str]:
    rows = db.execute(text("""
        SELECT original_photo_url FROM vehicle_photos WHERE vehicle_id::text = :v AND shows_plate ORDER BY created_at
    """), {"v": vehicle_id}).all()
    return [r[0] for r in rows]


async def _read_upload(file: UploadFile) -> bytes:
    raw = await file.read()
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="That photo is too large. Use one under 8 MB.")
    return _clean_image(raw, max_side=2400)


def _store(user_id: str, vehicle_id: str, kind: str, jpeg: bytes) -> str:
    _ensure_bucket()
    path = f"{vehicle_id}/{kind}_{uuid.uuid4().hex}.jpg"
    try:
        supabase.storage.from_(DOCS_BUCKET).upload(path, jpeg, {"content-type": "image/jpeg"})
    except Exception as e:
        log_error(logger, e, {"user_id": user_id, "vehicle_id": vehicle_id}, "vehicle_doc_upload_error")
        raise HTTPException(status_code=500, detail="Could not save the document. Try again.")
    return path


def _remove(path: Optional[str]) -> None:
    if path:
        try:
            supabase.storage.from_(DOCS_BUCKET).remove([path])
        except Exception:
            pass


@router.post("/{vehicle_id}/documents")
async def upload_documents(
    vehicle_id: str,
    insurance_expiry: Optional[str] = Form(None),
    rc: Optional[UploadFile] = File(None),
    insurance: Optional[UploadFile] = File(None),
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    uid = str(current_user["user_id"])
    v = _vehicle(db, vehicle_id, uid)
    if not (rc or insurance or insurance_expiry):
        raise HTTPException(status_code=400, detail="Add the RC or the insurance copy.")
    expiry = None
    if insurance_expiry:
        try:
            expiry = date.fromisoformat(insurance_expiry)
        except ValueError:
            raise HTTPException(status_code=400, detail="Enter the insurance expiry date as YYYY-MM-DD.")
        if expiry <= date.today():
            raise HTTPException(status_code=400, detail="This insurance has expired. Add a valid policy.")

    new_rc = _store(uid, vehicle_id, "rc", await _read_upload(rc)) if rc else None
    new_ins = _store(uid, vehicle_id, "insurance", await _read_upload(insurance)) if insurance else None

    db.execute(text("""
        UPDATE vehicles SET
            rc_path = COALESCE(:rc, rc_path),
            insurance_path = COALESCE(:ins, insurance_path),
            insurance_expiry = COALESCE(:exp, insurance_expiry),
            verification_status = CASE WHEN verification_status = 'approved' THEN 'draft' ELSE verification_status END
        WHERE id::text = :v
    """), {"rc": new_rc, "ins": new_ins, "exp": expiry, "v": vehicle_id})
    db.commit()
    if new_rc:
        _remove(v["rc_path"])
    if new_ins:
        _remove(v["insurance_path"])
    return {"success": True}


@router.get("/{vehicle_id}/status")
def verification_status(vehicle_id: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    v = _vehicle(db, vehicle_id, str(current_user["user_id"]))
    return {
        "status": v["verification_status"],
        "rejection_reason": v["rejection_reason"] if v["verification_status"] == "rejected" else None,
        "has_plate_photo": bool(_plate_photo_paths(db, vehicle_id)),
        "has_rc": bool(v["rc_path"]),
        "has_insurance": bool(v["insurance_path"]),
        "insurance_expiry": v["insurance_expiry"].isoformat() if v["insurance_expiry"] else None,
    }


@router.post("/{vehicle_id}/submit")
def submit_for_review(vehicle_id: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    v = _vehicle(db, vehicle_id, uid)
    if v["verification_status"] == "approved":
        raise HTTPException(status_code=400, detail="This vehicle is already approved.")
    plate_paths = _plate_photo_paths(db, vehicle_id)
    if not plate_paths:
        raise HTTPException(status_code=400, detail="Add a photo that clearly shows the number plate.")
    if not v["rc_path"]:
        raise HTTPException(status_code=400, detail="Add a photo of the RC (registration certificate).")
    if not v["insurance_path"] or not v["insurance_expiry"]:
        raise HTTPException(status_code=400, detail="Add your insurance copy and its expiry date.")
    if v["insurance_expiry"] <= date.today():
        raise HTTPException(status_code=400, detail="Your insurance has expired. Add a valid policy.")

    # Compare the plate in the photos and on the RC with the number the owner typed
    result = {"ocr": plate_ocr.ocr_available(), "photo": {"status": "unreadable", "read": []}, "rc": {"status": "unreadable", "read": []}}
    try:
        photo_candidates: List[str] = []
        for path in plate_paths[:3]:
            data = supabase.storage.from_(PRIVATE_PHOTO_BUCKET).download(path)
            photo_candidates += plate_ocr.read_plates(data)
        result["photo"] = plate_ocr.compare(v["license_plate"], list(dict.fromkeys(photo_candidates)))
        rc_data = supabase.storage.from_(DOCS_BUCKET).download(v["rc_path"])
        result["rc"] = plate_ocr.compare(v["license_plate"], plate_ocr.read_plates(rc_data, document=True))
    except Exception as e:
        log_error(logger, e, {"vehicle_id": vehicle_id}, "vehicle_ocr_error")

    db.execute(text("""
        UPDATE vehicles SET verification_status = 'pending', rejection_reason = NULL, ocr_result = CAST(:r AS JSONB),
            verification_submitted_at = now(), verification_reviewed_at = NULL
        WHERE id::text = :v
    """), {"r": json.dumps(result), "v": vehicle_id})
    db.commit()

    for admin_id in [a.strip() for a in os.getenv("ADMIN_USER_IDS", "").split(",") if a.strip()]:
        notify_user(admin_id, "Vehicle to review", f"{v['brand']} {v['model']} ({v['license_plate']}) is waiting for a check.", {"type": "vehicle_submitted"})

    hints = []
    if result["photo"]["status"] in ("mismatch", "unreadable"):
        hints.append("We could not read the number plate in your photos. If it is hard to see, add a clearer, straight-on photo.")
    if result["rc"]["status"] in ("mismatch", "unreadable"):
        hints.append("We could not match the number on your RC. Make sure the whole RC is in the frame and readable.")
    logger.info("Vehicle submitted for review", extra={"vehicle_id": vehicle_id, "ocr": result})
    return {"status": "pending", "hints": hints}


def _require_admin(current_user: dict) -> None:
    if not _is_admin(str(current_user["user_id"])):
        raise HTTPException(status_code=403, detail="Not allowed")


def _sign(bucket: str, path: Optional[str]) -> Optional[str]:
    if not path:
        return None
    try:
        res = supabase.storage.from_(bucket).create_signed_url(path, SIGNED_URL_SECONDS)
        return res.get("signedURL") or res.get("signedUrl")
    except Exception as e:
        log_error(logger, e, {"path": path}, "vehicle_doc_sign_error")
        return None


@router.get("/admin/pending")
def pending_vehicles(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    rows = db.execute(text("""
        SELECT v.id, v.brand, v.model, v.year, v.license_plate, v.rc_path, v.insurance_path, v.insurance_expiry,
               v.ocr_result, v.verification_submitted_at, u.full_name, u.phone_number
        FROM vehicles v JOIN users u ON u.id = v.owner_id
        WHERE v.verification_status = 'pending' AND v.deleted_at IS NULL ORDER BY v.verification_submitted_at
    """)).mappings().all()
    items = []
    for r in rows:
        vid = str(r["id"])
        items.append({
            "vehicle_id": vid, "name": f"{r['brand']} {r['model']} {r['year']}", "license_plate": r["license_plate"],
            "owner_name": r["full_name"], "owner_phone": r["phone_number"],
            "insurance_expiry": r["insurance_expiry"].isoformat() if r["insurance_expiry"] else None,
            "ocr": r["ocr_result"] or {},
            "plate_photos": [u for u in (_sign(PRIVATE_PHOTO_BUCKET, p) for p in _plate_photo_paths(db, vid)) if u],
            "rc_url": _sign(DOCS_BUCKET, r["rc_path"]),
            "insurance_url": _sign(DOCS_BUCKET, r["insurance_path"]),
        })
    return {"items": items}


class ReviewBody(BaseModel):
    approve: bool
    reason: Optional[str] = None


@router.post("/admin/{vehicle_id}/review")
def review_vehicle(vehicle_id: str, body: ReviewBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    _require_admin(current_user)
    reason = (body.reason or "").strip()
    if not body.approve and not reason:
        raise HTTPException(status_code=400, detail="Tell the owner what to fix.")
    row = db.execute(text("""
        UPDATE vehicles SET verification_status = :s, rejection_reason = :r, verification_reviewed_at = now()
        WHERE id::text = :v AND verification_status = 'pending' AND deleted_at IS NULL
        RETURNING owner_id, brand, model
    """), {"s": "approved" if body.approve else "rejected", "r": None if body.approve else reason, "v": vehicle_id}).first()
    db.commit()
    if not row:
        raise HTTPException(status_code=404, detail="No pending vehicle with this ID")
    name = f"{row.brand} {row.model}"
    if body.approve:
        notify_user(str(row.owner_id), "Vehicle approved", f"{name} is now live for renters.", {"type": "vehicle_reviewed"})
    else:
        notify_user(str(row.owner_id), "Vehicle needs changes", f"{name}: {reason}", {"type": "vehicle_reviewed"})
    logger.info("Vehicle reviewed", extra={"vehicle_id": vehicle_id, "approved": body.approve})
    return {"success": True}
