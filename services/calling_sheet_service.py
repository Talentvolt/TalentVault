"""
Service layer for the TalentVault Calling Sheet.

Shared by the Add Entry / inline-update API endpoints and the list endpoint so
that every write path uses the same deduplication and validation rules as the
``import_calling_sheet`` CLI command.
"""
import logging
from decimal import Decimal

from django.db import transaction

from apps.accounts.models import User
from apps.applications.models import (
    Application,
    ApplicationStatusHistory,
    LEGACY_STAGE_TO_RECRUITMENT_MAP,
)
from apps.candidates.calling_sheet_utils import (
    is_blank,
    parse_ctc,
    parse_date_value,
    parse_experience,
    parse_notice_period,
    phone_match_key,
    sanitize_phone,
)
from apps.candidates.models import CandidateProfile
from apps.candidates.utils import make_internal_login_email
from apps.clients.models import Client
from apps.jobs.models import Job
from utils.salary_formatter import format_salary_lpa
from utils.tenant import get_tenant_applications_qs

logger = logging.getLogger(__name__)

# Reverse map so the legacy ``stage`` field stays consistent with the new
# standardized (recruitment_stage, sub_status) journey.
REVERSE_LEGACY_STAGE = {}
for _legacy, _pair in LEGACY_STAGE_TO_RECRUITMENT_MAP.items():
    REVERSE_LEGACY_STAGE.setdefault(tuple(_pair), _legacy)

TA_ROLES = {User.Role.SUPER_ADMIN, User.Role.COMPANY_ADMIN, User.Role.RECRUITER}


class CallingSheetValidationError(Exception):
    """A controlled, user-facing validation error (never a 500)."""

    def __init__(self, message, status=400, field_errors=None, code=None, extra=None):
        self.message = message
        self.status = status
        self.field_errors = field_errors or {}
        self.code = code
        self.extra = extra or {}
        super().__init__(message)


def is_calling_sheet_manager(user):
    """True for roles allowed to bulk-import and override the sourcing TA."""
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return (
        getattr(user, "role", None) in (User.Role.SUPER_ADMIN, User.Role.COMPANY_ADMIN)
        or getattr(user, "is_superuser", False)
        or getattr(user, "is_staff", False)
    )


# ---------------------------------------------------------------- row builder
def _pick_num(*values):
    for value in values:
        if value is None or value == "":
            continue
        try:
            if float(value) == 0:
                continue
        except (TypeError, ValueError):
            continue
        return value
    return None


def _ctc_display(candidate_val, app_val):
    val = _pick_num(candidate_val, app_val)
    if val is None:
        return ""
    return format_salary_lpa(val)


def _experience_display(candidate_val, app_val):
    val = _pick_num(candidate_val, app_val)
    if val is None:
        return ""
    return f"{val} yrs"


def _notice_display(candidate, app):
    val = None
    is_immediate = False
    if candidate is not None and candidate.notice_period is not None:
        val = candidate.notice_period
        is_immediate = candidate.is_immediate_joiner
    elif app.notice_period is not None:
        val = app.notice_period
        is_immediate = app.is_immediate_joiner
    if val is None:
        return ""
    try:
        n = int(val)
    except (TypeError, ValueError):
        return ""
    if n == 0 or is_immediate:
        return "Immediate"
    return f"{n} Days"


def _interview_status_display(stage, sub_status, sub_labels):
    if stage in (
        Application.RecruitmentStage.INTERVIEW_PROCESS,
        Application.RecruitmentStage.FINAL_DECISION,
    ):
        return sub_labels.get(sub_status, sub_status)
    return ""


def _sub_status_options(stage):
    subs = Application.RECRUITMENT_SUB_STATUS_BY_STAGE.get(stage, [])
    return [{"value": str(s), "label": str(Application.RecruitmentSubStatus(s).label)} for s in subs]


