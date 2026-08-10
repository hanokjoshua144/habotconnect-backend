"""
HabotConnect LSA Booking Module — Data Models
------------------------------------------------
Entities: Parent, LSAProfile, BookingRequest, Payment

Design notes:
- All monetary values use DecimalField (never Float) to avoid rounding errors.
- Skills are modelled as a separate `Skill` entity + M2M so that the
  GET /api/v1/lsas/search/?skill=... query can be indexed and filtered
  efficiently instead of doing substring matches on a comma-separated
  string field.
- BookingRequest overlap-prevention is enforced at the application layer
  (see bookings/services.py, inside a transaction + select_for_update)
  plus a DB-level CheckConstraint guard (end_time > start_time) as
  defense-in-depth. A true EXCLUDE USING gist constraint is
  Postgres-specific and is documented in the README as a production
  hardening step.
- Booking / Payment are separated (1-to-1) so payment provider state can
  evolve independently of the business "is this session going ahead" state.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class TimeStampedModel(models.Model):
    """Abstract base providing created_at / updated_at bookkeeping."""

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Skill(TimeStampedModel):
    """A learning-support skill/specialisation (e.g. Dyslexia, ADHD, Autism)."""

    name = models.CharField(max_length=100, unique=True, db_index=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Parent(TimeStampedModel):
    """A parent/guardian looking to book a Learning Support Assistant."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="parent_profile",
    )
    full_name = models.CharField(max_length=150)
    phone_number = models.CharField(max_length=20)
    address = models.CharField(max_length=255, blank=True)

    class Meta:
        indexes = [models.Index(fields=["full_name"])]

    def __str__(self) -> str:
        return self.full_name


class LSAProfile(TimeStampedModel):
    """A Learning Support Assistant's public-facing profile."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="lsa_profile",
    )
    full_name = models.CharField(max_length=150)
    bio = models.TextField(blank=True)
    hourly_rate = models.DecimalField(max_digits=8, decimal_places=2)
    skills = models.ManyToManyField(Skill, related_name="lsas", blank=True)
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="Whether this LSA is currently accepting new bookings.",
    )

    class Meta:
        indexes = [
            models.Index(fields=["is_active"]),
            models.Index(fields=["full_name"]),
        ]

    def __str__(self) -> str:
        return self.full_name


class BookingRequest(TimeStampedModel):
    """
    A requested session between a Parent and an LSA.

    Status lifecycle (driven by the payment webhook):
        PENDING  --(payment success)--> CONFIRMED
        PENDING  --(payment failure)--> CANCELLED
        CONFIRMED --(session elapses)--> COMPLETED   (out of scope for the
                                                        webhook, included for
                                                        completeness)
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending Payment"
        CONFIRMED = "CONFIRMED", "Confirmed"
        CANCELLED = "CANCELLED", "Cancelled"
        COMPLETED = "COMPLETED", "Completed"

    parent = models.ForeignKey(
        Parent, on_delete=models.CASCADE, related_name="bookings"
    )
    lsa = models.ForeignKey(
        LSAProfile, on_delete=models.CASCADE, related_name="bookings"
    )
    start_time = models.DateTimeField()
    end_time = models.DateTimeField()
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-start_time"]
        indexes = [
            # Composite index: this matches the exact shape of the overlap
            # query (WHERE lsa_id = ? AND start_time < ? AND end_time > ?),
            # letting Postgres/MySQL use an index range scan instead of a
            # full table scan as booking volume grows.
            models.Index(fields=["lsa", "start_time", "end_time"]),
            models.Index(fields=["parent", "start_time"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(end_time__gt=models.F("start_time")),
                name="booking_end_after_start",
            )
        ]

    def clean(self):
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError("end_time must be after start_time.")

    def __str__(self) -> str:
        return f"Booking #{self.pk}: {self.parent} <> {self.lsa} @ {self.start_time}"


class Payment(TimeStampedModel):
    """Payment record tied 1-to-1 with a BookingRequest."""

    class Status(models.TextChoices):
        INITIATED = "INITIATED", "Initiated"
        SUCCESS = "SUCCESS", "Success"
        FAILED = "FAILED", "Failed"

    booking = models.OneToOneField(
        BookingRequest, on_delete=models.CASCADE, related_name="payment"
    )
    amount = models.DecimalField(max_digits=8, decimal_places=2)
    provider_transaction_id = models.CharField(
        max_length=100, unique=True, db_index=True
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.INITIATED, db_index=True
    )
    raw_webhook_payload = models.JSONField(blank=True, null=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    def mark_success(self):
        self.status = self.Status.SUCCESS
        self.processed_at = timezone.now()
        self.save(update_fields=["status", "processed_at", "updated_at"])

    def mark_failed(self):
        self.status = self.Status.FAILED
        self.processed_at = timezone.now()
        self.save(update_fields=["status", "processed_at", "updated_at"])

    def __str__(self) -> str:
        return f"Payment {self.provider_transaction_id} ({self.status})"
