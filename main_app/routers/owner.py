from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from uuid import UUID
from datetime import datetime, timezone, timedelta
from typing import List, Optional
from ..db import get_db
from ..models import VehicleModel, Booking, VehicleAvailabilitySlot, VehiclePhoto
from ..schemas import OwnerDashboardStats, OwnerBookingResponse, BookingActionRequest, TripStartRequest, TripCompleteRequest
from ..auth import get_current_user
from ..logging_config import get_logger, log_error
from ..lifecycle import (pickup_code, START_EARLY_MINUTES, hold_until, auto_cancel_at, EXTEND_STEP_MINUTES,
                         MAX_EXTENSIONS, NO_SHOW_OWNER_SHARE)
from ..housekeeping import run_if_due
from ..payment.models import Payment
from ..payment.service import PaymentService, CashfreeError
import hmac
from ..notifications import notify_booking_event, notify_user

logger = get_logger(__name__)

router = APIRouter(prefix="/owner", tags=["owner"])

@router.patch("/bookings/{booking_id}/approve")
def approve_booking(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Approve a pending booking"""
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid booking ID format"
        )
    
    # Check if booking belongs to owner's vehicle
    booking = db.query(Booking).join(VehicleModel).filter(
        Booking.id == booking_uuid,
        VehicleModel.owner_id == current_user_data["user_id"],
        Booking.status == 'pending'
    ).first()
    
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found or cannot be approved"
        )
    
    booking.status = 'confirmed'
    booking.confirmed_at = datetime.now(timezone.utc)
    
    try:
        db.commit()
        
        logger.info(f"Booking approved by owner", extra={
            "booking_id": str(booking_uuid),
            "owner_id": current_user_data["user_id"],
            "renter_id": str(booking.renter_id),
            "vehicle_id": str(booking.vehicle_id),
            "booking_amount": float(booking.total_amount),
            "booking_start": booking.start_time.isoformat()
        })
        
        return {"message": "Booking approved successfully"}
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {
            "booking_id": str(booking_uuid),
            "owner_id": current_user_data["user_id"]
        }, "booking_approval_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to approve booking"
        )

@router.patch("/bookings/{booking_id}/reject")
def reject_booking(
    booking_id: str,
    reason: str = Query(..., min_length=1, max_length=500),
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Reject a pending booking"""
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid booking ID format"
        )
    
    booking = db.query(Booking).join(VehicleModel).filter(
        Booking.id == booking_uuid,
        VehicleModel.owner_id == current_user_data["user_id"],
        Booking.status == 'pending'
    ).first()
    
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found or cannot be rejected"
        )
    
    booking.status = 'cancelled'
    booking.cancelled_at = datetime.now(timezone.utc)
    booking.cancellation_reason = f"Rejected by owner: {reason}"
    
    try:
        db.commit()
        
        logger.info(f"Booking rejected by owner", extra={
            "booking_id": str(booking_uuid),
            "owner_id": current_user_data["user_id"],
            "renter_id": str(booking.renter_id),
            "vehicle_id": str(booking.vehicle_id),
            "rejection_reason": reason,
            "booking_amount": float(booking.total_amount)
        })
        
        return {"message": "Booking rejected successfully"}
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {
            "booking_id": str(booking_uuid),
            "owner_id": current_user_data["user_id"],
            "reason": reason
        }, "booking_rejection_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to reject booking"
        )

