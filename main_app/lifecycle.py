"""Booking lifecycle helpers: pickup handover code and one-time schema upgrade."""
import hashlib
import hmac
import os
from datetime import datetime, timedelta

from sqlalchemy import text

from .logging_config import get_logger

logger = get_logger(__name__)

# Owner may start the trip this long before the booked pickup time.
START_EARLY_MINUTES = 60

# Pickup hold policy (mirrored in the app: vehicle-rental-app/src/utils/holdPolicy.ts)
HOLD_MIN_MINUTES = 60        # every booking is held at least this long after pickup time
HOLD_PERCENT = 0.25          # ... or 25% of the booked length, whichever is longer
HOLD_MAX_MINUTES = 180       # ... but never more than this
EXTEND_STEP_MINUTES = 60     # each "renter is late" extension
MAX_EXTENSIONS = 2
NO_SHOW_DECISION_MINUTES = 120  # after the hold ends, the owner has this long to mark a no-show; then it auto-refunds
NO_SHOW_OWNER_SHARE = 1.0    # share of the rental amount (base_amount) the owner keeps on a confirmed no-show


def hold_until(start: datetime, end: datetime, extension_minutes: int = 0) -> datetime:
    minutes = (end - start).total_seconds() / 60
    base = int(min(HOLD_MAX_MINUTES, max(HOLD_MIN_MINUTES, minutes * HOLD_PERCENT)))
    return start + timedelta(minutes=base + (extension_minutes or 0))


def auto_cancel_at(start: datetime, end: datetime, extension_minutes: int = 0) -> datetime:
    return hold_until(start, end, extension_minutes) + timedelta(minutes=NO_SHOW_DECISION_MINUTES)


SCHEMA_UPGRADES = [
    """CREATE TABLE IF NOT EXISTS reports (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        reporter_id UUID NOT NULL REFERENCES users(id),
        booking_id UUID REFERENCES bookings(id),
        category TEXT NOT NULL,
        message TEXT NOT NULL,
        photo_paths JSONB NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'open',
        admin_note TEXT,
        created_at TIMESTAMPTZ DEFAULT now(),
        resolved_at TIMESTAMPTZ
    )""",
    "CREATE INDEX IF NOT EXISTS idx_reports_status ON reports (status, created_at)",
    """CREATE TABLE IF NOT EXISTS condition_photos (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        booking_id UUID NOT NULL REFERENCES bookings(id),
        uploader_id UUID NOT NULL REFERENCES users(id),
        stage TEXT NOT NULL,
        path TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_condition_photos_booking ON condition_photos (booking_id)",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS cancelled_by TEXT",
    """CREATE TABLE IF NOT EXISTS owner_payout_accounts (
        user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        method TEXT NOT NULL,
        upi_id TEXT,
        account_holder TEXT,
        account_number TEXT,
        ifsc TEXT,
        updated_at TIMESTAMPTZ DEFAULT now()
    )""",
    """CREATE TABLE IF NOT EXISTS payouts (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        owner_id UUID NOT NULL REFERENCES users(id),
        amount NUMERIC(12,2) NOT NULL,
        destination TEXT NOT NULL,
        reference TEXT NOT NULL,
        paid_by TEXT,
        booking_count INTEGER NOT NULL DEFAULT 0,
        paid_at TIMESTAMPTZ DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_payouts_owner ON payouts (owner_id, paid_at DESC)",
    """CREATE TABLE IF NOT EXISTS payout_items (
        booking_id UUID PRIMARY KEY REFERENCES bookings(id),
        payout_id UUID NOT NULL REFERENCES payouts(id),
        amount NUMERIC(10,2) NOT NULL
    )""",
    # Vehicle verification. Existing vehicles are grandfathered as approved; new ones default to draft.
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS verification_status TEXT NOT NULL DEFAULT 'approved'",
    "ALTER TABLE vehicles ALTER COLUMN verification_status SET DEFAULT 'draft'",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS rejection_reason TEXT",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS rc_path TEXT",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS insurance_path TEXT",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS insurance_expiry DATE",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS ocr_result JSONB",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS verification_submitted_at TIMESTAMPTZ",
    "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS verification_reviewed_at TIMESTAMPTZ",
    "ALTER TABLE vehicle_photos ADD COLUMN IF NOT EXISTS shows_plate BOOLEAN NOT NULL DEFAULT false",
    """CREATE TABLE IF NOT EXISTS driving_licences (
        user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        licence_number TEXT NOT NULL,
        expiry_date DATE NOT NULL,
        photo_path TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        rejection_reason TEXT,
        submitted_at TIMESTAMPTZ DEFAULT now(),
        reviewed_at TIMESTAMPTZ,
        reviewed_by TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_licences_status ON driving_licences (status)",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS reminder_sent_at TIMESTAMPTZ",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS overdue_notified_at TIMESTAMPTZ",
    """CREATE TABLE IF NOT EXISTS push_tokens (
        token TEXT PRIMARY KEY,
        user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        platform TEXT,
        updated_at TIMESTAMPTZ DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_push_tokens_user ON push_tokens (user_id)",
    """CREATE TABLE IF NOT EXISTS notifications (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        data JSONB,
        read_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications (user_id, created_at DESC)",
    "ALTER TABLE bookings ADD COLUMN IF NOT EXISTS start_extension_minutes INTEGER NOT NULL DEFAULT 0",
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
