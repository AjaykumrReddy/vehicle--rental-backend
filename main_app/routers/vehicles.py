from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from geoalchemy2.elements import WKTElement
from geoalchemy2.functions import ST_X, ST_Y
from uuid import UUID
from typing import List
from datetime import datetime, timedelta, timezone
import re
import uuid
from supabase import create_client, Client
import os
from ..db import get_db
from ..models import VehicleModel, VehiclePhoto, VehiclePricing, VehicleAvailabilitySlot, Booking
from ..schemas import Vehicle, VehicleResponse, SetAvailabilityRequest, AvailabilitySlotResponse
from ..auth import get_current_user
from ..logging_config import get_logger, log_api_request, log_api_response, log_database_operation, log_business_event, log_error

PUBLIC_PHOTO_BUCKET = "vehicle-photos"            # blurred photos only (public)
PRIVATE_PHOTO_BUCKET = "vehicle-photos-private"   # unblurred originals (signed URLs only)
ORIGINAL_URL_EXPIRY_SECONDS = 3600
ORIGINAL_ACCESS_DAYS_AFTER_RENTAL = 30

# Supabase client with service role key for server operations
supabase_url = os.getenv("SUPABASE_URL")
supabase_service_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
supabase: Client = create_client(supabase_url, supabase_service_key)

router = APIRouter(prefix="/vehicles", tags=["vehicles"])
logger = get_logger("vehicles")

