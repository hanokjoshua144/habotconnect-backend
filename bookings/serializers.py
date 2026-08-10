from rest_framework import serializers

from .models import BookingRequest, LSAProfile, Parent, Payment, Skill


class SkillSerializer(serializers.ModelSerializer):
    class Meta:
        model = Skill
        fields = ["id", "name"]


class LSASearchResultSerializer(serializers.ModelSerializer):
    """
    Read-only representation for GET /api/v1/lsas/search/.

    IMPORTANT: this serializer only touches fields/relations that the view
    has already pre-fetched with select_related/prefetch_related, so
    serializing a page of results does not trigger the N+1 query problem.
    """

    skills = SkillSerializer(many=True, read_only=True)

    class Meta:
        model = LSAProfile
        fields = ["id", "full_name", "bio", "hourly_rate", "skills", "is_active"]


class BookingCreateSerializer(serializers.ModelSerializer):
    """Input validation for POST /api/v1/bookings/."""

    class Meta:
        model = BookingRequest
        fields = ["id", "parent", "lsa", "start_time", "end_time", "notes", "status"]
        read_only_fields = ["id", "status"]

    def validate(self, attrs):
        start_time = attrs.get("start_time")
        end_time = attrs.get("end_time")
        if start_time and end_time and end_time <= start_time:
            raise serializers.ValidationError(
                {"end_time": "end_time must be after start_time."}
            )

        lsa = attrs.get("lsa")
        if lsa is not None and not lsa.is_active:
            raise serializers.ValidationError(
                {"lsa": "This LSA is not currently accepting bookings."}
            )
        return attrs


class BookingDetailSerializer(serializers.ModelSerializer):
    parent_name = serializers.CharField(source="parent.full_name", read_only=True)
    lsa_name = serializers.CharField(source="lsa.full_name", read_only=True)

    class Meta:
        model = BookingRequest
        fields = [
            "id",
            "parent",
            "parent_name",
            "lsa",
            "lsa_name",
            "start_time",
            "end_time",
            "status",
            "notes",
            "created_at",
        ]


class PaymentWebhookSerializer(serializers.Serializer):
    """
    Validates the inbound payload from the mock payment gateway webhook.
    Kept as a plain Serializer (not ModelSerializer) since the wire format
    of a webhook is defined by the *external* provider, not our schema.
    """

    transaction_id = serializers.CharField(max_length=100)
    status = serializers.ChoiceField(choices=["SUCCESS", "FAILED"])
    signature = serializers.CharField(max_length=200)