def build_row(application):
    """Serialize an Application into the Calling Sheet row shape."""
    stage_labels = {v: str(l) for v, l in Application.RecruitmentStage.choices}
    sub_labels = {v: str(l) for v, l in Application.RecruitmentSubStatus.choices}

    candidate = application.candidate
    user_obj = candidate.user if candidate else None
    job = application.job
    client = job.client if job else None

    candidate_name = ""
    if candidate is not None:
        candidate_name = (candidate.full_name or "") or (user_obj.email if user_obj else "")

    sourcing_ta = ""
    sourcing_ta_id = ""
    if application.recruiter:
        sourcing_ta = (application.recruiter.get_full_name() or "").strip() or application.recruiter.email
        sourcing_ta_id = str(application.recruiter_id)

    screening_ta = ""
    for hist in application.status_history.all():
        actor = hist.updated_by or hist.created_by
        if actor is not None:
            screening_ta = (actor.get_full_name() or "").strip() or actor.email
            break

    stage = application.recruitment_stage or Application.RecruitmentStage.SOURCED
    sub_status = application.sub_status or ""

    def _actor_name(user):
        if not user:
            return ""
        full = (user.get_full_name() or "").strip()
        return full or user.email or ""

    return {
        "id": str(application.id),
        "date": application.created_at.strftime("%Y-%m-%d") if application.created_at else "",
        "client_name": (client.company_name if client else (job.display_company if job else "")) or "",
        "client_id": str(client.id) if client else "",
        "role": job.title if job else "",
        "job_id": str(job.id) if job else "",
        "sourcing_ta": sourcing_ta,
        "sourcing_ta_id": sourcing_ta_id,
        "portal": (candidate.source if candidate else "") or "",
        "location": (candidate.location if candidate else "") or "",
        "candidate_id": str(candidate.id) if candidate else "",
        "candidate_name": candidate_name,
        "phone": (application.mobile_number or (user_obj.phone_number if user_obj else "")) or "",
        "current_ctc": _ctc_display(candidate.current_salary if candidate else None, application.current_ctc),
        "expected_ctc": _ctc_display(candidate.expected_salary if candidate else None, application.expected_ctc),
        "experience": _experience_display(candidate.total_experience if candidate else None, application.total_experience),
        "notice_period": _notice_display(candidate, application),
        "resume_url": (candidate.source_resume_url if candidate else "") or "",
        "screening_ta": screening_ta,
        "stage": stage,
        "sub_status": sub_status,
        "stage_label": stage_labels.get(stage, stage),
        "sub_status_label": sub_labels.get(sub_status, sub_status),
        "sub_status_options": _sub_status_options(stage),
        "reason": application.reason or "",
        "interview_status": _interview_status_display(stage, sub_status, sub_labels),
        "joining_date": application.expected_joining_date.strftime("%Y-%m-%d") if application.expected_joining_date else "",
        "created_by_name": _actor_name(application.created_by),
        "updated_by_name": _actor_name(application.updated_by),
        "updated_at": application.updated_at.isoformat() if application.updated_at else "",
    }


# ------------------------------------------------------------- create / update
def _resolve_client(client_name, user):
    client = Client.objects.filter(company_name__iexact=client_name).first()
    if client:
        return client
    return Client.objects.create(
        company_name=client_name,
        spoc_name="",
        status=Client.Status.ACTIVE,
        created_by=user,
        updated_by=user,
    )


def _resolve_job(client, role, location, user):
    job = Job.objects.filter(client=client, title__iexact=role).first()
    if job:
        return job
    return Job.objects.create(
        client=client,
        title=role,
        description=role,
        location=(location or "Not Specified")[:100],
        created_by=user,
        updated_by=user,
    )


def _resolve_sourcing_ta(user, sourcing_ta_id):
    """Return the effective sourcing TA. Plain recruiters are always self."""
    if not is_calling_sheet_manager(user):
        return user
    if not sourcing_ta_id:
        return user
    ta = User.objects.filter(id=sourcing_ta_id).first()
    if not ta or getattr(ta, "role", None) not in TA_ROLES:
        raise CallingSheetValidationError(
            "The selected sourcing TA is not a valid recruiter.",
            field_errors={"sourcing_ta_id": ["Not a valid recruiter/admin user."]},
        )
    return ta


def _find_existing_user_by_phone(phone):
    if not phone:
        return None
    user = User.objects.filter(phone_number=phone).first()
    if user:
        return user
    return User.objects.filter(phone_number__endswith=phone).first()


