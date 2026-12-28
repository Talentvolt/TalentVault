import uuid
from django.db import models
from django.conf import settings
from django.core.validators import FileExtensionValidator

class UUIDModel(models.Model):
    """
    Abstract base class that provides UUID primary key.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True

class TimeStampedModel(models.Model):
    """
    Abstract base class that provides self-updating
    'created_at' and 'updated_at' fields.
    """
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

class AuditModel(TimeStampedModel):
    """
    Abstract base class that provides 'created_by' and 'updated_by' fields.
    """
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_created",
        related_query_name="%(app_label)s_%(class)s_created_by"
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(app_label)s_%(class)s_updated",
        related_query_name="%(app_label)s_%(class)s_updated_by"
    )

    class Meta:
        abstract = True

class BaseAppModel(UUIDModel, AuditModel):
    """
    Combined base model with UUID, Timestamps, and Audit fields.
    """
    class Meta:
        abstract = True

class Location(TimeStampedModel):
    name = models.CharField(max_length=255, db_index=True)
    state = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    location_type = models.CharField(max_length=50, choices=[
        ('STATE', 'State'),
        ('DISTRICT', 'District'),
        ('CITY', 'City'),
        ('OTHER', 'Other')
    ], default='CITY')
    country = models.CharField(max_length=100, default='India')

    class Meta:
        ordering = ['name']
        unique_together = ('name', 'state', 'country')

    def __str__(self):
        if self.state:
            return f"{self.name}, {self.state}"
        return self.name


class LandingIntake(BaseAppModel):
    """
    Anonymous "Define Your Next Role" reverse-recruitment intake submission.

    Captured from the public landing page. Every field is intentionally lenient
    (blank allowed) — there are no hard blockers so recruiters/candidates can
    save partial preferences without friction.
    """

    class IntakeStatus(models.TextChoices):
        PENDING = "PENDING", "Pending"
        CONFIRMED = "CONFIRMED", "Confirmed"
        COMPLETED = "COMPLETED", "Completed"
        NO_SHOW = "NO_SHOW", "No-Show"
        CANCELLED = "CANCELLED", "Cancelled"

    class MeetingMode(models.TextChoices):
        PHONE_CALL = "PHONE_CALL", "Phone Call"
        GOOGLE_MEET = "GOOGLE_MEET", "Google Meet"
        VIDEO_CALL = "VIDEO_CALL", "Video Call"

    desired_role = models.CharField(max_length=255, blank=True, default='')
    industry = models.CharField(max_length=150, blank=True, default='')
    preferred_city = models.CharField(max_length=255, blank=True, default='')
    current_ctc = models.CharField(max_length=50, blank=True, default='')
    expected_ctc = models.CharField(max_length=50, blank=True, default='')
    notice_period = models.PositiveIntegerField(null=True, blank=True, help_text="Notice period in days (0/15/30/60)")
    full_name = models.CharField(max_length=255, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    phone = models.CharField(max_length=20, blank=True, default='')
    resume = models.FileField(
        upload_to='landing_intake/resumes/',
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=['pdf', 'doc', 'docx'])],
    )
    slot_date = models.DateField(null=True, blank=True)
    slot_window = models.CharField(max_length=50, blank=True, default='')
    status = models.CharField(max_length=20, choices=IntakeStatus.choices, default=IntakeStatus.PENDING, db_index=True)
    meeting_mode = models.CharField(max_length=30, choices=MeetingMode.choices, blank=True, default='')
    meeting_link = models.URLField(blank=True, default='')
    meeting_datetime = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    assigned_recruiter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_landing_intakes',
    )
    recruiter_notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'landing intake'
        verbose_name_plural = 'landing intakes'

    def __str__(self):
        return self.desired_role or self.industry or f"Intake {self.id}"
