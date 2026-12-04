"""Push notifications and the in-app notification inbox.

Every notification is stored (the inbox) and sent as an Expo push to the user's registered devices.
Sending happens on a small thread pool with its own database session, so a slow or failed push can never
break the request that triggered it. Call sites use notify_booking_event(...) / notify_user(...) /
notify_message(...) after their own commit.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Optional

import requests
from sqlalchemy import text

from .db import SessionLocal
from .lifecycle import hold_until
from .logging_config import get_logger
from .models import Booking, User, VehicleModel

logger = get_logger(__name__)

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
IST = timezone(timedelta(hours=5, minutes=30))  # India has no daylight saving

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def _when(dt: datetime) -> str:
    local = dt.astimezone(IST)
    return f"{local.strftime('%a %d %b')}, {local.strftime('%I:%M %p').lstrip('0')}"


def _clock(dt: datetime) -> str:
    return dt.astimezone(IST).strftime('%I:%M %p').lstrip('0')


def _send_expo(tokens: list, title: str, body: str, data: dict) -> list:
    """Returns tokens Expo says are no longer valid."""
    messages = [{"to": t, "title": title, "body": body, "data": data, "sound": "default", "channelId": "default", "priority": "high"} for t in tokens]
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if os.getenv("EXPO_ACCESS_TOKEN"):
        headers["Authorization"] = f"Bearer {os.getenv('EXPO_ACCESS_TOKEN')}"
    dead = []
    try:
        resp = requests.post(EXPO_PUSH_URL, json=messages, headers=headers, timeout=10)
        results = resp.json().get("data", [])
        for token, result in zip(tokens, results):
            if result.get("status") == "error":
                if (result.get("details") or {}).get("error") == "DeviceNotRegistered":
                    dead.append(token)
                else:
                    logger.warning(f"Expo push error for a device: {result.get('message')}")
    except Exception as e:
        logger.warning(f"Expo push request failed: {e}")
    return dead


def _store_and_push(db, user_id, title: str, body: str, data: dict, store: bool = True) -> None:
    if store:
        db.execute(
            text("INSERT INTO notifications (user_id, title, body, data) VALUES (:uid, :title, :body, CAST(:data AS JSONB))"),
            {"uid": str(user_id), "title": title, "body": body, "data": json.dumps(data)},
        )
        db.commit()
    tokens = [r[0] for r in db.execute(text("SELECT token FROM push_tokens WHERE user_id::text = :uid"), {"uid": str(user_id)}).fetchall()]
    if not tokens:
        return
    dead = _send_expo(tokens, title, body, data)
    if dead:
        db.execute(text("DELETE FROM push_tokens WHERE token = ANY(:dead)"), {"dead": dead})
        db.commit()


def _run(fn, *args):
    def job():
        db = SessionLocal()
        try:
            fn(db, *args)
        except Exception as e:  # never let a notification problem escape
            db.rollback()
            logger.warning(f"Notification job failed: {e}")
        finally:
            db.close()
    _pool.submit(job)


# ---- public API -----------------------------------------------------------------------------------------

def notify_user(user_id, title: str, body: str, data: Optional[dict] = None) -> None:
    _run(lambda db: _store_and_push(db, user_id, title, body, data or {}))


def notify_message(recipient_id, sender_name: str, message_text: str, booking_id) -> None:
    """Chat message for someone who is not connected to the live socket. Push only, not kept in the inbox."""
    preview = message_text if len(message_text) <= 90 else message_text[:87] + "..."
    _run(lambda db: _store_and_push(db, recipient_id, sender_name, preview, {"type": "chat_message", "bookingId": str(booking_id)}, store=False))


def notify_booking_event(booking_id, event: str) -> None:
    _run(_booking_event, str(booking_id), event)


def _booking_event(db, booking_id: str, event: str) -> None:
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking:
        return
    vehicle = db.query(VehicleModel).filter(VehicleModel.id == booking.vehicle_id).first()
    renter = db.query(User).filter(User.id == booking.renter_id).first()
    if not vehicle or not renter:
        return
    car = f"{vehicle.brand} {vehicle.model}"
    renter_first = (renter.full_name or "A renter").split(" ")[0]
    start, end = booking.start_time, booking.end_time
    base = {"type": event, "bookingId": booking_id}

    def to_renter(title, body):
        _store_and_push(db, booking.renter_id, title, body, {**base, "role": "renter"})

    def to_owner(title, body):
        _store_and_push(db, vehicle.owner_id, title, body, {**base, "role": "owner"})

    if event == "paid":
        to_owner("New booking", f"{renter_first} booked your {car} for {_when(start)}.")
        to_renter("Booking confirmed", f"Your {car} is booked for {_when(start)}. Show your pickup code to the owner at pickup.")
    elif event == "trip_started":
        to_renter("Trip started", f"Enjoy your ride. Return the {car} by {_when(end)}.")
    elif event == "trip_completed":
        extra = {"released": " Your security deposit is being refunded.", "withheld": " The owner kept your security deposit."}.get(booking.deposit_status or "", "")
        to_renter("Trip completed", f"Thanks for riding.{extra} Tap to rate your trip.")
    elif event == "wait_extended":
        until = hold_until(start, end, booking.start_extension_minutes)
        to_renter("Pickup held longer", f"The owner will hold your {car} until {_clock(until)}.")
    elif event == "no_show":
        to_renter("Marked as no-show", f"The {car} was not collected in time. Your security deposit has been refunded.")
    elif event == "cancelled_by_renter":
        to_owner("Booking cancelled", f"{renter_first} cancelled the booking for your {car} on {_when(start)}.")
    elif event == "cancelled_by_owner":
        to_renter("Booking cancelled by the owner", f"The owner cancelled your {car} booking for {_when(start)}. You are being refunded in full. It can take a few days to reach you.")
    elif event == "auto_refunded":
        to_renter("Booking cancelled and refunded", f"The owner did not start your {car} trip, so you were refunded in full.")
        to_owner("Booking expired", f"{renter_first}'s booking for your {car} was cancelled because the trip was never started.")
    elif event == "unpaid_expired":
        to_renter("Booking expired", f"Your booking for the {car} was cancelled because payment was not completed in time.")
    elif event == "pickup_reminder":
        to_renter("Pickup soon", f"Your {car} pickup is at {_clock(start)}. Have your pickup code ready.")
        to_owner("Pickup soon", f"{renter_first} is due to collect your {car} at {_clock(start)}.")
    elif event == "return_overdue":
        to_renter("Return due", f"Your return time for the {car} has passed. Please return it to the owner.")
        to_owner("Vehicle overdue", f"{renter_first} has not returned your {car} yet.")
