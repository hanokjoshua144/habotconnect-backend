"""
Automated test suite for the LSA Booking module.

Run with:  pytest
Covers:
  1. Booking creation success
  2. Overlapping booking rejected (double-booking guard)
  3. Back-to-back (non-overlapping, touching) bookings ARE allowed (edge case)
  4. LSA search filters correctly by skill
  5. LSA search does not suffer the N+1 query problem
  6. Payment webhook SUCCESS confirms the booking
  7. Payment webhook FAILURE cancels the booking
  8. Payment webhook with a bad signature is rejected (403) and booking
     state is left untouched
  9. Mock payment gateway client handles a downstream HTTP failure cleanly
"""

import hashlib
import hmac
from datetime import timedelta
from unittest.mock import Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bookings.models import BookingRequest, LSAProfile, Parent, Payment, Skill
from bookings.services import (
    MockPaymentGatewayClient,
    OverlappingBookingError,
    PaymentGatewayError,
    create_booking,
)

User = get_user_model()


@pytest.fixture
def api_client():
    return Client()


@pytest.fixture
def parent(db):
    user = User.objects.create_user(username="parent1", password="pw12345")
    return Parent.objects.create(
        user=user, full_name="Jane Doe", phone_number="+1-555-0100"
    )


@pytest.fixture
def dyslexia_skill(db):
    return Skill.objects.create(name="Dyslexia Support")


@pytest.fixture
def adhd_skill(db):
    return Skill.objects.create(name="ADHD Support")


@pytest.fixture
def lsa(db, dyslexia_skill):
    user = User.objects.create_user(username="lsa1", password="pw12345")
    profile = LSAProfile.objects.create(
        user=user, full_name="Alex LSA", hourly_rate="35.00", is_active=True
    )
    profile.skills.add(dyslexia_skill)
    return profile


def _make_window(hours_from_now=1, duration_hours=1):
    start = timezone.now() + timedelta(hours=hours_from_now)
    end = start + timedelta(hours=duration_hours)
    return start, end


# --------------------------------------------------------------------------
# 1. Booking creation — success path
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_create_booking_success(parent, lsa):
    start, end = _make_window()
    booking = create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)

    assert booking.pk is not None
    assert booking.status == BookingRequest.Status.PENDING
    assert booking.parent == parent
    assert booking.lsa == lsa


# --------------------------------------------------------------------------
# 2. Overlapping booking is rejected
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_overlapping_booking_is_rejected(parent, lsa):
    start, end = _make_window(hours_from_now=2, duration_hours=2)
    create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)

    # New request overlaps the middle of the existing booking.
    overlap_start = start + timedelta(minutes=30)
    overlap_end = end + timedelta(minutes=30)

    with pytest.raises(OverlappingBookingError):
        create_booking(
            parent=parent, lsa=lsa, start_time=overlap_start, end_time=overlap_end
        )

    # Only the first booking should exist.
    assert BookingRequest.objects.filter(lsa=lsa).count() == 1


# --------------------------------------------------------------------------
# 3. Edge case: back-to-back bookings (no overlap) ARE allowed
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_back_to_back_bookings_are_allowed(parent, lsa):
    start1, end1 = _make_window(hours_from_now=3, duration_hours=1)
    booking1 = create_booking(parent=parent, lsa=lsa, start_time=start1, end_time=end1)

    # Second booking starts exactly when the first ends — not an overlap.
    booking2 = create_booking(
        parent=parent, lsa=lsa, start_time=end1, end_time=end1 + timedelta(hours=1)
    )

    assert booking1.pk != booking2.pk
    assert BookingRequest.objects.filter(lsa=lsa).count() == 2


# --------------------------------------------------------------------------
# 4. LSA search filters by skill correctly
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_lsa_search_filters_by_skill(api_client, lsa, adhd_skill):
    other_user = User.objects.create_user(username="lsa2", password="pw12345")
    other_lsa = LSAProfile.objects.create(
        user=other_user, full_name="Sam LSA", hourly_rate="40.00", is_active=True
    )
    other_lsa.skills.add(adhd_skill)

    url = reverse("lsa-search")
    response = api_client.get(url, {"skill": "Dyslexia Support"})

    assert response.status_code == 200
    names = [item["full_name"] for item in response.json()["results"]]
    assert "Alex LSA" in names
    assert "Sam LSA" not in names


