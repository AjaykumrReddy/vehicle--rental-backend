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
    """CREATE TABLE IF NOT EXISTS reviews (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        booking_id UUID NOT NULL REFERENCES bookings(id),
        vehicle_id UUID NOT NULL REFERENCES vehicles(id),
        reviewer_id UUID NOT NULL REFERENCES users(id),
        reviewee_id UUID NOT NULL REFERENCES users(id),
        reviewer_role TEXT NOT NULL CHECK (reviewer_role IN ('renter', 'owner')),
        rating SMALLINT NOT NULL CHECK (rating BETWEEN 1 AND 5),
        comment TEXT,
        created_at TIMESTAMPTZ DEFAULT now(),
        UNIQUE (booking_id, reviewer_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_reviews_vehicle ON reviews (vehicle_id)",
    "CREATE INDEX IF NOT EXISTS idx_reviews_reviewee ON reviews (reviewee_id)",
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
