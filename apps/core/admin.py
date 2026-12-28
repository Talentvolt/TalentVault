from django.contrib import admin

from apps.core.models import LandingIntake


@admin.register(LandingIntake)
class LandingIntakeAdmin(admin.ModelAdmin):
    list_display = (
        "full_name",
        "email",
        "phone",
        "desired_role",
        "industry",
        "preferred_city",
        "current_ctc",
        "expected_ctc",
        "notice_period",
        "slot_date",
        "slot_window",
        "status",
        "meeting_mode",
        "assigned_recruiter",
        "created_at",
    )
    search_fields = ("full_name", "email", "phone", "desired_role", "industry", "preferred_city")
    list_filter = ("status", "meeting_mode", "industry", "notice_period", "slot_window", "created_at")
    readonly_fields = ("created_at", "updated_at")
