"""Booking lifecycle helpers: pickup handover code and one-time schema upgrade."""
import hashlib
import hmac
import os

from sqlalchemy import text

from .logging_config import get_logger

logger = get_logger(__name__)

# Owner may start the trip this long before the booked pickup time.
START_EARLY_MINUTES = 60

SCHEMA_UPGRADES = [
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS deposit_status TEXT NOT NULL DEFAULT 'held'",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS deposit_note TEXT",
]


def pickup_code(booking_id) -> str:
    """4-digit code the renter shows the owner at pickup. Derived from the booking id, so nothing is stored."""
    secret = os.getenv("SECRET_KEY", "your-secret-key-change-in-production").encode()
    digest = hmac.new(secret, f"pickup:{booking_id}".encode(), hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 10000:04d}"


def apply_schema_upgrades(engine) -> None:
    """Idempotent column additions so deploys do not depend on a manual SQL step."""
    try:
        with engine.begin() as conn:
            for statement in SCHEMA_UPGRADES:
                conn.execute(text(statement))
        logger.info("Booking lifecycle columns are in place")
    except Exception as e:  # keep the API up; lifecycle endpoints will fail loudly if columns are missing
        logger.error(f"Could not apply booking lifecycle schema upgrade: {e}")
