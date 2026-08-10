import hashlib
import hmac
import logging

from django.conf import settings
from rest_framework import status
from rest_framework.generics import CreateAPIView, ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import LSAProfile, Payment
from .serializers import (
    BookingCreateSerializer,
    BookingDetailSerializer,
    LSASearchResultSerializer,
    PaymentWebhookSerializer,
)
from .services import OverlappingBookingError, apply_webhook_event, create_booking

logger = logging.getLogger(__name__)


class LSASearchView(ListAPIView):
    """
    GET /api/v1/lsas/search/?skill=<name>&min_rate=&max_rate=

    Query-optimization notes (N+1 avoidance):
      - `.prefetch_related("skills")` issues exactly ONE extra query to
        fetch all skills for the whole result page, instead of one query
        per LSA (which is what `lsa.skills.all()` would do per-row inside
        the serializer without it).
      - `.distinct()` is required because filtering on a M2M
        (`skills__name`) performs a JOIN that can duplicate LSA rows when
        an LSA matches on more than one skill.
      - Filtering happens in the DB via indexed columns
        (`is_active`, `skills__name`, `hourly_rate`) rather than pulling
        all LSAs into Python and filtering there.
    """

    serializer_class = LSASearchResultSerializer

    def get_queryset(self):
        qs = LSAProfile.objects.filter(is_active=True).prefetch_related("skills")

        skill = self.request.query_params.get("skill")
        if skill:
            qs = qs.filter(skills__name__iexact=skill)

        min_rate = self.request.query_params.get("min_rate")
        max_rate = self.request.query_params.get("max_rate")
        if min_rate:
            qs = qs.filter(hourly_rate__gte=min_rate)
        if max_rate:
            qs = qs.filter(hourly_rate__lte=max_rate)

        return qs.distinct().order_by("full_name")


class BookingCreateView(CreateAPIView):
    """
    POST /api/v1/bookings/

    Delegates the actual "is this slot free?" decision to
    services.create_booking(), which runs inside a locking transaction so
    two concurrent requests for the same overlapping slot can't both
    succeed (see services.py docstring).
    """

    serializer_class = BookingCreateSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        try:
            booking = create_booking(
                parent=data["parent"],
                lsa=data["lsa"],
                start_time=data["start_time"],
                end_time=data["end_time"],
                notes=data.get("notes", ""),
            )
        except OverlappingBookingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)

        output = BookingDetailSerializer(booking)
        return Response(output.data, status=status.HTTP_201_CREATED)


def _verify_webhook_signature(payload: dict, signature: str) -> bool:
    """
    Verifies the mock gateway's HMAC-SHA256 signature so the webhook can't
    be spoofed by an arbitrary POST from the internet. The signed message
    is `transaction_id:status`, keyed with settings.PAYMENT_WEBHOOK_SECRET.
    """
    message = f"{payload['transaction_id']}:{payload['status']}".encode()
    expected = hmac.new(
        settings.PAYMENT_WEBHOOK_SECRET.encode(), message, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


class PaymentWebhookView(APIView):
    """
    POST /api/payments/webhook/

    Listens for payment success/failure events from the (mock) payment
    gateway and transitions the associated BookingRequest's status
    accordingly (PENDING -> CONFIRMED on success, PENDING -> CANCELLED on
    failure). See services.apply_webhook_event for the idempotent state
    transition logic.
    """

    # Webhook callers are the payment provider, not an end user — no
    # session/user auth applies here, only signature verification.
    authentication_classes = []
    permission_classes = []

    def post(self, request, *args, **kwargs):
        serializer = PaymentWebhookSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if not _verify_webhook_signature(data, data["signature"]):
            logger.warning(
                "Rejected webhook with invalid signature for transaction_id=%s",
                data["transaction_id"],
            )
            return Response(
                {"detail": "Invalid signature."}, status=status.HTTP_403_FORBIDDEN
            )

        try:
            apply_webhook_event(
                transaction_id=data["transaction_id"],
                event_status=data["status"],
                raw_payload=request.data,
            )
        except Payment.DoesNotExist:
            # Return 200 anyway: this tells the provider "received, don't
            # retry" for a transaction we genuinely don't recognise,
            # rather than triggering endless webhook retries.
            logger.warning(
                "Webhook for unknown transaction_id=%s", data["transaction_id"]
            )
            return Response(status=status.HTTP_200_OK)

        return Response(status=status.HTTP_200_OK)
