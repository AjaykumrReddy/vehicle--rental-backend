from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..db import get_db

router = APIRouter(prefix="/notifications", tags=["notifications"])


class TokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=300)
    platform: Optional[str] = None


class ReadBody(BaseModel):
    ids: Optional[List[str]] = None  # omit to mark everything read


@router.post("/token")
def register_token(body: TokenBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Register this device for push. The same device logging in as someone else moves the token to them."""
    db.execute(text("""
        INSERT INTO push_tokens (token, user_id, platform, updated_at) VALUES (:token, :uid, :platform, now())
        ON CONFLICT (token) DO UPDATE SET user_id = EXCLUDED.user_id, platform = EXCLUDED.platform, updated_at = now()
    """), {"token": body.token, "uid": current_user["user_id"], "platform": body.platform})
    db.commit()
    return {"success": True}


@router.delete("/token")
def unregister_token(body: TokenBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(text("DELETE FROM push_tokens WHERE token = :token AND user_id::text = :uid"), {"token": body.token, "uid": current_user["user_id"]})
    db.commit()
    return {"success": True}


@router.get("/")
def list_notifications(limit: int = Query(50, ge=1, le=100), current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    rows = db.execute(text("""
        SELECT id, title, body, data, read_at, created_at FROM notifications
        WHERE user_id::text = :uid
        ORDER BY created_at DESC LIMIT :limit
    """), {"uid": uid, "limit": limit}).mappings().all()
    unread = db.execute(text("""
        SELECT COUNT(*) FROM notifications WHERE user_id::text = :uid AND read_at IS NULL
    """), {"uid": uid}).scalar()
    return {
        "unread": unread,
        "items": [
            {"id": str(r["id"]), "title": r["title"], "body": r["body"], "data": r["data"] or {},
             "read": r["read_at"] is not None, "created_at": r["created_at"].isoformat()}
            for r in rows
        ],
    }


@router.post("/read")
def mark_read(body: ReadBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    uid = str(current_user["user_id"])
    if body.ids:
        db.execute(text("UPDATE notifications SET read_at = now() WHERE user_id::text = :uid AND read_at IS NULL AND id::text = ANY(:ids)"), {"uid": uid, "ids": body.ids})
    else:
        db.execute(text("UPDATE notifications SET read_at = now() WHERE user_id::text = :uid AND read_at IS NULL"), {"uid": uid})
    db.commit()
    return {"success": True}
