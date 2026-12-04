from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import text
from uuid import UUID
import math
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import List
from ..db import get_db
from ..models import Booking, VehicleModel, VehicleAvailabilitySlot
from ..schemas import BookingRequest, BookingResponse
from ..auth import get_current_user
from ..lifecycle import pickup_code, hold_until
from ..housekeeping import run_if_due
from ..notifications import notify_booking_event
from .licence import check_can_rent
from ..logging_config import get_logger, log_error
from ..payment.models import Payment
from ..payment.service import PaymentService, CashfreeError

logger = get_logger(__name__)

router = APIRouter(prefix="/bookings", tags=["bookings"])

SECURITY_DEPOSIT = Decimal("50")
PLATFORM_FEE_PERCENT = Decimal("10")


def calculate_price(slot: VehicleAvailabilitySlot, start: datetime, end: datetime) -> dict:
    """Server-side price: the cheaper of hourly and daily pricing, plus deposit and platform fee.
    Mirrors the app's price breakdown; the client's amounts are never trusted."""
    hours = max(1, math.ceil((end - start).total_seconds() / 3600))
    full_days, remaining = divmod(hours, 24)
    hourly = Decimal(str(slot.hourly_rate))

    base = hourly * hours
    if slot.daily_rate is not None:
        daily = Decimal(str(slot.daily_rate))
        daily_cost = full_days * daily + remaining * hourly if full_days > 0 else daily
        base = min(base, daily_cost)

    fee = (base * PLATFORM_FEE_PERCENT / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    total = base + SECURITY_DEPOSIT + fee
    return {"hours": hours, "base_amount": base, "security_deposit": SECURITY_DEPOSIT,
            "platform_fee": fee, "total_amount": total}

@router.post("/", response_model=BookingResponse)
def create_booking(
    booking_data: BookingRequest,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a new booking"""
    logger.info(f"Booking creation attempt", extra={
        "user_id": current_user_data["user_id"],
        "vehicle_id": booking_data.vehicle_id,
        "total_amount": float(booking_data.total_amount),
        "start_time": booking_data.start_time.isoformat(),
        "end_time": booking_data.end_time.isoformat()
    })
    
    try:
        vehicle_uuid = UUID(booking_data.vehicle_id)
    except ValueError:
        logger.warning(f"Invalid vehicle ID format in booking request", extra={
            "user_id": current_user_data["user_id"],
            "vehicle_id": booking_data.vehicle_id
        })
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    # Check vehicle exists and is available
    vehicle = db.query(VehicleModel).filter(
        VehicleModel.id == vehicle_uuid,
        VehicleModel.available == True,
        VehicleModel.deleted_at.is_(None),
        VehicleModel.verification_status == 'approved',
        (VehicleModel.insurance_expiry.is_(None)) | (VehicleModel.insurance_expiry >= datetime.now(timezone.utc).date())
    ).first()
    
    if not vehicle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Vehicle not found or not available"
        )
    
    # Check for conflicting bookings
    conflicting_booking = db.query(Booking).filter(
        Booking.vehicle_id == vehicle_uuid,
        Booking.status.in_(['confirmed', 'active']),
        Booking.start_time < booking_data.end_time,
        Booking.end_time > booking_data.start_time
    ).first()
    
    if conflicting_booking:
        logger.warning(f"Booking conflict detected", extra={
            "user_id": current_user_data["user_id"],
            "vehicle_id": str(vehicle_uuid),
            "conflicting_booking_id": str(conflicting_booking.id),
            "requested_start": booking_data.start_time.isoformat(),
            "requested_end": booking_data.end_time.isoformat()
        })
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Vehicle is already booked for this time period"
        )
    
    # Basic time validation
    start_time, end_time = booking_data.start_time, booking_data.end_time
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=timezone.utc)
    if end_time <= start_time:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Return time must be after pickup time")
    if start_time < datetime.now(timezone.utc) - timedelta(minutes=5):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Pickup time must be in the future")
    if str(vehicle.owner_id) == str(current_user_data["user_id"]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="You cannot book your own vehicle")
    licence_problem = check_can_rent(db, current_user_data["user_id"], end_time)
    if licence_problem:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=licence_problem)
    if not booking_data.availability_slot_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An availability slot is required")

    # Validate availability slot
    availability_slot_uuid = None
    if booking_data.availability_slot_id:
        try:
            availability_slot_uuid = UUID(booking_data.availability_slot_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid availability slot ID format"
            )
        
        # Check if slot exists and is active
        slot = db.query(VehicleAvailabilitySlot).filter(
            VehicleAvailabilitySlot.id == availability_slot_uuid,
            VehicleAvailabilitySlot.vehicle_id == vehicle_uuid,
            VehicleAvailabilitySlot.is_active == True
        ).first()
        
        if not slot:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Availability slot not found or inactive"
            )
        
        # Validate booking time is within slot time
        if (booking_data.start_time < slot.start_datetime or 
            booking_data.end_time > slot.end_datetime):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Booking time must be within availability slot time"
            )
    
    # Rental length limits and server-side pricing
    if slot.min_rental_hours and math.ceil((end_time - start_time).total_seconds() / 3600) < slot.min_rental_hours:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Minimum rental is {slot.min_rental_hours} hours")
    if slot.max_rental_hours and math.ceil((end_time - start_time).total_seconds() / 3600) > slot.max_rental_hours:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Maximum rental is {slot.max_rental_hours} hours")
    price = calculate_price(slot, start_time, end_time)
    if abs(price["total_amount"] - Decimal(str(booking_data.total_amount))) > Decimal("1"):
        logger.warning("Client price differs from server price", extra={
            "user_id": current_user_data["user_id"],
            "client_total": float(booking_data.total_amount),
            "server_total": float(price["total_amount"]),
        })

    # Create booking
    booking = Booking(
        vehicle_id=vehicle_uuid,
        renter_id=current_user_data["user_id"],
        availability_slot_id=availability_slot_uuid,
        start_time=start_time,
        end_time=end_time,
        base_amount=price["base_amount"],
        security_deposit=price["security_deposit"],
        platform_fee=price["platform_fee"],
        total_amount=price["total_amount"],
        pickup_address=booking_data.pickup_address,
        dropoff_address=booking_data.dropoff_address,
        special_instructions=booking_data.special_instructions
    )
    
    try:
        db.add(booking)
        db.commit()
        db.refresh(booking)
        # An owner who rents a vehicle becomes both renter and owner
        db.execute(text("UPDATE users SET user_type = 'both' WHERE id::text = :u AND user_type = 'owner'"), {"u": str(current_user_data["user_id"])})
        db.commit()
        
        logger.info(f"Booking created successfully", extra={
            "booking_id": str(booking.id),
            "user_id": current_user_data["user_id"],
            "vehicle_id": str(vehicle_uuid),
            "total_amount": float(booking_data.total_amount),
            "duration_hours": (booking_data.end_time - booking_data.start_time).total_seconds() / 3600
        })
        
        return booking
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {
            "user_id": current_user_data["user_id"],
            "vehicle_id": str(vehicle_uuid),
            "total_amount": float(booking_data.total_amount)
        }, "booking_creation_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create booking"
        )

@router.get("/")
def get_user_bookings(
    current_user_data: dict = Depends(get_current_user),
    page: int = Query(1, ge=1, le=1000, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status_filter: str = Query(None, regex="^(pending|confirmed|active|completed|cancelled)$", description="Filter by status"),
    db: Session = Depends(get_db)
):
    """Get user bookings with vehicle details - production optimized"""
    run_if_due()
    try:
        # Validate user_id format
        try:
            user_uuid = UUID(current_user_data["user_id"])
        except (ValueError, KeyError):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid user session"
            )
        
        offset = (page - 1) * limit
        
        # Build dynamic WHERE clause
        where_conditions = ["b.renter_id = :user_id"]
        params = {
            "user_id": str(user_uuid),
            "limit": limit + 1,  # Get one extra to check has_more
            "offset": offset
        }
        
        if status_filter:
            where_conditions.append("b.status = :status")
            params["status"] = status_filter
        
        where_clause = " AND ".join(where_conditions)
        
        # Optimized query with only essential fields
        sql = f"""
            SELECT 
                b.id, b.vehicle_id, b.start_time, b.end_time, 
                b.status, b.total_amount, b.created_at, b.payment_status,
                v.brand, v.model, v.vehicle_type, v.color, v.year
            FROM bookings b
            JOIN vehicles v ON b.vehicle_id = v.id
            WHERE {where_clause}
            ORDER BY b.created_at DESC
            LIMIT :limit OFFSET :offset
        """
        
        result = db.execute(text(sql), params).fetchall()
        
        # Check if there are more records
        has_more = len(result) > limit
        records = result[:limit] if has_more else result
        
        # Fast response formatting
        bookings = []
        for row in records:
            try:
                booking = {
                    "id": str(row.id),
                    "vehicle_id": str(row.vehicle_id),
                    "start_time": row.start_time.isoformat() if row.start_time else None,
                    "end_time": row.end_time.isoformat() if row.end_time else None,
                    "status": row.status.upper() if row.status else "UNKNOWN",
                    "payment_status": row.payment_status.upper() if row.payment_status else "UNKNOWN",
                    "total_amount": float(row.total_amount) if row.total_amount else 0.0,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "vehicle": {
                        "brand": row.brand or "Unknown",
                        "model": row.model or "Unknown",
                        "vehicle_type": row.vehicle_type or "Unknown",
                        "color": row.color or "Unknown",
                        "year": row.year or 0
                    }
                }
                bookings.append(booking)
            except (AttributeError, ValueError) as e:
                # Skip malformed records, log in production
                continue
        
        return {
            "success": True,
            "data": {
                "bookings": bookings,
                "page": page,
                "limit": limit,
                "has_more": has_more,
                "total_returned": len(bookings),
                "filters": {
                    "status": status_filter
                }
            }
        }
    
    except HTTPException:
        raise
    
    except Exception as e:
        log_error(logger, e, {
            "user_id": current_user_data.get("user_id"),
            "page": page,
            "limit": limit,
            "status_filter": status_filter
        }, "get_user_bookings_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to fetch bookings. Please try again."
        )


@router.get("/{booking_id}", response_model=BookingResponse)
def get_booking(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get specific booking details"""
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid booking ID format"
        )
    
    booking = db.query(Booking).filter(
        Booking.id == booking_uuid,
        Booking.renter_id == current_user_data["user_id"]
    ).first()
    
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found"
        )

    response = BookingResponse.model_validate(booking)
    if booking.status == 'confirmed' and booking.payment_status == 'paid':
        response.pickup_code = pickup_code(booking.id)
        response.hold_until = hold_until(booking.start_time, booking.end_time, booking.start_extension_minutes)
    return response