@router.post("/register")
def register_vehicle(vehicle: Vehicle, owner_id: str, current_user_data: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Register a new vehicle with user-friendly error messages"""
    if str(current_user_data["user_id"]) != str(owner_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You can only register vehicles for your own account")
    log_api_request(logger, "POST", "/vehicles/register", owner_id)
    
    try:
        point_wkt = WKTElement(f'POINT({vehicle.longitude} {vehicle.latitude})', srid=4326)
        db_vehicle = VehicleModel(
            owner_id=owner_id,
            brand=vehicle.brand,
            model=vehicle.model,
            location=point_wkt,
            available=vehicle.available,
            vehicle_type=vehicle.vehicle_type,
            color=vehicle.color,
            license_plate=re.sub(r"[^A-Z0-9]", "", vehicle.license_plate.upper()),
            year=vehicle.year,
            verification_status="draft"
        )
        db.add(db_vehicle)
        db.commit()
        # A renter who lists a vehicle becomes both renter and owner
        db.execute(text("UPDATE users SET user_type = 'both' WHERE id::text = :u AND user_type = 'rider'"), {"u": str(current_user_data["user_id"])})
        db.commit()
        db.refresh(db_vehicle)
        
        log_database_operation(logger, "INSERT", "vehicles", owner_id, str(db_vehicle.id))
        log_business_event(logger, "vehicle_registered", {
            "vehicle_id": str(db_vehicle.id),
            "owner_id": owner_id,
            "brand": vehicle.brand,
            "model": vehicle.model
        })
        
        return {"status": "success", "vehicle_id": str(db_vehicle.id)}
    
    except IntegrityError as e:
        db.rollback()
        log_error(logger, e, {"owner_id": owner_id, "license_plate": vehicle.license_plate}, "vehicle_registration")
        if "license_plate" in str(e.orig):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This license plate is already registered. Please check and enter the correct license plate."
            )
        elif "owner_id" in str(e.orig):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Your session has expired. Please log in again to register your vehicle."
            )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Vehicle information conflicts with existing data. Please check your details."
        )
    
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to connect to server. Please check your internet connection and try again."
        )
    
    except Exception as e:
        db.rollback()
        log_error(logger, e, {"owner_id": owner_id}, "vehicle_registration")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred. Please try again."
        )

@router.get("/search")
def search_available_vehicles(
    lat: float,
    lng: float,
    start_datetime: str,
    end_datetime: str,
    radius_km: float = 10,
    db: Session = Depends(get_db)
):
    """Search vehicles available for specific dates and location"""
    try:
        # Validate coordinates
        if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid coordinates"
            )
        
        # Parse datetime strings
        try:
            start_dt = datetime.fromisoformat(start_datetime.replace('Z', '+00:00'))
            end_dt = datetime.fromisoformat(end_datetime.replace('Z', '+00:00'))
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid datetime format. Use ISO format"
            )
        
        if start_dt >= end_dt:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Start time must be before end time"
            )
        point_wkt = f'SRID=4326;POINT({lng} {lat})'
        
        # Find vehicles with availability slots that cover the requested period
        sql = """
            SELECT v.id, v.owner_id, v.vehicle_type, v.brand, v.model, 
                   ST_AsText(v.location::geometry) as location, v.color, v.year, 
                   v.available, v.created_at, u.full_name as owner_name,
                   ROUND(ST_Distance(v.location::geography, ST_GeogFromText(:point))::numeric, 0) as distance_meters,
                   (SELECT ROUND(AVG(rv.rating)::numeric, 1) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as avg_rating,
                   (SELECT COUNT(*) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as review_count,
                   MIN(vas.hourly_rate) as hourly_rate, 
                   MIN(vas.daily_rate) as daily_rate, 
                   MIN(vas.weekly_rate) as weekly_rate,
                   COALESCE((
                       SELECT json_agg(json_build_object('id', vp.id, 'photo_url', vp.photo_url, 'is_primary', vp.is_primary))
                       FROM vehicle_photos vp WHERE vp.vehicle_id = v.id
                   ), '[]'::json) as photos
            FROM vehicles v
            JOIN users u ON v.owner_id = u.id
            JOIN vehicle_availability_slots vas ON vas.vehicle_id = v.id
            WHERE ST_DWithin(v.location::geography, ST_GeogFromText(:point), :radius)
            AND v.available = true
            AND v.verification_status = 'approved'
            AND (v.insurance_expiry IS NULL OR v.insurance_expiry >= CURRENT_DATE)
            AND v.deleted_at IS NULL
            AND vas.is_active = true
            AND vas.start_datetime <= :start_time
            AND vas.end_datetime >= :end_time
            AND NOT EXISTS (
                SELECT 1 FROM bookings b 
                WHERE b.vehicle_id = v.id 
                AND b.status IN ('confirmed', 'active')
                AND NOT (b.end_time <= :start_time OR b.start_time >= :end_time)
            )
            GROUP BY v.id, v.owner_id, v.vehicle_type, v.brand, v.model, v.location, 
                     v.color, v.year, v.available, v.created_at, u.full_name
            ORDER BY distance_meters
            LIMIT 50
        """
        
        result = db.execute(text(sql), {
            "point": point_wkt, 
            "radius": radius_km * 1000,
            "start_time": start_dt,
            "end_time": end_dt
        })
        
        return result.mappings().all()
    
    except HTTPException:
        raise
    except Exception as e:
        log_error(logger, e, {"lat": lat, "lng": lng, "start_datetime": start_datetime, "end_datetime": end_datetime}, "search_available_vehicles")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Search failed"
        )

def _free_windows(slot_start, slot_end, day_start, day_end, earliest, bookings, min_hours):
    """Slot clipped to the day window, minus bookings. Returns [(start, end)] each at least min_hours long."""
    lo = max(slot_start, day_start, earliest)
    hi = min(slot_end, day_end)
    if lo >= hi:
        return []
    windows = [(lo, hi)]
    for b_start, b_end in bookings:
        next_windows = []
        for w_start, w_end in windows:
            if b_end <= w_start or b_start >= w_end:
                next_windows.append((w_start, w_end))
                continue
            if b_start > w_start:
                next_windows.append((w_start, b_start))
            if b_end < w_end:
                next_windows.append((b_end, w_end))
        windows = next_windows
    need = timedelta(hours=max(1, min_hours or 1))
    return [(a, b) for a, b in windows if b - a >= need]


@router.get("/search/availability")
def search_vehicle_availability(
    lat: float,
    lng: float,
    date: str,
    tz_offset_minutes: int = 330,
    from_hour: int = 0,
    to_hour: int = 24,
    radius_km: float = 10,
    db: Session = Depends(get_db)
):
    """Day-first search: vehicles with free time inside [from_hour, to_hour) of a local date.

    `date` is YYYY-MM-DD in the renter's local time; `tz_offset_minutes` is minutes east of UTC
    (India = 330). Each vehicle comes back with its free windows so the renter can pick exact times.
    """
    if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid coordinates")
    if not (0 <= from_hour < to_hour <= 24):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid time window")
    try:
        local_day = datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date. Use YYYY-MM-DD")

    offset = timedelta(minutes=tz_offset_minutes)
    day_start = (local_day + timedelta(hours=from_hour) - offset).replace(tzinfo=timezone.utc)
    day_end = (local_day + timedelta(hours=to_hour) - offset).replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    # Next whole hour, in the renter's local clock
    earliest = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    if day_end <= earliest:
        return []

    try:
        point_wkt = f'SRID=4326;POINT({lng} {lat})'
        vehicles = db.execute(text("""
            SELECT v.id, v.owner_id, v.vehicle_type, v.brand, v.model,
                   ST_AsText(v.location::geometry) as location, v.color, v.year,
                   v.available, v.created_at, u.full_name as owner_name,
                   ROUND(ST_Distance(v.location::geography, ST_GeogFromText(:point))::numeric, 0) as distance_meters,
                   (SELECT ROUND(AVG(rv.rating)::numeric, 1) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as avg_rating,
                   (SELECT COUNT(*) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as review_count,
                   COALESCE((
                       SELECT json_agg(json_build_object('id', vp.id, 'photo_url', vp.photo_url, 'is_primary', vp.is_primary))
                       FROM vehicle_photos vp WHERE vp.vehicle_id = v.id
                   ), '[]'::json) as photos
            FROM vehicles v
            JOIN users u ON v.owner_id = u.id
            WHERE ST_DWithin(v.location::geography, ST_GeogFromText(:point), :radius)
            AND v.available = true
            AND v.verification_status = 'approved'
            AND (v.insurance_expiry IS NULL OR v.insurance_expiry >= CURRENT_DATE)
            AND v.deleted_at IS NULL
            ORDER BY distance_meters
            LIMIT 100
        """), {"point": point_wkt, "radius": radius_km * 1000}).mappings().all()
        if not vehicles:
            return []
        ids = [str(v["id"]) for v in vehicles]

        slots = db.execute(text("""
            SELECT id, vehicle_id, start_datetime, end_datetime, hourly_rate, daily_rate,
                   min_rental_hours, max_rental_hours
            FROM vehicle_availability_slots
            WHERE vehicle_id::text = ANY(:ids) AND is_active = true
            AND start_datetime < :day_end AND end_datetime > :day_start
            ORDER BY start_datetime
        """), {"ids": ids, "day_start": day_start, "day_end": day_end}).mappings().all()

        booked = db.execute(text("""
            SELECT vehicle_id, start_time, end_time FROM bookings
            WHERE vehicle_id::text = ANY(:ids) AND status IN ('confirmed', 'active')
            AND start_time < :day_end AND end_time > :day_start
        """), {"ids": ids, "day_start": day_start, "day_end": day_end}).mappings().all()
    except Exception as e:
        log_error(logger, e, {"lat": lat, "lng": lng, "date": date}, "search_vehicle_availability")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Search failed")

    def aware(d):
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

    bookings_by_vehicle = {}
    for b in booked:
        bookings_by_vehicle.setdefault(str(b["vehicle_id"]), []).append((aware(b["start_time"]), aware(b["end_time"])))

    results = []
    for v in vehicles:
        vid = str(v["id"])
        windows = []
        for s in slots:
            if str(s["vehicle_id"]) != vid:
                continue
            for w_start, w_end in _free_windows(
                aware(s["start_datetime"]), aware(s["end_datetime"]), day_start, day_end, earliest,
                bookings_by_vehicle.get(vid, []), s["min_rental_hours"],
            ):
                windows.append({
                    "slot_id": str(s["id"]),
                    "start": w_start.isoformat(),
                    "end": w_end.isoformat(),
                    "hourly_rate": float(s["hourly_rate"]),
                    "daily_rate": float(s["daily_rate"]) if s["daily_rate"] is not None else None,
                    "min_rental_hours": s["min_rental_hours"],
                    "max_rental_hours": s["max_rental_hours"],
                })
        if not windows:
            continue
        windows.sort(key=lambda w: w["start"])
        item = dict(v)
        item["free_windows"] = windows
        item["hourly_rate"] = min(w["hourly_rate"] for w in windows)
        rates = [w["daily_rate"] for w in windows if w["daily_rate"] is not None]
        item["daily_rate"] = min(rates) if rates else None
        results.append(item)
    return results

@router.get("/nearby")
def get_nearby_vehicles(
    lat: float, 
    lng: float, 
    radius_km: float = 5, 
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get vehicles within specified radius ordered by distance (excluding own vehicles)"""
    try:
        # Validate coordinates
        if not (-90 <= lat <= 90) or not (-180 <= lng <= 180):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid coordinates"
            )
        
        if radius_km <= 0 or radius_km > 100:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Radius must be between 0 and 100 km"
            )
        
        user_id = current_user["user_id"]
        point_wkt = f'SRID=4326;POINT({lng} {lat})'
        
        # Only show vehicles with future availability slots
        sql = """
            SELECT v.id, v.owner_id, v.vehicle_type, v.brand, v.model, ST_AsText(v.location::geometry) as location,
            v.color, v.year, v.available, v.created_at, u.full_name as owner_name,
            ROUND(ST_Distance(v.location::geography, ST_GeogFromText(:point))::numeric, 0) as distance_meters,
                   (SELECT ROUND(AVG(rv.rating)::numeric, 1) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as avg_rating,
                   (SELECT COUNT(*) FROM reviews rv WHERE rv.vehicle_id = v.id AND rv.reviewer_role = 'renter') as review_count
            FROM vehicles v
            JOIN users u ON v.owner_id = u.id
            WHERE ST_DWithin(v.location::geography, ST_GeogFromText(:point), :radius)
            AND v.available = true
            AND v.verification_status = 'approved'
            AND (v.insurance_expiry IS NULL OR v.insurance_expiry >= CURRENT_DATE)
            AND v.deleted_at IS NULL
            AND v.owner_id != :user_id
            AND EXISTS (
                SELECT 1 FROM vehicle_availability_slots vas 
                WHERE vas.vehicle_id = v.id 
                AND vas.end_datetime > NOW()
                AND vas.is_active = true
            )
            ORDER BY ST_Distance(v.location::geography, ST_GeogFromText(:point))
            LIMIT 50
        """
        result = db.execute(text(sql), {"point": point_wkt, "radius": radius_km * 1000, "user_id": user_id})
        return result.mappings().all()
    
    except SQLAlchemyError as e:
        log_error(logger, e, {"user_id": user_id, "lat": lat, "lng": lng, "radius_km": radius_km}, "get_nearby_vehicles_db_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database query failed"
        )
    
    except Exception as e:
        log_error(logger, e, {"user_id": user_id, "lat": lat, "lng": lng, "radius_km": radius_km}, "get_nearby_vehicles_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred"
        )

@router.get("/{vehicle_id}", response_model=VehicleResponse)
def get_vehicle_details(vehicle_id: str, db: Session = Depends(get_db)):
    """Get full vehicle information by ID"""
    try:
        # Validate UUID format
        try:
            uuid_obj = UUID(vehicle_id)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid vehicle ID format"
            )
        
        vehicle = db.query(VehicleModel).filter(
            VehicleModel.id == uuid_obj,
            VehicleModel.deleted_at.is_(None)
        ).first()
        
        if not vehicle:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Vehicle not found"
            )
        
        # Get coordinates from PostGIS geometry
        lat = db.scalar(ST_Y(vehicle.location))
        lng = db.scalar(ST_X(vehicle.location))
        
        # Get vehicle photos
        photos = db.query(VehiclePhoto).filter(VehiclePhoto.vehicle_id == vehicle_id).all()
        
        return {
            "id": vehicle.id,
            "owner_id": vehicle.owner_id,
            "brand": vehicle.brand,
            "model": vehicle.model,
            "latitude": lat,
            "longitude": lng,
            "available": vehicle.available,
            "vehicle_type": vehicle.vehicle_type,
            "color": vehicle.color,
            "license_plate": vehicle.license_plate,
            "year": vehicle.year,
            "created_at": vehicle.created_at,
            "photos": photos
        }
    
    except SQLAlchemyError as e:
        log_error(logger, e, {"vehicle_id": vehicle_id}, "get_vehicle_details_db_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error occurred"
        )
    
    except Exception as e:
        log_error(logger, e, {"vehicle_id": vehicle_id}, "get_vehicle_details_error")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred"
        )

