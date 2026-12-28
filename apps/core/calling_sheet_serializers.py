"""
DRF serializers for the Calling Sheet API (Add Entry / inline update).

Validation here is intentionally strict and returns field-level errors so the
frontend can render clear messages (400) without ever hitting a 500.
"""
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from apps.applications.models import Application
from apps.candidates.calling_sheet_utils import parse_date_value, sanitize_phone
from apps.candidates.models import validate_candidate_name


def _validate_candidate_name(value):
    value = (value or "").strip()
    if not value:
        return value
    try:
        validate_candidate_name(value)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(exc.messages[0])
    return value


def _validate_contact_number(value):
    value = (value or "").strip()
    if not value:
        return value
    if sanitize_phone(value) is None:
        raise serializers.ValidationError("Enter a valid 10-digit Indian mobile number.")
    return value


def _validate_date_field(value):
    if value in (None, ""):
        return None
    parsed = parse_date_value(str(value))
    if parsed is None:
        raise serializers.ValidationError("Enter a valid date.")
    return value


class BaseCallingSheetSerializer(serializers.Serializer):
    """Shared field definitions and cross-field validation."""

    client_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    role = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    sourcing_ta_id = serializers.UUIDField(required=False, allow_null=True)
    portal = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    location = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    candidate_name = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    candidate_email = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=254)
    contact_number = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=100)
    current_ctc = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    expected_ctc = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    experience = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    notice_period = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=50)
    resume_url = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=2000)
    stage = serializers.ChoiceField(choices=Application.RecruitmentStage.choices, required=False)
    sub_status = serializers.ChoiceField(choices=Application.RecruitmentSubStatus.choices, required=False, allow_blank=True, allow_null=True)
    remarks = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    date = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    joining_date = serializers.CharField(required=False, allow_blank=True, allow_null=True)

    def validate_candidate_name(self, value):
        return _validate_candidate_name(value)

    def validate_contact_number(self, value):
        return _validate_contact_number(value)

    def validate_candidate_email(self, value):
        value = (value or "").strip()
        if not value:
            return value
        from apps.candidates.utils import is_placeholder_email, VALID_EMAIL_RE

        if is_placeholder_email(value) or not VALID_EMAIL_RE.match(value):
            raise serializers.ValidationError("Enter a valid candidate email.")
        return value

    def validate_date(self, value):
        return _validate_date_field(value)

    def validate_joining_date(self, value):
        return _validate_date_field(value)

    def validate(self, attrs):
        stage = attrs.get("stage")
        sub_status = attrs.get("sub_status")
        if stage and sub_status:
            allowed = [str(s) for s in Application.RECRUITMENT_SUB_STATUS_BY_STAGE.get(stage, [])]
            if sub_status not in allowed:
                raise serializers.ValidationError({"sub_status": "Invalid sub-status for the selected stage."})
        return attrs


class CallingSheetEntrySerializer(BaseCallingSheetSerializer):
    """Create a new Calling Sheet entry."""

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if not (attrs.get("client_name") or "").strip():
            raise serializers.ValidationError({"client_name": "Client name is required."})
        if not (attrs.get("role") or "").strip():
            raise serializers.ValidationError({"role": "Role is required."})
        if not (attrs.get("candidate_name") or "").strip() and not (attrs.get("contact_number") or "").strip():
            raise serializers.ValidationError({
                "candidate_name": "Provide a candidate name or contact number.",
                "contact_number": "Provide a candidate name or contact number.",
            })
        return attrs


class CallingSheetUpdateSerializer(BaseCallingSheetSerializer):
    """Inline update of an existing Calling Sheet entry (all fields optional)."""
