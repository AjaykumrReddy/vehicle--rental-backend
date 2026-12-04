"""Rules that move money or decide who keeps what. These must not change by accident."""
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException

from main_app import lifecycle, ratelimit
from main_app.lifecycle import auto_cancel_at, hold_until
from main_app.routers.payouts import ACCOUNT_RE, EARNED_SQL, _mask_account

T0 = datetime(2026, 1, 1, 10, 0)


def minutes(a, b):
    return (b - a).total_seconds() / 60


# ---- pickup hold ----

def test_short_booking_holds_at_least_an_hour():
    assert minutes(T0, hold_until(T0, T0 + timedelta(hours=2))) == 60


def test_hold_is_a_quarter_of_the_booking():
    assert minutes(T0, hold_until(T0, T0 + timedelta(hours=8))) == 120


def test_hold_never_exceeds_three_hours():
    assert minutes(T0, hold_until(T0, T0 + timedelta(days=5))) == 180


def test_each_extension_adds_to_the_hold():
    end = T0 + timedelta(hours=2)
    assert minutes(T0, hold_until(T0, end, 60)) == 120
    assert minutes(T0, hold_until(T0, end, 120)) == 180


def test_owner_has_decision_window_before_auto_refund():
    end = T0 + timedelta(hours=2)
    assert auto_cancel_at(T0, end) - hold_until(T0, end) == timedelta(minutes=lifecycle.NO_SHOW_DECISION_MINUTES)


def test_no_show_owner_share_is_a_fraction():
    assert 0 <= lifecycle.NO_SHOW_OWNER_SHARE <= 1


# ---- payout rules ----

def test_earnings_use_rental_amount_only():
    sql = " ".join(EARNED_SQL.split())
    assert "b.base_amount" in sql
    assert "total_amount" not in sql and "deposit" not in sql and "platform_fee" not in sql


def test_earnings_exclude_refunded_unfinished_and_already_paid():
    sql = " ".join(EARNED_SQL.split())
    assert "b.status IN ('completed', 'no_show')" in sql
    assert "b.payment_status <> 'refunded'" in sql
    assert "NOT EXISTS (SELECT 1 FROM payout_items" in sql


def test_no_show_is_scaled_by_the_owner_share():
    assert "WHEN b.status = 'no_show' THEN :share" in " ".join(EARNED_SQL.split())


def test_upi_is_masked():
    out = _mask_account({"method": "upi", "upi_id": "ramesh@okhdfc"})
    assert out["label"].endswith("@okhdfc") and "ramesh" not in out["label"]


def test_bank_account_shows_only_last_four():
    out = _mask_account({"method": "bank", "account_number": "123456789012", "ifsc": "HDFC0001234", "account_holder": "R Kumar"})
    assert "9012" in out["label"] and "123456789012" not in out["label"]


def test_account_number_format():
    assert ACCOUNT_RE.match("123456789") and ACCOUNT_RE.match("123456789012345678")
    assert not ACCOUNT_RE.match("12345678") and not ACCOUNT_RE.match("12AB56789012")


# ---- rate limiter (guards OTP guessing) ----

def test_limiter_blocks_after_the_allowance_and_names_the_wait():
    key = "test:blocks"
    ratelimit.clear(key)
    for _ in range(3):
        ratelimit.limit(key, 3, 60, "slow down")
    with pytest.raises(HTTPException) as e:
        ratelimit.limit(key, 3, 60, "slow down")
    assert e.value.status_code == 429


def test_limiter_clear_resets():
    key = "test:clear"
    ratelimit.clear(key)
    ratelimit.limit(key, 1, 60, "x")
    ratelimit.clear(key)
    ratelimit.limit(key, 1, 60, "x")