# --------------------------------------------------------------------------
# 5. LSA search avoids the N+1 query problem
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_lsa_search_does_not_trigger_n_plus_1(
    api_client, dyslexia_skill, django_assert_max_num_queries
):
    # Create several LSAs, each with 2 skills, to make an N+1 bug obvious.
    extra_skill = Skill.objects.create(name="Autism Support")
    for i in range(10):
        user = User.objects.create_user(username=f"lsa_bulk_{i}", password="pw12345")
        profile = LSAProfile.objects.create(
            user=user, full_name=f"LSA {i}", hourly_rate="30.00", is_active=True
        )
        profile.skills.add(dyslexia_skill, extra_skill)

    url = reverse("lsa-search")

    # Expected query budget regardless of result-set size:
    #   1 COUNT query (pagination) + 1 SELECT for LSAProfile rows
    #   + 1 SELECT for the prefetched skills = 3 queries total.
    # Without prefetch_related this would be 1 + 1 + N (one skills query
    # per LSA), i.e. 12+ queries for 10 LSAs.
    with django_assert_max_num_queries(4):
        response = api_client.get(url)

    assert response.status_code == 200
    assert len(response.json()["results"]) >= 10


# --------------------------------------------------------------------------
# 6. Webhook SUCCESS confirms the booking
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_webhook_success_confirms_booking(api_client, settings, parent, lsa):
    start, end = _make_window()
    booking = create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)
    payment = Payment.objects.create(
        booking=booking, amount="35.00", provider_transaction_id="txn_abc123"
    )

    payload = {"transaction_id": "txn_abc123", "status": "SUCCESS"}
    signature = hmac.new(
        settings.PAYMENT_WEBHOOK_SECRET.encode(),
        f"{payload['transaction_id']}:{payload['status']}".encode(),
        hashlib.sha256,
    ).hexdigest()
    payload["signature"] = signature

    url = reverse("payment-webhook")
    response = api_client.post(url, data=payload, content_type="application/json")

    assert response.status_code == 200
    booking.refresh_from_db()
    payment.refresh_from_db()
    assert booking.status == BookingRequest.Status.CONFIRMED
    assert payment.status == Payment.Status.SUCCESS


# --------------------------------------------------------------------------
# 7. Webhook FAILURE cancels the booking
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_webhook_failure_cancels_booking(api_client, settings, parent, lsa):
    start, end = _make_window()
    booking = create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)
    Payment.objects.create(
        booking=booking, amount="35.00", provider_transaction_id="txn_fail001"
    )

    payload = {"transaction_id": "txn_fail001", "status": "FAILED"}
    signature = hmac.new(
        settings.PAYMENT_WEBHOOK_SECRET.encode(),
        f"{payload['transaction_id']}:{payload['status']}".encode(),
        hashlib.sha256,
    ).hexdigest()
    payload["signature"] = signature

    url = reverse("payment-webhook")
    response = api_client.post(url, data=payload, content_type="application/json")

    assert response.status_code == 200
    booking.refresh_from_db()
    assert booking.status == BookingRequest.Status.CANCELLED


# --------------------------------------------------------------------------
# 8. Webhook with an invalid signature is rejected and state is untouched
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_webhook_invalid_signature_is_rejected(api_client, parent, lsa):
    start, end = _make_window()
    booking = create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)
    Payment.objects.create(
        booking=booking, amount="35.00", provider_transaction_id="txn_bad_sig"
    )

    payload = {
        "transaction_id": "txn_bad_sig",
        "status": "SUCCESS",
        "signature": "not-a-real-signature",
    }

    url = reverse("payment-webhook")
    response = api_client.post(url, data=payload, content_type="application/json")

    assert response.status_code == 403
    booking.refresh_from_db()
    assert booking.status == BookingRequest.Status.PENDING


# --------------------------------------------------------------------------
# 9. Mock payment gateway client surfaces downstream failures cleanly
# --------------------------------------------------------------------------
@pytest.mark.django_db
def test_payment_gateway_client_raises_on_http_failure(parent, lsa):
    start, end = _make_window()
    booking = create_booking(parent=parent, lsa=lsa, start_time=start, end_time=end)

    client = MockPaymentGatewayClient(base_url="https://mock-gateway.invalid")

    with patch("bookings.services.requests.post") as mock_post:
        mock_post.side_effect = __import__("requests").exceptions.ConnectionError(
            "boom"
        )
        with pytest.raises(PaymentGatewayError):
            client.initiate_payment(booking, amount="35.00")

    # No local Payment row should be created if the upstream call failed.
    assert not Payment.objects.filter(booking=booking).exists()