def _candidate_defaults(candidate_name, location, portal, resume_url, current_ctc, expected_ctc, experience, notice, user):
    defaults = {
        "full_name": candidate_name[:255] if candidate_name else "",
        "location": (location or "Not Specified")[:100],
        "source": (portal or "calling_sheet")[:50],
        "source_resume_url": resume_url[:2000] or None,
        "candidate_status": "ACTIVE",
        "uploaded_by": user,
        "created_by": user,
        "total_experience": experience or Decimal("0.0"),
        "current_salary": current_ctc,
        "expected_salary": expected_ctc,
    }
    if notice is not None:
        defaults["notice_period"] = notice
        defaults["is_immediate_joiner"] = notice == 0
    return defaults


def _fill_candidate_blanks(profile, candidate_name, location, portal, current_ctc, expected_ctc, experience, user):
    changes = []

    if candidate_name and is_blank(profile.full_name):
        profile.full_name = candidate_name[:255]
        changes.append("full_name")
    if location and is_blank(profile.location):
        profile.location = location[:100]
        changes.append("location")
    if portal and is_blank(profile.source):
        profile.source = portal[:50]
        changes.append("source")
    if experience is not None and is_blank(profile.total_experience):
        profile.total_experience = experience
        changes.append("total_experience")
    if current_ctc is not None and is_blank(profile.current_salary):
        profile.current_salary = current_ctc
        changes.append("current_salary")
    if expected_ctc is not None and is_blank(profile.expected_salary):
        profile.expected_salary = expected_ctc
        changes.append("expected_salary")

    if changes:
        profile.updated_by = user
        profile.save(update_fields=changes + ["updated_by"])


def _sync_candidate_email(candidate_user, candidate_email):
    """Fill a placeholder candidate email with a real one parsed from a resume.

    Never overwrites an existing real email and never creates a duplicate.
    """
    if not candidate_user or not candidate_email:
        return
    from apps.candidates.utils import VALID_EMAIL_RE, is_placeholder_email

    email = (candidate_email or "").strip().lower()
    if not email or not VALID_EMAIL_RE.match(email) or is_placeholder_email(email):
        return

    current = (getattr(candidate_user, "email", "") or "").strip().lower()
    if current == email:
        return
    if current and not is_placeholder_email(current):
        return

    from apps.accounts.models import User

    if User.objects.filter(email__iexact=email).exclude(pk=candidate_user.pk).exists():
        return
    try:
        candidate_user.email = email
        candidate_user.save(update_fields=["email"])
    except Exception as exc:
        logger.warning("Failed to sync candidate email %s: %s", email, exc)


def _get_or_create_candidate(phone, candidate_name, location, portal, resume_url, user, candidate_email="", current_ctc=None, expected_ctc=None, experience=None, notice=None):
    existing_user = _find_existing_user_by_phone(phone)
    if existing_user:
        profile = CandidateProfile.objects.filter(user=existing_user).first()
        if profile is None:
            profile = CandidateProfile.objects.create(
                user=existing_user,
                **_candidate_defaults(candidate_name, location, portal, resume_url, current_ctc, expected_ctc, experience, notice, user),
            )
        else:
            _fill_candidate_blanks(profile, candidate_name, location, portal, current_ctc, expected_ctc, experience, user)
        _sync_candidate_email(existing_user, candidate_email)
        return profile, False

    seed = phone or candidate_name or "calling_sheet"
    login_email = make_internal_login_email(seed)
    candidate_user, _ = User.objects.get_or_create(
        email=login_email,
        defaults={"role": User.Role.CANDIDATE, "phone_number": phone},
    )
    if phone and not candidate_user.phone_number:
        candidate_user.phone_number = phone
        candidate_user.save(update_fields=["phone_number"])
    _sync_candidate_email(candidate_user, candidate_email)

    profile, created = CandidateProfile.objects.get_or_create(
        user=candidate_user,
        defaults=_candidate_defaults(candidate_name, location, portal, resume_url, current_ctc, expected_ctc, experience, notice, user),
    )
    if not created:
        _fill_candidate_blanks(profile, candidate_name, location, portal, current_ctc, expected_ctc, experience, user)
    return profile, created