@router.post("/{vehicle_id}/upload_photos")
def upload_vehicle_photos(
    vehicle_id: str,
    files: List[UploadFile] = File(...),
    plate_flags: str = Form(""),
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Upload photos for a vehicle"""
    try:
        uuid_obj = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    vehicle = db.query(VehicleModel).filter(
        VehicleModel.id == uuid_obj,
        VehicleModel.owner_id == current_user_data["user_id"]
    ).first()
    
    if not vehicle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Vehicle not found"
        )
    
    uploaded_photos = []
    flags = [f.strip() == "1" for f in plate_flags.split(",")] if plate_flags else []
    
    for i, file in enumerate(files):
        # Validate file type
        if file.content_type not in ["image/jpeg", "image/png", "image/jpg"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only JPEG/PNG files allowed"
            )
        
        # Generate unique filename
        file_extension = "jpg"
        unique_filename = f"vehicles/{vehicle_id}/{uuid.uuid4()}.{file_extension}"
        
        # Upload to Supabase Storage
        try:
            file_content = shrink_image(file.file.read())
            
            # Blur license plates before upload
            from ..image_processing import plate_blurrer, shrink_image
            blurred_content = plate_blurrer.blur_license_plate(file_content)
            
            # Upload blurred version (public)
            blurred_filename = f"vehicles/{vehicle_id}/blurred_{uuid.uuid4()}.{file_extension}"
            supabase.storage.from_(PUBLIC_PHOTO_BUCKET).upload(
                blurred_filename, 
                blurred_content,
                {"content-type": "image/jpeg"}
            )
            blurred_url = supabase.storage.from_(PUBLIC_PHOTO_BUCKET).get_public_url(blurred_filename)
            
            # Upload original version to the PRIVATE bucket; only the object path is stored
            original_path = f"vehicles/{vehicle_id}/original_{uuid.uuid4()}.{file_extension}"
            supabase.storage.from_(PRIVATE_PHOTO_BUCKET).upload(
                original_path,
                file_content,
                {"content-type": "image/jpeg"}
            )
            
            # Save to database
            db_photo = VehiclePhoto(
                vehicle_id=uuid_obj,
                photo_url=blurred_url,
                original_photo_url=original_path,
                is_primary=(i == 0),
                shows_plate=(flags[i] if i < len(flags) else False)
            )
            db.add(db_photo)
            uploaded_photos.append({"url": blurred_url, "is_primary": (i == 0)})
            
        except Exception as e:
            log_error(logger, e, {"vehicle_id": vehicle_id, "user_id": current_user_data["user_id"], "file_name": file.filename}, "photo_upload_error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to upload photo: {str(e)}"
            )
    
    db.commit()
    logger.info(f"Uploaded {len(files)} photos for vehicle", extra={
        "vehicle_id": vehicle_id,
        "user_id": current_user_data["user_id"],
        "photo_count": len(files)
    })
    return {"message": f"Uploaded {len(files)} photos", "photos": uploaded_photos}

@router.post("/{vehicle_id}/availability_slots")
def set_vehicle_availability(
    vehicle_id: str,
    availability_data: SetAvailabilityRequest,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Set vehicle availability slots"""
    try:
        uuid_obj = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    vehicle = db.query(VehicleModel).filter(
        VehicleModel.id == uuid_obj,
        VehicleModel.owner_id == current_user_data["user_id"]
    ).first()
    
    if not vehicle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Vehicle not found"
        )
    
    # # Only delete future slots (preserve slots with bookings)
    # current_time = datetime.utcnow()
    
    # # Get slots with active bookings
    # slots_with_bookings = db.query(VehicleAvailabilitySlot.id).filter(
    #     VehicleAvailabilitySlot.vehicle_id == uuid_obj,
    #     VehicleAvailabilitySlot.start_datetime > current_time
    # ).join(Booking, 
    #     (Booking.vehicle_id == VehicleAvailabilitySlot.vehicle_id) &
    #     (Booking.start_time >= VehicleAvailabilitySlot.start_datetime) &
    #     (Booking.end_time <= VehicleAvailabilitySlot.end_datetime) &
    #     (Booking.status.in_(['confirmed', 'active']))
    # ).subquery()
    
    # # Delete only future slots without bookings
    # db.query(VehicleAvailabilitySlot).filter(
    #     VehicleAvailabilitySlot.vehicle_id == uuid_obj,
    #     VehicleAvailabilitySlot.start_datetime > current_time,
    #     ~VehicleAvailabilitySlot.id.in_(slots_with_bookings)
    # ).delete(synchronize_session=False)
    
    # Create new slots
    for slot in availability_data.slots:
        db_slot = VehicleAvailabilitySlot(
            vehicle_id=uuid_obj,
            start_datetime=slot.start_datetime,
            end_datetime=slot.end_datetime,
            hourly_rate=slot.hourly_rate,
            daily_rate=slot.daily_rate,
            weekly_rate=slot.weekly_rate,
            min_rental_hours=slot.min_rental_hours,
            max_rental_hours=slot.max_rental_hours
        )
        db.add(db_slot)
    
    db.commit()
    return {"message": f"Set {len(availability_data.slots)} availability slots"}


