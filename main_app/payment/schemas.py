from pydantic import BaseModel, Field
from typing import Optional
from uuid import UUID
from datetime import datetime
from decimal import Decimal

class CreatePaymentRequest(BaseModel):
    booking_id: UUID
    amount: float = Field(..., gt=0)
    currency: str = Field("INR", pattern="^[A-Z]{3}$")

class PaymentOrderResponse(BaseModel):
    order_id: str
    payment_session_id: str  # used by the Cashfree checkout on the frontend
    amount: float  # Amount in rupees
    currency: str
    environment: str  # sandbox | production

class VerifyPaymentRequest(BaseModel):
    order_id: str

class PaymentResponse(BaseModel):
    id: UUID
    booking_id: UUID
    cashfree_order_id: str
    cashfree_payment_id: Optional[str]
    amount: float
    currency: str
    status: str
    payment_method: Optional[str]
    created_at: datetime
    
    class Config:
        from_attributes = True

class RefundRequest(BaseModel):
    payment_id: UUID
    amount: Optional[float] = Field(None, gt=0)  # Partial refund if specified
    reason: Optional[str] = None