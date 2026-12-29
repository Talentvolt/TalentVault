from django.db import models
from django.utils.translation import gettext_lazy as _
from apps.core.models import BaseAppModel
from apps.jobs.models import Job
from apps.candidates.models import CandidateProfile

def format_ctc_lpa(value):
    if value is None or value == "":
        return "N/A"
    try:
        val = float(value)
        if val <= 0:
            return "N/A"
        if val >= 1000:
            val = val / 100000.0
        if val == int(val):
            return f"₹{int(val)} LPA"
        else:
            s = f"{val:.2f}"
            if s.endswith('.00'):
                return f"₹{int(val)} LPA"
            elif s.endswith('0'):
                return f"₹{s[:-1]} LPA"
            return f"₹{s} LPA"
    except (ValueError, TypeError):
        return str(value)

class Application(BaseAppModel):
    """
    Applicant Tracking System (ATS) - Application model.
    """
    class ApplicationStage(models.TextChoices):
        OPEN = "OPEN", _("Open")
        SYSTEM_SELECTED = "SYSTEM_SELECTED", _("System Selected")
        SYSTEM_REJECTED = "SYSTEM_REJECTED", _("System Rejected")
        SYSTEM_SUBMITTED = "SYSTEM_SUBMITTED", _("System Submitted")
        AUTOMATION_SKIPPED = "AUTOMATION_SKIPPED", _("Automation Skipped")
        SCREENING_FEEDBACK_PENDING = "SCREENING_FEEDBACK_PENDING", _("Screening Feedback Pending")
        SCREENING_SELECT = "SCREENING_SELECT", _("Screening Select")
        SCREENING_REJECT = "SCREENING_REJECT", _("Screening Reject")
        INTERVIEW_SCHEDULE = "INTERVIEW_SCHEDULE", _("Interview Schedule")
        INTERVIEW_IN_PROCESS = "INTERVIEW_IN_PROCESS", _("Interview In Process")
        INTERVIEW_SELECT = "INTERVIEW_SELECT", _("Interview Select")
        INTERVIEW_REJECT = "INTERVIEW_REJECT", _("Interview Reject")
        DOCUMENTATION_STAGE = "DOCUMENTATION_STAGE", _("Documentation Stage")
        NEGOTIATION_STAGE = "NEGOTIATION_STAGE", _("Negotiation Stage")
        OFFER_STAGE = "OFFER_STAGE", _("Offer Stage")
        ACCEPTED = "ACCEPTED", _("Accepted")
        JOINING_CONFIRMATION_REQUESTED = "JOINING_CONFIRMATION_REQUESTED", _("Joining Confirmation Requested")
        JOINING_CONFIRMATION_RECEIVED = "JOINING_CONFIRMATION_RECEIVED", _("Joining Confirmation Received")
        JOINED = "JOINED", _("Joined")
        DROPOUT = "DROPOUT", _("Dropout")
        CLIENT_DUPLICATE = "CLIENT_DUPLICATE", _("Client Duplicate")
        HOLD = "HOLD", _("Hold")
        RESIGNED = "RESIGNED", _("Resigned")
        RELIEVED = "RELIEVED", _("Relieved")

    class RecruitmentStage(models.TextChoices):
        SOURCED = "SOURCED", _("Sourced")
        INTERNAL_SCREENING = "INTERNAL_SCREENING", _("Internal Screening")
        SHARED_WITH_CLIENT = "SHARED_WITH_CLIENT", _("Shared with Client")
        CLIENT_SCREENING = "CLIENT_SCREENING", _("Client Screening")
        INTERVIEW_PROCESS = "INTERVIEW_PROCESS", _("Interview Process")
        FINAL_DECISION = "FINAL_DECISION", _("Final Decision")
        OFFER_JOINING = "OFFER_JOINING", _("Offer & Joining")
        JOINING_STATUS = "JOINING_STATUS", _("Joining Status")
        POST_JOINING = "POST_JOINING", _("Post Joining")

    class RecruitmentSubStatus(models.TextChoices):
        # SOURCED
        NEW = "NEW", _("New")
        PROFILE_UPDATED = "PROFILE_UPDATED", _("Profile Updated")
        DUPLICATE = "DUPLICATE", _("Duplicate")
        NOT_INTERESTED = "NOT_INTERESTED", _("Not Interested")
        # INTERNAL_SCREENING
        PENDING_REVIEW = "PENDING_REVIEW", _("Pending Review")
        SUITABLE = "SUITABLE", _("Suitable")
        NOT_SUITABLE = "NOT_SUITABLE", _("Not Suitable")
        INTERNAL_ON_HOLD = "INTERNAL_ON_HOLD", _("On Hold")
        # SHARED_WITH_CLIENT
        PROFILE_SHARED = "PROFILE_SHARED", _("Profile Shared")
        AWAITING_FEEDBACK = "AWAITING_FEEDBACK", _("Awaiting Feedback")
        # CLIENT_SCREENING
        SHORTLISTED = "SHORTLISTED", _("Shortlisted")
        CLIENT_REJECTED = "CLIENT_REJECTED", _("Rejected")
        CLIENT_ON_HOLD = "CLIENT_ON_HOLD", _("On Hold")
        CLIENT_FEEDBACK_PENDING = "CLIENT_FEEDBACK_PENDING", _("Feedback Pending")
        # INTERVIEW_PROCESS
        INTERVIEW_SCHEDULED = "INTERVIEW_SCHEDULED", _("Interview Scheduled")
        RESCHEDULED = "RESCHEDULED", _("Rescheduled")
        INTERVIEW_COMPLETED = "INTERVIEW_COMPLETED", _("Interview Completed")
        INTERVIEW_FEEDBACK_PENDING = "INTERVIEW_FEEDBACK_PENDING", _("Feedback Pending")
        INTERVIEW_SELECTED = "INTERVIEW_SELECTED", _("Selected")
        INTERVIEW_REJECTED = "INTERVIEW_REJECTED", _("Rejected")
        CANDIDATE_NO_SHOW = "CANDIDATE_NO_SHOW", _("Candidate No Show")
        INTERVIEW_CANCELLED = "INTERVIEW_CANCELLED", _("Interview Cancelled")
        # FINAL_DECISION
        FINAL_SELECTED = "FINAL_SELECTED", _("Selected")
        FINAL_REJECTED = "FINAL_REJECTED", _("Rejected")
        FINAL_ON_HOLD = "FINAL_ON_HOLD", _("On Hold")
        OFFER_PENDING = "OFFER_PENDING", _("Offer Pending")
        # OFFER_JOINING
        OFFER_RELEASED = "OFFER_RELEASED", _("Offer Released")
        OFFER_ACCEPTED = "OFFER_ACCEPTED", _("Offer Accepted")
        OFFER_DECLINED = "OFFER_DECLINED", _("Offer Declined")
        JOINING_DATE_CONFIRMED = "JOINING_DATE_CONFIRMED", _("Joining Date Confirmed")
        JOINING_DATE_PENDING = "JOINING_DATE_PENDING", _("Joining Date Pending")
        # JOINING_STATUS
        JOINED = "JOINED", _("Joined")
        BACKED_OUT = "BACKED_OUT", _("Backed Out")
        NO_SHOW = "NO_SHOW", _("No Show")
        JOINING_DEFERRED = "JOINING_DEFERRED", _("Joining Deferred")
        # POST_JOINING
        REPLACEMENT_PERIOD_ACTIVE = "REPLACEMENT_PERIOD_ACTIVE", _("Replacement Period Active")
        SUCCESSFULLY_CLOSED = "SUCCESSFULLY_CLOSED", _("Successfully Closed")
        REPLACEMENT_REQUIRED = "REPLACEMENT_REQUIRED", _("Replacement Required")

        # Calling Sheet "Working Sheet" call-disposition statuses (flat list).
        INTERESTED = "INTERESTED", _("Interested")
        NOT_ANSWERING = "NOT_ANSWERING", _("Not Answering")
        ASKED_TO_CALL_BACK = "ASKED_TO_CALL_BACK", _("Asked to call back")
        SWITCHED_OFF = "SWITCHED_OFF", _("Switched Off")
        NUMBER_OUT_OF_SERVICE = "NUMBER_OUT_OF_SERVICE", _("Number out of Service")
        NOT_REACHABLE = "NOT_REACHABLE", _("Not Reachable")
        INCOMING_NOT_AVAILABLE = "INCOMING_NOT_AVAILABLE", _("Incoming not available")
        REJECT = "REJECT", _("Reject")
        BUSY_ON_ANOTHER_CALL = "BUSY_ON_ANOTHER_CALL", _("Busy on another call")
        ATTEMPT_1 = "ATTEMPT_1", _("Attempt 1")
        ATTEMPT_2 = "ATTEMPT_2", _("Attempt 2")
        ATTEMPT_3 = "ATTEMPT_3", _("Attempt 3")
        WRONG_NUMBER = "WRONG_NUMBER", _("Wrong Number")
        CALL_DISCONNECTED = "CALL_DISCONNECTED", _("Call disconnected")
        HIGH_CTC_EXPECTATION = "HIGH_CTC_EXPECTATION", _("High CTC Expectation")
        HOLD = "HOLD", _("Hold")
        LOCATION_ISSUE = "LOCATION_ISSUE", _("Location issue")
        ALREADY_CONNECTED = "ALREADY_CONNECTED", _("already connected")

    # Sub-statuses allowed per standardized recruitment stage.
    RECRUITMENT_SUB_STATUS_BY_STAGE = {
        RecruitmentStage.SOURCED: [
            RecruitmentSubStatus.NEW, RecruitmentSubStatus.PROFILE_UPDATED,
            RecruitmentSubStatus.DUPLICATE, RecruitmentSubStatus.NOT_INTERESTED,
        ],
        RecruitmentStage.INTERNAL_SCREENING: [
            RecruitmentSubStatus.PENDING_REVIEW, RecruitmentSubStatus.SUITABLE,
            RecruitmentSubStatus.NOT_SUITABLE, RecruitmentSubStatus.INTERNAL_ON_HOLD,
        ],
        RecruitmentStage.SHARED_WITH_CLIENT: [
            RecruitmentSubStatus.PROFILE_SHARED, RecruitmentSubStatus.AWAITING_FEEDBACK,
        ],
        RecruitmentStage.CLIENT_SCREENING: [
            RecruitmentSubStatus.SHORTLISTED, RecruitmentSubStatus.CLIENT_REJECTED,
            RecruitmentSubStatus.CLIENT_ON_HOLD, RecruitmentSubStatus.CLIENT_FEEDBACK_PENDING,
        ],
        RecruitmentStage.INTERVIEW_PROCESS: [
            RecruitmentSubStatus.INTERVIEW_SCHEDULED, RecruitmentSubStatus.RESCHEDULED,
            RecruitmentSubStatus.INTERVIEW_COMPLETED, RecruitmentSubStatus.INTERVIEW_FEEDBACK_PENDING,
            RecruitmentSubStatus.INTERVIEW_SELECTED, RecruitmentSubStatus.INTERVIEW_REJECTED,
            RecruitmentSubStatus.CANDIDATE_NO_SHOW, RecruitmentSubStatus.INTERVIEW_CANCELLED,
        ],
        RecruitmentStage.FINAL_DECISION: [
            RecruitmentSubStatus.FINAL_SELECTED, RecruitmentSubStatus.FINAL_REJECTED,
            RecruitmentSubStatus.FINAL_ON_HOLD, RecruitmentSubStatus.OFFER_PENDING,
        ],
        RecruitmentStage.OFFER_JOINING: [
            RecruitmentSubStatus.OFFER_RELEASED, RecruitmentSubStatus.OFFER_ACCEPTED,
            RecruitmentSubStatus.OFFER_DECLINED, RecruitmentSubStatus.JOINING_DATE_CONFIRMED,
            RecruitmentSubStatus.JOINING_DATE_PENDING,
        ],
        RecruitmentStage.JOINING_STATUS: [
            RecruitmentSubStatus.JOINED, RecruitmentSubStatus.BACKED_OUT,
            RecruitmentSubStatus.NO_SHOW, RecruitmentSubStatus.JOINING_DEFERRED,
        ],
        RecruitmentStage.POST_JOINING: [
            RecruitmentSubStatus.REPLACEMENT_PERIOD_ACTIVE, RecruitmentSubStatus.SUCCESSFULLY_CLOSED,
            RecruitmentSubStatus.REPLACEMENT_REQUIRED,
        ],
    }

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name='applications')
    candidate = models.ForeignKey(CandidateProfile, on_delete=models.CASCADE, related_name='job_applications')
    recruiter = models.ForeignKey(
        'accounts.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='recruiter_applications'
    )
    stage = models.CharField(
        max_length=40, 
        choices=ApplicationStage.choices, 
        default=ApplicationStage.OPEN,
        db_index=True
    )
    match_score = models.DecimalField(
        max_digits=5, 
        decimal_places=2, 
        default=0.0,
        help_text="Calculated match score percentage"
    )
    cover_letter = models.TextField(blank=True, null=True)
    rejection_reason = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)
    in_pipeline = models.BooleanField(default=False, db_index=True)

    # Standardized 9-stage candidate recruitment journey (Phase 1).
    recruitment_stage = models.CharField(
        max_length=40,
        choices=RecruitmentStage.choices,
        default=RecruitmentStage.SOURCED,
        db_index=True,
        blank=True,
    )
    sub_status = models.CharField(
        max_length=40,
        choices=RecruitmentSubStatus.choices,
        default=RecruitmentSubStatus.NEW,
        db_index=True,
        blank=True,
    )

    # Optional tracking fields for the recruitment journey.
    reason = models.TextField(blank=True, default='', help_text="Rejection / On Hold / Backout reason")
    follow_up_date = models.DateField(null=True, blank=True)
    offered_ctc = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    offer_release_date = models.DateField(null=True, blank=True)
    expected_joining_date = models.DateField(null=True, blank=True)
    actual_joining_date = models.DateField(null=True, blank=True)
    replacement_expiry_date = models.DateField(null=True, blank=True)

    @property
    def candidate_status_display(self):
        if self.stage in [Application.ApplicationStage.OPEN, Application.ApplicationStage.SYSTEM_SUBMITTED]:
            return "Applied"
        elif self.stage in [Application.ApplicationStage.SCREENING_FEEDBACK_PENDING, Application.ApplicationStage.SYSTEM_SELECTED, Application.ApplicationStage.AUTOMATION_SKIPPED]:
            return "Under Review"
        elif self.stage in [Application.ApplicationStage.SCREENING_SELECT]:
            return "Shortlisted"
        elif self.stage in [Application.ApplicationStage.INTERVIEW_SCHEDULE, Application.ApplicationStage.INTERVIEW_IN_PROCESS]:
            return "Interview Scheduled"
        elif self.stage in [Application.ApplicationStage.INTERVIEW_SELECT, Application.ApplicationStage.ACCEPTED, Application.ApplicationStage.JOINED, Application.ApplicationStage.OFFER_STAGE, Application.ApplicationStage.DOCUMENTATION_STAGE, Application.ApplicationStage.NEGOTIATION_STAGE]:
            return "Selected"
        elif self.stage in [Application.ApplicationStage.SCREENING_REJECT, Application.ApplicationStage.INTERVIEW_REJECT, Application.ApplicationStage.SYSTEM_REJECTED, Application.ApplicationStage.DROPOUT]:
            return "Rejected"
        return "Under Review"

    @property
    def formatted_current_ctc(self):
        val = self.current_ctc if self.current_ctc is not None else (self.candidate.current_salary if self.candidate else None)
        return format_ctc_lpa(val)

    @property
    def formatted_expected_ctc(self):
        val = self.expected_ctc if self.expected_ctc is not None else (self.candidate.expected_salary if self.candidate else None)
        return format_ctc_lpa(val)

    @property
    def skills_list(self):
        if self.key_skills:
            if isinstance(self.key_skills, list):
                return self.key_skills
            elif isinstance(self.key_skills, str):
                return [s.strip() for s in self.key_skills.split(',') if s.strip()]
        if self.candidate and self.candidate.skills.exists():
            return [s.skill_name for s in self.candidate.skills.all()]
        return []

    # Application Snapshot Fields
    current_company = models.CharField(max_length=255, blank=True, null=True)
    current_designation = models.CharField(max_length=255, blank=True, null=True)
    total_experience = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    relevant_experience = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    current_ctc = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    expected_ctc = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    notice_period = models.PositiveIntegerField(null=True, blank=True, help_text="Notice period in days")
    is_immediate_joiner = models.BooleanField(default=False)
    preferred_location = models.CharField(max_length=255, blank=True, null=True)
    current_location = models.CharField(max_length=255, blank=True, null=True)
    current_location_city = models.CharField(max_length=100, blank=True, null=True)
    current_location_state = models.CharField(max_length=100, blank=True, null=True)
    current_location_tier = models.CharField(max_length=20, blank=True, null=True)
    preferred_locations = models.JSONField(default=list, blank=True, null=True)
    preferred_locations_info = models.JSONField(default=list, blank=True, null=True)
    key_skills = models.JSONField(default=list, blank=True, null=True)
    screening_answers = models.JSONField(default=list, blank=True)
    preferred_work_mode = models.CharField(max_length=50, blank=True, null=True)
    mobile_number = models.CharField(max_length=20, blank=True, null=True)
    date_of_birth = models.DateField(null=True, blank=True)
    note_to_recruiter = models.TextField(max_length=500, blank=True, null=True)
    linkedin_url = models.URLField(max_length=500, blank=True, null=True)
    portfolio_url = models.URLField(max_length=500, blank=True, null=True)
    resume = models.FileField(upload_to='application_resumes/', null=True, blank=True)
    @property
    def resume_download_url(self):
        """
        Returns the secure authorized resume download URL.
        """
        if self.candidate and self.candidate.has_resume:
            return self.candidate.resume_file_url
        if self.resume and self.resume.name:
            from utils.s3 import get_presigned_url
            return get_presigned_url(self.resume, expires_in=900, as_attachment=True)
        return "#"

    class Meta:
        unique_together = ('job', 'candidate')
        verbose_name = _('application')
        verbose_name_plural = _('applications')
        ordering = ['-match_score', '-created_at']
        indexes = [
            models.Index(fields=['job', 'recruitment_stage']),
            models.Index(fields=['recruiter', 'created_at']),
        ]

    def __str__(self):
        return f"{self.candidate.user.email} -> {self.job.title}"

    @property
    def badge_class(self):
        stage_val = self.stage
        if stage_val == 'OPEN':
            return 'bg-primary text-white' # blue
        elif stage_val in ['SCREENING_SELECT', 'INTERVIEW_SELECT']:
            return 'bg-success text-white' # green
        elif stage_val in ['SCREENING_REJECT', 'INTERVIEW_REJECT', 'SYSTEM_REJECTED']:
            return 'bg-danger text-white' # red
        elif stage_val == 'INTERVIEW_SCHEDULE':
            return 'bg-warning text-dark' # yellow
        elif stage_val == 'OFFER_STAGE':
            return 'bg-purple text-white' # purple
        elif stage_val == 'ACCEPTED':
            return 'bg-teal text-white' # teal
        elif stage_val == 'JOINED':
            return 'bg-dark-green text-white' # dark green
        elif stage_val == 'DROPOUT':
            return 'bg-secondary text-white' # gray
        elif stage_val in ['SYSTEM_SELECTED', 'SYSTEM_SUBMITTED', 'INTERVIEW_IN_PROCESS', 'DOCUMENTATION_STAGE', 'NEGOTIATION_STAGE', 'JOINING_CONFIRMATION_REQUESTED', 'JOINING_CONFIRMATION_RECEIVED']:
            return 'bg-info text-dark'
        else:
            return 'bg-secondary text-white'

    @property
    def stage_color(self):
        stage_colors = {
            'OPEN': '#3b82f6',
            'SCREENING_SELECT': '#198754',
            'SCREENING_REJECT': '#dc3545',
            'INTERVIEW_SCHEDULE': '#ffc107',
            'INTERVIEW_SELECT': '#198754',
            'INTERVIEW_REJECT': '#dc3545',
            'OFFER_STAGE': '#6f42c1',
            'ACCEPTED': '#20c997',
            'JOINED': '#0f5132',
            'DROPOUT': '#6c757d',
        }
        return stage_colors.get(self.stage, '#cbd5e1')

    @property
    def normalized_linkedin_url(self):
        from utils.url_helpers import normalize_external_url
        return normalize_external_url(self.linkedin_url)

    @property
    def normalized_portfolio_url(self):
        from utils.url_helpers import normalize_external_url
        return normalize_external_url(self.portfolio_url)

    def save(self, *args, **kwargs):
        from utils.url_helpers import normalize_external_url
        if self.screening_answers is None:
            self.screening_answers = []
        if self.linkedin_url:
            self.linkedin_url = normalize_external_url(self.linkedin_url)
        if self.portfolio_url:
            self.portfolio_url = normalize_external_url(self.portfolio_url)
        super().save(*args, **kwargs)

    @property
    def ats_analysis(self):
        from services.candidate_matching_service import CandidateMatchingService
        return CandidateMatchingService.calculate_job_ats_score(self.candidate, self.job)

    def is_follow_up_due(self, now=None):
        """
        True when the application is stuck in SHARED_WITH_CLIENT (Awaiting
        Feedback) for more than 3 days, used for the follow-up flag.
        """
        from datetime import timedelta
        from django.utils import timezone as tz

        if self.recruitment_stage != Application.RecruitmentStage.SHARED_WITH_CLIENT:
            return False
        if self.sub_status != Application.RecruitmentSubStatus.AWAITING_FEEDBACK:
            return False

        if now is None:
            now = tz.now()

        anchor = None
        for entry in self.status_history.all():
            if entry.new_stage == Application.RecruitmentStage.SHARED_WITH_CLIENT:
                anchor = entry.created_at
                break
        if anchor is None:
            anchor = self.updated_at
        if anchor is None:
            return False

        return (now - anchor) > timedelta(days=3)


