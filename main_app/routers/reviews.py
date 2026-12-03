from uuid import UUID
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from ..auth import get_current_user
from ..db import get_db
from ..logging_config import get_logger, log_error
from ..models import Booking, Review, VehicleModel
from ..notifications import notify_user

logger = get_logger(__name__)

router = APIRouter(prefix="/reviews", tags=["reviews"])


class ReviewCreate(BaseModel):
    booking_id: str
    rating: int = Field(ge=1, le=5)
    comment: Optional[str] = Field(default=None, max_length=500)


def _uuid(value: str, what: str) -> UUID:
    try:
        return UUID(value)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {what} ID format")


def _review_dict(row) -> dict:
    return {
        "id": str(row["id"]),
        "rating": row["rating"],
        "comment": row["comment"],
        "reviewer_name": row["reviewer_name"],
        "reviewer_role": row["reviewer_role"],
        "created_at": row["created_at"].isoformat(),
    }


@router.post("/", status_code=status.HTTP_201_CREATED)
def create_review(
    body: ReviewCreate,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Rate the other party after a completed trip. The renter rates the owner/vehicle, the owner rates the renter."""
    user_id = _uuid(str(current_user_data["user_id"]), "user")
    booking = db.query(Booking).filter(Booking.id == _uuid(body.booking_id, "booking")).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    vehicle = db.query(VehicleModel).filter(VehicleModel.id == booking.vehicle_id).first()

    if booking.renter_id == user_id:
        role, reviewee = "renter", vehicle.owner_id
    elif vehicle and vehicle.owner_id == user_id:
        role, reviewee = "owner", booking.renter_id
    else:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You were not part of this booking")

    if booking.status != "completed":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can rate a trip once it is completed")
    if db.query(Review).filter(Review.booking_id == booking.id, Review.reviewer_id == user_id).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="You have already rated this trip")

    comment = (body.comment or "").strip() or None
    review = Review(
        booking_id=booking.id,
        vehicle_id=booking.vehicle_id,
        reviewer_id=user_id,
        reviewee_id=reviewee,
        reviewer_role=role,
        rating=body.rating,
        comment=comment,
    )
    db.add(review)
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        log_error(logger, e, {"booking_id": str(booking.id)}, "create_review_error")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not save your rating. Please try again.")
    notify_user(reviewee, "You got a new rating", f"{body.rating} out of 5 stars from your recent trip.", {"type": "rating_received", "bookingId": str(booking.id)})
    logger.info("Review created", extra={"booking_id": str(booking.id), "role": role, "rating": body.rating})
    return {"message": "Thanks for your feedback", "id": str(review.id)}


@router.get("/booking/{booking_id}")
def booking_review_status(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Has the current user rated this trip yet, and can they?"""
    user_id = _uuid(str(current_user_data["user_id"]), "user")
    booking = db.query(Booking).filter(Booking.id == _uuid(booking_id, "booking")).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    vehicle = db.query(VehicleModel).filter(VehicleModel.id == booking.vehicle_id).first()
    if booking.renter_id != user_id and not (vehicle and vehicle.owner_id == user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You were not part of this booking")

    mine = db.query(Review).filter(Review.booking_id == booking.id, Review.reviewer_id == user_id).first()
    return {
        "can_review": booking.status == "completed" and mine is None,
        "my_review": {"rating": mine.rating, "comment": mine.comment} if mine else None,
    }


@router.get("/vehicle/{vehicle_id}")
def vehicle_reviews(
    vehicle_id: str,
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """Renters' ratings of a vehicle and its owner, newest first, with the average."""
    vid = str(_uuid(vehicle_id, "vehicle"))
    summary = db.execute(text("""
        SELECT COALESCE(ROUND(AVG(rating)::numeric, 1), 0) AS average, COUNT(*) AS count
        FROM reviews WHERE vehicle_id::text = :vid AND reviewer_role = 'renter'
    """), {"vid": vid}).mappings().first()
    rows = db.execute(text("""
        SELECT r.id, r.rating, r.comment, r.reviewer_role, r.created_at, u.full_name AS reviewer_name
        FROM reviews r JOIN users u ON u.id = r.reviewer_id
        WHERE r.vehicle_id::text = :vid AND r.reviewer_role = 'renter'
        ORDER BY r.created_at DESC LIMIT :limit
    """), {"vid": vid, "limit": limit}).mappings().all()
    return {"average": float(summary["average"]), "count": summary["count"], "reviews": [_review_dict(r) for r in rows]}


@router.get("/me")
def my_ratings(
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Ratings the current user has received: as a host (from renters) and as a renter (from owners)."""
    rows = db.execute(text("""
        SELECT reviewer_role, ROUND(AVG(rating)::numeric, 1) AS average, COUNT(*) AS count
        FROM reviews WHERE reviewee_id::text = :uid GROUP BY reviewer_role
    """), {"uid": str(current_user_data["user_id"])}).mappings().all()
    out = {"as_host": {"average": 0.0, "count": 0}, "as_renter": {"average": 0.0, "count": 0}}
    for r in rows:
        key = "as_host" if r["reviewer_role"] == "renter" else "as_renter"
        out[key] = {"average": float(r["average"]), "count": r["count"]}
    return out