def create_entry(data, user, resume=None):
    """Create a Client/Job/Candidate/Application from a validated entry.

    ``resume`` is optionally an uploaded resume (``UploadedFile``) or a staged
    resume reference (``{"path", "filename"}``) that is attached to the
    application after it is created.

    Raises ``CallingSheetValidationError`` (400/409) on validation or duplicate
    application, so the view never returns an unhandled 500.
    """
    client_name = (data.get("client_name") or "").strip()
    role = (data.get("role") or "").strip()
    candidate_name = (data.get("candidate_name") or "").strip()
    candidate_email = (data.get("candidate_email") or "").strip()
    location = (data.get("location") or "").strip()
    portal = (data.get("portal") or "").strip()
    resume_url = (data.get("resume_url") or "").strip()
    contact_number = (data.get("contact_number") or "").strip()

    if not client_name:
        raise CallingSheetValidationError("Client name is required.", field_errors={"client_name": ["This field is required."]})
    if not role:
        raise CallingSheetValidationError("Role is required.", field_errors={"role": ["This field is required."]})
    if not candidate_name and not contact_number:
        raise CallingSheetValidationError(
            "Candidate name or contact number is required.",
            field_errors={"candidate_name": ["Provide a name or phone."], "contact_number": ["Provide a name or phone."]},
        )

    phone = sanitize_phone(contact_number)
    if contact_number and not phone:
        raise CallingSheetValidationError(
            "Enter a valid 10-digit contact number.",
            field_errors={"contact_number": ["Enter a valid 10-digit Indian mobile number."]},
        )

    if not resume_url.lower().startswith(("http://", "https://")):
        resume_url = ""

    sourcing_ta = _resolve_sourcing_ta(user, data.get("sourcing_ta_id"))

    stage = data.get("stage") or Application.RecruitmentStage.SOURCED
    sub_status = data.get("sub_status") or Application.RECRUITMENT_SUB_STATUS_BY_STAGE.get(stage, [Application.RecruitmentSubStatus.NEW])[0]
    legacy_stage = REVERSE_LEGACY_STAGE.get((stage, sub_status), Application.ApplicationStage.OPEN)

    joining_date = parse_date_value(data.get("joining_date"))
    is_joined = stage == "JOINING_STATUS" and sub_status == "JOINED"

    current_ctc = parse_ctc(data.get("current_ctc"))
    expected_ctc = parse_ctc(data.get("expected_ctc"))
    experience = parse_experience(data.get("experience"))
    notice = parse_notice_period(data.get("notice_period"))

    with transaction.atomic():
        client = _resolve_client(client_name, user)
        job = _resolve_job(client, role, location, user)
        profile, _created = _get_or_create_candidate(
            phone, candidate_name, location, portal, resume_url, user,
            candidate_email=candidate_email,
            current_ctc=current_ctc,
            expected_ctc=expected_ctc,
            experience=experience,
            notice=notice,
        )

        existing = Application.objects.filter(candidate=profile, job=job).first()
        if existing:
            raise CallingSheetValidationError(
                "This candidate is already in this job.",
                status=409,
                code="duplicate_application",
                field_errors={"contact_number": ["Candidate already exists for this role."]},
                extra={"existing_application_id": str(existing.id)},
            )

        defaults = {
            "recruiter": sourcing_ta,
            "stage": legacy_stage,
            "recruitment_stage": stage,
            "sub_status": sub_status,
            "reason": (data.get("remarks") or "").strip(),
            "in_pipeline": True,
            "is_active": True,
            "current_ctc": current_ctc,
            "expected_ctc": expected_ctc,
            "total_experience": experience,
            "notice_period": notice,
            "mobile_number": phone,
            "current_location": location or None,
        }
        if joining_date:
            defaults["expected_joining_date"] = joining_date
            if is_joined:
                defaults["actual_joining_date"] = joining_date

        application = Application.objects.create(
            candidate=profile,
            job=job,
            created_by=user,
            updated_by=user,
            **defaults,
        )
        ApplicationStatusHistory.objects.create(
            application=application,
            new_stage=stage,
            new_sub_status=sub_status,
            remarks=(data.get("remarks") or "").strip(),
            created_by=user,
            updated_by=user,
        )

        # Backdate support: "Date" maps to created_at (default today).
        entry_date = parse_date_value(data.get("date"))
        if entry_date and entry_date != application.created_at.date():
            application.created_at = application.created_at.replace(
                year=entry_date.year, month=entry_date.month, day=entry_date.day
            )
            application.save(update_fields=["created_at"])

        # Attach an uploaded / staged resume file (best-effort, never fails the entry).
        if resume is not None:
            try:
                from services.calling_sheet_resume import attach_resume_to_application

                attach_resume_to_application(application, resume)
            except Exception as exc:
                logger.warning("Failed to attach resume to application %s: %s", application.id, exc)

        return build_row(application)