@router.patch("/{booking_id}/cancel")
def cancel_booking(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Cancel a booking"""
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid booking ID format"
        )
    
    booking = db.query(Booking).filter(
        Booking.id == booking_uuid,
        Booking.renter_id == current_user_data["user_id"]
    ).first()
    
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found"
        )
    
    if booking.status in ['completed', 'cancelled']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot cancel completed or already cancelled booking"
        )
    
    # Paid booking: refund first (full amount), and only cancel if the refund succeeds
    if booking.payment_status == 'paid':
        if booking.start_time <= datetime.now(timezone.utc):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A paid booking cannot be cancelled after the rental has started"
            )
        payment = db.query(Payment).filter(
            Payment.booking_id == booking.id,
            Payment.status == 'paid'
        ).first()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Payment record not found. Please contact support."
            )
        try:
            # Marks payment refunded and booking cancelled, and commits
            refund = PaymentService(db).process_refund(payment.id, None, "Cancelled by user")
        except (CashfreeError, ValueError) as e:
            db.rollback()
            log_error(logger, e, {
                "booking_id": str(booking_uuid),
                "user_id": current_user_data["user_id"]
            }, "booking_cancellation_refund_error")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Refund could not be processed, so the booking was not cancelled. Please try again."
            )
        except Exception as e:
            db.rollback()
            log_error(logger, e, {
                "booking_id": str(booking_uuid),
                "user_id": current_user_data["user_id"]
            }, "booking_cancellation_error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to cancel booking"
            )
        logger.info(f"Paid booking cancelled with refund", extra={
            "booking_id": str(booking_uuid),
            "user_id": current_user_data["user_id"],
            "refund_amount": refund["amount"]
        })
        notify_booking_event(booking_uuid, "cancelled_by_renter")
        return {
            "message": "Booking cancelled and refund initiated",
            "refund_amount": refund["amount"]
        }

    booking.status = 'cancelled'
    booking.cancelled_at = datetime.now(timezone.utc)
    booking.cancellation_reason = "Cancelled by user"
    
    try:
        db.commit()
        
        logger.info(f"Booking cancelled by user", extra={
            "booking_id": str(booking_uuid),
            "user_id": current_user_data["user_id"],
            "vehicle_id": str(booking.vehicle_id),
            "cancelled_amount": float(booking.total_amount),
            "original_start_time": booking.start_time.isoformat()
        })
        
        return {"message": "Booking cancelled successfully"}
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {
            "booking_id": str(booking_uuid),
            "user_id": current_user_data["user_id"]
        }, "booking_cancellation_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to cancel booking"
        )

@router.patch("/{booking_id}/confirm")
def confirm_booking(
    booking_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Confirm a booking (after payment)"""
    try:
        booking_uuid = UUID(booking_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid booking ID format"
        )
    
    booking = db.query(Booking).filter(
        Booking.id == booking_uuid,
        Booking.renter_id == current_user_data["user_id"]
    ).first()
    
    if not booking:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found"
        )
    
    if booking.status != 'pending':
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only pending bookings can be confirmed"
        )
    
    booking.status = 'confirmed'
    booking.confirmed_at = datetime.now(timezone.utc)
    booking.payment_status = 'completed'
    
    db.commit()
    
    return {"message": "Booking confirmed successfully"}