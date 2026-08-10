"""
Service layer — keeps business logic (overlap checks, payment-provider
calls) out of views/serializers so it stays independently unit-testable.
"""

import logging
import uuid

import requests
from django.conf import settings
from django.db import transaction

from .models import BookingRequest, Payment

logger = logging.getLogger(__name__)


class OverlappingBookingError(Exception):
    """Raised when a requested slot overlaps an existing active booking."""


class PaymentGatewayError(Exception):
    """Raised when the (mock) external payment gateway call fails."""


@transaction.atomic
def create_booking(*, parent, lsa, start_time, end_time, notes=""):
    """
    Create a BookingRequest for `lsa` in the given window, guarding against
    double-booking.

    Concurrency safety: select_for_update() locks the LSA's existing rows
    for the duration of the transaction so two simultaneous requests for
    the same overlapping slot cannot both pass the overlap check (classic
    TOCTOU race). This is the standard Django pattern for "check then
    insert" invariants that can't be expressed as a simple unique
    constraint.
    """
    overlapping = (
        BookingRequest.objects.select_for_update()
        .filter(
            lsa=lsa,
            status__in=[BookingRequest.Status.PENDING, BookingRequest.Status.CONFIRMED],
            start_time__lt=end_time,
            end_time__gt=start_time,
        )
    )
    if overlapping.exists():
        raise OverlappingBookingError(
            f"LSA {lsa.full_name} already has a booking that overlaps "
            f"{start_time} - {end_time}."
        )

    booking = BookingRequest.objects.create(
        parent=parent,
        lsa=lsa,
        start_time=start_time,
        end_time=end_time,
        notes=notes,
        status=BookingRequest.Status.PENDING,
    )
    return booking


class MockPaymentGatewayClient:
    """
    Thin wrapper around a (mock) third-party payment gateway, called via
    `requests`. In this simulation PAYMENT_GATEWAY_URL points at a
    configurable mock endpoint (default: httpbin-style echo service);
    swap it for a real provider's base URL in production settings.
    """

    def __init__(self, base_url=None, timeout=5):
        self.base_url = base_url or settings.PAYMENT_GATEWAY_URL
        self.timeout = timeout

    def initiate_payment(self, booking: BookingRequest, amount) -> Payment:
        """
        Calls the external payment gateway to create a payment intent for
        `booking`, then records a local Payment row in INITIATED state.
        Network/HTTP failures are logged and re-raised as
        PaymentGatewayError so callers (views) can return a clean 502
        instead of leaking a raw requests exception.
        """
        transaction_id = f"txn_{uuid.uuid4().hex[:16]}"
        payload = {
            "transaction_id": transaction_id,
            "booking_id": booking.id,
            "amount": str(amount),
            "currency": "USD",
        }
        try:
            response = requests.post(
                f"{self.base_url}/payment-intents",
                json=payload,
                timeout=self.timeout,
            )
            response.raise_for_status()
        except requests.exceptions.RequestException:
            logger.exception(
                "Payment gateway call failed for booking_id=%s", booking.id
            )
            raise PaymentGatewayError(
                "Unable to reach payment gateway. Please try again."
            )

        payment = Payment.objects.create(
            booking=booking,
            amount=amount,
            provider_transaction_id=transaction_id,
            status=Payment.Status.INITIATED,
        )
        logger.info(
            "Initiated payment %s for booking %s", transaction_id, booking.id
        )
        return payment


@transaction.atomic
def apply_webhook_event(*, transaction_id: str, event_status: str, raw_payload: dict):
    """
    Applies a payment provider webhook event to the matching Payment +
    BookingRequest, transitioning booking state as a side effect.

    Idempotency: if the payment is already in a terminal state
    (SUCCESS/FAILED) matching the incoming event, this is a no-op — payment
    providers routinely redeliver webhooks, and Poka-Yoke design means we
    must not double-apply a state transition.
    """
    try:
        payment = Payment.objects.select_related("booking").select_for_update().get(
            provider_transaction_id=transaction_id
        )
    except Payment.DoesNotExist:
        logger.warning(
            "Webhook received for unknown transaction_id=%s", transaction_id
        )
        raise

    payment.raw_webhook_payload = raw_payload
    payment.save(update_fields=["raw_webhook_payload", "updated_at"])

    if event_status == "SUCCESS":
        if payment.status != Payment.Status.SUCCESS:
            payment.mark_success()
            payment.booking.status = BookingRequest.Status.CONFIRMED
            payment.booking.save(update_fields=["status", "updated_at"])
    elif event_status == "FAILED":
        if payment.status != Payment.Status.FAILED:
            payment.mark_failed()
            payment.booking.status = BookingRequest.Status.CANCELLED
            payment.booking.save(update_fields=["status", "updated_at"])
    else:
        logger.warning("Unrecognised webhook event_status=%s", event_status)

    return payment