# Ordered "Working Sheet" call-disposition sub-statuses shown in the Calling
# Sheet SUB-STATUS dropdown (independent of recruitment stage). Legacy values
# (New / Profile Updated / Duplicate) are appended so older rows stay valid.
CALLING_SHEET_SUB_STATUS_ORDER = [
    Application.RecruitmentSubStatus.INTERESTED,
    Application.RecruitmentSubStatus.NOT_INTERESTED,
    Application.RecruitmentSubStatus.NOT_ANSWERING,
    Application.RecruitmentSubStatus.ASKED_TO_CALL_BACK,
    Application.RecruitmentSubStatus.SWITCHED_OFF,
    Application.RecruitmentSubStatus.NUMBER_OUT_OF_SERVICE,
    Application.RecruitmentSubStatus.NOT_REACHABLE,
    Application.RecruitmentSubStatus.INCOMING_NOT_AVAILABLE,
    Application.RecruitmentSubStatus.REJECT,
    Application.RecruitmentSubStatus.BUSY_ON_ANOTHER_CALL,
    Application.RecruitmentSubStatus.ATTEMPT_1,
    Application.RecruitmentSubStatus.ATTEMPT_2,
    Application.RecruitmentSubStatus.ATTEMPT_3,
    Application.RecruitmentSubStatus.WRONG_NUMBER,
    Application.RecruitmentSubStatus.CALL_DISCONNECTED,
    Application.RecruitmentSubStatus.HIGH_CTC_EXPECTATION,
    Application.RecruitmentSubStatus.HOLD,
    Application.RecruitmentSubStatus.LOCATION_ISSUE,
    Application.RecruitmentSubStatus.ALREADY_CONNECTED,
]

