from apps.core.models import LandingIntake


def pending_intake_count(request):
    """Expose the number of pending (unconfirmed) landing intakes for the sidebar badge."""
    count = 0
    user = getattr(request, "user", None)
    if user and user.is_authenticated:
        role = getattr(user, "role", None)
        if role in ("RECRUITER", "COMPANY_ADMIN", "SUPER_ADMIN") or user.is_superuser or user.is_staff:
            count = LandingIntake.objects.filter(status=LandingIntake.IntakeStatus.PENDING).count()
    return {"pending_intake_count": count}
