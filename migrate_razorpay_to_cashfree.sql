-- Run once on the existing database when switching Razorpay -> Cashfree
BEGIN;
ALTER TABLE payments RENAME COLUMN razorpay_order_id TO cashfree_order_id;
ALTER TABLE payments RENAME COLUMN razorpay_payment_id TO cashfree_payment_id;
ALTER TABLE payments DROP COLUMN IF EXISTS razorpay_signature;
-- keep index names tidy (names may differ depending on how the table was created)
ALTER INDEX IF EXISTS ix_payments_razorpay_order_id RENAME TO ix_payments_cashfree_order_id;
ALTER INDEX IF EXISTS ix_payments_razorpay_payment_id RENAME TO ix_payments_cashfree_payment_id;
COMMIT;