CALLING_SHEET_LEGACY_SUB_STATUS_ORDER = [
    Application.RecruitmentSubStatus.NEW,
    Application.RecruitmentSubStatus.PROFILE_UPDATED,
    Application.RecruitmentSubStatus.DUPLICATE,
]

# Subtle Excel-like badge colors (background, foreground) for known statuses.
CALLING_SHEET_SUB_STATUS_COLORS = {
    "INTERESTED": {"bg": "#e6f4ea", "fg": "#1e7e34"},
    "NOT_INTERESTED": {"bg": "#fdecea", "fg": "#c0392b"},
    "NOT_ANSWERING": {"bg": "#f1f3f5", "fg": "#495057"},
    "ASKED_TO_CALL_BACK": {"bg": "#fff4e5", "fg": "#b26a00"},
    "SWITCHED_OFF": {"bg": "#fdecea", "fg": "#c0392b"},
    "NUMBER_OUT_OF_SERVICE": {"bg": "#fdecea", "fg": "#c0392b"},
    "NOT_REACHABLE": {"bg": "#fdecea", "fg": "#c0392b"},
    "INCOMING_NOT_AVAILABLE": {"bg": "#f1f3f5", "fg": "#495057"},
    "REJECT": {"bg": "#fdecea", "fg": "#c0392b"},
    "BUSY_ON_ANOTHER_CALL": {"bg": "#fff4e5", "fg": "#b26a00"},
    "ATTEMPT_1": {"bg": "#e8f0fe", "fg": "#1a56db"},
    "ATTEMPT_2": {"bg": "#e8f0fe", "fg": "#1a56db"},
    "ATTEMPT_3": {"bg": "#e8f0fe", "fg": "#1a56db"},
    "WRONG_NUMBER": {"bg": "#fdecea", "fg": "#c0392b"},
    "CALL_DISCONNECTED": {"bg": "#fdecea", "fg": "#c0392b"},
    "HIGH_CTC_EXPECTATION": {"bg": "#f3e8fd", "fg": "#7b2cbf"},
    "HOLD": {"bg": "#fff8e1", "fg": "#8a6d00"},
    "LOCATION_ISSUE": {"bg": "#ffede0", "fg": "#c25e00"},
    "ALREADY_CONNECTED": {"bg": "#e0f5f4", "fg": "#0f766e"},
    "NEW": {"bg": "#eef2ff", "fg": "#4338ca"},
    "PROFILE_UPDATED": {"bg": "#eef2ff", "fg": "#4338ca"},
    "DUPLICATE": {"bg": "#f1f3f5", "fg": "#495057"},
}