@router.get("/bookings/pending")
def get_pending_bookings(
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all pending bookings for owner's vehicles"""
    owner_id = current_user_data["user_id"]
    
    bookings_sql = """
        SELECT 
            b.id, b.start_time, b.end_time, b.total_amount, b.created_at,
            b.pickup_address, b.special_instructions,
            v.vehicle_type, v.brand, v.model, v.license_plate,
            u.full_name as renter_name, u.phone_number as renter_phone
        FROM bookings b
        JOIN vehicles v ON b.vehicle_id = v.id
        JOIN users u ON b.renter_id = u.id
        WHERE v.owner_id = :owner_id AND b.status = 'pending'
        ORDER BY b.created_at ASC
    """
    
    bookings = db.execute(text(bookings_sql), {"owner_id": owner_id}).fetchall()
    
    return [
        {
            "booking_id": str(booking.id),
            "vehicle" : {
                "vehicle_type": booking.vehicle_type,
                "brand": booking.brand,
                "model": booking.model,
                "license_plate": booking.license_plate
            },
            "customer":{
                "name": booking.renter_name,
                "phone": booking.renter_phone
            },
            "start_time": booking.start_time.isoformat(),
            "end_time": booking.end_time.isoformat(),
            "total_amount": float(booking.total_amount),
            "pickup_address": booking.pickup_address,
            "special_instructions": booking.special_instructions,
            "created_at": booking.created_at.isoformat()
        }
        for booking in bookings
    ]

@router.get("/bookings/active")
def get_active_bookings(
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all active/confirmed bookings for owner's vehicles"""
    run_if_due()
    owner_id = current_user_data["user_id"]
    
    bookings_sql = """
        SELECT 
            b.id, b.start_time, b.end_time, b.status, b.total_amount, b.created_at,
            b.pickup_address, b.dropoff_address, b.payment_status, b.started_at,
            b.security_deposit, b.deposit_status, b.base_amount, b.start_extension_minutes,
            v.vehicle_type, v.brand, v.model, v.license_plate,
            u.full_name as renter_name, u.phone_number as renter_phone
        FROM bookings b
        JOIN vehicles v ON b.vehicle_id = v.id
        JOIN users u ON b.renter_id = u.id
        WHERE v.owner_id = :owner_id AND b.status IN ('confirmed', 'active')
        ORDER BY b.start_time ASC
    """
    
    bookings = db.execute(text(bookings_sql), {"owner_id": owner_id}).fetchall()
    
    return [
        {
            "id": str(booking.id),
            "vehicle" : {
                "vehicle_type": booking.vehicle_type,
                "brand": booking.brand,
                "model": booking.model,
                "license_plate": booking.license_plate
            },
            "customer":{
                "name": booking.renter_name,
                "phone": booking.renter_phone
            },
            "start_time": booking.start_time.isoformat(),
            "end_time": booking.end_time.isoformat(),
            "status": booking.status.upper(),
            "total_amount": float(booking.total_amount),
            "pickup_address": booking.pickup_address,
            "dropoff_address": booking.dropoff_address,
            "payment_status": (booking.payment_status or "").upper(),
            "started_at": booking.started_at.isoformat() if booking.started_at else None,
            "hold_until": hold_until(booking.start_time, booking.end_time, booking.start_extension_minutes).isoformat() if booking.status == 'confirmed' else None,
            "can_extend": booking.status == 'confirmed' and booking.start_extension_minutes < EXTEND_STEP_MINUTES * MAX_EXTENSIONS,
            "base_amount": float(booking.base_amount or 0),
            "security_deposit": float(booking.security_deposit or 0),
            "deposit_status": booking.deposit_status,
            "created_at": booking.created_at.isoformat()
        }
        for booking in bookings
    ]

def _owner_booking(db: Session, booking_id: str, owner_id) -> Booking:
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid booking ID format")
    booking = db.query(Booking).join(VehicleModel).filter(
        Booking.id == booking_uuid,
        VehicleModel.owner_id == owner_id,
    ).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return booking


@router.patch("/bookings/{booking_id}/start")
def start_trip(
    booking_id: str,
    body: TripStartRequest,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Owner hands the vehicle over: confirmed + paid booking, renter's pickup code, within the booked window."""
    booking = _owner_booking(db, booking_id, current_user_data["user_id"])
    if booking.status != 'confirmed' or booking.payment_status != 'paid':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only paid, confirmed bookings can be started")
    now = datetime.now(timezone.utc)
    if now < booking.start_time - timedelta(minutes=START_EARLY_MINUTES):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="It is too early to start this trip. You can start it up to an hour before pickup.")
    if now >= booking.end_time:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This booking's time has already ended")
    if not hmac.compare_digest(body.pickup_code.strip(), pickup_code(booking.id)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="That pickup code is not correct. Ask the renter to check the code in their booking.")

    booking.status = 'active'
    booking.started_at = now
    db.commit()
    notify_booking_event(booking.id, "trip_started")
    logger.info("Trip started", extra={"booking_id": str(booking.id), "owner_id": current_user_data["user_id"]})
    return {"message": "Trip started", "status": "ACTIVE", "started_at": now.isoformat()}


@router.patch("/bookings/{booking_id}/extend-wait")
def extend_wait(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """The renter is running late: hold the pickup for another hour (up to MAX_EXTENSIONS times)."""
    booking = _owner_booking(db, booking_id, current_user_data["user_id"])
    now = datetime.now(timezone.utc)
    if booking.status != 'confirmed' or booking.payment_status != 'paid':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only paid, confirmed bookings can be extended")
    if now >= auto_cancel_at(booking.start_time, booking.end_time, booking.start_extension_minutes):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="The waiting period is over")
    if booking.start_extension_minutes >= EXTEND_STEP_MINUTES * MAX_EXTENSIONS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You have already extended the wait the maximum number of times")
    booking.start_extension_minutes += EXTEND_STEP_MINUTES
    db.commit()
    notify_booking_event(booking.id, "wait_extended")
    until = hold_until(booking.start_time, booking.end_time, booking.start_extension_minutes)
    return {"message": "Pickup held for another hour", "hold_until": until.isoformat(),
            "can_extend": booking.start_extension_minutes < EXTEND_STEP_MINUTES * MAX_EXTENSIONS}


OWNER_CANCEL_WARN = 2     # cancellations in the window before the owner is warned
OWNER_CANCEL_REVIEW = 3   # and before an admin is told
OWNER_CANCEL_WINDOW_DAYS = 90


@router.patch("/bookings/{booking_id}/cancel")
def owner_cancel_booking(
    booking_id: str,
    reason: str = Query(..., min_length=3, max_length=300),
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """The owner cannot hand the vehicle over (breakdown, emergency). The renter is refunded in full.
    Repeated cancellations are counted and reviewed."""
    booking = _owner_booking(db, booking_id, current_user_data["user_id"])
    if booking.status != 'confirmed' or booking.payment_status != 'paid':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only a paid booking that has not started can be cancelled this way")
    payment = db.query(Payment).filter(Payment.booking_id == booking.id, Payment.status == 'paid').first()
    if not payment:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No paid payment found for this booking")
    try:
        refund = PaymentService(db).process_refund(payment.id, None, f"Cancelled by owner: {reason.strip()}")
    except (CashfreeError, ValueError) as e:
        db.rollback()
        log_error(logger, e, {"booking_id": str(booking.id)}, "owner_cancel_refund_error")
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The refund could not be processed, so the booking was not cancelled. Please try again.")

    booking.cancelled_by = 'owner'
    db.commit()
    notify_booking_event(booking.id, "cancelled_by_owner")

    owner_id = str(current_user_data["user_id"])
    recent = db.execute(text("""
        SELECT COUNT(*) FROM bookings b JOIN vehicles v ON v.id = b.vehicle_id
        WHERE v.owner_id::text = :o AND b.cancelled_by = 'owner' AND b.cancelled_at > now() - make_interval(days => :d)
    """), {"o": owner_id, "d": OWNER_CANCEL_WINDOW_DAYS}).scalar()
    if recent == OWNER_CANCEL_WARN:
        notify_user(owner_id, "Please avoid cancelling", "You have cancelled 2 paid bookings recently. More cancellations can lead to your listings being reviewed.", {"type": "owner_cancel_warning", "role": "owner"})
    elif recent >= OWNER_CANCEL_REVIEW:
        import os
        for admin_id in [a.strip() for a in os.getenv("ADMIN_USER_IDS", "").split(",") if a.strip()]:
            notify_user(admin_id, "Owner cancelled again", f"An owner has cancelled {recent} paid bookings in {OWNER_CANCEL_WINDOW_DAYS} days.", {"type": "owner_cancel_review"})
    logger.info("Booking cancelled by owner", extra={"booking_id": str(booking.id), "recent_cancellations": recent})
    return {"message": "Booking cancelled and the renter is being refunded", "refund_amount": refund["amount"], "recent_cancellations": recent}


@router.patch("/bookings/{booking_id}/no-show")
def mark_no_show(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """The renter never came. After the pickup hold ends the owner keeps the rental amount; the deposit is refunded."""
    booking = _owner_booking(db, booking_id, current_user_data["user_id"])
    now = datetime.now(timezone.utc)
    if booking.status != 'confirmed' or booking.payment_status != 'paid':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only paid, confirmed bookings can be marked as a no-show")
    held_until = hold_until(booking.start_time, booking.end_time, booking.start_extension_minutes)
    if now < held_until:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You can mark a no-show once the pickup hold ends")

    deposit = float(booking.security_deposit or 0)
    if deposit > 0:
        payment = db.query(Payment).filter(Payment.booking_id == booking.id, Payment.status == 'paid').first()
        if not payment:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No paid payment found for this booking")
        try:
            PaymentService(db).refund_deposit(payment.id, deposit, "Renter did not show up: deposit returned")
        except (CashfreeError, ValueError) as e:
            db.rollback()
            log_error(logger, e, {"booking_id": str(booking.id)}, "no_show_deposit_refund_error")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The deposit refund could not be processed. Please try again.")

    booking.status = 'no_show'
    booking.completed_at = now
    booking.cancellation_reason = "Renter did not show up"
    booking.deposit_status = 'released' if deposit > 0 else 'none'
    db.commit()
    notify_booking_event(booking.id, "no_show")
    owner_amount = round(float(booking.base_amount or 0) * NO_SHOW_OWNER_SHARE, 2)
    logger.info("Booking marked no-show", extra={"booking_id": str(booking.id), "owner_amount": owner_amount})
    return {"message": "Marked as a no-show", "status": "NO_SHOW", "owner_amount": owner_amount}


@router.patch("/bookings/{booking_id}/complete")
def complete_trip(
    booking_id: str,
    body: TripCompleteRequest,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Owner gets the vehicle back: finish the trip and release (or withhold, with a reason) the security deposit."""
    booking = _owner_booking(db, booking_id, current_user_data["user_id"])
    if booking.status != 'active':
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only trips in progress can be completed")

    note = (body.note or "").strip()
    deposit = float(booking.security_deposit or 0)
    now = datetime.now(timezone.utc)

    if deposit <= 0:
        deposit_status = 'none'
    elif body.release_deposit:
        payment = db.query(Payment).filter(Payment.booking_id == booking.id, Payment.status == 'paid').first()
        if not payment:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No paid payment found for this booking, so the deposit cannot be refunded")
        try:
            PaymentService(db).refund_deposit(payment.id, deposit, "Security deposit released")
        except (CashfreeError, ValueError) as e:
            db.rollback()
            log_error(logger, e, {"booking_id": str(booking.id)}, "deposit_release_error")
            raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The deposit refund could not be processed, so the trip was not completed. Please try again.")
        deposit_status = 'released'
    else:
        if len(note) < 5:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Explain why you are keeping the deposit (at least 5 characters)")
        deposit_status = 'withheld'

    booking.status = 'completed'
    booking.completed_at = now
    booking.deposit_status = deposit_status
    booking.deposit_note = note or None
    db.commit()

    notify_booking_event(booking.id, "trip_completed")
    late_minutes = max(0, int((now - booking.end_time).total_seconds() // 60))
    logger.info("Trip completed", extra={"booking_id": str(booking.id), "deposit_status": deposit_status, "late_minutes": late_minutes})
    return {"message": "Trip completed", "status": "COMPLETED", "deposit_status": deposit_status, "late_minutes": late_minutes}


@router.get("/vehicles")
def get_owner_vehicles(
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all vehicles owned by current user with booking stats"""
    owner_id = current_user_data["user_id"]
    
    vehicles_sql = """
        SELECT 
            v.id, v.brand, v.model, v.vehicle_type, v.color, v.year, 
            v.license_plate, v.available, v.created_at, v.verification_status,
            COUNT(b.id) as total_bookings,
            COUNT(CASE WHEN b.status = 'pending' THEN 1 END) as pending_bookings,
            COUNT(CASE WHEN b.status IN ('confirmed', 'active') THEN 1 END) as active_bookings,
            COALESCE(SUM(CASE WHEN b.status IN ('confirmed', 'completed') THEN b.total_amount END), 0) as total_earnings
        FROM vehicles v
        LEFT JOIN bookings b ON v.id = b.vehicle_id
        WHERE v.owner_id = :owner_id AND v.deleted_at IS NULL
        GROUP BY v.id
        ORDER BY v.created_at DESC
    """
    
    vehicles = db.execute(text(vehicles_sql), {"owner_id": owner_id}).fetchall()
    
    return {
        "vehicles": [
            {
                "id": str(vehicle.id),
                "name": f"{vehicle.brand} {vehicle.model}",
                "vehicle_type": vehicle.vehicle_type,
                "color": vehicle.color,
                "year": vehicle.year,
                "license_plate": vehicle.license_plate,
                "available": vehicle.available,
                "verification_status": vehicle.verification_status,
                "stats": {
                    "total_bookings": vehicle.total_bookings,
                    "pending_bookings": vehicle.pending_bookings,
                    "active_bookings": vehicle.active_bookings,
                    "total_earnings": float(vehicle.total_earnings)
                },
                "created_at": vehicle.created_at.isoformat()
            }
            for vehicle in vehicles
        ]
    }

@router.patch("/vehicles/{vehicle_id}/toggle-availability")
def toggle_vehicle_availability(
    vehicle_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Toggle vehicle availability"""
    try:
        vehicle_uuid = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    vehicle = db.query(VehicleModel).filter(
        VehicleModel.id == vehicle_uuid,
        VehicleModel.owner_id == current_user_data["user_id"],
        VehicleModel.deleted_at.is_(None)
    ).first()
    
    if not vehicle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Vehicle not found"
        )
    
    old_status = vehicle.available
    vehicle.available = not vehicle.available
    
    try:
        db.commit()
        
        logger.info(f"Vehicle availability toggled", extra={
            "vehicle_id": str(vehicle_uuid),
            "owner_id": current_user_data["user_id"],
            "old_status": old_status,
            "new_status": vehicle.available,
            "vehicle_info": f"{vehicle.brand} {vehicle.model}"
        })
        
        return {
            "message": f"Vehicle {'activated' if vehicle.available else 'deactivated'} successfully",
            "available": vehicle.available
        }
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {
            "vehicle_id": str(vehicle_uuid),
            "owner_id": current_user_data["user_id"]
        }, "vehicle_availability_toggle_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to update vehicle availability"
        )

@router.get("/earnings")
def get_earnings_summary(
    current_user_data: dict = Depends(get_current_user),
    period: str = Query("month", regex="^(week|month|year)$"),
    db: Session = Depends(get_db)
):
    """Get earnings summary for different periods"""
    owner_id = current_user_data["user_id"]
    
    # Calculate date range based on period
    now = datetime.now(timezone.utc)
    if period == "week":
        start_date = now - timedelta(days=7)
    elif period == "month":
        start_date = now - timedelta(days=30)
    else:  # year
        start_date = now - timedelta(days=365)
    
    earnings_sql = """
        SELECT 
            DATE(b.completed_at) as date,
            COUNT(b.id) as bookings_count,
            SUM(CASE WHEN b.status = 'no_show' THEN b.base_amount * :share ELSE b.base_amount END) as daily_earnings
        FROM bookings b
        JOIN vehicles v ON b.vehicle_id = v.id
        WHERE v.owner_id = :owner_id 
        AND b.status IN ('completed', 'no_show')
        AND b.completed_at >= :start_date
        GROUP BY DATE(b.completed_at)
        ORDER BY date DESC
    """
    
    earnings = db.execute(text(earnings_sql), {
        "owner_id": owner_id,
        "start_date": start_date,
        "share": NO_SHOW_OWNER_SHARE
    }).fetchall()
    
    total_earnings = sum(float(e.daily_earnings) for e in earnings)
    total_bookings = sum(e.bookings_count for e in earnings)
    
    return {
        "period": period,
        "total_earnings": total_earnings,
        "total_bookings": total_bookings,
        "daily_breakdown": [
            {
                "date": earning.date.isoformat(),
                "bookings": earning.bookings_count,
                "earnings": float(earning.daily_earnings)
            }
            for earning in earnings
        ]
    }