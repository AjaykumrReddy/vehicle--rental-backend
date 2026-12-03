import base64
import hashlib
import hmac
import os
import re
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Optional
from uuid import UUID

import requests
from sqlalchemy.orm import Session

from ..models import Booking, User
from .models import Payment
from .schemas import CreatePaymentRequest, VerifyPaymentRequest
from ..logging_config import get_logger
from ..notifications import notify_booking_event

logger = get_logger(__name__)

CASHFREE_API_VERSION = "2023-08-01"
CASHFREE_BASE_URLS = {
    "sandbox": "https://sandbox.cashfree.com/pg",
    "production": "https://api.cashfree.com/pg",
}
REQUEST_TIMEOUT = 15


class CashfreeError(Exception):
    pass


class CashfreeService:
    def __init__(self):
        self.app_id = os.getenv("CASHFREE_APP_ID")
        self.secret_key = os.getenv("CASHFREE_SECRET_KEY")
        if not self.app_id or not self.secret_key:
            raise ValueError("Cashfree credentials not found in environment variables")

        # CASHFREE_ENV: "sandbox" (default) or "production"
        self.environment = os.getenv("CASHFREE_ENV", "sandbox").lower()
        if self.environment not in CASHFREE_BASE_URLS:
            raise ValueError("CASHFREE_ENV must be 'sandbox' or 'production'")
        self.base_url = CASHFREE_BASE_URLS[self.environment]

    @property
    def _headers(self) -> Dict[str, str]:
        return {
            "x-client-id": self.app_id,
            "x-client-secret": self.secret_key,
            "x-api-version": CASHFREE_API_VERSION,
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, json: Optional[dict] = None) -> Any:
        try:
            resp = requests.request(
                method, f"{self.base_url}{path}", headers=self._headers,
                json=json, timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException as e:
            raise CashfreeError(f"Could not reach Cashfree: {e}")
        if not resp.ok:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            raise CashfreeError(f"Cashfree error ({resp.status_code}): {message}")
        return resp.json()

    def create_order(self, order_id: str, amount: float, currency: str,
                     customer: Dict[str, str], return_url: str,
                     notify_url: Optional[str] = None) -> Dict[str, Any]:
        """Create a Cashfree order; the response contains payment_session_id."""
        order_meta = {"return_url": return_url}
        if notify_url:
            order_meta["notify_url"] = notify_url
        body = {
            "order_id": order_id,
            "order_amount": round(float(amount), 2),  # Cashfree takes rupees, not paise
            "order_currency": currency,
            "customer_details": customer,
            "order_meta": order_meta,
        }
        return self._request("POST", "/orders", body)

    def get_order(self, order_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/orders/{order_id}")

    def get_order_payments(self, order_id: str) -> list:
        return self._request("GET", f"/orders/{order_id}/payments")

    def create_refund(self, order_id: str, refund_id: str, amount: float,
                      note: Optional[str] = None) -> Dict[str, Any]:
        body = {"refund_amount": round(float(amount), 2), "refund_id": refund_id}
        if note:
            body["refund_note"] = note[:100]
        return self._request("POST", f"/orders/{order_id}/refunds", body)

    def verify_webhook_signature(self, raw_body: bytes, signature: str, timestamp: str) -> bool:
        """signature = base64(HMAC-SHA256(timestamp + raw_body, secret_key))"""
        if not signature or not timestamp:
            return False
        digest = hmac.new(
            self.secret_key.encode(), timestamp.encode() + raw_body, hashlib.sha256
        ).digest()
        return hmac.compare_digest(base64.b64encode(digest).decode(), signature)


def _mark_paid(db: Session, payment: Payment, cf_payment: Optional[dict]) -> None:
    """Idempotently mark a payment and its booking as paid."""
    if payment.status == "paid":
        return
    if cf_payment:
        payment.cashfree_payment_id = str(cf_payment.get("cf_payment_id") or "") or None
        method = cf_payment.get("payment_group")
        payment.payment_method = method
    payment.status = "paid"
    payment.failure_reason = None
    payment.updated_at = datetime.now(timezone.utc)

    booking = payment.booking
    booking.payment_status = "paid"
    booking.payment_id = payment.cashfree_payment_id or payment.cashfree_order_id
    if booking.status == "cancelled":
        # Paid after the booking expired: keep it cancelled; housekeeping refunds this payment
        logger.warning(f"Payment {payment.id} arrived for cancelled booking {booking.id}")
        return
    booking.status = "confirmed"
    booking.confirmed_at = datetime.now(timezone.utc)


class PaymentService:
    def __init__(self, db: Session):
        self.db = db
        self.cashfree = CashfreeService()

    def create_payment_order(self, request: CreatePaymentRequest, user_id: UUID) -> Dict[str, Any]:
        """Create a Cashfree order for a booking"""
        booking = self.db.query(Booking).filter(
            Booking.id == request.booking_id,
            Booking.renter_id == user_id,
            Booking.payment_status == "pending"
        ).first()
        if not booking:
            raise ValueError("Booking not found or already paid")

        user = self.db.query(User).filter(User.id == user_id).first()
        if not user:
            raise ValueError("User not found")

        # Cashfree needs a 10 digit phone number
        phone = re.sub(r"\D", "", user.phone_number or "")[-10:]
        customer = {
            "customer_id": str(user_id).replace("-", ""),
            "customer_phone": phone,
            "customer_name": user.full_name or "Customer",
        }
        if user.email:
            customer["customer_email"] = user.email

        # A fresh order id per attempt (Cashfree order ids must be unique)
        order_id = f"bk_{booking.id.hex}_{int(time.time())}"
        return_url = os.getenv(
            "CASHFREE_RETURN_URL", "https://example.com/payment-return"
        ) + f"?order_id={order_id}"
        notify_url = os.getenv("CASHFREE_WEBHOOK_URL")  # public https URL of POST /payments/webhook

        # Charge the server-side booking amount rather than trusting the client
        amount = float(booking.total_amount)

        order = self.cashfree.create_order(
            order_id=order_id, amount=amount, currency=request.currency,
            customer=customer, return_url=return_url, notify_url=notify_url,
        )

        payment = Payment(
            booking_id=request.booking_id,
            user_id=user_id,
            cashfree_order_id=order["order_id"],
            amount=Decimal(str(amount)),
            currency=request.currency,
            status="created",
        )
        self.db.add(payment)
        self.db.commit()
        self.db.refresh(payment)

        return {
            "payment_id": str(payment.id),
            "order_id": order["order_id"],
            "payment_session_id": order["payment_session_id"],
            "amount": amount,
            "currency": request.currency,
            "environment": self.cashfree.environment,
        }

    def verify_payment(self, request: VerifyPaymentRequest, user_id: UUID) -> Dict[str, Any]:
        """Ask Cashfree for the order's real status and confirm the booking if paid"""
        payment = self.db.query(Payment).filter(
            Payment.cashfree_order_id == request.order_id,
            Payment.user_id == user_id
        ).first()
        if not payment:
            raise ValueError("Payment not found")

        order = self.cashfree.get_order(request.order_id)
        order_status = order.get("order_status")

        if order_status != "PAID":
            if order_status in ("EXPIRED", "TERMINATED"):
                payment.status = "failed"
                payment.failure_reason = f"Order {order_status.lower()}"
                self.db.commit()
            raise ValueError(f"Payment not completed (status: {order_status})")

        attempts = self.cashfree.get_order_payments(request.order_id)
        successful = next((p for p in attempts if p.get("payment_status") == "SUCCESS"), None)
        newly_paid = payment.status != "paid"
        _mark_paid(self.db, payment, successful)
        self.db.commit()
        if newly_paid and payment.booking.status == "confirmed":
            notify_booking_event(payment.booking.id, "paid")

        return {
            "success": True,
            "payment_id": str(payment.id),
            "booking_id": str(payment.booking.id),
            "cashfree_payment_id": payment.cashfree_payment_id,
            "status": "confirmed",
        }

    def handle_webhook(self, event: dict) -> None:
        event_type = event.get("type")
        data = event.get("data", {})
        order_id = data.get("order", {}).get("order_id")
        cf_payment = data.get("payment", {})
        # Details go in the message itself so they show in plain-text logs (no payload/PII logged)
        logger.info(f"Cashfree webhook received: type={event_type} order_id={order_id}")

        if not order_id:
            # Most likely a different payload format (e.g. another webhook version)
            logger.warning(
                f"Cashfree webhook ignored: no data.order.order_id; "
                f"top_level_keys={sorted(event.keys())} data_keys={sorted(data.keys()) if isinstance(data, dict) else type(data).__name__}"
            )
            return

        payment = self.db.query(Payment).filter(Payment.cashfree_order_id == order_id).first()
        if not payment:
            logger.warning(f"Cashfree webhook ignored: no payment found for order_id={order_id}")
            return

        if event_type == "PAYMENT_SUCCESS_WEBHOOK":
            if payment.status == "paid":
                logger.info(f"Cashfree webhook: order_id={order_id} already paid, nothing to do")
                return
            _mark_paid(self.db, payment, cf_payment)
            self.db.commit()
            if payment.booking.status == "confirmed":
                notify_booking_event(payment.booking.id, "paid")
            logger.info(f"Cashfree webhook: order_id={order_id} marked PAID, booking confirmed")
        elif event_type == "PAYMENT_FAILED_WEBHOOK":
            if payment.status != "created":
                logger.info(f"Cashfree webhook: order_id={order_id} failure ignored, payment status={payment.status}")
                return
            payment.failure_reason = cf_payment.get("payment_message")
            payment.updated_at = datetime.now(timezone.utc)
            self.db.commit()
            logger.info(f"Cashfree webhook: order_id={order_id} failure recorded")
        else:
            logger.info(f"Cashfree webhook: unhandled event type={event_type} for order_id={order_id}")

    def refund_deposit(self, payment_id: UUID, amount: float, reason: str = None) -> Dict[str, Any]:
        """Refund part of a payment (the security deposit) without cancelling the booking."""
        payment = self.db.query(Payment).filter(Payment.id == payment_id).first()
        if not payment or payment.status != "paid":
            raise ValueError("Payment not found or not eligible for refund")
        if payment.refund_amount:
            raise ValueError("This payment has already been refunded")
        if amount <= 0 or amount > float(payment.amount):
            raise ValueError("Refund amount must be between 0 and the paid amount")
        refund = self.cashfree.create_refund(
            payment.cashfree_order_id,
            refund_id=f"dep_{payment.id.hex}_{int(time.time())}",
            amount=amount,
            note=reason,
        )
        payment.refund_amount = Decimal(str(amount))
        payment.refunded_at = datetime.now(timezone.utc)
        payment.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        return {"refund_id": refund.get("cf_refund_id") or refund.get("refund_id"), "amount": amount}

    def process_refund(self, payment_id: UUID, amount: float = None, reason: str = None) -> Dict[str, Any]:
        """Process refund for a payment"""
        payment = self.db.query(Payment).filter(Payment.id == payment_id).first()
        if not payment or payment.status != "paid":
            raise ValueError("Payment not found or not eligible for refund")

        refund_amount = amount if amount is not None else float(payment.amount)
        if refund_amount <= 0 or refund_amount > float(payment.amount):
            raise ValueError("Refund amount must be between 0 and the paid amount")
        refund = self.cashfree.create_refund(
            payment.cashfree_order_id,
            refund_id=f"rf_{payment.id.hex}_{int(time.time())}",
            amount=refund_amount,
            note=reason,
        )

        payment.status = "refunded"
        payment.refund_amount = Decimal(str(refund_amount))
        payment.refunded_at = datetime.now(timezone.utc)

        booking = payment.booking
        booking.payment_status = "refunded"
        booking.status = "cancelled"
        booking.cancelled_at = datetime.now(timezone.utc)
        booking.cancellation_reason = reason or "Refund processed"

        self.db.commit()

        return {
            "success": True,
            "refund_id": refund.get("cf_refund_id") or refund.get("refund_id"),
            "amount": refund_amount,
            "status": "refunded",
        }