def _apply_patch(application, data, user):
    """Apply a validated inline-update payload; returns a set of changed fields."""
    candidate = application.candidate
    changed = False

    def assign(field, value):
        nonlocal changed
        if getattr(application, field) != value:
            setattr(application, field, value)
            changed = True

    if "stage" in data:
        assign("recruitment_stage", data["stage"])
        if "sub_status" not in data:
            subs = Application.RECRUITMENT_SUB_STATUS_BY_STAGE.get(data["stage"], [])
            new_sub = subs[0] if subs else ""
            assign("sub_status", new_sub)
    if "sub_status" in data:
        assign("sub_status", data["sub_status"])
    if "reason" in data or "remarks" in data:
        assign("reason", (data.get("reason") if "reason" in data else data.get("remarks", "")).strip())

    if "current_ctc" in data:
        assign("current_ctc", parse_ctc(data["current_ctc"]))
    if "expected_ctc" in data:
        assign("expected_ctc", parse_ctc(data["expected_ctc"]))
    if "experience" in data:
        assign("total_experience", parse_experience(data["experience"]))
    if "notice_period" in data:
        assign("notice_period", parse_notice_period(data["notice_period"]))
    if "contact_number" in data and "phone" not in data:
        phone = sanitize_phone(data["contact_number"])
        if phone and phone != application.mobile_number:
            application.mobile_number = phone
            changed = True
        if phone and candidate is not None and candidate.user and candidate.user.phone_number != phone:
            candidate.user.phone_number = phone
            candidate.user.save(update_fields=["phone_number"])
    if "location" in data:
        assign("current_location", (data["location"] or "").strip() or None)
    if "joining_date" in data:
        joining_date = parse_date_value(data["joining_date"])
        assign("expected_joining_date", joining_date)
        if application.recruitment_stage == "JOINING_STATUS" and application.sub_status == "JOINED":
            assign("actual_joining_date", joining_date)

    # Candidate-level fields.
    if candidate is not None:
        if "candidate_name" in data:
            name = (data["candidate_name"] or "").strip()
            if name and name != candidate.full_name:
                candidate.full_name = name[:255]
                changed = True
        if "location" in data:
            loc = (data["location"] or "").strip()
            if loc and loc != candidate.location:
                candidate.location = loc[:100]
                changed = True
        if "portal" in data:
            portal = (data["portal"] or "").strip()
            if portal and portal != candidate.source:
                candidate.source = portal[:50]
                changed = True
        if "resume_url" in data:
            resume_url = (data["resume_url"] or "").strip()
            if not resume_url.lower().startswith(("http://", "https://")):
                resume_url = ""
            if resume_url != candidate.source_resume_url:
                candidate.source_resume_url = resume_url[:2000] or None
                changed = True

    if "sourcing_ta_id" in data and is_calling_sheet_manager(user):
        ta = _resolve_sourcing_ta(user, data.get("sourcing_ta_id"))
        if application.recruiter_id != ta.id:
            application.recruiter = ta
            changed = True

    if candidate is not None:
        candidate.updated_by = user
        candidate.save()
    if changed:
        application.updated_by = user
        application.save()

    return changed


def update_entry(application, data, user):
    """Apply an inline update, appending history when stage/sub-status/reason change."""
    previous_stage = application.recruitment_stage
    previous_sub_status = application.sub_status
    previous_reason = application.reason

    changed = _apply_patch(application, data, user)

    stage_changed = application.recruitment_stage != previous_stage or application.sub_status != previous_sub_status
    remark_changed = application.reason != previous_reason

    if stage_changed or remark_changed:
        ApplicationStatusHistory.objects.create(
            application=application,
            previous_stage=previous_stage,
            previous_sub_status=previous_sub_status,
            new_stage=application.recruitment_stage,
            new_sub_status=application.sub_status,
            remarks=application.reason or "",
            created_by=user,
            updated_by=user,
        )

    return build_row(application)