class ApplicationHistory(BaseAppModel):
    """
    Tracks stage transitions and notes for an application.
    """
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name='history')
    from_stage = models.CharField(max_length=40, choices=Application.ApplicationStage.choices)
    to_stage = models.CharField(max_length=40, choices=Application.ApplicationStage.choices)
    notes = models.TextField(blank=True)

    class Meta:
        verbose_name = _('application history')
        verbose_name_plural = _('application histories')
        ordering = ['-created_at']


# Backward-compatible mapping from the legacy ``stage`` field values to the new
# standardized (recruitment_stage, sub_status) journey. Used to keep existing
# rows meaningful without breaking any existing ``stage``-based logic.
LEGACY_STAGE_TO_RECRUITMENT_MAP = {
    Application.ApplicationStage.OPEN: (Application.RecruitmentStage.SOURCED, Application.RecruitmentSubStatus.NEW),
    Application.ApplicationStage.SYSTEM_SUBMITTED: (Application.RecruitmentStage.SOURCED, Application.RecruitmentSubStatus.NEW),
    Application.ApplicationStage.CLIENT_DUPLICATE: (Application.RecruitmentStage.SOURCED, Application.RecruitmentSubStatus.DUPLICATE),
    Application.ApplicationStage.SYSTEM_SELECTED: (Application.RecruitmentStage.INTERNAL_SCREENING, Application.RecruitmentSubStatus.SUITABLE),
    Application.ApplicationStage.AUTOMATION_SKIPPED: (Application.RecruitmentStage.INTERNAL_SCREENING, Application.RecruitmentSubStatus.PENDING_REVIEW),
    Application.ApplicationStage.SYSTEM_REJECTED: (Application.RecruitmentStage.INTERNAL_SCREENING, Application.RecruitmentSubStatus.NOT_SUITABLE),
    Application.ApplicationStage.HOLD: (Application.RecruitmentStage.INTERNAL_SCREENING, Application.RecruitmentSubStatus.INTERNAL_ON_HOLD),
    Application.ApplicationStage.SCREENING_FEEDBACK_PENDING: (Application.RecruitmentStage.SHARED_WITH_CLIENT, Application.RecruitmentSubStatus.AWAITING_FEEDBACK),
    Application.ApplicationStage.SCREENING_SELECT: (Application.RecruitmentStage.CLIENT_SCREENING, Application.RecruitmentSubStatus.SHORTLISTED),
    Application.ApplicationStage.SCREENING_REJECT: (Application.RecruitmentStage.CLIENT_SCREENING, Application.RecruitmentSubStatus.CLIENT_REJECTED),
    Application.ApplicationStage.INTERVIEW_SCHEDULE: (Application.RecruitmentStage.INTERVIEW_PROCESS, Application.RecruitmentSubStatus.INTERVIEW_SCHEDULED),
    Application.ApplicationStage.INTERVIEW_IN_PROCESS: (Application.RecruitmentStage.INTERVIEW_PROCESS, Application.RecruitmentSubStatus.INTERVIEW_COMPLETED),
    Application.ApplicationStage.INTERVIEW_SELECT: (Application.RecruitmentStage.FINAL_DECISION, Application.RecruitmentSubStatus.FINAL_SELECTED),
    Application.ApplicationStage.INTERVIEW_REJECT: (Application.RecruitmentStage.INTERVIEW_PROCESS, Application.RecruitmentSubStatus.INTERVIEW_REJECTED),
    Application.ApplicationStage.DOCUMENTATION_STAGE: (Application.RecruitmentStage.OFFER_JOINING, Application.RecruitmentSubStatus.OFFER_RELEASED),
    Application.ApplicationStage.NEGOTIATION_STAGE: (Application.RecruitmentStage.OFFER_JOINING, Application.RecruitmentSubStatus.OFFER_PENDING),
    Application.ApplicationStage.OFFER_STAGE: (Application.RecruitmentStage.OFFER_JOINING, Application.RecruitmentSubStatus.OFFER_RELEASED),
    Application.ApplicationStage.ACCEPTED: (Application.RecruitmentStage.OFFER_JOINING, Application.RecruitmentSubStatus.OFFER_ACCEPTED),
    Application.ApplicationStage.JOINING_CONFIRMATION_REQUESTED: (Application.RecruitmentStage.JOINING_STATUS, Application.RecruitmentSubStatus.JOINING_DATE_PENDING),
    Application.ApplicationStage.JOINING_CONFIRMATION_RECEIVED: (Application.RecruitmentStage.JOINING_STATUS, Application.RecruitmentSubStatus.JOINING_DATE_CONFIRMED),
    Application.ApplicationStage.JOINED: (Application.RecruitmentStage.JOINING_STATUS, Application.RecruitmentSubStatus.JOINED),
    Application.ApplicationStage.DROPOUT: (Application.RecruitmentStage.JOINING_STATUS, Application.RecruitmentSubStatus.BACKED_OUT),
    Application.ApplicationStage.RESIGNED: (Application.RecruitmentStage.POST_JOINING, Application.RecruitmentSubStatus.REPLACEMENT_REQUIRED),
    Application.ApplicationStage.RELIEVED: (Application.RecruitmentStage.POST_JOINING, Application.RecruitmentSubStatus.SUCCESSFULLY_CLOSED),
}