@router.get("/{vehicle_id}/availability_slots", response_model=List[AvailabilitySlotResponse])
def get_vehicle_availability(vehicle_id: str, db: Session = Depends(get_db)):
    """Get vehicle availability slots"""
    try:
        uuid_obj = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    current_time = datetime.now(timezone.utc)
    
    slots = db.query(VehicleAvailabilitySlot).filter(
        VehicleAvailabilitySlot.vehicle_id == uuid_obj,
        VehicleAvailabilitySlot.is_active == True,
        VehicleAvailabilitySlot.end_datetime > current_time
    ).order_by(VehicleAvailabilitySlot.start_datetime).all()
    
    return slots

@router.delete("/{vehicle_id}/availability_slots/{slot_id}")
def delete_availability_slot(
    vehicle_id: str,
    slot_id: str,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a vehicle availability slot"""
    user_id = current_user["user_id"]
    log_api_request(logger, "DELETE", f"/vehicles/{vehicle_id}/availability_slots/{slot_id}", user_id)
    
    try:
        vehicle_uuid = UUID(vehicle_id)
        slot_uuid = UUID(slot_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ID format"
        )
    
    try:
        # Get slot and verify ownership through vehicle
        slot = db.query(VehicleAvailabilitySlot).join(VehicleModel).filter(
            VehicleAvailabilitySlot.id == slot_uuid,
            VehicleAvailabilitySlot.vehicle_id == vehicle_uuid,
            VehicleModel.owner_id == current_user["user_id"]
        ).first()
        
        if not slot:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Availability slot not found"
            )
        
        # Check for active bookings in this slot
        active_bookings = db.query(Booking).filter(
            Booking.availability_slot_id == slot_uuid,
            Booking.status.in_(['confirmed', 'active'])
        ).count()
        
        if active_bookings > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete slot with active bookings"
            )
        
        # Soft delete - set is_active to false
        slot.is_active = False
        db.commit()
        
        log_database_operation(logger, "SOFT_DELETE", "vehicle_availability_slots", user_id, slot_id)
        log_business_event(logger, "availability_slot_deleted", {
            "slot_id": slot_id,
            "vehicle_id": vehicle_id,
            "user_id": user_id
        })
        
        return {
            "status": "success",
            "message": "Availability slot deleted successfully"
        }
    
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        log_error(logger, e, {"vehicle_id": vehicle_id, "slot_id": slot_id, "user_id": user_id}, "delete_availability_slot")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete availability slot"
        )

@router.delete("/{vehicle_id}")
def delete_vehicle(vehicle_id: str, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Delete a vehicle (soft delete)"""
    try:
        uuid_obj = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )
    
    try:
        # Verify vehicle ownership
        vehicle = db.query(VehicleModel).filter(
            VehicleModel.id == uuid_obj,
            VehicleModel.owner_id == current_user["user_id"],
            VehicleModel.deleted_at.is_(None)
        ).first()
        print("Vehicle found:", vehicle)
        if not vehicle:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Vehicle not found or you don't have permission to delete it"
            )
        
        # # Check for active bookings
        # active_bookings = db.query(Booking).filter(
        #     Booking.vehicle_id == uuid_obj,
        #     Booking.status.in_(['confirmed', 'active']),
        #     Booking.end_time > datetime.utcnow()
        # ).count()
        
        # if active_bookings > 0:
        #     raise HTTPException(
        #         status_code=status.HTTP_409_CONFLICT,
        #         detail="Cannot delete vehicle with active or upcoming bookings"
        #     )
        
        # Soft delete - set deleted_at timestamp
        vehicle.deleted_at = datetime.utcnow()
        vehicle.available = False
        
        # Deactivate availability slots
        db.query(VehicleAvailabilitySlot).filter(
            VehicleAvailabilitySlot.vehicle_id == uuid_obj
        ).update({"is_active": False})
        
        db.commit()
        return {
            "status": "success",
            "message": "Vehicle deleted successfully",
            "vehicle_id": str(vehicle_id)
        }
    
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete vehicle due to data constraints"
        )
    
    except SQLAlchemyError as e:
        print(e)
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error occurred while deleting vehicle"
        )
    
    except HTTPException:
        raise
    
    except Exception as e:
        print(e)
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred"
        )