class ApplicationStatusHistory(BaseAppModel):
    """
    Append-only log of every standardized stage / sub-status change on an
    application. Records are never overwritten.
    """
    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name='status_history')
    previous_stage = models.CharField(max_length=40, choices=Application.RecruitmentStage.choices, blank=True, default='')
    previous_sub_status = models.CharField(max_length=40, choices=Application.RecruitmentSubStatus.choices, blank=True, default='')
    new_stage = models.CharField(max_length=40, choices=Application.RecruitmentStage.choices)
    new_sub_status = models.CharField(max_length=40, choices=Application.RecruitmentSubStatus.choices, blank=True, default='')
    remarks = models.TextField(blank=True, default='')
    follow_up_date = models.DateField(null=True, blank=True)

    class Meta:
        verbose_name = _('application status history')
        verbose_name_plural = _('application status histories')
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.application} -> {self.new_stage}"

    @property
    def actor_name(self):
        """Full name / email fallback for the user who performed this action."""
        actor = self.updated_by or self.created_by
        if actor is None:
            return 'System'
        full = (actor.get_full_name() or '').strip()
        if full:
            return full
        return actor.email or actor.username or 'Unknown'


class InterviewRound(BaseAppModel):
    """
    Dynamic interview round for an application (R1, R2, HR, Final, ...).
    Rounds are stored as rows rather than hardcoded fields.
    """
    class InterviewMode(models.TextChoices):
        IN_PERSON = "IN_PERSON", _("In-person")
        VIDEO = "VIDEO", _("Video")
        PHONE = "PHONE", _("Phone")

    class RoundStatus(models.TextChoices):
        SCHEDULED = "SCHEDULED", _("Scheduled")
        RESCHEDULED = "RESCHEDULED", _("Rescheduled")
        COMPLETED = "COMPLETED", _("Completed")
        FEEDBACK_PENDING = "FEEDBACK_PENDING", _("Feedback Pending")
        SELECTED = "SELECTED", _("Selected")
        REJECTED = "REJECTED", _("Rejected")
        CANDIDATE_NO_SHOW = "CANDIDATE_NO_SHOW", _("Candidate No Show")
        INTERVIEW_CANCELLED = "INTERVIEW_CANCELLED", _("Interview Cancelled")

    class RoundResult(models.TextChoices):
        PENDING = "PENDING", _("Pending")
        SELECTED = "SELECTED", _("Selected")
        REJECTED = "REJECTED", _("Rejected")
        ON_HOLD = "ON_HOLD", _("On Hold")

    application = models.ForeignKey(
        Application, on_delete=models.CASCADE, related_name='interview_rounds'
    )
    round_name = models.CharField(max_length=100, help_text="e.g. R1, R2, R3, HR, Final Round")
    interview_type = models.CharField(max_length=100, blank=True, default='', help_text="e.g. Technical, HR, Managerial")
    interview_date = models.DateField(null=True, blank=True)
    interview_time = models.TimeField(null=True, blank=True)
    mode = models.CharField(max_length=20, choices=InterviewMode.choices, default=InterviewMode.IN_PERSON)
    interviewer_name = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(max_length=30, choices=RoundStatus.choices, default=RoundStatus.SCHEDULED)
    feedback = models.TextField(blank=True, default='')
    result = models.CharField(max_length=20, choices=RoundResult.choices, default=RoundResult.PENDING)

    class Meta:
        verbose_name = _('interview round')
        verbose_name_plural = _('interview rounds')
        ordering = ['created_at']

    def __str__(self):
        return f"{self.round_name} - {self.application}"