# get vehicle photos
@router.get("/{vehicle_id}/photos")
def get_vehicle_photos(vehicle_id: str, db: Session = Depends(get_db)):
    """Fetch vehicle photos"""
    try:
        uuid_obj = UUID(vehicle_id)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid vehicle ID format"
        )

    photos = db.query(VehiclePhoto).filter(VehiclePhoto.vehicle_id == uuid_obj).all()
    return photos

@router.get("/photos/{photo_id}/original")
def get_original_photo(
    photo_id: str,
    current_user_data: dict = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Return a short-lived signed URL for the unblurred original photo.
    Allowed for the vehicle owner, and for renters with a confirmed/active booking
    (or a completed one within the last 30 days)."""
    try:
        photo_uuid = UUID(photo_id)
        user_uuid = UUID(str(current_user_data["user_id"]))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid ID format")

    photo = db.query(VehiclePhoto).filter(VehiclePhoto.id == photo_uuid).first()
    if not photo:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Photo not found")

    vehicle = db.query(VehicleModel).filter(VehicleModel.id == photo.vehicle_id).first()
    allowed = bool(vehicle and vehicle.owner_id == user_uuid)

    if not allowed:
        cutoff = datetime.now(timezone.utc) - timedelta(days=ORIGINAL_ACCESS_DAYS_AFTER_RENTAL)
        allowed = db.query(Booking).filter(
            Booking.vehicle_id == photo.vehicle_id,
            Booking.renter_id == user_uuid,
            (Booking.status.in_(["confirmed", "active"])) |
            ((Booking.status == "completed") & (Booking.end_time >= cutoff))
        ).first() is not None

    if not allowed:
        logger.warning("Denied original photo access", extra={"photo_id": photo_id, "user_id": str(user_uuid)})
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to view the original photo")

    try:
        result = supabase.storage.from_(PRIVATE_PHOTO_BUCKET).create_signed_url(
            photo.original_photo_url, ORIGINAL_URL_EXPIRY_SECONDS
        )
    except Exception as e:
        log_error(logger, e, {"photo_id": photo_id}, "original_photo_sign_error")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Could not generate photo URL")

    url = result.get("signedURL") or result.get("signedUrl")
    logger.info("Original photo accessed", extra={"photo_id": photo_id, "user_id": str(user_uuid)})
    return {"url": url, "expires_in": ORIGINAL_URL_EXPIRY_SECONDS}
