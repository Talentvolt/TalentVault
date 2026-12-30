import os
import random
import json
import re
import logging
from decimal import Decimal
from datetime import datetime
from django.http import JsonResponse, HttpResponse, FileResponse, Http404, HttpResponseForbidden
from django.utils.dateparse import parse_date, parse_time
from django.views.generic import TemplateView, ListView, DetailView, View, CreateView, UpdateView, DeleteView
from django.utils.decorators import method_decorator
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.db import transaction
from django.db.models import Count, Q, Avg, Prefetch, Case, When, Sum, IntegerField
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives, send_mail
from django.conf import settings
from apps.accounts.models import User
from apps.jobs.models import Job
from apps.jobs.forms import JobForm
from apps.candidates.models import (
    CandidateProfile, DuplicateResumeLog, CandidateSkill, Experience, Education, Project, Certification
)
from apps.applications.models import Application, ApplicationStatusHistory
from apps.interviews.models import Interview
from apps.notifications.models import Notification
from apps.companies.models import CompanyMember, Company
from .permissions import SuperAdminRequiredMixin, RecruiterRequiredMixin, CandidateRequiredMixin
from .hire_worldwide import (
    CURRENCY_CHOICES,
    COUNTRY_CHOICES,
    COUNTRY_CURRENCY_MAP,
    SALARY_PERIOD_CHOICES,
    DEFAULT_CURRENCY,
    DEFAULT_SALARY_PERIOD,
    default_currency_for_country,
)
from services.resume_intelligence import ResumeIntelligenceService
from services.candidate_matching_service import CandidateMatchingService
from utils.tenant import (
    get_user_company,
    get_tenant_jobs_qs,
    get_tenant_clients_qs,
    get_tenant_applications_qs,
    get_tenant_candidates_qs,
    get_tenant_interviews_qs,
    get_editable_candidates_qs,
    get_deletable_candidates_qs,
    get_deletable_jobs_qs,
    can_edit_candidate,
    is_admin_user,
)

from apps.core.models import LandingIntake, Location
from services.location_service import LocationService, UNIQUE_MASTER_LOCATIONS

logger = logging.getLogger(__name__)


def _job_location_choices():
    """
    Build a clean, deduplicated list of city names for the job posting
    location multi-select, derived from the shared location master data.
    """
    cities = set()
    noise = ('sector', 'phase', 'chowk', 'road', 'extension', 'knowledge',
             'udyog', 'dlf', 'cyber', 'golf', 'sohna', 'pari')
    for item in UNIQUE_MASTER_LOCATIONS:
        for key in ('name', 'city'):
            val = (item.get(key) or '').strip()
            if not val:
                continue
            low = val.lower()
            if any(n in low for n in noise) or any(ch.isdigit() for ch in val):
                continue
            cities.add(val)
    return sorted(cities, key=lambda x: x.lower())


def noindex_response(view_func):
    """
    Decorator that marks a response as noindex via the X-Robots-Tag header.

    Used on private/share and resume preview/download endpoints so search
    engines never index them, regardless of response content type (HTML or
    binary). Works with both regular and streaming/FileResponse responses.
    """
    from functools import wraps

    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        response = view_func(request, *args, **kwargs)
        if response is not None and hasattr(response, "headers"):
            response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return _wrapped

class LocationSearchView(View):
    def get(self, request, *args, **kwargs):
        q = request.GET.get('q', '').strip()
        
        # Fetch real distinct locations from published/active jobs in database
        db_locations = Job.objects.filter(status='ACTIVE') \
            .exclude(location__isnull=True) \
            .exclude(location='') \
            .values_list('location', flat=True) \
            .distinct()
            
        results = []
        seen = set()
        
        for loc in db_locations:
            clean_loc = loc.strip()
            if not clean_loc:
                continue
                
            if clean_loc.islower():
                clean_loc = clean_loc.title()
                
            base_city = clean_loc.split(',')[0].strip()
            
            if not q or q.lower() in clean_loc.lower() or q.lower() in base_city.lower():
                norm_key = base_city.lower()
                if norm_key not in seen:
                    seen.add(norm_key)
                    results.append({
                        'id': clean_loc,
                        'name': clean_loc,
                        'text': clean_loc
                    })
                    
        return JsonResponse({'results': results})

class DashboardView(TemplateView):
    template_name = 'dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['active_jobs_count'] = Job.objects.filter(status='ACTIVE').count()
        context['total_applications_count'] = Application.objects.count()
        context['interviews_today_count'] = Interview.objects.filter(start_time__date=timezone.now().date()).count()
        context['hires_this_month_count'] = Application.objects.filter(stage='HIRED', updated_at__month=timezone.now().month).count()
        context['recent_activity'] = Notification.objects.all()[:5]
        return context

class LandingPageView(TemplateView):
    template_name = 'landing.html'

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            if request.user.role == User.Role.CANDIDATE:
                return redirect('frontend:candidate_dashboard')
            elif request.user.role in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN, User.Role.SUPER_ADMIN]:
                return redirect('frontend:recruiter_dashboard')
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from collections import Counter
        
        # Generate Popular Searches dynamically from REAL active jobs in database
        active_jobs = Job.objects.filter(status='ACTIVE').prefetch_related('skills')
        terms_counter = Counter()
        
        for job in active_jobs:
            if job.title and job.title.strip():
                t = job.title.strip()
                terms_counter[t.title() if t.islower() else t] += 3
            if job.department and job.department.strip():
                d = job.department.strip()
                terms_counter[d.title() if d.islower() else d] += 2
            for sk in job.skills.all():
                if sk.skill_name and sk.skill_name.strip():
                    s = sk.skill_name.strip()
                    terms_counter[s.title() if s.islower() else s] += 2
                    
        popular_chips = []
        for term, _count in terms_counter.most_common(8):
            popular_chips.append({
                'label': term,
                'query': term
            })
            
        context['popular_searches'] = popular_chips

        # Career categories derived from REAL active job departments (dynamic counts)
        dept_counter = Counter()
        for job in active_jobs:
            dept = (job.department or '').strip()
            if dept:
                dept_counter[dept] += 1

        def _category_icon(name):
            n = name.lower()
            if any(k in n for k in ['software', 'platform', 'cloud', 'data', 'tech', 'engineer', 'it']):
                return 'bi-cpu'
            if any(k in n for k in ['sales', 'marketing', 'business', 'growth']):
                return 'bi-graph-up-arrow'
            if any(k in n for k in ['finance', 'account', 'bank']):
                return 'bi-cash-coin'
            if any(k in n for k in ['health', 'nurs', 'medical', 'pharma']):
                return 'bi-heart-pulse'
            if any(k in n for k in ['education', 'teaching', 'academic']):
                return 'bi-mortarboard'
            if any(k in n for k in ['support', 'service', 'experience', 'customer']):
                return 'bi-headset'
            if any(k in n for k in ['operation', 'logistic', 'supply', 'construction', 'manufactur', 'inspection', 'vehicle', 'aftermarket']):
                return 'bi-gear-wide-connected'
            return 'bi-briefcase'

        job_categories = []
        for dept, count in dept_counter.most_common(8):
            job_categories.append({
                'name': dept,
                'count': count,
                'query': dept,
                'icon': _category_icon(dept),
            })
        context['job_categories'] = job_categories

        # Top hiring locations derived from REAL active jobs (dynamic counts)
        loc_counter = Counter()
        for job in active_jobs:
            loc = (job.location or '').strip()
            if not loc:
                continue
            base = loc.split(',')[0].strip()
            if not base:
                continue
            if base.islower():
                base = base.title()
            loc_counter[base] += 1

        top_locations = []
        for loc, count in loc_counter.most_common(8):
            top_locations.append({'name': loc, 'count': count})
        context['top_locations'] = top_locations

        # Real aggregate counts for trust markers
        context['active_jobs_count'] = len(active_jobs)
        context['hiring_companies_count'] = len({job.company_id for job in active_jobs if job.company_id})
        context['hiring_locations_count'] = len(loc_counter)

        # "Open Roles This Week" — latest live roles surfaced on the landing page.
        context['open_roles'] = list(
            Job.objects.filter(status='ACTIVE')
            .select_related('company', 'client')
            .order_by('-created_at')[:6]
        )

        # Hero visual asset (hashed URL when collected, literal static path as fallback)
        try:
            from django.templatetags.static import static as _static_url
            hero_woman_url = _static_url('images/landing/hero-woman.png')
        except Exception:
            hero_woman_url = f"{settings.STATIC_URL}images/landing/hero-woman.png"
        context['hero_woman_url'] = hero_woman_url

        # Deduplicated company dataset with 1 card per company identity
        trusted_dataset = [
            {"name": "ShipGlobal", "industry": "Logistics", "logo": "images/client_logos/shipglobal.png", "website": "https://shipglobal.in/"},
            {"name": "Lumax", "industry": "Automotive", "logo": "images/client_logos/lumax-group.png", "website": "https://www.lumaxworld.in/"},
            {"name": "CARS24", "industry": "Automotive", "logo": "images/client_logos/cars24.png", "website": "https://www.cars24.com/", "sub_label": "FINANCIAL"},
            {"name": "CARS24 Australia", "industry": "Internationally", "logo": "images/client_logos/cars24.png", "website": "https://www.cars24.com/au/", "sub_label": "AUSTRALIA"},
            {"name": "ExpertPanel", "industry": "Internet", "logo": "images/client_logos/expertpanel.svg", "website": "https://www.expertpanel.in/"},
            {"name": "Murugappa", "industry": "Manufacturing", "logo": "images/client_logos/murugappa-group.svg", "website": "https://www.murugappa.com/"},
            {"name": "Vame", "industry": "Internationally", "logo": "images/client_logos/vame.svg", "website": "https://www.vame.in/"},
            {"name": "Scaler Academy", "industry": "Edtech", "logo": "images/client_logos/scaler-academy.svg", "website": "https://www.scaler.com/"},
            {"name": "OYO", "industry": "Hospitality", "logo": "images/client_logos/oyo.png", "website": "https://www.oyorooms.com/"},
            {"name": "Gumlet", "industry": "SaaS", "logo": "images/client_logos/gumlet.svg", "website": "https://www.gumlet.com/"},
            {"name": "Meshr", "industry": "FMCG", "logo": "images/client_logos/meshr.png", "website": "https://www.meshr.in/"},
            {"name": "Alyfy Freight System", "industry": "Logistics", "logo": "images/client_logos/alyf.svg", "website": "https://alyfy.com/"},
            {"name": "Ambak", "industry": "Fintech", "logo": "images/client_logos/ambak.png", "website": "https://ambak.com/"},
            {"name": "ACT Fibernet", "industry": "Internet", "logo": "images/client_logos/act-fibernet.svg", "website": "https://www.actcorp.in/"},
            {"name": "Entri", "industry": "Edtech", "logo": "images/client_logos/entri.svg", "website": "https://entri.app/"},
            {"name": "Zingbus", "industry": "Internet", "logo": "images/client_logos/zingbus.svg", "website": "https://www.zingbus.com/"},
            {"name": "magicpin", "industry": "SaaS", "logo": "images/client_logos/magicpin.svg", "website": "https://magicpin.in/"},
            {"name": "NoBroker Vanguard", "industry": "Real Estate", "logo": "images/client_logos/nobroker.svg", "website": "https://www.nobroker.in/"},
            {"name": "Spinny", "industry": "Automotive", "logo": "images/client_logos/spinny.svg", "website": "https://www.spinny.com/"},
            {"name": "Aye Finance", "industry": "Fintech", "logo": "images/client_logos/ayefinance.svg", "website": "https://www.ayefin.com/"},
            {"name": "Hero Group", "industry": "Automotive", "logo": "images/client_logos/hero-group.svg", "website": "https://www.herogroup.com/"},
            {"name": "Suraasa", "industry": "Edtech", "logo": "images/client_logos/suraasa.svg", "website": "https://www.suraasa.com/"},
            {"name": "redBus", "industry": "Internet", "logo": "images/client_logos/redbus.svg", "website": "https://www.redbus.in/"},
            {"name": "apna", "industry": "Internet", "logo": "images/client_logos/apna.svg", "website": "https://apna.co/"},
            {"name": "QuickShift", "industry": "Logistics", "logo": "images/client_logos/quickshift.svg", "website": "https://quickshift.in/"},
            {"name": "Rane", "industry": "Automotive", "logo": "images/client_logos/rane-group.svg", "website": "https://www.rane.co.in/"},
            {"name": "Truck Loans", "industry": "Fintech", "logo": "images/client_logos/truck-loans.svg", "website": "https://www.truckloans.in/"},
            {"name": "Wired", "industry": "Internet", "logo": "images/client_logos/wired.svg", "website": "https://www.wired.com/"},
            {"name": "CloudFuze", "industry": "SaaS", "logo": "images/client_logos/cloudfuze.svg", "website": "https://www.cloudfuze.com/"},
            {"name": "WheelsEye", "industry": "Logistics", "logo": "images/client_logos/wheelseye.svg", "website": "https://wheelseye.com/"},
            {"name": "DriveX", "industry": "Automotive", "logo": "images/client_logos/drivex.svg", "website": "https://www.drivex.in/"},
            {"name": "IndusInd Bank", "industry": "Fintech", "logo": "images/client_logos/indusind-bank.jpg", "website": "https://www.indusind.com/"},
            {"name": "Justdial", "industry": "Internet", "logo": "images/client_logos/justdial.svg", "website": "https://www.justdial.com/"},
            {"name": "BuyY Commodity", "industry": "Manufacturing", "logo": "images/client_logos/buy-commodity.svg", "website": "https://buyy.com/"},
            {"name": "Netcore", "industry": "SaaS", "logo": "images/client_logos/netcore-software.svg", "website": "https://netcorecloud.com/"},
            {"name": "FleetX.io", "industry": "Logistics", "logo": "images/client_logos/fleetx-io.svg", "website": "https://fleetx.com/"},
            {"name": "Motilal Oswal", "industry": "Fintech", "logo": "images/client_logos/motilal-oswal.svg", "website": "https://www.motilaloswal.com/"},
            {"name": "Unicorn DenMart", "industry": "Internet", "logo": "images/client_logos/unicorn-denmart.svg", "website": "https://unicorndenmart.com/"},
            {"name": "CUMI", "industry": "Manufacturing", "logo": "images/client_logos/cumi.svg", "website": "https://www.cumi-murugappa.com/"},
            {"name": "SmartWinnr", "industry": "SaaS", "logo": "images/client_logos/smartwinnr.svg", "website": "https://smartwinnr.com/"},
            {"name": "TVS", "industry": "Automotive", "logo": "images/client_logos/tvs-group.png", "website": "https://www.tvsmotor.com/"},
            {"name": "Bonanza", "industry": "Fintech", "logo": "images/client_logos/bonanza.svg", "website": "https://www.bonanzaonline.com/"},
            {"name": "Vutto", "industry": "Automotive", "logo": "images/client_logos/vutto.svg", "website": "https://vutto.in/"},
            {"name": "Insurity", "industry": "Fintech", "logo": "images/client_logos/onsurity.svg", "website": "https://insurity.com/"},
            {"name": "TECHXR", "industry": "Internet", "logo": "images/client_logos/techxr.png", "website": "https://techxr.co/"},
            {"name": "91TRUCKS", "industry": "Automotive", "logo": "images/client_logos/91-trucks.svg", "website": "https://www.91trucks.com/"},
            {"name": "EchoVME", "industry": "Internet", "logo": "images/client_logos/echovme.svg", "website": "https://echovme.in/"},
            {"name": "ATI Motors", "industry": "Automotive", "logo": "images/client_logos/ati-motors.svg", "website": "https://atimotors.com/"},
            {"name": "MG / Morris Garages", "industry": "Automotive", "logo": "images/client_logos/mg.svg", "website": "https://www.mgmotor.co.in/"},
            {"name": "Lenskart", "industry": "Retail", "logo": "images/client_logos/lenskart.jpg", "website": "https://www.lenskart.com/"}
        ]
        
        import json
        context['trusted_employers'] = trusted_dataset
        context['trusted_employers_json'] = json.dumps(trusted_dataset)
        
        # Unique ordered list of categories for UI filters
        categories = []
        seen_cats = set()
        for item in trusted_dataset:
            cat = item['industry']
            if cat not in seen_cats:
                seen_cats.add(cat)
                categories.append(cat)
        context['trusted_categories'] = categories
        

        return context


class LandingIntakeCreateView(View):
    """POST: save a 3-step "Define Your Next Role" reverse-recruitment intake.

    A single endpoint drives the whole flow, one step per request:

      * Step 1 (preferences)  -> creates the record and returns ``intake_id``.
      * Step 2 (contact)      -> ``intake_id`` + name/email/phone/resume -> updates.
      * Step 3 (book slot)    -> ``intake_id`` + slot_date/slot_window -> books.

    All fields for the submitted step are required: a missing field returns a
    400 with per-field error messages. CSRF is enforced by middleware (the token
    is supplied by the landing page). Accepts JSON or multipart/form-encoded
    bodies.
    """

    _FIELD_MAX = {
        "desired_role": 255,
        "industry": 150,
        "preferred_city": 255,
        "current_ctc": 50,
        "expected_ctc": 50,
        "full_name": 255,
        "phone": 20,
        "slot_window": 50,
    }

    _REQUIRED_BY_STEP = {
        1: ("desired_role", "industry", "preferred_city", "notice_period", "current_ctc", "expected_ctc"),
        2: ("full_name", "email", "phone"),
        3: ("slot_date", "slot_window"),
    }

    def _read_body(self, request):
        content_type = (request.content_type or "").lower()
        if "application/json" in content_type:
            try:
                body = json.loads(request.body.decode("utf-8") or "{}")
            except (ValueError, TypeError, UnicodeDecodeError):
                return {}
            return body if isinstance(body, dict) else {}
        return request.POST

    def _clean(self, body, key):
        value = body.get(key)
        if value is None:
            return ""
        return str(value).strip()[: self._FIELD_MAX[key]]

    def _validate(self, step, body, request):
        errors = {}
        required = self._REQUIRED_BY_STEP.get(step, ())
        for key in required:
            if not str(body.get(key) or "").strip():
                errors[key] = "This field is required."
        if step == 2 and request.FILES.get("resume") is None:
            errors["resume"] = "Resume is required."
        return errors

    def post(self, request, *args, **kwargs):
        body = self._read_body(request)

        try:
            step = int(body.get("step") or 1)
        except (TypeError, ValueError):
            step = 1

        errors = self._validate(step, body, request)
        if errors:
            return JsonResponse({"status": "error", "errors": errors}, status=400)

        intake_id = (body.get("intake_id") or "").strip()
        record = LandingIntake.objects.filter(id=intake_id).first() if intake_id else None
        if record is None:
            record = LandingIntake()

        for key in ("desired_role", "industry", "preferred_city", "current_ctc", "expected_ctc", "full_name", "phone", "slot_window"):
            if key in body:
                setattr(record, key, self._clean(body, key))

        if "email" in body:
            value = body.get("email")
            record.email = "" if value is None else str(value).strip()[:254]

        if "notice_period" in body:
            notice_raw = body.get("notice_period")
            try:
                record.notice_period = int(notice_raw) if notice_raw not in (None, "") else None
            except (TypeError, ValueError):
                record.notice_period = None

        if "slot_date" in body:
            record.slot_date = parse_date(str(body.get("slot_date") or "").strip()) or None

        record.save()

        resume_file = request.FILES.get("resume")
        if resume_file is not None:
            ext = os.path.splitext(resume_file.name or "")[1].lower()
            if ext in (".pdf", ".doc", ".docx") and resume_file.size <= 10 * 1024 * 1024:
                record.resume = resume_file
                record.save(update_fields=["resume", "updated_at"])
            else:
                logger.warning("Ignoring invalid landing intake resume upload: %s", resume_file.name)

        return JsonResponse({"status": "success", "intake_id": str(record.id)})


class IntakeBookingsView(RecruiterRequiredMixin, ListView):
    """List & filter landing-page slot bookings / intake leads (recruiter/admin)."""

    model = LandingIntake
    template_name = "intake_bookings.html"
    context_object_name = "intakes"
    paginate_by = 25

    def get_queryset(self):
        qs = LandingIntake.objects.all()

        status = (self.request.GET.get("status") or "").strip()
        if status in LandingIntake.IntakeStatus.values:
            qs = qs.filter(status=status)

        slot_date = (self.request.GET.get("slot_date") or "").strip()
        if slot_date:
            parsed = parse_date(slot_date)
            if parsed:
                qs = qs.filter(slot_date=parsed)

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(full_name__icontains=q)
                | Q(email__icontains=q)
                | Q(phone__icontains=q)
                | Q(desired_role__icontains=q)
            )

        return qs.order_by("-created_at")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["base_template"] = "layouts/recruiter_base.html"
        context["statuses"] = LandingIntake.IntakeStatus.choices
        context["meeting_modes"] = LandingIntake.MeetingMode.choices
        context["status_filter"] = (self.request.GET.get("status") or "").strip()
        context["slot_date_filter"] = (self.request.GET.get("slot_date") or "").strip()
        context["q"] = (self.request.GET.get("q") or "").strip()
        context["pending_count"] = LandingIntake.objects.filter(
            status=LandingIntake.IntakeStatus.PENDING
        ).count()
        return context


class IntakeBookingConfirmView(RecruiterRequiredMixin, View):
    """Confirm a booked slot: set status, meeting details, send email."""

    def post(self, request, *args, **kwargs):
        intake = get_object_or_404(LandingIntake, pk=kwargs["pk"])

        mode = (request.POST.get("meeting_mode") or "").strip()
        if mode not in LandingIntake.MeetingMode.values:
            mode = ""
        intake.meeting_mode = mode
        intake.meeting_link = (request.POST.get("meeting_link") or "").strip()[:500]
        intake.recruiter_notes = (request.POST.get("remarks") or "").strip()

        meeting_date = parse_date((request.POST.get("meeting_date") or "").strip())
        meeting_time = parse_time((request.POST.get("meeting_time") or "").strip())
        if meeting_date:
            meeting_datetime = datetime.combine(
                meeting_date, meeting_time or datetime.min.time()
            )
            if settings.USE_TZ:
                meeting_datetime = timezone.make_aware(meeting_datetime)
            intake.meeting_datetime = meeting_datetime

        intake.status = LandingIntake.IntakeStatus.CONFIRMED
        intake.confirmed_at = timezone.now()
        intake.assigned_recruiter = request.user
        intake.save()

        sent = False
        error = ""
        if intake.email:
            sent, error = self._send_confirmation_email(intake)

        if sent:
            messages.success(request, f"Meeting confirmed & email sent to {intake.email}.")
        elif not intake.email:
            messages.success(request, f"Meeting confirmed for {intake.full_name or 'candidate'} (no email on file).")
        else:
            messages.warning(request, f"Meeting confirmed, email failed: {error}")

        return redirect("frontend:intake_bookings")

    def _send_confirmation_email(self, intake):
        """Send the confirmation email. Returns ``(sent: bool, error: str)``."""
        if not intake.email:
            return False, "candidate has no email"

        display_datetime = (
            intake.meeting_datetime.strftime("%d %b %Y, %I:%M %p")
            if intake.meeting_datetime
            else (f"{intake.slot_date} {intake.slot_window}" if intake.slot_date else "To be confirmed")
        )
        mode_label = dict(LandingIntake.MeetingMode.choices).get(intake.meeting_mode, "Call")
        name = intake.full_name or "there"
        role = intake.desired_role or "your next role"

        subject = f"Profile Screening Confirmed — {role} | TalentVault"

        link_plain = f"Meeting Link: {intake.meeting_link}\n" if intake.meeting_link else ""
        remarks_plain = f"Remarks: {intake.recruiter_notes}\n" if intake.recruiter_notes else ""

        plain = (
            f"Hi {name},\n\n"
            f"Good news — your Profile Screening for the role '{role}' is confirmed.\n\n"
            f"Role: {role}\n"
            f"Date & Time: {display_datetime}\n"
            f"Mode: {mode_label}\n"
            + link_plain
            + remarks_plain
            + "\nThank you,\nTalentVault Team"
        )

        link_html = (
            '<tr><td style="padding:12px 0;color:#64748b;font-size:13px;">Meeting Link</td>'
            '<td style="padding:12px 0;">'
            f'<a href="{intake.meeting_link}" style="display:inline-block;background:linear-gradient(135deg,#4F46E5,#7C3AED);color:#ffffff;text-decoration:none;font-weight:600;font-size:13px;padding:9px 16px;border-radius:8px;">Join Meeting</a>'
            '</td></tr>'
            if intake.meeting_link else ""
        )
        remarks_html = (
            '<tr><td style="padding:12px 0;color:#64748b;font-size:13px;vertical-align:top;">Remarks</td>'
            f'<td style="padding:12px 0;color:#334155;font-size:13px;">{intake.recruiter_notes}</td></tr>'
            if intake.recruiter_notes else ""
        )

        html = (
            '<div style="max-width:600px;margin:0 auto;font-family:Arial,Helvetica,sans-serif;color:#1e293b;background:#f6f8ff;">'
            '<div style="background:linear-gradient(135deg,#4F46E5 0%,#7C3AED 100%);padding:32px;border-radius:16px 16px 0 0;">'
            '<div style="display:inline-block;background:rgba(255,255,255,0.18);color:#ffffff;font-size:11px;font-weight:700;letter-spacing:2px;padding:6px 14px;border-radius:999px;">PROFILE SCREENING CONFIRMED</div>'
            '<h1 style="color:#ffffff;font-size:22px;margin:16px 0 6px;font-weight:800;">Your Profile Screening is Confirmed</h1>'
            f'<p style="color:rgba(255,255,255,0.9);font-size:14px;margin:0;">Hi {name}, we\'ve locked in your screening for <strong>{role}</strong>.</p>'
            '</div>'
            '<div style="background:#ffffff;border:1px solid #eef2ff;border-top:0;padding:28px 32px;">'
            '<table style="width:100%;border-collapse:collapse;">'
            f'<tr><td style="padding:12px 0;color:#64748b;font-size:13px;">Role</td><td style="padding:12px 0;color:#1e293b;font-weight:600;font-size:14px;">{role}</td></tr>'
            f'<tr><td style="padding:12px 0;color:#64748b;font-size:13px;">Date &amp; Time</td><td style="padding:12px 0;color:#1e293b;font-weight:600;font-size:14px;">{display_datetime}</td></tr>'
            f'<tr><td style="padding:12px 0;color:#64748b;font-size:13px;">Mode</td><td style="padding:12px 0;color:#1e293b;font-weight:600;font-size:14px;">{mode_label}</td></tr>'
            + link_html
            + remarks_html
            + '</table>'
            '</div>'
            '<div style="padding:20px 32px;text-align:center;color:#94a3b8;font-size:12px;background:#ffffff;border:1px solid #eef2ff;border-top:0;border-radius:0 0 16px 16px;">'
            'Thank you,<br><strong style="color:#4F46E5;">TalentVault Team</strong>'
            '</div>'
            '</div>'
        )

        # The confirmation email is always sent From Support@talent-vault.in and
        # never falls back to DEFAULT_FROM_EMAIL / EMAIL_HOST_USER (the SMTP auth
        # account, e.g. talentvault2020@gmail.com).
        from_email = getattr(settings, "SUPPORT_FROM_EMAIL", "") or "TalentVault <Support@talent-vault.in>"
        reply_to = [getattr(settings, "SUPPORT_REPLY_EMAIL", "") or "Support@talent-vault.in"]

        try:
            email = EmailMultiAlternatives(
                subject,
                plain,
                from_email,
                [intake.email],
                reply_to=reply_to,
            )
            email.attach_alternative(html, "text/html")
            email.send(fail_silently=False)
        except Exception as exc:
            logger.exception("Failed to send intake confirmation email to %s", intake.email)
            return False, str(exc)

        logger.info("Sent intake confirmation email to %s for %s", intake.email, display_datetime)
        return True, ""


class IntakeBookingStatusView(RecruiterRequiredMixin, View):
    """Update the status of a booked slot (Completed / No-Show / Cancelled / etc.)."""

    def post(self, request, *args, **kwargs):
        intake = get_object_or_404(LandingIntake, pk=kwargs["pk"])

        status = (request.POST.get("status") or "").strip()
        if status not in LandingIntake.IntakeStatus.values:
            messages.error(request, "Invalid status.")
            return redirect("frontend:intake_bookings")

        intake.status = status
        notes = (request.POST.get("notes") or "").strip()
        if notes:
            intake.recruiter_notes = notes
        intake.assigned_recruiter = request.user
        if status == LandingIntake.IntakeStatus.CONFIRMED and not intake.confirmed_at:
            intake.confirmed_at = timezone.now()
        intake.save()

        messages.success(request, f"Status updated to {intake.get_status_display()}.")
        return redirect("frontend:intake_bookings")


class IntakeBookingResumeDownloadView(RecruiterRequiredMixin, View):
    """Stream a landing-intake resume to authorized recruiters/admins.

    The S3 bucket is private, so we never link the raw ``resume.url`` — instead
    we open the file through Django's storage backend (which supplies the right
    credentials) and stream it as an attachment.
    """

    def get(self, request, *args, **kwargs):
        intake = get_object_or_404(LandingIntake, pk=kwargs["pk"])

        if not intake.resume or not intake.resume.name:
            return HttpResponse("No resume file found for this booking.", status=404)

        try:
            resume_file = intake.resume.open("rb")
        except Exception:
            logger.exception("Failed to open landing intake resume %s", kwargs["pk"])
            return HttpResponse("Resume file is not available.", status=404)

        filename = os.path.basename(intake.resume.name)
        return FileResponse(resume_file, as_attachment=True, filename=filename)


class PrivacyPolicyView(TemplateView):
    """
    Public privacy policy page (no authentication required).

    Documents the TalentVault Candidate Importer Chrome extension's data
    collection, transmission, storage and sharing practices. The copy is kept
    accurate to the extension source (talentvault_extension/) and the import
    and enrichment API views (apps/candidates/import_views.py and
    apps/candidates/enrichment_views.py).
    """
    template_name = 'privacy_policy.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['privacy_contact_email'] = getattr(
            settings, 'DEFAULT_FROM_EMAIL', None
        ) or 'Talentvault2020@gmail.com'
        return context


class EmployerLandingView(TemplateView):
    template_name = 'landing_employer.html'

    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


class RoleRedirectView(LoginRequiredMixin, View):
    """
    Redirect users to their respective dashboards based on their role.
    This is used after login (LOGIN_REDIRECT_URL) to route to the correct dashboard.
    """
    def handle_no_permission(self):
        return redirect('/')

    def get(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            user = request.user
            from django.utils.http import url_has_allowed_host_and_scheme
            next_url = request.GET.get('next') or request.POST.get('next')
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            if user.role == User.Role.SUPER_ADMIN or getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False):
                return redirect('frontend:admin_dashboard')
            elif user.role in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
                return redirect('frontend:recruiter_dashboard')
            elif user.role == User.Role.CANDIDATE:
                return redirect('frontend:candidate_dashboard')
        return redirect('/')

class ShortcutRouteView(View):
    """
    Handles shortcuts like /candidate/, /recruiter/, /admin/.
    If not authenticated, redirects to homepage /.
    If authenticated, redirects to appropriate dashboard.
    """
    def get(self, request, target=None, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('/')
        user = request.user
        if user.role == User.Role.SUPER_ADMIN or getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False):
            return redirect('frontend:admin_dashboard')
        elif user.role in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
            return redirect('frontend:recruiter_dashboard')
        elif user.role == User.Role.CANDIDATE:
            return redirect('frontend:candidate_dashboard')
        return redirect('/')

class CandidateDashboardView(CandidateRequiredMixin, TemplateView):
    template_name = 'candidate_dashboard.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        from apps.candidates.models import CandidateProfile
        candidate_profile = CandidateProfile.objects.filter(user=user).prefetch_related('skills', 'educations', 'experiences', 'job_applications', 'saved_jobs').first()
        
        if candidate_profile:
            context['candidate_profile'] = candidate_profile
            context['profile_completion_percentage'] = candidate_profile.profile_completion_percentage
            context['has_resume'] = candidate_profile.has_resume
            context['resume_url'] = candidate_profile.resume_file_url
            context['applications_count'] = Application.objects.filter(candidate=candidate_profile).count()
            from apps.candidates.models import SavedJob
            context['saved_jobs_count'] = SavedJob.objects.filter(candidate=candidate_profile).count()
            context['interviews_count'] = Interview.objects.filter(application__candidate=candidate_profile).count()
            
            context['recent_activity'] = list(Notification.objects.filter(recipient=user).order_by('-created_at')[:5])
            context['upcoming_interviews'] = list(Interview.objects.filter(
                application__candidate=candidate_profile, 
                start_time__gte=timezone.now()
            ).select_related('application__job', 'application__job__company').order_by('start_time')[:3])
            
            from services.candidate_matching_service import CandidateMatchingService
            context['recommended_jobs'] = CandidateMatchingService.get_recommended_jobs(candidate_profile, limit=5)
            
            context['applied_job_ids'] = list(candidate_profile.job_applications.values_list('job_id', flat=True))
            context['saved_job_ids'] = list(candidate_profile.saved_jobs.values_list('job_id', flat=True))
        else:
            context['candidate_profile'] = None
            context['profile_completion_percentage'] = 0
            context['has_resume'] = False
            context['resume_url'] = '#'
            context['applications_count'] = 0
            context['saved_jobs_count'] = 0
            context['interviews_count'] = 0
            context['recent_activity'] = []
            context['upcoming_interviews'] = []
            context['recommended_jobs'] = []
            context['applied_job_ids'] = []
            context['saved_job_ids'] = []
            
        context['recruiter_views_count'] = 0
        return context

class RecruiterDashboardView(RecruiterRequiredMixin, TemplateView):
    template_name = 'recruiter_dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        
        # Detect logged in user role
        is_super_admin = (user.role == User.Role.SUPER_ADMIN) or getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False)
        is_company_admin = (user.role == User.Role.COMPANY_ADMIN)
        is_recruiter = (user.role == User.Role.RECRUITER)
        
        context['is_super_admin'] = is_super_admin
        context['is_company_admin'] = is_company_admin
        context['is_recruiter'] = is_recruiter
        context['user_role'] = user.role
        context['user_role_display'] = "Super Admin" if is_super_admin else ("Company Admin" if is_company_admin else "Recruiter")
        
        context['timezone_now'] = timezone.now()
        from apps.candidates.models import CandidateProfile
        from apps.applications.models import Application
        from apps.notifications.models import EmailLog
        from django.utils import timezone as django_timezone
        from django.db.models import Count, Q, Avg, Prefetch
        
        company_member = user.company_affiliations.select_related('company').first()
        company = company_member.company if company_member else None
        context['company'] = company
        
        jobs_qs = get_tenant_jobs_qs(user)
        apps_qs = get_tenant_applications_qs(user)
        candidates_qs = get_tenant_candidates_qs(user)
        
        context['total_candidates_count'] = candidates_qs.count()
        context['open_jobs_count'] = jobs_qs.filter(status='ACTIVE').count()
        context['open_positions_count'] = context['open_jobs_count']
        context['total_emails_count'] = EmailLog.objects.count()
        
        # New applications count (last 7 days)
        seven_days_ago = django_timezone.now() - django_timezone.timedelta(days=7)
        context['new_applications_count'] = apps_qs.filter(created_at__gte=seven_days_ago).count()
        
        # New applications today count
        today_start = django_timezone.localtime(django_timezone.now()).replace(hour=0, minute=0, second=0, microsecond=0)
        context['applications_today_count'] = apps_qs.filter(created_at__gte=today_start).count()
        context['total_pipeline_count'] = apps_qs.count()
        
        today_date = django_timezone.now().date()
        
        # Recent Job Openings
        context['recent_jobs'] = jobs_qs.filter(status='ACTIVE').order_by('-created_at')[:5]
        
        # Candidates added over last 7 days (Single aggregated query)
        candidates_by_day = []
        six_days_ago = today_date - django_timezone.timedelta(days=6)
        cand_counts_dict = dict(
            candidates_qs.filter(created_at__date__gte=six_days_ago)
            .values('created_at__date')
            .annotate(cnt=Count('id'))
            .values_list('created_at__date', 'cnt')
        )
        for i in range(6, -1, -1):
            day = today_date - django_timezone.timedelta(days=i)
            count = cand_counts_dict.get(day, 0)
            candidates_by_day.append({
                'day': day.strftime("%a"),
                'count': count
            })
        context['candidates_by_day'] = candidates_by_day
        
        # 1. Applicant Status (Single aggregated query for pipeline stats counts)
        stage_counts_dict = dict(
            apps_qs.values('stage').annotate(cnt=Count('id')).values_list('stage', 'cnt')
        )
        pipeline_counts = []
        for stage_val, stage_label in Application.ApplicationStage.choices:
            count = stage_counts_dict.get(stage_val, 0)
            
            if stage_val == 'OPEN':
                badge_class = 'bg-primary text-white' # blue
            elif stage_val in ['SCREENING_SELECT', 'INTERVIEW_SELECT']:
                badge_class = 'bg-success text-white' # green
            elif stage_val in ['SCREENING_REJECT', 'INTERVIEW_REJECT', 'SYSTEM_REJECTED']:
                badge_class = 'bg-danger text-white' # red
            elif stage_val == 'INTERVIEW_SCHEDULE':
                badge_class = 'bg-warning text-dark' # yellow
            elif stage_val == 'OFFER_STAGE':
                badge_class = 'bg-purple text-white' # purple
            elif stage_val == 'ACCEPTED':
                badge_class = 'bg-teal text-white' # teal
            elif stage_val == 'JOINED':
                badge_class = 'bg-dark-green text-white' # dark green
            elif stage_val == 'DROPOUT':
                badge_class = 'bg-secondary text-white' # gray
            elif stage_val in ['SYSTEM_SELECTED', 'SYSTEM_SUBMITTED', 'INTERVIEW_IN_PROCESS', 'DOCUMENTATION_STAGE', 'NEGOTIATION_STAGE', 'JOINING_CONFIRMATION_REQUESTED', 'JOINING_CONFIRMATION_RECEIVED']:
                badge_class = 'bg-info text-dark'
            else:
                badge_class = 'bg-secondary text-white'
                
            pipeline_counts.append({
                'value': stage_val,
                'label': stage_label,
                'count': count,
                'badge_class': badge_class
            })
        context['pipeline_counts'] = pipeline_counts
        
        # 5. Job Applicants (Active jobs and their applicant counts)
        context['job_applicants'] = jobs_qs.filter(status='ACTIVE').annotate(
            applicant_count=Count('applications'),
            avg_ats_score=Avg('applications__match_score')
        ).order_by('-applicant_count')[:10]
        
        # 6. Candidate Signup Overview Analytics (Single aggregated DB query)
        from utils.date_helpers import format_relative_time, format_registration_date

        now = django_timezone.now()
        local_now = django_timezone.localtime(now)
        today_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        yesterday_start = today_start - django_timezone.timedelta(days=1)
        start_of_week = today_start - django_timezone.timedelta(days=local_now.weekday())
        start_of_month = today_start.replace(day=1)

        signup_stats = candidates_qs.aggregate(
            total=Count('id'),
            today=Count('id', filter=Q(created_at__gte=today_start)),
            yesterday=Count('id', filter=Q(created_at__gte=yesterday_start, created_at__lt=today_start)),
            this_week=Count('id', filter=Q(created_at__gte=start_of_week)),
            mtd=Count('id', filter=Q(created_at__gte=start_of_month))
        )
        context['candidate_signup_stats'] = signup_stats

        # 7. Recent Candidate Activity
        raw_candidates = candidates_qs.select_related('user').prefetch_related(
            Prefetch('job_applications', queryset=apps_qs.select_related('job').order_by('-created_at'), to_attr='latest_applications')
        ).order_by('-created_at')[:10]

        recent_candidate_activity = []
        for candidate in raw_candidates:
            latest_apps = getattr(candidate, 'latest_applications', [])
            latest_app = latest_apps[0] if latest_apps else None
            job_obj = latest_app.job if latest_app else None

            recent_candidate_activity.append({
                'id': candidate.id,
                'name': candidate.full_name or candidate.user.email,
                'email': candidate.user.email,
                'applied_job': job_obj,
                'registered_date_formatted': format_registration_date(candidate.created_at),
                'last_login_formatted': format_relative_time(candidate.user.last_login or candidate.created_at)
            })
        context['recent_candidate_activity'] = recent_candidate_activity

        # Dynamic Greeting based on Asia/Kolkata local time
        import zoneinfo
        kolkata_tz = zoneinfo.ZoneInfo('Asia/Kolkata')
        now_local = django_timezone.localtime(django_timezone.now(), kolkata_tz)
        hour = now_local.hour

        if 5 <= hour < 12:
            greeting_prefix = "Good Morning"
            greeting_emoji = "👋"
        elif 12 <= hour < 17:
            greeting_prefix = "Good Afternoon"
            greeting_emoji = "☀️"
        elif 17 <= hour < 21:
            greeting_prefix = "Good Evening"
            greeting_emoji = "🌇"
        else:
            greeting_prefix = "Good Night"
            greeting_emoji = "🌙"

        first_name = (user.first_name or "").strip()
        if first_name and "@" not in first_name and "talentvault" not in first_name.lower():
            greeting_text = f"{greeting_prefix}, {first_name} {greeting_emoji}"
        else:
            greeting_text = f"{greeting_prefix} {greeting_emoji}"

        context['dynamic_greeting'] = greeting_text

        # 8. Recent Job Applications
        context['recent_applications'] = apps_qs.select_related('candidate__user', 'job').order_by('-created_at')[:10]

        # 8b. Recruiter Candidate Upload Activity (grouped by recruiter & date, date-range aware)
        from django.db.models.functions import Coalesce, TruncDate
        from utils.date_helpers import KOLKATA_TZ

        today_kolkata = django_timezone.localtime(django_timezone.now(), KOLKATA_TZ).date()

        def _parse_date_param(raw):
            from datetime import date as _date
            if not raw:
                return None
            try:
                return _date.fromisoformat(raw)
            except (ValueError, TypeError):
                return None

        start_date = _parse_date_param(self.request.GET.get('start'))
        end_date = _parse_date_param(self.request.GET.get('end'))

        if end_date is None and start_date is None:
            end_date = today_kolkata
            start_date = today_kolkata - django_timezone.timedelta(days=6)
        elif end_date is None:
            end_date = start_date
        elif start_date is None:
            start_date = end_date - django_timezone.timedelta(days=6)

        if start_date > end_date:
            start_date, end_date = end_date, start_date

        # Safety cap to keep the table/breakdown usable for extreme ranges.
        if (end_date - start_date).days > 90:
            start_date = end_date - django_timezone.timedelta(days=89)

        activity_start = start_date
        activity_today = end_date

        activity_start_dt = django_timezone.make_aware(
            datetime.combine(activity_start, datetime.min.time()), KOLKATA_TZ
        )
        activity_end_dt = django_timezone.make_aware(
            datetime.combine(activity_today + django_timezone.timedelta(days=1), datetime.min.time()), KOLKATA_TZ
        )

        upload_rows = list(
            candidates_qs.filter(created_at__gte=activity_start_dt, created_at__lt=activity_end_dt)
            .annotate(
                activity_date=TruncDate('created_at', tzinfo=KOLKATA_TZ),
                owner_id=Coalesce('uploaded_by_id', 'created_by_id'),
            )
            .values('owner_id', 'activity_date')
            .annotate(cnt=Count('id'))
            .order_by()
        )

        owner_ids = {row['owner_id'] for row in upload_rows if row['owner_id'] is not None}
        owner_map = {}
        if owner_ids:
            owner_map = {
                u.id: u
                for u in User.objects.filter(id__in=owner_ids).only('id', 'first_name', 'last_name', 'email')
            }

        def _recruiter_display_name(user_obj):
            full = (user_obj.get_full_name() or '').strip()
            if full:
                return full
            email = (user_obj.email or '').strip()
            if email:
                local = email.split('@')[0]
                clean = re.sub(r'[._\d+]+', ' ', local).strip().title()
                if clean and len(clean) >= 3:
                    return clean
                return email
            return 'Unassigned'

        def _initials(name):
            parts = name.strip().split()
            if not parts:
                return '?'
            if len(parts) == 1:
                return parts[0][:2].upper()
            return (parts[0][0] + parts[-1][0]).upper()

        num_days = (activity_today - activity_start).days
        activity_dates = [activity_today - django_timezone.timedelta(days=i) for i in range(num_days, -1, -1)]
        activity_dates_desc = list(reversed(activity_dates))

        owner_totals = {}
        for row in upload_rows:
            oid = row['owner_id']
            key = oid if oid is not None else 'unassigned'
            entry = owner_totals.setdefault(key, {
                'user': owner_map.get(oid) if oid is not None else None,
                'counts': {},
            })
            entry['counts'][row['activity_date']] = entry['counts'].get(row['activity_date'], 0) + row['cnt']

        recruiter_upload_rows = []
        for key, entry in owner_totals.items():
            if entry['user'] is not None:
                name = _recruiter_display_name(entry['user'])
                is_unassigned = False
            else:
                name = 'Unassigned'
                is_unassigned = True
            counts = {d: entry['counts'].get(d, 0) for d in activity_dates}
            recruiter_upload_rows.append({
                'name': name,
                'initials': _initials(name),
                'is_unassigned': is_unassigned,
                'recruiter_id': ('unassigned' if is_unassigned else str(entry['user'].id)),
                'counts': counts,
                'total': sum(counts.values()),
            })
        recruiter_upload_rows.sort(key=lambda r: (-r['total'], r['name'].lower()))
        for r in recruiter_upload_rows:
            r['cells'] = [r['counts'].get(d, 0) for d in activity_dates_desc]

        recruiter_upload_activity_by_date = []
        for d in activity_dates_desc:
            entries = []
            for r in recruiter_upload_rows:
                c = r['counts'].get(d, 0)
                if c > 0:
                    entries.append({
                        'name': r['name'],
                        'initials': r['initials'],
                        'is_unassigned': r['is_unassigned'],
                        'count': c,
                    })
            if entries:
                max_in_date = max(e['count'] for e in entries)
                for e in entries:
                    e['bar_pct'] = round((e['count'] / max_in_date) * 100) if max_in_date else 0
                recruiter_upload_activity_by_date.append({
                    'date': d,
                    'label': d.strftime('%d %b %Y'),
                    'entries': entries,
                })

        context['recruiter_upload_dates'] = [
            {'date': d, 'label': d.strftime('%d %b'), 'full_label': d.strftime('%d %b %Y')}
            for d in activity_dates_desc
        ]
        context['recruiter_upload_rows'] = recruiter_upload_rows
        context['recruiter_upload_activity_by_date'] = recruiter_upload_activity_by_date
        context['recruiter_upload_has_data'] = bool(recruiter_upload_rows)

        # Date range controls for the dashboard date picker
        context['activity_start_date'] = activity_start
        context['activity_end_date'] = activity_today
        context['activity_start_iso'] = activity_start.isoformat()
        context['activity_end_iso'] = activity_today.isoformat()
        context['activity_start_label'] = activity_start.strftime('%d %b %Y')
        context['activity_end_label'] = activity_today.strftime('%d %b %Y')
        if activity_start == activity_today:
            context['activity_range_label'] = activity_today.strftime('%d %b %Y')
        else:
            context['activity_range_label'] = (
                f"{activity_start.strftime('%d %b %Y')} \u2192 {activity_today.strftime('%d %b %Y')}"
            )

        _quick_ranges = [
            ('Today', today_kolkata, today_kolkata),
            ('Yesterday', today_kolkata - django_timezone.timedelta(days=1), today_kolkata - django_timezone.timedelta(days=1)),
            ('Last 7 Days', today_kolkata - django_timezone.timedelta(days=6), today_kolkata),
            ('Last 30 Days', today_kolkata - django_timezone.timedelta(days=29), today_kolkata),
        ]
        context['activity_quick_ranges'] = [
            {'label': label, 'start': s.isoformat(), 'end': e.isoformat()}
            for label, s, e in _quick_ranges
        ]

        # 9. Super Admin specific data
        if is_super_admin:
            context['pending_recruiters_count'] = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN], recruiter_status='PENDING').count()
            
        return context


class RecruiterJobsView(RecruiterRequiredMixin, TemplateView):
    template_name = 'recruiter_jobs.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        company_member = user.company_affiliations.select_related('company').first()
        company = company_member.company if company_member else None

        status_filter = self.request.GET.get('status', 'ALL').upper()

        jobs_qs = get_tenant_jobs_qs(user)

        if status_filter in ['ACTIVE', 'DRAFT', 'PAUSED', 'ON_HOLD', 'CLOSED']:
            jobs_qs = jobs_qs.filter(status=status_filter)

        context['jobs'] = jobs_qs.order_by('-created_at')
        context['company'] = company
        context['status_filter'] = status_filter
        context['active_count'] = get_tenant_jobs_qs(user).filter(status='ACTIVE').count()
        context['closed_count'] = get_tenant_jobs_qs(user).filter(status='CLOSED').count()
        return context

    def post(self, request, *args, **kwargs):
        user = request.user
        action = request.POST.get('action')
        company_member = user.company_affiliations.select_related('company').first()
        company = company_member.company if company_member else None

        if not company:
            from apps.companies.models import Company, CompanyMember
            from django.utils.text import slugify
            comp_name = f"{user.first_name or 'Recruiter'} Organization"
            company, _ = Company.objects.get_or_create(
                name=comp_name,
                defaults={'slug': slugify(f"{comp_name}-{user.id}")}
            )
            CompanyMember.objects.get_or_create(company=company, user=user, defaults={'designation': 'Recruiter'})

        if action == 'create':
            title = request.POST.get('title', '').strip()
            department = request.POST.get('department', '').strip()
            job_type = request.POST.get('job_type', 'FULL_TIME')
            location = request.POST.get('location', '').strip()
            min_exp = int(request.POST.get('min_experience') or 0)
            max_exp = int(request.POST.get('max_experience') or 1)
            min_sal = request.POST.get('min_salary') or None
            max_sal = request.POST.get('max_salary') or None
            req_skills = request.POST.get('required_skills', '').strip()
            pref_skills = request.POST.get('preferred_skills', '').strip()
            education = request.POST.get('education', '').strip()
            notice_period = int(request.POST.get('notice_period') or 30)
            description = request.POST.get('description', '').strip()
            ai_matching_enabled = request.POST.get('ai_matching_enabled') == 'on' or request.POST.get('ai_matching_enabled') == 'true'

            client_id = request.POST.get('client_id') or request.POST.get('client')
            client_obj = None
            if client_id:
                from apps.clients.models import Client
                client_obj = Client.objects.filter(id=client_id).first()

            if client_obj:
                from apps.companies.models import Company
                from django.utils.text import slugify
                comp_name = client_obj.company_name.strip()
                company_record = Company.objects.filter(name__iexact=comp_name).first()
                if not company_record:
                    base_slug = slugify(comp_name) or 'company'
                    slug = base_slug
                    counter = 1
                    while Company.objects.filter(slug=slug).exists():
                        slug = f"{base_slug}-{counter}"
                        counter += 1
                    company_record = Company.objects.create(
                        name=comp_name,
                        slug=slug,
                        industry=getattr(client_obj, 'industry', '') or 'General',
                        location=client_obj.city or 'India'
                    )
                target_company = company_record
            else:
                target_company = company

            new_job = Job.objects.create(
                company=target_company,
                client=client_obj,
                created_by=user,
                title=title,
                department=department,
                job_type=job_type,
                location=location,
                min_experience=min_exp,
                max_experience=max_exp,
                min_salary=min_sal if min_sal else None,
                max_salary=max_sal if max_sal else None,
                required_skills_text=req_skills,
                preferred_skills_text=pref_skills,
                education=education,
                notice_period=notice_period,
                description=description,
                ai_matching_enabled=ai_matching_enabled,
                status='ACTIVE'
            )

            from apps.jobs.models import JobSkill
            if req_skills:
                for sname in req_skills.split(','):
                    sname_clean = sname.strip()
                    if sname_clean:
                        JobSkill.objects.get_or_create(job=new_job, skill_name=sname_clean, defaults={'is_mandatory': True})
            if pref_skills:
                for sname in pref_skills.split(','):
                    sname_clean = sname.strip()
                    if sname_clean:
                        JobSkill.objects.get_or_create(job=new_job, skill_name=sname_clean, defaults={'is_mandatory': False})

            messages.success(request, f"Job '{title}' has been created and published successfully!")
            return redirect('frontend:recruiter_jobs')

        return redirect('frontend:recruiter_jobs')


class ParseJobDescriptionView(RecruiterRequiredMixin, View):
    """
    AJAX endpoint for uploading and parsing a Job Description document (PDF, DOC, DOCX).
    Returns extracted fields to auto-fill the Create Job Posting modal.
    """
    def post(self, request, *args, **kwargs):
        if 'jd_file' not in request.FILES:
            return JsonResponse({
                'success': False,
                'error': 'No file uploaded. Please select a PDF, DOC, or DOCX file.'
            }, status=400)

        uploaded_file = request.FILES['jd_file']
        filename = uploaded_file.name
        ext = os.path.splitext(filename)[1].lower().replace('.', '')

        if ext not in ['pdf', 'doc', 'docx']:
            return JsonResponse({
                'success': False,
                'error': 'Invalid file format. Supported formats: PDF, DOC, DOCX.'
            }, status=400)

        if uploaded_file.size > 10 * 1024 * 1024:
            return JsonResponse({
                'success': False,
                'error': 'File size exceeds maximum limit of 10 MB.'
            }, status=400)

        try:
            from apps.jobs.services import JobDescriptionParserService
            file_bytes = uploaded_file.read()
            raw_text = JobDescriptionParserService.extract_text(file_bytes, filename)

            if not raw_text or len(raw_text.strip()) < 10:
                return JsonResponse({
                    'success': False,
                    'error': 'Unable to extract automatically. Please fill the remaining fields manually.'
                })

            parsed_result = JobDescriptionParserService.parse_jd(raw_text)
            return JsonResponse(parsed_result)

        except Exception as e:
            logger.error(f"[JD PARSE ERROR] Exception parsing JD file {filename}: {e}", exc_info=True)
            return JsonResponse({
                'success': False,
                'error': 'Unable to extract automatically. Please fill the remaining fields manually.'
            })


class RecruiterCandidatesView(RecruiterRequiredMixin, TemplateView):
    template_name = 'recruiter_candidates.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        import re

        recruiter_jobs = get_tenant_jobs_qs(user).filter(status='ACTIVE').order_by('-created_at')

        job_id_param = self.request.GET.get('job_id')
        selected_job = None
        if job_id_param:
            selected_job = recruiter_jobs.filter(id=job_id_param).first()
        if not selected_job and recruiter_jobs.exists():
            selected_job = recruiter_jobs.first()

        search_query = self.request.GET.get('q', '').strip().lower()
        min_exp_param = self.request.GET.get('min_exp')
        location_param = self.request.GET.get('location', '').strip().lower()
        sort_by = self.request.GET.get('sort', 'match_desc')

        all_candidates = get_tenant_candidates_qs(user).select_related('user').prefetch_related('skills', 'educations', 'experiences')[:50]
        matched_candidates = []

        if selected_job:
            job_required_skills_list = selected_job.get_required_skills_list
            job_required_skills = {s.strip().lower() for s in job_required_skills_list if s.strip()}
            TITLE_STOP_WORDS = {'senior', 'junior', 'lead', 'manager', 'associate', 'director', 'intern', 'staff', 'principal', 'vp', 'head', 'executive', 'assistant'}
            job_title_words = set(re.findall(r'\w+', (selected_job.title or '').lower())) - TITLE_STOP_WORDS

            for cand in all_candidates:
                cand_skills = {s.skill_name.strip().lower() for s in cand.skills.all() if s.skill_name and s.skill_name.strip()}
                matched_skill_names = [s for s in job_required_skills_list if s.strip().lower() in cand_skills]
                missing_skill_names = [s for s in job_required_skills_list if s.strip().lower() not in cand_skills]

                cand_title_words = set(re.findall(r'\w+', (cand.current_designation or '').lower())) - TITLE_STOP_WORDS
                title_overlap = bool(job_title_words.intersection(cand_title_words))

                # Exclude unrelated candidates: candidate must have at least 1 matching skill OR title overlap
                if len(matched_skill_names) == 0 and not title_overlap and job_required_skills_list:
                    continue

                if search_query:
                    c_text = f"{(cand.full_name or '')} {(cand.user.email or '')} {(cand.current_designation or '')} {(cand.location or '')} {' '.join(cand_skills)}".lower()
                    if search_query not in c_text:
                        continue

                if min_exp_param:
                    try:
                        if cand.total_experience < float(min_exp_param):
                            continue
                    except ValueError:
                        pass

                if location_param and location_param not in (cand.location or '').lower():
                    continue

                total_req = len(job_required_skills_list)
                if total_req > 0:
                    base_calc = int((len(matched_skill_names) / total_req) * 80)
                    score = min(100, base_calc + (20 if title_overlap else 0))
                else:
                    score = cand.ats_score or 75

                if score >= 80:
                    match_label = 'Excellent Match'
                    badge_class = 'bg-success text-white'
                elif score >= 60:
                    match_label = 'Good Match'
                    badge_class = 'bg-warning text-dark'
                else:
                    match_label = 'Moderate Match'
                    badge_class = 'bg-secondary text-white'

                matched_candidates.append({
                    'candidate': cand,
                    'job': selected_job,
                    'match_score': score,
                    'matched_skills': matched_skill_names,
                    'missing_skills': missing_skill_names,
                    'match_label': match_label,
                    'badge_class': badge_class,
                })

        if sort_by == 'match_desc':
            matched_candidates.sort(key=lambda x: x['match_score'], reverse=True)
        elif sort_by == 'match_asc':
            matched_candidates.sort(key=lambda x: x['match_score'])
        elif sort_by == 'exp_desc':
            matched_candidates.sort(key=lambda x: float(x['candidate'].total_experience or 0), reverse=True)

        context['recruiter_jobs'] = recruiter_jobs
        context['selected_job'] = selected_job
        context['candidates'] = matched_candidates
        context['search_query'] = search_query
        context['selected_job_id'] = str(selected_job.id) if selected_job else ''
        return context

class AdminDashboardView(SuperAdminRequiredMixin, TemplateView):
    template_name = 'recruiter_dashboard.html'
    
    def get(self, request, *args, **kwargs):
        return redirect('frontend:recruiter_dashboard')
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.now().date()
        context['open_jobs'] = Job.objects.filter(status='ACTIVE').count()
        context['candidates_added'] = CandidateProfile.objects.count()
        context['interviews_scheduled'] = Interview.objects.count()
        context['placements'] = Application.objects.filter(stage__in=['ACCEPTED', 'JOINED', 'HIRED', 'OFFER_STAGE']).count()
        context['duplicates_found'] = DuplicateResumeLog.objects.count()
        context['resumes_uploaded_today'] = CandidateProfile.objects.filter(created_at__date=today).count()
        context['recent_applicants'] = Application.objects.select_related('candidate__user', 'job').order_by('-created_at')[:10]
        context['total_users'] = User.objects.count()
        context['total_recruiters'] = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN]).count()
        context['pending_recruiters_count'] = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN], recruiter_status='PENDING').count()
        
        pending_qs = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN], recruiter_status='PENDING').order_by('-created_at')[:5]
        pending_list = []
        for u in pending_qs:
            cm = u.company_affiliations.select_related('company').first()
            comp = cm.company if cm else None
            pending_list.append({
                'user': u,
                'company_name': comp.name if comp else "Company",
                'company_industry': comp.industry if comp else "Technology"
            })
        context['pending_recruiters'] = pending_list
        return context


class AdminRecruiterApprovalsView(SuperAdminRequiredMixin, TemplateView):
    template_name = 'admin_recruiter_approvals.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        status_filter = self.request.GET.get('status', 'PENDING').upper()
        if status_filter not in ['PENDING', 'ACTIVE', 'REJECTED', 'SUSPENDED', 'ALL']:
            status_filter = 'PENDING'

        recruiter_qs = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN]).order_by('-created_at')
        if status_filter != 'ALL':
            recruiter_qs = recruiter_qs.filter(recruiter_status=status_filter)

        recruiter_list = []
        for u in recruiter_qs:
            cm = u.company_affiliations.select_related('company').first()
            comp = cm.company if cm else None
            recruiter_list.append({
                'user': u,
                'company_name': comp.name if comp else (u.first_name + " Company" if u.first_name else "Company"),
                'company_website': comp.website if comp else '',
                'company_industry': comp.industry if comp else '',
                'company_size': comp.employee_count if comp else ''
            })

        context['recruiters'] = recruiter_list
        context['status_filter'] = status_filter
        context['pending_count'] = User.objects.filter(role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN], recruiter_status='PENDING').count()
        return context

    def post(self, request, *args, **kwargs):
        user_id = request.POST.get('user_id')
        action = request.POST.get('action')

        if not user_id or not action:
            messages.error(request, "Invalid request parameters.")
            return redirect('frontend:admin_recruiter_approvals')

        target_user = get_object_or_404(User, pk=user_id, role__in=[User.Role.RECRUITER, User.Role.COMPANY_ADMIN])

        from django.urls import reverse

        if action in ['approve', 'reactivate']:
            target_user.recruiter_status = User.RecruiterStatus.ACTIVE
            target_user.is_active = True
            target_user.save()
            msg_action = "Reactivated" if action == 'reactivate' else "Approved"
            messages.success(request, f"{msg_action} recruiter {target_user.email} successfully. Account is now ACTIVE.")

            if action == 'approve':
                try:
                    from django.utils import timezone
                    from apps.accounts.services.email_service import send_recruiter_approval_emails

                    cm = target_user.company_affiliations.select_related('company').first()
                    comp_name = cm.company.name if cm else "your company"
                    login_url = request.build_absolute_uri('/accounts/login/employer/')
                    appr_time = timezone.now().strftime('%Y-%m-%d %H:%M:%S UTC')

                    send_recruiter_approval_emails(
                        recruiter_email=target_user.email,
                        company_name=comp_name,
                        approval_timestamp=appr_time,
                        login_url=login_url
                    )
                except Exception as e:
                    logger.error(f"Error sending approval email to {target_user.email}: {e}")

            return redirect(f"{reverse('frontend:admin_recruiter_approvals')}?status=ACTIVE")

        elif action == 'reject':
            target_user.recruiter_status = User.RecruiterStatus.REJECTED
            target_user.is_active = False
            target_user.save()
            messages.warning(request, f"Rejected recruiter {target_user.email}. Verification status set to REJECTED.")

            try:
                from django.utils import timezone
                from apps.accounts.services.email_service import send_recruiter_rejection_emails

                cm = target_user.company_affiliations.select_related('company').first()
                comp_name = cm.company.name if cm else "your company"
                rej_time = timezone.now().strftime('%Y-%m-%d %H:%M:%S UTC')

                send_recruiter_rejection_emails(
                    recruiter_email=target_user.email,
                    company_name=comp_name,
                    rejection_timestamp=rej_time
                )
            except Exception as e:
                logger.error(f"Error sending rejection email to {target_user.email}: {e}")

            return redirect(f"{reverse('frontend:admin_recruiter_approvals')}?status=REJECTED")

        elif action == 'suspend':
            target_user.recruiter_status = User.RecruiterStatus.SUSPENDED
            target_user.is_active = False
            target_user.save()
            messages.info(request, f"Suspended recruiter {target_user.email}. Account status set to SUSPENDED.")
            return redirect(f"{reverse('frontend:admin_recruiter_approvals')}?status=SUSPENDED")

        return redirect('frontend:admin_recruiter_approvals')


class HireNestIntegrationError(Exception):
    """Base error for the server-to-server HireNest admin API integration."""


class HireNestAPIAuthError(HireNestIntegrationError):
    """The HireNest admin API rejected TalentVault's credentials (HTTP 401/403)."""


class HireNestAPIUnavailable(HireNestIntegrationError):
    """The HireNest admin API could not be reached or returned an invalid response."""


class HireNestAdminAPIMixin:
    """
    Shared helpers for the secure server-to-server HireNest admin API.

    TalentVault and HireNest keep separate databases. Views using this mixin
    never read or write HireNest records directly; they call the authenticated
    HireNest admin API server-side using a shared secret that is read from the
    server environment and never exposed to the browser.
    """
    api_timeout = 15

    def _api_base(self):
        # Normalize the configured base URL so stray whitespace or a missing
        # scheme cannot turn into a misleading "API unavailable" error.
        base = (getattr(settings, 'HIRENEST_API_BASE_URL', '') or '').strip()
        if base and not base.lower().startswith(('http://', 'https://')):
            base = 'https://' + base
        return base.rstrip('/')

    def _api_key(self):
        return (getattr(settings, 'HIRENEST_ADMIN_API_KEY', '') or '').strip()

    def _public_base_url(self):
        base = (getattr(settings, 'HIRENEST_PUBLIC_BASE_URL', '') or '').strip()
        if not base:
            base = self._api_base()
        return base.rstrip('/')

    def _job_public_url(self, job):
        job_id = job.get('id') if isinstance(job, dict) else getattr(job, 'id', None)
        if not job_id:
            return ''
        return f"{self._public_base_url()}/jobs/{job_id}/"

    def _api_configured(self):
        return bool(self._api_base() and self._api_key())

    def _missing_config(self):
        missing = []
        if not self._api_base():
            missing.append('HIRENEST_API_BASE_URL')
        if not self._api_key():
            missing.append('HIRENEST_ADMIN_API_KEY')
        return missing

    def _api_headers(self):
        # The shared secret is sent only in this server-side request header.
        # It is never logged, rendered, or returned to the browser.
        return {
            'X-HireNest-Admin-Key': self._api_key(),
            'Accept': 'application/json',
        }

    def _raise_for_api_status(self, response, context, url=''):
        if response.status_code in (401, 403):
            logger.error(
                "HireNest admin API authentication failed (status=%s, context=%s, url=%s)",
                response.status_code, context, url,
            )
            raise HireNestAPIAuthError()
        if response.status_code >= 400:
            # Include a short body snippet so a wrong URL/endpoint (e.g. an HTML
            # 404) is obvious in the backend logs instead of just "unavailable".
            body = (getattr(response, 'text', '') or '')[:200].replace('\n', ' ')
            logger.error(
                "HireNest admin API error (status=%s, context=%s, url=%s, body=%s)",
                response.status_code, context, url, body,
            )
            raise HireNestAPIUnavailable()


class HirenestEmployerApprovalsView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, TemplateView):
    """
    Admin-only HireNest Australia employer approvals.

    TalentVault and HireNest keep separate databases. This view never reads or
    writes HireNest employer records directly; it calls the authenticated
    HireNest admin API server-side using a shared secret that is read from the
    server environment and never exposed to the browser. The existing
    TalentVault recruiter approvals flow is untouched.
    """
    template_name = 'admin_hirenest_employer_approvals.html'
    allowed_statuses = ['PENDING', 'ACTIVE', 'REJECTED', 'SUSPENDED', 'ALL']

    def _fetch_employers(self, status_filter):
        import requests
        url = f"{self._api_base()}/api/admin/employer-approvals/?status={status_filter}"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=list status=%s, url=%s): %s",
                status_filter, url, exc,
            )
            raise HireNestAPIUnavailable()

        self._raise_for_api_status(response, f"list status={status_filter}", url)

        try:
            payload = response.json()
        except ValueError:
            logger.error("HireNest admin API returned invalid JSON (context=list status=%s)", status_filter)
            raise HireNestAPIUnavailable()
        return payload.get('employers', [])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        status_filter = self.request.GET.get('status', 'PENDING').upper()
        if status_filter not in self.allowed_statuses:
            status_filter = 'PENDING'

        context['status_filter'] = status_filter
        context['hirenest_configured'] = self._api_configured()
        context['hirenest_missing_config'] = self._missing_config()
        context['employers'] = []
        context['integration_error'] = ''
        context['pending_count'] = 0

        if context['hirenest_configured']:
            try:
                context['employers'] = self._fetch_employers(status_filter)
                if status_filter == 'PENDING':
                    context['pending_count'] = len(context['employers'])
                else:
                    try:
                        context['pending_count'] = len(self._fetch_employers('PENDING'))
                    except HireNestIntegrationError:
                        context['pending_count'] = 0
            except HireNestAPIAuthError:
                context['integration_error'] = (
                    "HireNest integration authentication failed. "
                    "Please verify HIRENEST_ADMIN_API_KEY on the server."
                )
            except HireNestIntegrationError:
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )
            except Exception:
                logger.error("Unexpected HireNest employer approvals integration error")
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )
        return context

    def post(self, request, *args, **kwargs):
        user_id = request.POST.get('user_id')
        action = request.POST.get('action')
        status_filter = request.POST.get('status', 'PENDING').upper()
        if status_filter not in self.allowed_statuses:
            status_filter = 'PENDING'

        redirect_url = f"{reverse('frontend:admin_hirenest_employer_approvals')}?status={status_filter}"

        if not user_id or not action:
            messages.error(request, "Invalid request parameters.")
            return redirect(redirect_url)

        if not self._api_configured():
            messages.error(request, "The HireNest Australia integration is not configured.")
            return redirect(redirect_url)

        import requests
        url = f"{self._api_base()}/api/admin/employer-approvals/{user_id}/"
        try:
            response = requests.post(
                url, json={'action': action}, headers=self._api_headers(), timeout=self.api_timeout
            )
        except requests.exceptions.RequestException:
            logger.error("HireNest admin API unavailable (context=action=%s)", action)
            messages.error(request, "HireNest API unavailable. Please try again later.")
            return redirect(redirect_url)

        if response.status_code in (401, 403):
            logger.error(
                "HireNest admin API authentication failed (status=%s, context=action=%s)",
                response.status_code, action,
            )
            messages.error(
                request,
                "HireNest integration authentication failed. "
                "Please verify the server configuration."
            )
        elif response.status_code == 200:
            try:
                message = response.json().get('message', 'Employer updated.')
            except ValueError:
                message = 'Employer updated.'
            messages.success(request, message)
        else:
            try:
                detail = response.json().get('error', '')
            except Exception:
                detail = response.text[:200]
            messages.error(
                request,
                f"HireNest rejected the request: {detail or response.status_code}"
            )

        return redirect(redirect_url)


HIRENEST_JOB_FIELDS = [
    'title', 'company_name', 'location', 'country', 'state', 'city',
    'department', 'job_type', 'work_mode', 'status', 'min_experience',
    'max_experience', 'min_salary', 'max_salary', 'currency', 'salary_period',
    'required_skills_text', 'preferred_skills_text', 'description',
]


def _hirenest_job_payload(request):
    """
    Build the JSON payload sent to the HireNest admin jobs API.

    Uses explicitly provided currency as the source of truth. If no currency
    was selected, applies a sensible country-based default: USA -> USD,
    Australia -> AUD.
    """
    payload = {field: (request.POST.get(field) or '').strip() for field in HIRENEST_JOB_FIELDS}

    currency = (payload.get('currency') or '').strip().upper()
    if not currency:
        derived_location = payload.get('location') or ', '.join(
            part for part in (payload.get('city'), payload.get('state'), payload.get('country')) if part
        )
        payload['currency'] = default_currency_for_country(payload.get('country'), derived_location)
    else:
        payload['currency'] = currency

    if not payload.get('salary_period'):
        payload['salary_period'] = DEFAULT_SALARY_PERIOD
    if not payload.get('location'):
        payload['location'] = ', '.join(
            part for part in (payload.get('city'), payload.get('state'), payload.get('country')) if part
        )

    return payload


def _normalize_hirenest_job(job):
    """
    Return a copy of a HireNest job dict with worldwide fields populated.

    Legacy HireNest postings only carry ``location`` (an Australian city/state
    string). This fills in the newer fields so the edit form renders sensible
    defaults without mutating the shared list entry.
    """
    normalized = dict(job) if isinstance(job, dict) else dict(job or {})

    if not normalized.get('country') and not normalized.get('city') and not normalized.get('state'):
        loc = (normalized.get('location') or '').strip()
        parts = [p.strip() for p in loc.split(',') if p.strip()] if loc else []
        if len(parts) >= 3:
            normalized['city'] = parts[0]
            normalized['state'] = parts[1]
            normalized['country'] = parts[2]
        elif len(parts) == 2:
            normalized['city'] = parts[0]
            normalized['country'] = parts[1]
        elif len(parts) == 1:
            if parts[0] in COUNTRY_CURRENCY_MAP:
                normalized['country'] = parts[0]
            else:
                loc_lower = parts[0].lower()
                if any(c in loc_lower for c in ('usa', 'united states', 'new york', 'california', 'texas', 'san francisco')):
                    normalized['country'] = 'United States'
                    normalized['city'] = parts[0]
                else:
                    normalized['country'] = 'Australia'
                    normalized['city'] = parts[0]
        else:
            normalized['country'] = 'Australia'
            normalized['city'] = normalized.get('location') or ''

    c = normalized.get('country') or ''
    if c.lower() in ('usa', 'us', 'united states of america'):
        normalized['country'] = 'United States'
    elif c.lower() in ('aus', 'au'):
        normalized['country'] = 'Australia'

    if not normalized.get('currency'):
        normalized['currency'] = default_currency_for_country(
            normalized.get('country'), normalized.get('location')
        )
    if not normalized.get('salary_period'):
        normalized['salary_period'] = DEFAULT_SALARY_PERIOD

    return normalized


class HirenestAdminJobsView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, TemplateView):
    """
    Admin Portal management for HireNest Australia jobs.

    Admins can create/post HireNest Australia jobs and manage the postings they
    created. All reads and writes go through the authenticated HireNest admin
    API, so external employer postings are never touched and TalentVault India
    jobs are never mixed into HireNest.
    """
    template_name = 'admin_hirenest_jobs.html'
    allowed_statuses = ['DRAFT', 'ACTIVE', 'PAUSED', 'ON_HOLD', 'CLOSED', 'ALL']

    def _fetch_jobs(self, status_filter):
        import requests
        url = f"{self._api_base()}/api/admin/jobs/?status={status_filter}"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=jobs list status=%s, url=%s): %s",
                status_filter, url, exc,
            )
            raise HireNestAPIUnavailable()
        self._raise_for_api_status(response, f"jobs list status={status_filter}", url)
        try:
            return response.json().get('jobs', [])
        except ValueError:
            body = (getattr(response, 'text', '') or '')[:200].replace('\n', ' ')
            logger.error(
                "HireNest admin API returned invalid JSON (context=jobs list status=%s, url=%s, body=%s)",
                status_filter, url, body,
            )
            raise HireNestAPIUnavailable()

    def _job_choices(self):
        return {
            'job_types': Job._meta.get_field('job_type').choices,
            'work_modes': Job._meta.get_field('work_mode').choices,
            'job_statuses': Job._meta.get_field('status').choices,
            'currencies': CURRENCY_CHOICES,
            'countries': COUNTRY_CHOICES,
            'salary_periods': SALARY_PERIOD_CHOICES,
            'country_currency_map': COUNTRY_CURRENCY_MAP,
            'default_currency': DEFAULT_CURRENCY,
            'default_salary_period': DEFAULT_SALARY_PERIOD,
        }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        status_filter = self.request.GET.get('status', 'ALL').upper()
        if status_filter not in self.allowed_statuses:
            status_filter = 'ALL'

        context.update({
            'status_filter': status_filter,
            'hirenest_configured': self._api_configured(),
            'hirenest_missing_config': self._missing_config(),
            'hirenest_public_base': self._public_base_url(),
            'jobs': [],
            'integration_error': '',
            'edit_job': None,
            'form_values': {},
        })
        context.update(self._job_choices())

        if context['hirenest_configured']:
            try:
                context['jobs'] = self._fetch_jobs(status_filter)
            except HireNestAPIAuthError:
                context['integration_error'] = (
                    "HireNest integration authentication failed. "
                    "Please verify HIRENEST_ADMIN_API_KEY on the server."
                )
            except HireNestIntegrationError:
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )
            except Exception:
                logger.error("Unexpected HireNest admin jobs integration error")
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )

        for job in context['jobs']:
            job['share_url'] = self._job_public_url(job)

        edit_id = self.request.GET.get('edit')
        if edit_id:
            for job in context['jobs']:
                if str(job.get('id')) == str(edit_id):
                    context['edit_job'] = _normalize_hirenest_job(job)
                    break

        return context

    def post(self, request, *args, **kwargs):
        if not self._api_configured():
            messages.error(request, "The HireNest Australia integration is not configured.")
            return redirect(reverse('frontend:admin_hirenest_jobs'))

        payload = _hirenest_job_payload(request)
        import requests
        url = f"{self._api_base()}/api/admin/jobs/"
        try:
            response = requests.post(
                url, json=payload, headers=self._api_headers(), timeout=self.api_timeout
            )
        except requests.exceptions.RequestException as exc:
            logger.error("HireNest admin API request failed (context=job create, url=%s): %s", url, exc)
            messages.error(request, "HireNest API unavailable. Please try again later.")
            return redirect(reverse('frontend:admin_hirenest_jobs'))

        if response.status_code in (401, 403):
            logger.error("HireNest admin API authentication failed (context=job create, url=%s)", url)
            messages.error(
                request,
                "HireNest integration authentication failed. Please verify the server configuration."
            )
        elif response.status_code in (200, 201):
            try:
                message = response.json().get('message', 'Job posted to HireNest Australia.')
            except ValueError:
                message = 'Job posted to HireNest Australia.'
            messages.success(request, message)
        else:
            try:
                detail = response.json().get('error', '')
            except Exception:
                detail = response.text[:200]
            logger.error(
                "HireNest admin API rejected job create (status=%s, url=%s): %s",
                response.status_code, url, detail,
            )
            messages.error(request, f"HireNest rejected the job: {detail or response.status_code}")

        return redirect(reverse('frontend:admin_hirenest_jobs'))


class HirenestAdminJobDetailView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, View):
    """
    Admin Portal update/delete/lifecycle actions for a HireNest admin job.

    Only postings owned by the HireNest admin can be changed; the HireNest API
    rejects attempts to modify external employer postings.
    """

    def post(self, request, job_id, *args, **kwargs):
        action = (request.POST.get('action') or 'update').strip().lower()
        status_filter = request.POST.get('status', 'ALL').upper()
        if status_filter not in HirenestAdminJobsView.allowed_statuses:
            status_filter = 'ALL'
        redirect_url = f"{reverse('frontend:admin_hirenest_jobs')}?status={status_filter}"

        if not self._api_configured():
            messages.error(request, "The HireNest Australia integration is not configured.")
            return redirect(redirect_url)

        import requests
        url = f"{self._api_base()}/api/admin/jobs/{job_id}/"
        try:
            if action == 'delete':
                response = requests.delete(url, headers=self._api_headers(), timeout=self.api_timeout)
            elif action in ('publish', 'pause', 'close', 'reopen', 'on_hold', 'hold'):
                response = requests.post(
                    url, json={'action': action}, headers=self._api_headers(), timeout=self.api_timeout
                )
            else:
                payload = _hirenest_job_payload(request)
                response = requests.put(
                    url, json=payload, headers=self._api_headers(), timeout=self.api_timeout
                )
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=job action=%s, url=%s): %s",
                action, url, exc,
            )
            messages.error(request, "HireNest API unavailable. Please try again later.")
            return redirect(redirect_url)

        if response.status_code in (401, 403):
            logger.error(
                "HireNest admin API authentication failed (context=job action=%s, url=%s)",
                action, url,
            )
            messages.error(
                request,
                "HireNest integration authentication failed. Please verify the server configuration."
            )
        elif response.status_code in (200, 201):
            try:
                message = response.json().get('message', 'HireNest job updated.')
            except ValueError:
                message = 'HireNest job updated.'
            messages.success(request, message)
        else:
            try:
                detail = response.json().get('error', '')
            except Exception:
                detail = response.text[:200]
            logger.error(
                "HireNest admin API rejected job action (action=%s, status=%s, url=%s): %s",
                action, response.status_code, url, detail,
            )
            messages.error(request, f"HireNest rejected the request: {detail or response.status_code}")

        return redirect(redirect_url)


class HirenestAdminCandidatesView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, TemplateView):
    """
    Admin Portal read-only view of HireNest candidate applications and parser-imported candidates.

    TalentVault and HireNest keep separate databases. This view never reads or
    writes candidate records directly; it lists applications and candidates through the
    authenticated HireNest admin API. The shared secret is sent only server-side
    and never reaches the browser.
    """
    template_name = 'admin_hirenest_candidates.html'
    allowed_statuses = ['APPLIED', 'UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'SELECTED', 'REJECTED', 'ALL']

    def _fetch_applications(self, status_filter, job_filter, query):
        import requests
        from urllib.parse import urlencode
        params = {'status': status_filter}
        if job_filter:
            params['job'] = job_filter
        if query:
            params['q'] = query
        url = f"{self._api_base()}/api/admin/applications/?{urlencode(params)}"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=applications list, url=%s): %s",
                url, exc,
            )
            raise HireNestAPIUnavailable()

        self._raise_for_api_status(response, 'applications list', url)
        try:
            return response.json().get('applications', [])
        except ValueError:
            body = (getattr(response, 'text', '') or '')[:200].replace('\n', ' ')
            logger.error(
                "HireNest admin API returned invalid JSON (context=applications list, url=%s, body=%s)",
                url, body,
            )
            raise HireNestAPIUnavailable()

    def _fetch_parser_candidates(self, query):
        import requests
        from urllib.parse import urlencode
        params = {'source': 'RESUME_PARSER'}
        if query:
            params['q'] = query
        url = f"{self._api_base()}/api/admin/candidates/?{urlencode(params)}"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=parser candidates list, url=%s): %s",
                url, exc,
            )
            return []
        if response.status_code >= 400:
            return []
        try:
            return response.json().get('candidates', [])
        except ValueError:
            return []

    def _fetch_jobs(self):
        import requests
        url = f"{self._api_base()}/api/admin/jobs/?status=ALL"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=jobs list for filter, url=%s): %s",
                url, exc,
            )
            raise HireNestAPIUnavailable()

        self._raise_for_api_status(response, 'jobs list for filter', url)
        try:
            return response.json().get('jobs', [])
        except ValueError:
            logger.error("HireNest admin API returned invalid JSON (context=jobs list for filter)")
            raise HireNestAPIUnavailable()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        status_filter = self.request.GET.get('status', 'ALL').upper()
        if status_filter not in self.allowed_statuses:
            status_filter = 'ALL'
        job_filter = (self.request.GET.get('job') or '').strip()
        query = (self.request.GET.get('q') or '').strip()

        context.update({
            'status_filter': status_filter,
            'job_filter': job_filter,
            'query': query,
            'hirenest_configured': self._api_configured(),
            'hirenest_missing_config': self._missing_config(),
            'candidates': [],
            'parser_candidates': [],
            'jobs': [],
            'integration_error': '',
        })

        if context['hirenest_configured']:
            try:
                context['candidates'] = self._fetch_applications(status_filter, job_filter, query)
                context['parser_candidates'] = self._fetch_parser_candidates(query)
                context['jobs'] = self._fetch_jobs()
            except HireNestAPIAuthError:
                context['integration_error'] = (
                    "HireNest integration authentication failed. "
                    "Please verify HIRENEST_ADMIN_API_KEY on the server."
                )
            except HireNestIntegrationError:
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )
            except Exception:
                logger.error("Unexpected HireNest admin candidates integration error")
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )

        return context


class HirenestAdminCandidateDetailView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, TemplateView):
    """
    Admin Portal read-only detail for a single HireNest candidate application.
    """
    template_name = 'admin_hirenest_candidate_detail.html'

    def _fetch_application(self, application_id):
        import requests
        url = f"{self._api_base()}/api/admin/applications/{application_id}/"
        try:
            response = requests.get(url, headers=self._api_headers(), timeout=self.api_timeout)
        except requests.exceptions.RequestException as exc:
            logger.error(
                "HireNest admin API request failed (context=application detail, url=%s): %s",
                url, exc,
            )
            raise HireNestAPIUnavailable()

        self._raise_for_api_status(response, 'application detail', url)
        try:
            return response.json().get('application', {})
        except ValueError:
            body = (getattr(response, 'text', '') or '')[:200].replace('\n', ' ')
            logger.error(
                "HireNest admin API returned invalid JSON (context=application detail, url=%s, body=%s)",
                url, body,
            )
            raise HireNestAPIUnavailable()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        application_id = self.kwargs.get('application_id')
        context.update({
            'application': None,
            'hirenest_configured': self._api_configured(),
            'hirenest_missing_config': self._missing_config(),
            'integration_error': '',
        })

        if context['hirenest_configured']:
            try:
                context['application'] = self._fetch_application(application_id)
            except HireNestAPIAuthError:
                context['integration_error'] = (
                    "HireNest integration authentication failed. "
                    "Please verify HIRENEST_ADMIN_API_KEY on the server."
                )
            except HireNestIntegrationError:
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )
            except Exception:
                logger.error("Unexpected HireNest admin candidate detail integration error")
                context['integration_error'] = (
                    "HireNest API unavailable. Please try again later, "
                    "or verify the integration configuration."
                )

        return context


class HirenestCandidateParserView(SuperAdminRequiredMixin, HireNestAdminAPIMixin, TemplateView):
    """
    HireNest Candidate Parser view in TalentVault Admin Portal.
    
    Reuses TalentVault's existing resume parsing engine (OCR, Parseora, extraction logic)
    to parse an uploaded CV without saving into TalentVault India's database.
    Allows recruiter to review/edit parsed details before confirming.
    On confirmation, creates the candidate profile in the HireNest database only
    via the secure HireNest admin API.
    """
    template_name = 'admin_hirenest_candidate_parser.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update({
            'hirenest_configured': self._api_configured(),
            'hirenest_missing_config': self._missing_config(),
        })
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get('action') or request.GET.get('action')
        
        # Step 1: Parse uploaded resume file using TalentVault parsing engine (no DB save)
        if action == 'parse_resume':
            file_obj = request.FILES.get('resume_file')
            if not file_obj:
                return JsonResponse({'success': False, 'message': 'No resume file uploaded.'}, status=400)
            
            try:
                from apps.candidates.utils import parse_resume_via_parseora
                from services.resume_intelligence import ResumeIntelligenceService

                filename = file_obj.name
                file_bytes = file_obj.read()

                # Run OCR / text extraction pipeline
                ocr_result = ResumeIntelligenceService.run_ocr_pipeline(file_bytes, filename)
                resume_text = ocr_result.get('text', '')

                # Run structured parser
                parsed_data = parse_resume_via_parseora(file_bytes, filename, raw_text=resume_text)
                personal = parsed_data.get('personal_info', {})
                
                extracted = {
                    "full_name": personal.get('name') or ocr_result.get('largest_bold_name') or 'Candidate',
                    "email": personal.get('email') or '',
                    "phone_number": personal.get('phone') or '',
                    "location": personal.get('location') or 'Australia',
                    "current_company": personal.get('current_company') or '',
                    "current_designation": personal.get('current_designation') or '',
                    "total_experience": personal.get('total_experience') or 0.0,
                    "summary": parsed_data.get('summary') or '',
                    "skills": ", ".join(parsed_data.get('skills', [])),
                    "linkedin_url": personal.get('linkedin_url') or '',
                    "portfolio_url": personal.get('portfolio_url') or '',
                    "notice_period": 30,
                    "experiences": parsed_data.get('experience', []),
                    "educations": parsed_data.get('education', []),
                }
                
                return JsonResponse({
                    "success": True,
                    "parsed_data": extracted,
                    "message": "Resume successfully parsed. Please review details before confirming."
                })
            except Exception as exc:
                logger.error(f"HireNest Candidate Parser extraction error: {exc}")
                return JsonResponse({
                    "success": False,
                    "message": f"Resume parsing failed: {str(exc)}"
                }, status=500)

        # Step 2: Confirm and create candidate in HireNest database via secure API
        elif action == 'confirm_create':
            if not self._api_configured():
                return JsonResponse({'success': False, 'message': 'HireNest integration is not configured.'}, status=400)
            
            payload = {
                "full_name": request.POST.get('full_name', '').strip(),
                "email": request.POST.get('email', '').strip(),
                "phone_number": request.POST.get('phone_number', '').strip(),
                "location": request.POST.get('location', '').strip(),
                "current_company": request.POST.get('current_company', '').strip(),
                "current_designation": request.POST.get('current_designation', '').strip(),
                "total_experience": request.POST.get('total_experience') or 0.0,
                "summary": request.POST.get('summary', '').strip(),
                "skills": request.POST.get('skills', '').strip(),
                "linkedin_url": request.POST.get('linkedin_url', '').strip(),
                "portfolio_url": request.POST.get('portfolio_url', '').strip(),
                "notice_period": request.POST.get('notice_period') or 30,
                "ignore_duplicate": request.POST.get('ignore_duplicate', 'false')
            }
            
            if not payload['email']:
                return JsonResponse({'success': False, 'message': 'Candidate email is required.'}, status=400)
                
            url = f"{self._api_base()}/api/admin/candidates/"
            try:
                import requests
                response = requests.post(url, json=payload, headers=self._api_headers(), timeout=self.api_timeout)
                try:
                    data = response.json()
                except Exception:
                    data = {"success": False, "message": response.text[:200]}
                
                if response.status_code == 200 and data.get('success'):
                    return JsonResponse({
                        "success": True,
                        "candidate_id": data.get('candidate_id'),
                        "message": "Candidate profile successfully created in the HireNest database!"
                    })
                elif response.status_code == 400 and data.get('stage') == 'duplicate':
                    return JsonResponse(data, status=400)
                else:
                    return JsonResponse({
                        "success": False,
                        "message": data.get('message', f"HireNest API error ({response.status_code})")
                    }, status=response.status_code)
            except Exception as exc:
                logger.error(f"HireNest candidate creation API error: {exc}")
                return JsonResponse({
                    "success": False,
                    "message": f"HireNest API unavailable: {str(exc)}"
                }, status=500)
                
        return JsonResponse({'success': False, 'message': 'Invalid action.'}, status=400)


class JobActionView(RecruiterRequiredMixin, View):
    def post(self, request, pk, action):
        job = get_object_or_404(get_tenant_jobs_qs(request.user), pk=pk)
        if action == 'publish':
            job.status = 'ACTIVE'
        elif action == 'pause':
            job.status = 'PAUSED'
        elif action == 'on_hold':
            job.status = 'ON_HOLD'
        elif action == 'close':
            job.status = 'CLOSED'
            from django.utils import timezone
            job.closed_at = timezone.now()
            job.closed_by = request.user
        elif action == 'reopen':
            job.status = 'ACTIVE'
            job.closed_at = None
            job.closed_by = None
        elif action == 'clone':
            # Need to clone without mutating original job's PK
            new_job = Job.objects.get(pk=pk)
            new_job.pk = None
            new_job.title = f"Copy of {job.title}"
            new_job.status = 'DRAFT'
            new_job.closed_at = None
            new_job.closed_by = None
            new_job.created_by = request.user
            new_job.updated_by = request.user
            new_job.save()
            return redirect('frontend:job_edit', pk=new_job.pk)
        job.save()
        referer = request.META.get('HTTP_REFERER')
        if referer and ('recruiter/jobs' in referer or 'jobs' in referer):
            return redirect(referer)
        if not is_admin_user(request.user) and getattr(request.user, 'role', None) in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
            return redirect('frontend:recruiter_jobs')
        return redirect('frontend:jobs')

INTERNAL_COMPANY_NAME = 'Internal / TalentVault'


def _canonical_company_name(raw_name):
    """
    Normalize a raw client/company name into a canonical display name.

    Known brand variants (Lumax*, Prince*) are merged into a single identity;
    every other name is returned trimmed so that only casing/spacing
    differences are normalized away when grouping.
    """
    name = (raw_name or '').strip()
    low = name.lower()
    if 'lumax' in low:
        return 'Lumax Group'
    if 'prince' in low:
        return 'Prince Pipes'
    return name


def _job_group_name(job):
    """
    Canonical company name used to group a job on the main dashboard.

    Jobs linked to an explicit client are grouped under that client's
    normalized company name. Jobs without an explicit client are grouped under
    the internal TalentVault label so external client companies stand out.
    """
    if job.client is not None:
        client_name = (job.client.company_name or '').strip()
        if client_name:
            return _canonical_company_name(client_name)
    return INTERNAL_COMPANY_NAME


def _build_company_summary(jobs_qs):
    """
    Consolidate visible jobs into per-company rows for the main dashboard.

    Groups jobs by their canonical client/company name (merging Lumax* and
    Prince* variants plus casing/spacing differences), aggregates the status,
    priority and candidate counts, and assigns each group a URL-safe slug id.
    """
    from django.utils.text import slugify

    AVATAR_PALETTE = [
        ('#dbeafe', '#2563eb'),
        ('#dcfce7', '#16a34a'),
        ('#fee2e2', '#dc2626'),
        ('#fef3c7', '#d97706'),
        ('#ede9fe', '#7c3aed'),
        ('#cffafe', '#0891b2'),
        ('#fce7f3', '#db2777'),
        ('#e2e8f0', '#475569'),
    ]

    jobs = list(
        jobs_qs.select_related('company', 'client')
        .annotate(app_count=Count('applications', distinct=True))
        .order_by('-created_at')
    )

    groups = {}
    for job in jobs:
        name = _job_group_name(job)
        key = name.strip().lower()
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                'key': key,
                'name': name,
                'is_internal': key == INTERNAL_COMPANY_NAME.lower(),
                'jobs': [],
                'open_count': 0,
                'on_hold_count': 0,
                'draft_count': 0,
                'closed_count': 0,
                'high_count': 0,
                'low_count': 0,
                'candidates_count': 0,
                'total_jobs': 0,
            }
        group['jobs'].append(job)
        group['total_jobs'] += 1

        status = job.status
        if status == Job.JobStatus.ACTIVE:
            group['open_count'] += 1
        elif status == Job.JobStatus.ON_HOLD:
            group['on_hold_count'] += 1
        elif status == Job.JobStatus.DRAFT:
            group['draft_count'] += 1
        elif status == Job.JobStatus.CLOSED:
            group['closed_count'] += 1

        if job.priority == Job.Priority.HIGH:
            group['high_count'] += 1
        else:
            group['low_count'] += 1

        group['candidates_count'] += (job.app_count or 0)

    def _initials(name):
        parts = [p for p in name.split() if p]
        if not parts:
            return (name[:2].upper()) if name else '?'
        if len(parts) == 1:
            return parts[0][:2].upper()
        return (parts[0][0] + parts[1][0]).upper()

    companies = []
    used_ids = set()
    for key, group in groups.items():
        name = group['name']

        base_id = slugify(name) or 'company'
        cid = base_id
        suffix = 1
        while cid in used_ids:
            suffix += 1
            cid = f"{base_id}-{suffix}"
        used_ids.add(cid)

        initials = _initials(name)
        if not initials:
            initials = (name[:1] or '?').upper()
        elif len(initials) < 2 and len(name) >= 2:
            initials = name[:2].upper()

        color_index = sum(ord(c) for c in name) % len(AVATAR_PALETTE)
        avatar_bg, avatar_color = AVATAR_PALETTE[color_index]

        companies.append({
            'id': cid,
            'key': key,
            'name': name,
            'initials': initials,
            'avatar_bg': avatar_bg,
            'avatar_color': avatar_color,
            'open_count': group['open_count'],
            'on_hold_count': group['on_hold_count'],
            'draft_count': group['draft_count'],
            'closed_count': group['closed_count'],
            'candidates_count': group['candidates_count'],
            'high_count': group['high_count'],
            'low_count': group['low_count'],
            'priority': 'HIGH' if group['high_count'] > 0 else 'LOW',
            'total_jobs': group['total_jobs'],
            'is_internal': group['is_internal'],
            'jobs': group['jobs'],
        })

    return companies


def _drill_down_job_sort_key(job):
    """
    Rank a job for the main dashboard drill-down table ordering.

    Sequence (ascending):
        0. Open (ACTIVE) + High priority
        1. Open (ACTIVE) + Low priority
        2. Other statuses (ON_HOLD / DRAFT / PAUSED) + High
        3. Other statuses + Low
        4. Closed (CLOSED) + High
        5. Closed (CLOSED) + Low

    Sorting is stable, so jobs sharing a rank keep their prior
    (most-recent-first) ordering.
    """
    high = job.priority == Job.Priority.HIGH
    if job.status == Job.JobStatus.ACTIVE:
        return 0 if high else 1
    if job.status == Job.JobStatus.CLOSED:
        return 4 if high else 5
    return 2 if high else 3


@login_required
def main_job_dashboard(request):
    """Company-wise job activity dashboard with an interactive company drill-down."""
    user = request.user

    # Tenant-scoped jobs (respects admin / recruiter / candidate visibility rules).
    jobs_qs = get_tenant_jobs_qs(user)

    companies = _build_company_summary(jobs_qs)

    # Search filter (by company name).
    search = request.GET.get('search', '').strip()
    if search:
        companies = [c for c in companies if search.lower() in c['name'].lower()]

    # Priority filter (companies with urgent jobs vs. all-low jobs).
    priority_filter = request.GET.get('priority', '').strip()
    if priority_filter == 'high':
        companies = [c for c in companies if c['high_count'] > 0]
    elif priority_filter == 'low':
        companies = [c for c in companies if c['high_count'] == 0]

    # Sorting. High-priority companies always rank above Low-priority companies.
    # Within each priority group the selected secondary sort applies, and
    # external client companies still rank above internal jobs as a tie-breaker.
    sort = request.GET.get('sort', 'most_jobs')

    def _sort_key(c):
        priority_rank = 0 if c['priority'] == 'HIGH' else 1
        if sort == 'most_candidates':
            secondary = (-c['candidates_count'], c['name'].lower())
        elif sort == 'az':
            secondary = (c['name'].lower(),)
        else:
            secondary = (-c['total_jobs'], c['name'].lower())
        return (priority_rank, c['is_internal'], secondary)

    companies = sorted(companies, key=_sort_key)

    # Resolve the selected company for the drill-down, constrained to the
    # currently visible (filtered + sorted) company list. When no `company`
    # query param is present we default to the top company; an empty / "none"
    # value is treated as an explicit "clear selection".
    selected_company = None
    if 'company' in request.GET:
        company_param = request.GET.get('company', '').strip()
        if company_param and company_param.lower() not in ('none', 'clear'):
            selected_company = next((c for c in companies if c['id'] == company_param.lower()), None)
            if selected_company is None:
                selected_company = next((c for c in companies if c['key'] == company_param.strip().lower()), None)
    else:
        if companies:
            selected_company = companies[0]

    # Jobs for the drill-down section (all jobs across every merged variant).
    drill_down_jobs = []
    if selected_company:
        drill_down_jobs = list(selected_company['jobs'])
        if priority_filter == 'high':
            drill_down_jobs = [j for j in drill_down_jobs if j.priority == Job.Priority.HIGH]
        elif priority_filter == 'low':
            drill_down_jobs = [j for j in drill_down_jobs if j.priority == Job.Priority.LOW]

    # Sequence the drill-down jobs: Open+High -> Open+Low -> Others (High then
    # Low) -> Closed (High then Low). Stable sort preserves most-recent-first
    # ordering within each rank.
    drill_down_jobs.sort(key=_drill_down_job_sort_key)

    context = {
        'companies': companies,
        'search': search,
        'sort': sort,
        'priority_filter': priority_filter,
        'selected_company': selected_company,
        'selected_company_id': selected_company['id'] if selected_company else None,
        'drill_down_jobs': drill_down_jobs,
    }
    return render(request, 'main_job_dashboard.html', context)


@login_required
@require_POST
def main_job_dashboard_priority_toggle(request):
    """Toggle the priority of a single job, or bulk-toggle every job of a company group."""
    user = request.user
    jobs_qs = get_tenant_jobs_qs(user)

    job_id = request.POST.get('job_id', '').strip()
    company_key = request.POST.get('company_key', '').strip()
    target = request.POST.get('priority', '').strip()

    # Single-job toggle.
    if job_id:
        job = get_object_or_404(jobs_qs, id=job_id)
        if target in (Job.Priority.HIGH, Job.Priority.LOW):
            new_priority = target
        else:
            new_priority = (
                Job.Priority.HIGH
                if job.priority == Job.Priority.LOW
                else Job.Priority.LOW
            )
        job.priority = new_priority
        job.save(update_fields=['priority'])
        return JsonResponse({'success': True, 'priority': new_priority, 'job_id': str(job.id)})

    # Company-level bulk toggle (across every merged variant of the group).
    if company_key:
        companies = _build_company_summary(jobs_qs)
        selected = next((c for c in companies if c['id'] == company_key), None)
        if selected is None:
            return JsonResponse({'success': False, 'error': 'Company not found'}, status=404)
        job_ids = [j.id for j in selected['jobs']]
        company_jobs = Job.objects.filter(id__in=job_ids)
        has_high = company_jobs.filter(priority=Job.Priority.HIGH).exists()
        if target in (Job.Priority.HIGH, Job.Priority.LOW):
            new_priority = target
        else:
            new_priority = Job.Priority.LOW if has_high else Job.Priority.HIGH
        company_jobs.update(priority=new_priority)
        return JsonResponse({'success': True, 'priority': new_priority, 'company_key': company_key})

    return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)


@login_required
@require_POST
def main_job_dashboard_status_toggle(request):
    """Toggle a job between Open (ACTIVE) and Closed (CLOSED)."""
    user = request.user
    jobs_qs = get_tenant_jobs_qs(user)

    job_id = request.POST.get('job_id', '').strip()
    if not job_id:
        return JsonResponse({'success': False, 'error': 'Invalid request'}, status=400)

    job = get_object_or_404(jobs_qs, id=job_id)

    if job.status == Job.JobStatus.ACTIVE:
        job.status = Job.JobStatus.CLOSED
        job.closed_at = timezone.now()
        job.closed_by = user
    elif job.status == Job.JobStatus.CLOSED:
        job.status = Job.JobStatus.ACTIVE
        job.closed_at = None
        job.closed_by = None
    else:
        return JsonResponse({'success': False, 'error': 'Only Open/Closed jobs can be toggled'}, status=400)

    job.save(update_fields=['status', 'closed_at', 'closed_by'])

    # Recompute the company group counts so the top row updates live.
    companies = _build_company_summary(jobs_qs)
    group_key = _job_group_name(job).strip().lower()
    company = next((c for c in companies if c['key'] == group_key), None)

    payload = {
        'success': True,
        'job_id': str(job.id),
        'status': job.status,
    }
    if company:
        payload.update({
            'company_id': company['id'],
            'open_count': company['open_count'],
            'closed_count': company['closed_count'],
            'total_jobs': company['total_jobs'],
        })
    return JsonResponse(payload)


class JobsView(ListView):
    model = Job
    context_object_name = 'jobs'
    paginate_by = 10

    def get_template_names(self):
        if not self.request.user.is_authenticated or getattr(self.request.user, 'role', None) == 'CANDIDATE':
            return ['candidate_jobs.html']
        return ['jobs.html']

    def get(self, request, *args, **kwargs):
        # Handle invalid page numbers gracefully (Redirect instead of 404)
        page_raw = request.GET.get(self.page_kwarg)
        if page_raw is not None:
            try:
                page_num = int(page_raw)
                if page_num < 1:
                    params = request.GET.copy()
                    params[self.page_kwarg] = 1
                    return redirect(f"{request.path}?{params.urlencode()}")
            except (TypeError, ValueError):
                params = request.GET.copy()
                params[self.page_kwarg] = 1
                return redirect(f"{request.path}?{params.urlencode()}")

        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            self.object_list = self.get_queryset()
            paginator = self.get_paginator(self.object_list, self.paginate_by)
            max_pages = paginator.num_pages if paginator.num_pages > 0 else 1
            params = request.GET.copy()
            params[self.page_kwarg] = max_pages
            return redirect(f"{request.path}?{params.urlencode()}")

    def get_queryset(self):
        is_candidate_or_guest = not self.request.user.is_authenticated or getattr(self.request.user, 'role', None) == 'CANDIDATE'
        
        if is_candidate_or_guest:
            queryset = Job.objects.filter(status='ACTIVE').select_related('company', 'client').prefetch_related('skills')
            
            # 1. Search by Keyword (q, search, keyword)
            q = self.request.GET.get('q', '') or self.request.GET.get('search', '') or self.request.GET.get('keyword', '')
            q = q.strip()
            if q:
                queryset = queryset.filter(
                    Q(title__icontains=q) |
                    Q(description__icontains=q) |
                    Q(department__icontains=q) |
                    Q(required_skills_text__icontains=q) |
                    Q(preferred_skills_text__icontains=q) |
                    Q(company__name__icontains=q) |
                    Q(client__company_name__icontains=q) |
                    Q(location__icontains=q) |
                    Q(skills__skill_name__icontains=q)
                )
            
            # 2. Search by Location (location, city, preferred_location, state)
            loc = self.request.GET.get('location', '') or self.request.GET.get('preferred_location', '') or self.request.GET.get('city', '') or self.request.GET.get('state', '')
            loc = loc.strip()
            if loc:
                queryset = queryset.filter(location__icontains=loc)
                
            # 3. Search by Company
            company = self.request.GET.get('company', '').strip()
            if company:
                clean_name = company.replace('-', ' ').strip()
                queryset = queryset.filter(
                    Q(client__company_name__icontains=company) |
                    Q(client__company_name__icontains=clean_name) |
                    Q(company__name__icontains=company, client__isnull=True) |
                    Q(company__name__icontains=clean_name, client__isnull=True)
                )
                
            # 4. Search by Skills
            skills = self.request.GET.get('skills', '').strip()
            if skills:
                queryset = queryset.filter(skills__skill_name__icontains=skills)
                
            # 5. Experience Filter
            experience = self.request.GET.get('experience', '')
            if experience:
                try:
                    exp_val = int(experience)
                    queryset = queryset.filter(min_experience__lte=exp_val)
                except ValueError:
                    pass
                    
            # 6. Salary Filter
            salary = self.request.GET.get('salary', '')
            if salary:
                try:
                    salary_clean = salary.upper().replace('LPA', '').strip()
                    sal_val = float(salary_clean) * 100000
                    queryset = queryset.filter(Q(max_salary__gte=sal_val) | Q(min_salary__gte=sal_val))
                except ValueError:
                    pass
                    
            # 7. Job Type Filter
            job_type = self.request.GET.get('job_type', '')
            if job_type:
                queryset = queryset.filter(job_type=job_type)
                
            # 8. Work Mode Filter
            work_mode = self.request.GET.get('work_mode', '')
            if work_mode:
                queryset = queryset.filter(work_mode=work_mode)

            # Record candidate job-search intent for smart recommendations.
            if self.request.user.is_authenticated and getattr(self.request.user, 'role', None) == 'CANDIDATE':
                from services.candidate_matching_service import CandidateMatchingService
                CandidateMatchingService.record_job_search_intent(
                    self.request.user,
                    query=q or self.request.GET.get('title', ''),
                    filters={
                        'title': self.request.GET.get('title', ''),
                        'location': loc,
                        'skills': skills,
                        'job_type': job_type,
                        'work_mode': work_mode,
                        'experience': experience,
                    }
                )

            queryset = queryset.distinct()
                
            # 9. Sorting
            sort_by = self.request.GET.get('sort_by', 'newest')
            if sort_by == 'relevance' and q:
                from django.db.models import Case, When, Value, IntegerField
                queryset = queryset.annotate(
                    relevance=Case(
                        When(title__icontains=q, then=Value(3)),
                        When(description__icontains=q, then=Value(1)),
                        default=Value(0),
                        output_field=IntegerField(),
                    )
                ).order_by('-relevance', '-created_at')
            else:
                queryset = queryset.order_by('-created_at')
                
            return queryset
        else:
            queryset = get_tenant_jobs_qs(self.request.user).select_related('company', 'client').prefetch_related('skills').annotate(
                app_count=Count('applications'),
                interview_count=Count('applications__interviews')
            )
            
            # Search
            q = self.request.GET.get('q', '') or self.request.GET.get('search', '') or self.request.GET.get('keyword', '')
            q = q.strip()
            if q:
                queryset = queryset.filter(
                    Q(title__icontains=q) |
                    Q(description__icontains=q) |
                    Q(department__icontains=q) |
                    Q(location__icontains=q) |
                    Q(company__name__icontains=q) |
                    Q(client__company_name__icontains=q)
                )
                
            # Filters
            status = self.request.GET.get('status', '').strip()
            if status:
                queryset = queryset.filter(status=status)
            else:
                queryset = queryset.exclude(status='CLOSED')
                
            job_type = self.request.GET.get('job_type', '').strip()
            if job_type:
                queryset = queryset.filter(job_type=job_type)
                
            # Company / Client filter (Supports UUID, name, and slugified name)
            company_filter = self.request.GET.get('company', '').strip() or self.request.GET.get('client', '').strip()
            if company_filter:
                import uuid
                from apps.clients.models import Client
                from apps.companies.models import Company
                
                target_name = ""
                comp_uuid = None
                try:
                    comp_uuid = uuid.UUID(company_filter)
                    client_match = Client.objects.filter(id=comp_uuid).first()
                    if client_match and client_match.company_name:
                        target_name = client_match.company_name.strip()
                    else:
                        company_match = Company.objects.filter(id=comp_uuid).first()
                        if company_match and company_match.name:
                            target_name = company_match.name.strip()
                except ValueError:
                    target_name = company_filter.replace('-', ' ').strip()
                
                if target_name:
                    queryset = queryset.filter(
                        Q(client__company_name__iexact=target_name) |
                        Q(client__company_name__icontains=target_name) |
                        Q(company__name__iexact=target_name, client__isnull=True) |
                        Q(company__name__icontains=target_name, client__isnull=True)
                    )
                elif comp_uuid:
                    queryset = queryset.filter(Q(client_id=comp_uuid) | Q(company_id=comp_uuid, client__isnull=True))
                
            # Sorting
            sort_by = self.request.GET.get('sort_by', '-created_at').strip()
            if sort_by in ['title', '-title', 'created_at', '-created_at', 'app_count', '-app_count']:
                queryset = queryset.order_by(sort_by)
            else:
                queryset = queryset.order_by('-created_at')
                
            return queryset.distinct()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # Build encoded filter parameters query string (excluding 'page') for pagination links
        get_params = self.request.GET.copy()
        if 'page' in get_params:
            del get_params['page']
        encoded_filters = get_params.urlencode()
        context['filter_params'] = f"&{encoded_filters}" if encoded_filters else ""

        # Pre-generate absolute share URLs using request.build_absolute_uri()
        jobs_list = context.get('jobs', [])
        for job in jobs_list:
            job.share_url = self.request.build_absolute_uri(
                reverse('frontend:public_job_share', kwargs={'pk': job.pk})
            )
            
        is_candidate_or_guest = not self.request.user.is_authenticated or getattr(self.request.user, 'role', None) == 'CANDIDATE'
        if is_candidate_or_guest:
            candidate_profile = getattr(self.request.user, 'candidate_profile', None) if self.request.user.is_authenticated else None
            if candidate_profile:
                context['applied_job_ids'] = list(candidate_profile.job_applications.values_list('job_id', flat=True))
                context['saved_job_ids'] = list(candidate_profile.saved_jobs.values_list('job_id', flat=True))
            else:
                context['applied_job_ids'] = []
                context['saved_job_ids'] = []
                
            q_val = self.request.GET.get('q', '') or self.request.GET.get('search', '') or self.request.GET.get('keyword', '')
            loc_val = self.request.GET.get('location', '') or self.request.GET.get('preferred_location', '') or self.request.GET.get('city', '') or self.request.GET.get('state', '')
            
            context['q'] = q_val
            context['search'] = q_val
            context['company'] = self.request.GET.get('company', '')
            context['skills'] = self.request.GET.get('skills', '')
            context['city'] = self.request.GET.get('city', '')
            context['state'] = self.request.GET.get('state', '')
            context['preferred_location'] = loc_val
            context['location'] = loc_val
            context['experience'] = self.request.GET.get('experience', '')
            context['salary'] = self.request.GET.get('salary', '')
            context['selected_job_type'] = self.request.GET.get('job_type', '')
            context['selected_work_mode'] = self.request.GET.get('work_mode', '')
            context['selected_sort'] = self.request.GET.get('sort_by', 'newest')

            # --- SEO context for the public job listing page ---
            from urllib.parse import urlencode
            _loc_display = (loc_val or '').strip()
            _q_display = (q_val or '').strip()

            if _loc_display:
                context['seo_title'] = f"Jobs in {_loc_display} | Latest Job Vacancies | TalentVault"
                context['seo_description'] = (
                    f"Find the latest job vacancies in {_loc_display}. Search {_loc_display} jobs across IT, "
                    f"software, fresher, remote and work from home roles and apply online on TalentVault."
                )
                _canonical = f"{self.request.build_absolute_uri(reverse('frontend:jobs'))}?{urlencode({'location': _loc_display})}"
            elif _q_display:
                context['seo_title'] = f"{_q_display} Jobs | TalentVault"
                context['seo_description'] = (
                    f"Find {_q_display} jobs on TalentVault. Browse verified {_q_display} openings and apply online."
                )
                _canonical = f"{self.request.build_absolute_uri(reverse('frontend:jobs'))}?{urlencode({'search': _q_display})}"
            else:
                context['seo_title'] = "Latest Jobs in India 2026 | Find Jobs Online | TalentVault"
                context['seo_description'] = (
                    "Search and apply for the latest jobs in India on TalentVault — IT jobs, software jobs, "
                    "fresher jobs, remote and work from home jobs from verified employers."
                )
                _canonical = self.request.build_absolute_uri(reverse('frontend:jobs'))

            context['canonical_url'] = _canonical

            context['unique_locations'] = sorted(list(set(
                Job.objects.filter(status='ACTIVE').exclude(location=None).exclude(location='').values_list('location', flat=True)
            )))
        else:
            status_counts = get_tenant_jobs_qs(self.request.user).aggregate(
                active=Count('id', filter=Q(status='ACTIVE')),
                draft=Count('id', filter=Q(status='DRAFT')),
                on_hold=Count('id', filter=Q(status='ON_HOLD')),
                closed=Count('id', filter=Q(status='CLOSED'))
            )
            context['active_count'] = status_counts['active']
            context['draft_count'] = status_counts['draft']
            context['on_hold_count'] = status_counts['on_hold']
            context['closed_count'] = status_counts['closed']
            
            # Preserve search, filter and sort inputs in template
            context['q'] = self.request.GET.get('q', '')
            context['selected_status'] = self.request.GET.get('status', '')
            context['selected_job_type'] = self.request.GET.get('job_type', '')
            context['selected_sort'] = self.request.GET.get('sort_by', '-created_at')
            
            from apps.companies.models import Company
            from apps.clients.models import Client

            tenant_jobs = get_tenant_jobs_qs(self.request.user).select_related('client', 'company')
            
            company_options = []
            seen_normalized = set()

            # 1. Collect canonical hiring companies from tenant jobs
            for j in tenant_jobs:
                disp_name = j.display_company
                if disp_name and disp_name != "N/A":
                    norm_key = disp_name.strip().lower()
                    if norm_key not in seen_normalized:
                        opt_id = str(j.client.id) if j.client else str(j.company.id)
                        company_options.append({'id': opt_id, 'name': disp_name.strip()})
                        seen_normalized.add(norm_key)

            # 2. Also include active clients accessible to the tenant
            active_clients = get_tenant_clients_qs(self.request.user).filter(status='ACTIVE')
            for cl in active_clients:
                if cl.company_name and cl.company_name.strip():
                    norm_key = cl.company_name.strip().lower()
                    if norm_key not in seen_normalized:
                        company_options.append({'id': str(cl.id), 'name': cl.company_name.strip()})
                        seen_normalized.add(norm_key)

            # Sort options alphabetically
            company_options.sort(key=lambda x: x['name'].lower())

            context['companies'] = company_options
            context['selected_company'] = self.request.GET.get('company', '') or self.request.GET.get('client', '')

            context['clients'] = active_clients
            context['selected_client'] = self.request.GET.get('client', '') or self.request.GET.get('company', '')
            
            context['job_types'] = [
                ('FULL_TIME', 'Full Time'),
                ('PART_TIME', 'Part Time'),
                ('CONTRACT', 'Contract'),
                ('FREELANCE', 'Freelance'),
                ('ON_SITE', 'On Site'),
                ('HYBRID', 'Hybrid'),
                ('WORK_FROM_HOME', 'Work From Home'),
            ]
            context['statuses'] = Job.JobStatus.choices
        
        return context

from apps.jobs.models import Job, JobSkill

class JobCreateView(RecruiterRequiredMixin, CreateView):
    model = Job
    form_class = JobForm
    template_name = 'job_create.html'
    success_url = reverse_lazy('frontend:jobs')

    def get_success_url(self):
        referer = self.request.META.get('HTTP_REFERER')
        if referer and 'recruiter/jobs' in referer:
            return reverse_lazy('frontend:recruiter_jobs')
        if not is_admin_user(self.request.user) and getattr(self.request.user, 'role', None) in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
            return reverse_lazy('frontend:recruiter_jobs')
        return reverse_lazy('frontend:jobs')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Generate salary choices: 0, 1.0 to 100.0 in 0.5 increments
        salaries = [{'value': 0, 'label': '0 LPA'}]
        for i in range(2, 201): # 1.0, 1.5 ... 100.0
            val = i / 2.0
            label = f"{val:g} LPA" if val < 100 else "1 Crore"
            salaries.append({'value': int(val * 100000), 'label': label})
        context['salary_choices'] = salaries
        context['location_choices'] = _job_location_choices()
        return context

    def form_valid(self, form):
        client = form.cleaned_data.get('client') or getattr(form.instance, 'client', None)
        if client:
            from apps.companies.models import Company
            from django.utils.text import slugify
            comp_name = client.company_name.strip()
            company = Company.objects.filter(name__iexact=comp_name).first()
            if not company:
                base_slug = slugify(comp_name) or 'company'
                slug = base_slug
                counter = 1
                while Company.objects.filter(slug=slug).exists():
                    slug = f"{base_slug}-{counter}"
                    counter += 1
                company = Company.objects.create(
                    name=comp_name,
                    slug=slug,
                    industry=getattr(client, 'industry', '') or 'General',
                    location=client.city or 'India'
                )
            form.instance.company = company
            form.instance.client = client
        else:
            member = CompanyMember.objects.filter(user=self.request.user).first()
            if member and member.company:
                form.instance.company = member.company
            else:
                company, _ = Company.objects.get_or_create(name="Default Company", slug="default-company")
                form.instance.company = company
            
        if not form.instance.created_by_id:
            form.instance.created_by = self.request.user
        form.instance.updated_by = self.request.user

        if 'draft' in self.request.POST:
            form.instance.status = 'DRAFT'
        else:
            form.instance.status = 'ACTIVE'
            
        response = super().form_valid(form)
        
        # Handle Skills Tags
        skills_tags = form.cleaned_data.get('skills_tags')
        if skills_tags:
            skill_list = [s.strip() for s in skills_tags.split(',') if s.strip()]
            for skill_name in skill_list:
                JobSkill.objects.get_or_create(job=self.object, skill_name=skill_name)
                
        messages.success(self.request, f"Job '{self.object.title}' created successfully!")
        return response

class JobUpdateView(RecruiterRequiredMixin, UpdateView):
    model = Job
    form_class = JobForm
    template_name = 'job_create.html'
    success_url = reverse_lazy('frontend:jobs')

    def get_success_url(self):
        referer = self.request.META.get('HTTP_REFERER')
        if referer and 'recruiter/jobs' in referer:
            return reverse_lazy('frontend:recruiter_jobs')
        if not is_admin_user(self.request.user) and getattr(self.request.user, 'role', None) in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
            return reverse_lazy('frontend:recruiter_jobs')
        return reverse_lazy('frontend:jobs')

    def get_queryset(self):
        return get_tenant_jobs_qs(self.request.user)

    def get_initial(self):
        initial = super().get_initial()
        initial['skills_tags'] = ", ".join(self.object.skills.values_list('skill_name', flat=True))
        return initial

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Generate salary choices: 0, 1.0 to 100.0 in 0.5 increments
        salaries = [{'value': 0, 'label': '0 LPA'}]
        for i in range(2, 201): # 1.0, 1.5 ... 100.0
            val = i / 2.0
            label = f"{val:g} LPA" if val < 100 else "1 Crore"
            salaries.append({'value': int(val * 100000), 'label': label})
        context['salary_choices'] = salaries
        context['location_choices'] = _job_location_choices()
        return context

    def form_valid(self, form):
        client = form.cleaned_data.get('client') or getattr(form.instance, 'client', None)
        if client:
            from apps.companies.models import Company
            from django.utils.text import slugify
            comp_name = client.company_name.strip()
            company = Company.objects.filter(name__iexact=comp_name).first()
            if not company:
                base_slug = slugify(comp_name) or 'company'
                slug = base_slug
                counter = 1
                while Company.objects.filter(slug=slug).exists():
                    slug = f"{base_slug}-{counter}"
                    counter += 1
                company = Company.objects.create(
                    name=comp_name,
                    slug=slug,
                    industry=getattr(client, 'industry', '') or 'General',
                    location=client.city or 'India'
                )
            form.instance.company = company
            form.instance.client = client

        form.instance.updated_by = self.request.user

        if 'draft' in self.request.POST:
            form.instance.status = 'DRAFT'
        else:
            form.instance.status = 'ACTIVE'
            
        response = super().form_valid(form)
        
        # Update Skills Tags
        skills_tags = form.cleaned_data.get('skills_tags')
        if skills_tags:
            self.object.skills.all().delete()
            skill_list = [s.strip() for s in skills_tags.split(',') if s.strip()]
            for skill_name in skill_list:
                JobSkill.objects.get_or_create(job=self.object, skill_name=skill_name)
                
        # Recalculate ATS scores for all candidates applied to this job
        from services.candidate_matching_service import CandidateMatchingService
        CandidateMatchingService.update_ats_scores(job_id=self.object.id)
        
        return response

class JobDeleteView(RecruiterRequiredMixin, DeleteView):
    model = Job
    success_url = reverse_lazy('frontend:jobs')
    template_name = 'job_confirm_delete.html'

    def get_success_url(self):
        referer = self.request.META.get('HTTP_REFERER')
        if referer and 'recruiter/jobs' in referer:
            return reverse_lazy('frontend:recruiter_jobs')
        if not is_admin_user(self.request.user) and getattr(self.request.user, 'role', None) in [User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
            return reverse_lazy('frontend:recruiter_jobs')
        return reverse_lazy('frontend:jobs')

    def get_queryset(self):
        return get_deletable_jobs_qs(self.request.user)

    def form_valid(self, form):
        messages.success(self.request, "Job deleted successfully.")
        return super().form_valid(form)


class CandidateSearchView(RecruiterRequiredMixin, ListView):
    model = CandidateProfile
    template_name = 'candidate_search.html'
    context_object_name = 'candidates'
    paginate_by = 20

    def paginate_queryset(self, queryset, page_size):
        """
        Safe pagination that gracefully falls back to the nearest valid page
        or page 1 (with empty list) instead of raising a Django Http404 on invalid/out-of-range pages.
        """
        from django.core.paginator import Paginator, PageNotAnInteger, EmptyPage, InvalidPage

        paginator = self.get_paginator(
            queryset,
            page_size,
            orphans=self.get_paginate_orphans(),
            allow_empty_first_page=self.get_allow_empty(),
        )
        page_kwarg = self.page_kwarg
        page = self.kwargs.get(page_kwarg) or self.request.GET.get(page_kwarg) or 1

        if paginator.count == 0:
            page_obj = paginator.page(1)
            return (paginator, page_obj, page_obj.object_list, False)

        try:
            page_number = int(page)
        except (ValueError, TypeError):
            if str(page).lower() == "last":
                page_number = paginator.num_pages
            else:
                page_number = 1

        if page_number < 1:
            page_number = 1

        try:
            page_obj = paginator.page(page_number)
        except PageNotAnInteger:
            page_obj = paginator.page(1)
        except EmptyPage:
            if page_number > paginator.num_pages:
                page_obj = paginator.page(paginator.num_pages)
            else:
                page_obj = paginator.page(1)
        except InvalidPage:
            page_obj = paginator.page(1)

        return (paginator, page_obj, page_obj.object_list, page_obj.has_other_pages())
    
    def get_queryset(self):
        from django.db.models import Prefetch, Q
        from services.universal_candidate_search_service import UniversalCandidateSearchService
        from apps.candidates.models import RecentCandidateSearch
        
        user = self.request.user
        # IMPORTANT: no `candidate_status` / Draft / Pending filter is applied by
        # default. The base queryset is tenant-scoped only, so every imported
        # candidate (created_by=None via the extension's anonymous import API,
        # candidate_status defaults to 'ACTIVE') is always visible in the list.
        base_qs = get_tenant_candidates_qs(user).select_related(
            'uploaded_by', 'created_by', 'edited_by'
        ).order_by('-created_at').prefetch_related(
            Prefetch(
                'job_applications',
                queryset=get_tenant_applications_qs(user).select_related('job', 'job__company', 'job__client', 'created_by').order_by('-created_at')
            )
        )

        # Recruiter attribution filter (applied at the DB query level using the
        # recruiter's unique user ID). Mirrors the dashboard's owner resolution:
        # owner = coalesce(uploaded_by, created_by). When a dashboard date range
        # is supplied alongside the recruiter filter, the same Kolkata-day
        # boundaries are applied so the filtered count matches the dashboard
        # "TOTAL" exactly.
        recruiter_id_param = (self.request.GET.get('recruiter_id') or '').strip()
        if recruiter_id_param:
            if recruiter_id_param.lower() == 'unassigned':
                base_qs = base_qs.filter(uploaded_by__isnull=True, created_by__isnull=True)
            else:
                try:
                    import uuid as _uuid
                    _uuid.UUID(recruiter_id_param)
                except (ValueError, AttributeError):
                    recruiter_id_param = ''
                if recruiter_id_param:
                    base_qs = base_qs.filter(
                        Q(uploaded_by_id=recruiter_id_param) |
                        Q(uploaded_by__isnull=True, created_by_id=recruiter_id_param)
                    )

            if recruiter_id_param:
                start_param = (self.request.GET.get('start') or '').strip()
                end_param = (self.request.GET.get('end') or '').strip()
                if start_param or end_param:
                    from datetime import date as _date, timedelta as _timedelta
                    from utils.date_helpers import KOLKATA_TZ

                    def _iso_date(raw):
                        if not raw:
                            return None
                        try:
                            return _date.fromisoformat(raw)
                        except (ValueError, TypeError):
                            return None

                    activity_start = _iso_date(start_param)
                    activity_end = _iso_date(end_param)
                    if activity_start or activity_end:
                        if activity_end is None:
                            activity_end = activity_start
                        elif activity_start is None:
                            activity_start = activity_end - _timedelta(days=6)
                        if activity_start > activity_end:
                            activity_start, activity_end = activity_end, activity_start
                        range_start_dt = timezone.make_aware(
                            datetime.combine(activity_start, datetime.min.time()), KOLKATA_TZ
                        )
                        range_end_dt = timezone.make_aware(
                            datetime.combine(activity_end + _timedelta(days=1), datetime.min.time()), KOLKATA_TZ
                        )
                        base_qs = base_qs.filter(
                            created_at__gte=range_start_dt,
                            created_at__lt=range_end_dt,
                        )

        # 1. Extract query & tag inputs
        q = (self.request.GET.get('q') or self.request.GET.get('name') or '').strip()
        tags_raw = self.request.GET.getlist('tags')
        if not tags_raw and self.request.GET.get('tags'):
            tags_raw = [t.strip() for t in self.request.GET.get('tags').split(',') if t.strip()]

        selected_tags = []
        for t in tags_raw:
            if t and t.strip():
                selected_tags.append({"label": t.strip(), "type": "tag"})

        exclude_keywords = self.request.GET.get('exclude_keywords') or self.request.GET.get('excluded_keywords') or ''
        skills_param = (self.request.GET.get('skills') or '').strip()
        it_skills_param = (self.request.GET.get('it_skills') or '').strip()
        min_exp_param = self.request.GET.get('min_exp') or self.request.GET.get('min_experience')
        max_exp_param = self.request.GET.get('max_exp') or self.request.GET.get('max_experience')
        location_param = (self.request.GET.get('location') or '').strip()
        preferred_location_param = (self.request.GET.get('preferred_location') or '').strip()
        willing_to_relocate_param = True if self.request.GET.get('willing_to_relocate') in ['1', 'true', 'True', True] else (False if self.request.GET.get('willing_to_relocate') in ['0', 'false', 'False', False] else None)
        work_mode_param = (self.request.GET.get('work_mode') or '').strip()
        min_salary_param = self.request.GET.get('min_salary')
        max_salary_param = self.request.GET.get('max_salary')
        currency_param = self.request.GET.get('currency', 'INR')
        department_param = (self.request.GET.get('department') or '').strip()
        role_name_param = (self.request.GET.get('role') or self.request.GET.get('role_name') or '').strip()
        title_param = (self.request.GET.get('title') or self.request.GET.get('designation') or '').strip()
        prev_designation_param = (self.request.GET.get('previous_designation') or '').strip()
        industry_param = (self.request.GET.get('industry') or '').strip()
        company_param = (self.request.GET.get('company') or '').strip()
        prev_company_param = (self.request.GET.get('previous_company') or '').strip()
        excluded_company_param = (self.request.GET.get('excluded_company') or '').strip()
        company_type_param = (self.request.GET.get('company_type') or '').strip()
        employment_type_param = (self.request.GET.get('employment_type') or '').strip()
        notice_period_param = self.request.GET.get('notice_period')
        
        # Education parameters
        ug_degree = (self.request.GET.get('ug_degree') or '').strip()
        ug_specialization = (self.request.GET.get('ug_specialization') or '').strip()
        ug_education_type = (self.request.GET.get('ug_education_type') or '').strip()
        ug_passing_year_from = self.request.GET.get('ug_passing_year_from')
        ug_passing_year_to = self.request.GET.get('ug_passing_year_to')
        ug_institute = (self.request.GET.get('ug_institute') or '').strip()
        pg_degree = (self.request.GET.get('pg_degree') or '').strip()
        pg_specialization = (self.request.GET.get('pg_specialization') or '').strip()
        pg_education_type = (self.request.GET.get('pg_education_type') or '').strip()
        pg_passing_year_from = self.request.GET.get('pg_passing_year_from')
        pg_passing_year_to = self.request.GET.get('pg_passing_year_to')
        pg_institute = (self.request.GET.get('pg_institute') or '').strip()
        doctorate_degree = (self.request.GET.get('doctorate_degree') or '').strip()
        doctorate_specialization = (self.request.GET.get('doctorate_specialization') or '').strip()
        doctorate_institute = (self.request.GET.get('doctorate_institute') or '').strip()
        education_type = (self.request.GET.get('education_type') or '').strip()
        passing_year_from = self.request.GET.get('passing_year_from')
        passing_year_to = self.request.GET.get('passing_year_to')
        institute_param = (self.request.GET.get('institute') or '').strip()
        is_pursuing = True if self.request.GET.get('is_pursuing') in ['1', 'true', 'True'] else None

        # Diversity & Candidate attributes (explicit self-declared candidate data only)
        cand_name_param = (self.request.GET.get('candidate_name') or '').strip()
        cand_email_param = (self.request.GET.get('candidate_email') or '').strip()
        cand_phone_param = (self.request.GET.get('candidate_phone') or '').strip()
        gender_param = (self.request.GET.get('gender') or '').strip()
        has_career_break = True if self.request.GET.get('has_career_break') in ['1', 'true', 'True'] else None
        is_differently_abled = True if self.request.GET.get('is_differently_abled') in ['1', 'true', 'True'] else None
        disability_category = (self.request.GET.get('disability_category') or '').strip()
        has_defence_background = True if self.request.GET.get('has_defence_background') in ['1', 'true', 'True'] else None
        defence_branch = (self.request.GET.get('defence_branch') or '').strip()
        work_permit_country = (self.request.GET.get('work_permit_country') or '').strip()

        # Status & Freshness
        candidate_status_param = (self.request.GET.get('candidate_status') or self.request.GET.get('status') or '').strip()
        freshness_days = self.request.GET.get('freshness_days') or self.request.GET.get('activity_days')
        has_resume_param = self.request.GET.get('has_resume')
        has_verified_mobile = True if self.request.GET.get('has_verified_mobile') in ['1', 'true', 'True'] else None
        has_verified_email = True if self.request.GET.get('has_verified_email') in ['1', 'true', 'True'] else None
        search_within_results = (self.request.GET.get('search_within_results') or '').strip()

        job_id_param = (self.request.GET.get('job_id') or '').strip()
        stage_param = (self.request.GET.get('stage') or '').strip()
        mandatory_keywords_param = self.request.GET.getlist('mandatory_keywords')
        if not mandatory_keywords_param and self.request.GET.get('mandatory_keywords'):
            mandatory_keywords_param = [k.strip() for k in self.request.GET.get('mandatory_keywords').split(',') if k.strip()]
        boolean_query_param = (self.request.GET.get('boolean_query') or '').strip()
        sort_by = (self.request.GET.get('sort_by') or self.request.GET.get('sort') or 'newest').strip()

        # Tab routing (with_resume, without_resume, shortlisted, saved_for_later, new, modified, all)
        tab_param = self.request.GET.get('tab', '').strip().lower()
        if tab_param == 'without_resume' or has_resume_param in ['0', 'false', 'False']:
            has_resume = False
        elif tab_param == 'with_resume' or has_resume_param in ['1', 'true', 'True']:
            has_resume = True
        elif tab_param == 'shortlisted':
            candidate_status_param = 'SHORTLISTED'
            has_resume = None
        elif tab_param == 'saved_for_later':
            candidate_status_param = 'SAVED_FOR_LATER'
            has_resume = None
        elif tab_param == 'new':
            candidate_status_param = 'NEW_CANDIDATE'
            has_resume = None
        elif tab_param == 'modified':
            candidate_status_param = 'MODIFIED'
            has_resume = None
        elif tab_param == 'all':
            has_resume = None
        else:
            has_resume = None

        # A live search in the directory search box must always span ALL
        # candidates regardless of the active resume tab, so a resume-less
        # (extension-imported) candidate is found immediately.
        if q:
            has_resume = None

        # Record Recent Search if any search term is entered
        if q or selected_tags or title_param or skills_param or boolean_query_param:
            try:
                RecentCandidateSearch.objects.create(
                    user=user,
                    search_query=q or title_param or boolean_query_param or (selected_tags[0]["label"] if selected_tags else "Filtered Search"),
                    selected_tags=selected_tags,
                    filters_payload={
                        "title": title_param,
                        "location": location_param,
                        "skills": skills_param,
                        "department": department_param,
                        "industry": industry_param,
                        "min_exp": min_exp_param,
                        "max_exp": max_exp_param,
                        "boolean_query": boolean_query_param
                    }
                )
                rec_ids = list(RecentCandidateSearch.objects.filter(user=user).order_by('-created_at').values_list('id', flat=True)[:15])
                RecentCandidateSearch.objects.filter(user=user).exclude(id__in=rec_ids).delete()
            except Exception:
                pass

        # Execute universal hybrid relevance search with 41 structured filters
        scored_results = UniversalCandidateSearchService.search_candidates(
            base_queryset=base_qs,
            query=q,
            selected_tags=selected_tags,
            exclude_keywords=exclude_keywords,
            skills=skills_param,
            it_skills=it_skills_param,
            min_experience=float(min_exp_param) if min_exp_param else None,
            max_experience=float(max_exp_param) if max_exp_param else None,
            location=location_param,
            preferred_location=preferred_location_param,
            willing_to_relocate=willing_to_relocate_param,
            work_mode=work_mode_param,
            min_salary=float(min_salary_param) if min_salary_param else None,
            max_salary=float(max_salary_param) if max_salary_param else None,
            currency=currency_param,
            department=department_param,
            role_name=role_name_param,
            designation=title_param,
            previous_designation=prev_designation_param,
            industry=industry_param,
            company=company_param,
            previous_company=prev_company_param,
            excluded_company=excluded_company_param,
            company_type=company_type_param,
            employment_type=employment_type_param,
            notice_period=notice_period_param,
            ug_degree=ug_degree,
            ug_specialization=ug_specialization,
            ug_education_type=ug_education_type,
            ug_passing_year_from=int(ug_passing_year_from) if ug_passing_year_from else None,
            ug_passing_year_to=int(ug_passing_year_to) if ug_passing_year_to else None,
            ug_institute=ug_institute,
            pg_degree=pg_degree,
            pg_specialization=pg_specialization,
            pg_education_type=pg_education_type,
            pg_passing_year_from=int(pg_passing_year_from) if pg_passing_year_from else None,
            pg_passing_year_to=int(pg_passing_year_to) if pg_passing_year_to else None,
            pg_institute=pg_institute,
            doctorate_degree=doctorate_degree,
            doctorate_specialization=doctorate_specialization,
            doctorate_institute=doctorate_institute,
            education_type=education_type,
            passing_year_from=int(passing_year_from) if passing_year_from else None,
            passing_year_to=int(passing_year_to) if passing_year_to else None,
            institute=institute_param,
            is_pursuing=is_pursuing,
            candidate_name=cand_name_param,
            candidate_email=cand_email_param,
            candidate_phone=cand_phone_param,
            gender=gender_param,
            has_career_break=has_career_break,
            is_differently_abled=is_differently_abled,
            disability_category=disability_category,
            has_defence_background=has_defence_background,
            defence_branch=defence_branch,
            work_permit_country=work_permit_country,
            candidate_status=candidate_status_param,
            freshness_days=int(freshness_days) if freshness_days else None,
            has_resume=has_resume,
            has_verified_mobile=has_verified_mobile,
            has_verified_email=has_verified_email,
            search_within_results=search_within_results,
            mandatory_keywords=mandatory_keywords_param,
            boolean_query=boolean_query_param,
            stage=stage_param,
            job_id=job_id_param,
            sort_by=sort_by
        )

        candidates_list = []
        for item in scored_results:
            cand = item["candidate"]
            cand.relevance_score = item["relevance_score"]
            cand.match_quality = item["match_quality"]
            cand.matched_tags_list = item["matched_tags"]
            cand.why_matched_reasons = item["why_matched"]
            
            # Application snapshot
            apps_list = list(cand.job_applications.all())
            cand.latest_application = apps_list[0] if apps_list else None

            # Resolve effective uploader user name
            cand.effective_uploader_name = cand.uploader_name or "System Import"

            candidates_list.append(cand)

        return candidates_list

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        job_id = (self.request.GET.get('job_id') or '').strip()
        selected_job = None
        if job_id:
            selected_job = get_tenant_jobs_qs(user).filter(id=job_id).first()
            
        context['selected_job'] = selected_job

        # Recruiter attribution filter (from the recruiter upload activity table)
        recruiter_id_param = (self.request.GET.get('recruiter_id') or '').strip()
        active_recruiter_filter = None
        if recruiter_id_param:
            if recruiter_id_param.lower() == 'unassigned':
                active_recruiter_filter = {'id': 'unassigned', 'name': 'Unassigned'}
            else:
                try:
                    recruiter_user = User.objects.filter(id=recruiter_id_param).first()
                except Exception:
                    recruiter_user = None
                if recruiter_user:
                    active_recruiter_filter = {
                        'id': recruiter_id_param,
                        'name': recruiter_user.get_full_name() or recruiter_user.email,
                    }
                else:
                    active_recruiter_filter = {'id': recruiter_id_param, 'name': 'Recruiter'}
        context['active_recruiter_filter'] = active_recruiter_filter

        q = (self.request.GET.get('q') or self.request.GET.get('name') or '').strip()
        tags_raw = self.request.GET.getlist('tags')
        if not tags_raw and self.request.GET.get('tags'):
            tags_raw = [t.strip() for t in self.request.GET.get('tags').split(',') if t.strip()]

        selected_tags_list = [{"label": t.strip(), "type": "tag"} for t in tags_raw if t.strip()]

        context['current_tab'] = self.request.GET.get('tab', 'search').strip().lower()
        context['filters'] = {
            'q': q,
            'name': q,
            'title': (self.request.GET.get('title') or self.request.GET.get('designation') or '').strip(),
            'role': (self.request.GET.get('role') or self.request.GET.get('role_name') or '').strip(),
            'location': (self.request.GET.get('location') or '').strip(),
            'preferred_location': (self.request.GET.get('preferred_location') or '').strip(),
            'willing_to_relocate': self.request.GET.get('willing_to_relocate', ''),
            'work_mode': (self.request.GET.get('work_mode') or '').strip(),
            'skills': (self.request.GET.get('skills') or '').strip(),
            'it_skills': (self.request.GET.get('it_skills') or '').strip(),
            'exclude_keywords': (self.request.GET.get('exclude_keywords') or '').strip(),
            'department': (self.request.GET.get('department') or '').strip(),
            'industry': (self.request.GET.get('industry') or '').strip(),
            'company': (self.request.GET.get('company') or '').strip(),
            'previous_company': (self.request.GET.get('previous_company') or '').strip(),
            'excluded_company': (self.request.GET.get('excluded_company') or '').strip(),
            'company_type': (self.request.GET.get('company_type') or '').strip(),
            'employment_type': (self.request.GET.get('employment_type') or '').strip(),
            'job_id': job_id,
            'recruiter_id': recruiter_id_param,
            'start': (self.request.GET.get('start') or '').strip(),
            'end': (self.request.GET.get('end') or '').strip(),
            'stage': (self.request.GET.get('stage') or '').strip(),
            'tags': tags_raw,
            'min_exp': (self.request.GET.get('min_exp') or '').strip(),
            'max_exp': (self.request.GET.get('max_exp') or '').strip(),
            'min_salary': (self.request.GET.get('min_salary') or '').strip(),
            'max_salary': (self.request.GET.get('max_salary') or '').strip(),
            'currency': (self.request.GET.get('currency') or 'INR').strip(),
            'notice_period': (self.request.GET.get('notice_period') or '').strip(),
            'ug_degree': (self.request.GET.get('ug_degree') or '').strip(),
            'ug_specialization': (self.request.GET.get('ug_specialization') or '').strip(),
            'ug_education_type': (self.request.GET.get('ug_education_type') or '').strip(),
            'ug_passing_year_from': (self.request.GET.get('ug_passing_year_from') or '').strip(),
            'ug_passing_year_to': (self.request.GET.get('ug_passing_year_to') or '').strip(),
            'ug_institute': (self.request.GET.get('ug_institute') or '').strip(),
            'pg_degree': (self.request.GET.get('pg_degree') or '').strip(),
            'pg_specialization': (self.request.GET.get('pg_specialization') or '').strip(),
            'pg_education_type': (self.request.GET.get('pg_education_type') or '').strip(),
            'pg_passing_year_from': (self.request.GET.get('pg_passing_year_from') or '').strip(),
            'pg_passing_year_to': (self.request.GET.get('pg_passing_year_to') or '').strip(),
            'pg_institute': (self.request.GET.get('pg_institute') or '').strip(),
            'doctorate_degree': (self.request.GET.get('doctorate_degree') or '').strip(),
            'doctorate_specialization': (self.request.GET.get('doctorate_specialization') or '').strip(),
            'doctorate_institute': (self.request.GET.get('doctorate_institute') or '').strip(),
            'education_type': (self.request.GET.get('education_type') or '').strip(),
            'passing_year_from': (self.request.GET.get('passing_year_from') or '').strip(),
            'passing_year_to': (self.request.GET.get('passing_year_to') or '').strip(),
            'institute': (self.request.GET.get('institute') or '').strip(),
            'gender': (self.request.GET.get('gender') or '').strip(),
            'has_career_break': (self.request.GET.get('has_career_break') or '').strip(),
            'is_differently_abled': (self.request.GET.get('is_differently_abled') or '').strip(),
            'disability_category': (self.request.GET.get('disability_category') or '').strip(),
            'has_defence_background': (self.request.GET.get('has_defence_background') or '').strip(),
            'defence_branch': (self.request.GET.get('defence_branch') or '').strip(),
            'work_permit_country': (self.request.GET.get('work_permit_country') or '').strip(),
            'candidate_status': (self.request.GET.get('candidate_status') or '').strip(),
            'freshness_days': (self.request.GET.get('freshness_days') or '').strip(),
            'has_resume': (self.request.GET.get('has_resume') or '').strip(),
            'has_verified_email': (self.request.GET.get('has_verified_email') or '').strip(),
            'search_within_results': (self.request.GET.get('search_within_results') or '').strip(),
            'mandatory_keywords': (self.request.GET.get('mandatory_keywords') or '').strip(),
            'boolean_query': (self.request.GET.get('boolean_query') or '').strip(),
            'sort_by': (self.request.GET.get('sort_by') or self.request.GET.get('sort') or 'newest').strip(),
        }
        context['selected_tags'] = selected_tags_list
        context['selected_tags_json'] = json.dumps([t["label"] for t in selected_tags_list])
        context['active_jobs'] = get_tenant_jobs_qs(user).filter(status='ACTIVE')
        
        # Taxonomy Autocomplete & Smart Suggestions based on active search terms
        if q or selected_tags_list or self.request.GET.get('title'):
            from apps.taxonomy.services.taxonomy_engine import TaxonomyEngine
            TaxonomyEngine.ensure_seeded()
            suggestions_res = TaxonomyEngine.get_smart_suggestions(
                query=q or (self.request.GET.get('title') or ''),
                active_tags=[t["label"] for t in selected_tags_list],
                limit=15
            )
            context['smart_suggestions'] = suggestions_res.get('suggestions', [])
        else:
            context['smart_suggestions'] = []

        # User's Saved & Recent Searches
        from apps.candidates.models import SavedCandidateSearch, RecentCandidateSearch
        context['saved_searches'] = SavedCandidateSearch.objects.filter(user=user).order_by('-created_at')[:10]
        context['recent_searches'] = RecentCandidateSearch.objects.filter(user=user).order_by('-created_at')[:8]

        # Counts for tabs (computed in a single aggregate query)
        from django.db.models import Count
        base_all = get_tenant_candidates_qs(user)
        if recruiter_id_param:
            if recruiter_id_param.lower() == 'unassigned':
                base_all = base_all.filter(uploaded_by__isnull=True, created_by__isnull=True)
            elif recruiter_id_param:
                base_all = base_all.filter(
                    Q(uploaded_by_id=recruiter_id_param) |
                    Q(uploaded_by__isnull=True, created_by_id=recruiter_id_param)
                )
        from django.utils import timezone
        import datetime
        week_ago = timezone.now() - datetime.timedelta(days=7)
        tab_counts = base_all.aggregate(
            all=Count('id'),
            with_resume=Count('id', filter=Q(resume__isnull=False) & ~Q(resume='')),
            without_resume=Count('id', filter=Q(resume__isnull=True) | Q(resume='')),
            shortlisted=Count('id', filter=Q(is_shortlisted=True) | Q(candidate_status='SHORTLISTED')),
            saved_for_later=Count('id', filter=Q(is_saved_for_later=True) | Q(candidate_status='SAVED_FOR_LATER')),
            new=Count('id', filter=Q(created_at__gte=week_ago)),
            modified=Count('id', filter=Q(updated_at__gte=week_ago)),
        )
        tab_p = self.request.GET.get('tab', '').strip().lower()
        has_r_p = self.request.GET.get('has_resume')
        # A search query always shows results under "All" — the queryset already
        # ignores the resume tab when `q` is present, so the UI tab must match.
        if q:
            resolved_tab = 'all'
        elif tab_p == 'without_resume' or has_r_p in ['0', 'false', 'False']:
            resolved_tab = 'without_resume'
        elif tab_p == 'with_resume' or has_r_p in ['1', 'true', 'True']:
            resolved_tab = 'with_resume'
        elif tab_p in ['shortlisted', 'saved_for_later', 'new', 'modified', 'all']:
            resolved_tab = tab_p
        else:
            resolved_tab = 'all'

        context['current_tab'] = resolved_tab
        context['tab_counts'] = {
            'all': tab_counts['all'],
            'with_resume': tab_counts['with_resume'],
            'without_resume': tab_counts['without_resume'],
            'shortlisted': tab_counts['shortlisted'],
            'saved_for_later': tab_counts['saved_for_later'],
            'new': tab_counts['new'],
            'modified': tab_counts['modified'],
        }

        candidates_list = list(context.get('candidates') or context.get('object_list') or [])
        selected_job_required_skills = selected_job.get_required_skills_list if selected_job else []
        for candidate in candidates_list:
            if selected_job:
                cand_skills = {s.skill_name.strip().lower() for s in candidate.skills.all() if s.skill_name and s.skill_name.strip()}
                matched_skill_names = [s for s in selected_job_required_skills if s.strip().lower() in cand_skills]
                total_req = len(selected_job_required_skills)
                if total_req > 0:
                    score = min(100, int((len(matched_skill_names) / total_req) * 100))
                else:
                    score = getattr(candidate, 'relevance_score', candidate.ats_score or 75)
                candidate.match_details = {'total_score': score, 'matched_skills': matched_skill_names}
            else:
                score = getattr(candidate, 'relevance_score', candidate.ats_score or 75)
                candidate.match_details = {'total_score': score, 'matched_skills': getattr(candidate, 'matched_tags_list', [])}
                
        context['candidates'] = candidates_list
        context['object_list'] = candidates_list
        return context

    def render_to_response(self, context, **response_kwargs):
        if self.request.headers.get('x-requested-with') == 'XMLHttpRequest' or self.request.GET.get('ajax') == '1':
            from django.template.loader import render_to_string
            html = render_to_string('includes/candidate_search_list.html', context, request=self.request)
            count = context['page_obj'].paginator.count if context.get('page_obj') else len(context.get('candidates', []))
            return JsonResponse({
                'html': html,
                'count': count,
                'smart_suggestions': context.get('smart_suggestions', [])
            })
        return super().render_to_response(context, **response_kwargs)


class TalentSearchView(CandidateSearchView):
    """
    Dedicated Talent Search workspace for recruiter talent discovery, multi-domain taxonomy filters, 
    deterministic matching, and relevance ranking.
    """
    template_name = 'talent_search.html'


class CandidateSuggestionsAPIView(RecruiterRequiredMixin, View):
    """
    API endpoint returning dynamic AI & Taxonomy suggested keywords.
    """
    def get(self, request, *args, **kwargs):
        from apps.taxonomy.services.taxonomy_engine import TaxonomyEngine
        q = request.GET.get('q', '').strip()
        tags_raw = request.GET.getlist('tags')
        if not tags_raw and request.GET.get('tags'):
            tags_raw = [t.strip() for t in request.GET.get('tags').split(',') if t.strip()]

        data = TaxonomyEngine.get_smart_suggestions(query=q, active_tags=tags_raw, limit=15)
        return JsonResponse(data)


class CandidateSavedSearchesAPIView(RecruiterRequiredMixin, View):
    """
    CRUD API for recruiter Saved Searches.
    """
    def get(self, request, *args, **kwargs):
        from apps.candidates.models import SavedCandidateSearch
        searches = SavedCandidateSearch.objects.filter(user=request.user).order_by('-created_at')[:20]
        results = []
        for s in searches:
            results.append({
                "id": str(s.id),
                "name": s.name,
                "search_query": s.search_query,
                "selected_tags": s.selected_tags,
                "filters": s.filters_payload,
                "results_count": s.results_count,
                "created_at": s.created_at.strftime("%b %d, %Y")
            })
        return JsonResponse({"saved_searches": results})

    def post(self, request, *args, **kwargs):
        from apps.candidates.models import SavedCandidateSearch
        try:
            body = json.loads(request.body)
        except Exception:
            body = request.POST

        name = body.get('name', '').strip()
        if not name:
            name = f"Search - {timezone.now().strftime('%b %d, %H:%M')}"

        search_query = body.get('q', '').strip()
        selected_tags = body.get('tags', [])
        if isinstance(selected_tags, str):
            selected_tags = [t.strip() for t in selected_tags.split(',') if t.strip()]

        filters_payload = body.get('filters', {})
        results_count = int(body.get('count', 0))

        saved = SavedCandidateSearch.objects.create(
            user=request.user,
            name=name,
            search_query=search_query,
            selected_tags=selected_tags,
            filters_payload=filters_payload,
            results_count=results_count
        )

        return JsonResponse({
            "status": "success",
            "success": True,
            "message": "Search criteria saved successfully.",
            "saved_search": {
                "id": str(saved.id),
                "name": saved.name,
                "search_query": saved.search_query,
                "selected_tags": saved.selected_tags,
                "filters": saved.filters_payload,
                "results_count": saved.results_count
            }
        })

    def delete(self, request, *args, **kwargs):
        from apps.candidates.models import SavedCandidateSearch
        search_id = kwargs.get('pk') or request.GET.get('id')
        if not search_id:
            return JsonResponse({"status": "error", "message": "Search ID required."}, status=400)

        deleted, _ = SavedCandidateSearch.objects.filter(user=request.user, id=search_id).delete()
        return JsonResponse({"status": "success", "deleted": bool(deleted)})


class CandidateRecentSearchesAPIView(RecruiterRequiredMixin, View):
    """
    API endpoint returning recent searches for recruiter.
    """
    def get(self, request, *args, **kwargs):
        from apps.candidates.models import RecentCandidateSearch
        recent = RecentCandidateSearch.objects.filter(user=request.user).order_by('-created_at')[:10]
        results = []
        for r in recent:
            results.append({
                "id": str(r.id),
                "search_query": r.search_query,
                "selected_tags": r.selected_tags,
                "filters": r.filters_payload,
                "results_count": r.results_count,
                "created_at": r.created_at.strftime("%b %d, %H:%M")
            })
        return JsonResponse({"recent_searches": results})


class CandidateAutocompleteView(RecruiterRequiredMixin, View):
    """
    Universal Dynamic candidate & taxonomy autocomplete suggestions.
    Fast, debounced, indexed/multi-field partial search with rank ordering.
    Supports candidate name, email, phone, designation, company, skills, and location.
    """
    def get(self, request, *args, **kwargs):
        import urllib.parse
        from django.db.models import Q
        stype = request.GET.get('type', 'all').strip().lower()
        q = request.GET.get('q', '').strip()

        if not q or len(q) < 2:
            return JsonResponse({'query': q, 'count': 0, 'results': [], 'candidates': [], 'suggestions': []})

        user = request.user
        q_lower = q.lower()

        if stype == 'taxonomy':
            from apps.taxonomy.services.taxonomy_engine import TaxonomyEngine
            taxonomy_data = TaxonomyEngine.get_smart_suggestions(query=q, limit=12)
            results = []
            for s in taxonomy_data.get('results', []):
                results.append({
                    'id': s.get('id', ''),
                    'value': s['label'],
                    'name': s['label'],
                    'label': s['label'],
                    'title': s['label'],
                    'type': s.get('type', 'designation'),
                    'category': s.get('category', ''),
                    'score': s.get('score', 0.8),
                    'subtitle': f"{s.get('type', 'Keyword').title()} &bull; {s.get('category', '')}"
                })
            return JsonResponse({'query': q, 'count': len(results), 'results': results, 'suggestions': results})

        # Multi-field Candidate Directory Autocomplete Search.
        # Deliberately NO has_resume / resume filter: autocomplete must surface
        # every tenant-visible candidate (including resume-less extension uploads).
        candidates_qs = get_tenant_candidates_qs(user).select_related('user').prefetch_related('skills').filter(
            Q(full_name__icontains=q) |
            Q(user__first_name__icontains=q) |
            Q(user__last_name__icontains=q) |
            Q(user__email__icontains=q) |
            Q(user__phone_number__icontains=q) |
            Q(current_designation__icontains=q) |
            Q(current_company__icontains=q) |
            Q(skills__skill_name__icontains=q) |
            Q(location__icontains=q)
        ).distinct()[:20]

        results = []
        seen_ids = set()

        for cand in candidates_qs:
            if cand.id in seen_ids:
                continue
            seen_ids.add(cand.id)

            cand_name = cand.full_name or (cand.user.get_full_name().strip() if cand.user else '') or (cand.user.email if cand.user else 'Candidate')
            cand_name_lower = cand_name.lower()
            desig = cand.current_designation or ""
            desig_lower = desig.lower()
            comp = cand.current_company or ""
            comp_lower = comp.lower()
            skills = [s.skill_name for s in cand.skills.all()[:5] if s.skill_name]
            skills_lower = [s.lower() for s in skills]

            # Determine match relevance rank
            if cand_name_lower == q_lower:
                rank = 1
            elif cand_name_lower.startswith(q_lower):
                rank = 2
            elif q_lower in cand_name_lower:
                rank = 3
            elif desig_lower.startswith(q_lower) or q_lower in desig_lower:
                rank = 4
            elif any(q_lower in sk for sk in skills_lower):
                rank = 5
            elif q_lower in comp_lower:
                rank = 6
            else:
                rank = 7

            subtitle_parts = []
            if desig:
                subtitle_parts.append(desig)
            if comp:
                subtitle_parts.append(comp)
            subtitle = " · ".join(subtitle_parts) if subtitle_parts else (cand.location or "Candidate Profile")

            matched_skill = ""
            for sk in skills:
                if q_lower in sk.lower():
                    matched_skill = sk
                    break

            results.append({
                'id': str(cand.id),
                'value': cand_name,
                'name': cand_name,
                'title': desig or "Candidate",
                'designation': desig,
                'company': comp,
                'subtitle': subtitle,
                'location': cand.location or "",
                'skills': skills,
                'matched_skill': matched_skill,
                'rank': rank,
                'avatar': cand_name[0].upper() if cand_name else "C",
                'url': reverse('frontend:candidate_detail', kwargs={'pk': cand.id}),
            })

        results.sort(key=lambda x: (x['rank'], x['name'].lower()))
        top_results = results[:8]

        # If general search and no candidate profiles match, enrich with taxonomy suggestions
        if not top_results and stype in ['all', '']:
            from apps.taxonomy.services.taxonomy_engine import TaxonomyEngine
            taxonomy_data = TaxonomyEngine.get_smart_suggestions(query=q, limit=12)
            tax_results = []
            for s in taxonomy_data.get('results', []):
                tax_results.append({
                    'id': s.get('id', ''),
                    'value': s['label'],
                    'name': s['label'],
                    'label': s['label'],
                    'title': s['label'],
                    'type': s.get('type', 'designation'),
                    'category': s.get('category', ''),
                    'score': s.get('score', 0.8),
                    'subtitle': f"{s.get('type', 'Keyword').title()} &bull; {s.get('category', '')}"
                })
            return JsonResponse({
                'query': q,
                'count': len(tax_results),
                'total_matches': len(tax_results),
                'results': tax_results,
                'candidates': [],
                'suggestions': tax_results,
                'view_all_url': f"{reverse('frontend:candidate_search')}?q={urllib.parse.quote(q)}"
            })

        return JsonResponse({
            'query': q,
            'count': len(top_results),
            'total_matches': len(results),
            'results': top_results,
            'candidates': top_results,
            'suggestions': top_results,
            'view_all_url': f"{reverse('frontend:candidate_search')}?q={urllib.parse.quote(q)}"
        })


class JobCandidatesView(RecruiterRequiredMixin, ListView):
    model = Application
    template_name = 'job_candidates.html'
    context_object_name = 'applications'
    paginate_by = 10

    def get_queryset(self):
        self.job = get_object_or_404(get_tenant_jobs_qs(self.request.user), id=self.kwargs['job_id'])
        queryset = get_tenant_applications_qs(self.request.user).filter(job=self.job).select_related('candidate__user').prefetch_related('candidate__skills', 'candidate__educations')
        
        # Sync ATS scores for applications under this job
        from services.candidate_matching_service import CandidateMatchingService
        for app in queryset:
            if app.match_score == 0.0:
                CandidateMatchingService.update_ats_scores(candidate_id=app.candidate.id, job_id=self.job.id)
                
        # Refetch
        queryset = Application.objects.filter(job=self.job).select_related('candidate__user').prefetch_related('candidate__skills', 'candidate__educations')

        # Search
        q = self.request.GET.get('q', '').strip()
        if q:
            queryset = queryset.filter(
                Q(candidate__full_name__icontains=q) | 
                Q(candidate__user__email__icontains=q) |
                Q(candidate__current_company__icontains=q) |
                Q(candidate__current_designation__icontains=q)
            )
            
        # Filters:
        # Experience
        exp = self.request.GET.get('experience', '').strip()
        if exp:
            if exp == 'fresher':
                queryset = queryset.filter(candidate__total_experience=0)
            elif exp == '1-3':
                queryset = queryset.filter(candidate__total_experience__gte=1, candidate__total_experience__lte=3)
            elif exp == '3-5':
                queryset = queryset.filter(candidate__total_experience__gte=3, candidate__total_experience__lte=5)
            elif exp == '5-10':
                queryset = queryset.filter(candidate__total_experience__gte=5, candidate__total_experience__lte=10)
            elif exp == '10+':
                queryset = queryset.filter(candidate__total_experience__gt=10)

        # Location
        location = self.request.GET.get('location', '').strip()
        if location:
            queryset = queryset.filter(candidate__location__icontains=location)
            
        # Education
        education = self.request.GET.get('education', '').strip()
        if education:
            queryset = queryset.filter(candidate__educations__degree__icontains=education).distinct()
            
        # ATS Score
        ats_score = self.request.GET.get('ats_score', '').strip()
        if ats_score:
            if ats_score == '90+':
                queryset = queryset.filter(match_score__gte=90)
            elif ats_score == '75-90':
                queryset = queryset.filter(match_score__gte=75, match_score__lt=90)
            elif ats_score == '60-75':
                queryset = queryset.filter(match_score__gte=60, match_score__lt=75)
            elif ats_score == 'below-60':
                queryset = queryset.filter(match_score__lt=60)
                
        # Status
        status = self.request.GET.get('status', '').strip()
        if status:
            queryset = queryset.filter(stage=status)
            
        # Sorting
        sort_by = self.request.GET.get('sort_by', 'newest').strip()
        if sort_by == 'highest_ats' or sort_by == 'ats':
            queryset = queryset.order_by('-match_score', '-created_at')
        elif sort_by == 'highest_experience' or sort_by == 'experience':
            queryset = queryset.order_by('-candidate__total_experience', '-created_at')
        elif sort_by == 'highest_match' or sort_by == 'match':
            queryset = queryset.order_by('-match_score', '-created_at')
        else: # newest
            queryset = queryset.order_by('-created_at')

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['job'] = self.job
        context['total_applications_count'] = Application.objects.filter(job=self.job).count()
        
        from apps.notifications.models import RecruiterEmailAccount
        from apps.notifications.services import get_ats_template_options
        context['email_templates'] = get_ats_template_options()
        context['recruiter_email_accounts'] = RecruiterEmailAccount.objects.filter(recruiter=self.request.user, is_verified=True)

        # Get stages lists for filters
        context['stage_choices'] = Application.ApplicationStage.choices
        
        # Capture filter inputs for form persistent state
        context['q'] = self.request.GET.get('q', '')
        context['selected_experience'] = self.request.GET.get('experience', '')
        context['selected_sort_by'] = self.request.GET.get('sort_by', 'newest')
        context['selected_location'] = self.request.GET.get('location', '')
        context['selected_education'] = self.request.GET.get('education', '')
        context['selected_ats_score'] = self.request.GET.get('ats_score', '')
        context['selected_status'] = self.request.GET.get('status', '')
        
        return context


def _extract_candidate_ids(data):
    candidate_ids = []
    if hasattr(data, 'getlist'):
        c_val = data.getlist('candidate_ids[]') or data.getlist('candidate_ids')
        if not c_val:
            raw = data.get('candidate_ids') or data.get('candidate_ids[]')
            if isinstance(raw, list):
                c_val = raw
            elif isinstance(raw, str):
                c_val = [c.strip() for c in raw.split(',') if c.strip()]
        candidate_ids = [str(x).strip() for x in c_val if str(x).strip()]
    elif isinstance(data, dict):
        c_val = data.get('candidate_ids') or data.get('candidate_ids[]')
        if isinstance(c_val, list):
            candidate_ids = [str(x).strip() for x in c_val if str(x).strip()]
        elif isinstance(c_val, str):
            candidate_ids = [c.strip() for c in c_val.split(',') if c.strip()]
    return candidate_ids


class JobCandidatesEmailToClientView(RecruiterRequiredMixin, View):
    """
    Sends bulk client presentation email for selected candidates of a job,
    with template selection, placeholder rendering, and EmailLog tracking.
    """
    def post(self, request, job_id, *args, **kwargs):
        job = get_object_or_404(get_tenant_jobs_qs(request.user), id=job_id)
        
        data = {}
        try:
            if request.body:
                data = json.loads(request.body.decode('utf-8'))
        except Exception:
            pass

        if not data and hasattr(request, 'POST') and request.POST:
            data = request.POST

        candidate_ids = _extract_candidate_ids(data)

        to_email_raw = (data.get('to_email') or '').strip()
        cc_email_raw = (data.get('cc') or '').strip()
        bcc_email_raw = (data.get('bcc') or '').strip()

        to_emails = [e.strip() for e in re.split(r'[,;]+', to_email_raw) if e.strip()]
        cc_emails = [e.strip() for e in re.split(r'[,;]+', cc_email_raw) if e.strip()]
        bcc_emails = [e.strip() for e in re.split(r'[,;]+', bcc_email_raw) if e.strip()]

        if not to_emails or any('@' not in e for e in to_emails):
            return JsonResponse({'success': False, 'message': 'Valid recipient "To" email address(es) are required.'}, status=400)

        to_email = ", ".join(to_emails)
        cc_email = ", ".join(cc_emails)
        bcc_email = ", ".join(bcc_emails)

        subject = (data.get('subject') or f"Candidate Profiles for {job.title}").strip()
        body = (data.get('body') or '').strip()
        template_id = data.get('template_id')
        attach_resumes = str(data.get('attach_resumes', 'false')).lower() in ('true', '1', 'yes')
        attach_tracker = str(data.get('attach_tracker', 'true')).lower() in ('true', '1', 'yes')
        email_account_id = data.get('email_account_id')

        if not candidate_ids:
            return JsonResponse({'success': False, 'message': 'Please select at least one candidate.'}, status=400)

        candidates = CandidateProfile.objects.filter(id__in=candidate_ids).select_related('user').prefetch_related('skills', 'experiences', 'educations')
        if not candidates.exists():
            return JsonResponse({'success': False, 'message': 'Selected candidates not found.'}, status=404)

        connected_account = None
        from apps.notifications.models import RecruiterEmailAccount
        if email_account_id:
            try:
                connected_account = RecruiterEmailAccount.objects.get(
                    id=email_account_id,
                    recruiter=request.user,
                    is_verified=True
                )
            except RecruiterEmailAccount.DoesNotExist:
                return JsonResponse({'success': False, 'message': 'Selected email account is invalid or unauthorized.'}, status=400)
        else:
            connected_account = RecruiterEmailAccount.objects.filter(
                recruiter=request.user,
                is_verified=True,
                account_type='OAUTH',
                provider__in=['GMAIL', 'GOOGLE_WORKSPACE'],
                is_default=True
            ).first()
            if not connected_account:
                connected_account = RecruiterEmailAccount.objects.filter(
                    recruiter=request.user,
                    is_verified=True,
                    account_type='OAUTH',
                    provider__in=['GMAIL', 'GOOGLE_WORKSPACE']
                ).first()
            if not connected_account:
                connected_account = RecruiterEmailAccount.objects.filter(recruiter=request.user, is_verified=True, is_default=True).first()
                if not connected_account:
                    connected_account = RecruiterEmailAccount.objects.filter(recruiter=request.user, is_verified=True).first()

        if not connected_account:
            return JsonResponse({
                'success': False,
                'message': 'No connected email mailbox found. Please connect your Gmail or Custom SMTP account in Settings under "My Email Accounts".',
                'needs_email_connection': True
            }, status=400)

        template_name = None
        from apps.notifications.services import resolve_ats_template
        if template_id:
            resolved_tpl = resolve_ats_template(template_id)
            if resolved_tpl:
                template_name = resolved_tpl.get("name")
                if not subject or subject == f"Candidate Profiles for {job.title}":
                    subject = resolved_tpl.get("subject") or subject
                if not body:
                    body = resolved_tpl.get("body") or body

        try:
            from apps.notifications.services import (
                render_email_content,
                send_ats_email,
                build_candidate_tracker_plain,
                build_candidate_tracker_xlsx,
                build_html_body,
                read_candidate_resume,
            )

            primary_candidate = candidates.first()
            client_name = to_email.split(',')[0].strip().split('@')[0].capitalize() if to_email else "Client"
            rendered_subject = render_email_content(subject, candidate=primary_candidate, job=job, recruiter=request.user, client_name=client_name)
            rendered_body = render_email_content(body, candidate=primary_candidate, job=job, recruiter=request.user, client_name=client_name)

            plain_body = f"{rendered_body}\n\nSelected Candidates List:\n{build_candidate_tracker_plain(candidates)}"
            html_body = build_html_body(rendered_body, candidates)

            attachments = []
            if attach_resumes:
                for c in candidates:
                    resume_att = read_candidate_resume(c)
                    if resume_att:
                        attachments.append(resume_att)

            if attach_tracker:
                try:
                    excel_bytes = build_candidate_tracker_xlsx(candidates, job=job)
                    if excel_bytes:
                        attachments.append({
                            "filename": "candidate_tracker.xlsx",
                            "content": excel_bytes,
                            "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        })
                except Exception as exc_err:
                    logger.warning(f"Could not generate candidate tracker Excel: {exc_err}")

            email_log, success, message = send_ats_email(
                sender=request.user,
                recipient_email=to_email,
                subject=rendered_subject,
                body=plain_body,
                html_body=html_body,
                cc=cc_email,
                bcc=bcc_email,
                template_name=template_name or "Job Candidates Email to Client",
                candidate_ids=candidate_ids,
                attachments=attachments,
                request=request,
                email_account=connected_account
            )

            if success:
                logger.info(f"[EMAIL TO CLIENT] Successfully sent email for job {job.title} to {to_email} with {candidates.count()} candidates.")
                return JsonResponse({
                    'success': True,
                    'message': f'Successfully sent email to {to_email} with {candidates.count()} candidate profile(s).'
                })
            else:
                return JsonResponse({'success': False, 'message': message}, status=400)
        except Exception as exc:
            logger.error(f"Failed to send email to client: {exc}")
            return JsonResponse({'success': False, 'message': f'Failed to send email: {str(exc)}'}, status=400)


class JobCandidatesAISuggestEmailView(RecruiterRequiredMixin, View):
    """
    Uses OpenAI to generate a professional email subject and body presenting
    selected candidates to a client.
    """
    def post(self, request, job_id, *args, **kwargs):
        job = get_object_or_404(get_tenant_jobs_qs(request.user), id=job_id)
        
        data = {}
        try:
            if request.body:
                data = json.loads(request.body.decode('utf-8'))
        except Exception:
            pass

        if not data and hasattr(request, 'POST') and request.POST:
            data = request.POST

        candidate_ids = _extract_candidate_ids(data)
        logger.info(f"DEBUG AISuggest: data type={type(data)}, candidate_ids={candidate_ids}")

        if not candidate_ids:
            logger.info(f"DEBUG AISuggest: returning 400 because candidate_ids is empty. data={data}")
            return JsonResponse({'success': False, 'message': 'Please select at least one candidate.'}, status=400)

        candidates = CandidateProfile.objects.filter(id__in=candidate_ids).select_related('user').prefetch_related('skills', 'experiences', 'educations')

        openai_api_key = getattr(settings, "OPENAI_API_KEY", os.environ.get("OPENAI_API_KEY"))
        if not openai_api_key:
            return JsonResponse({
                'success': True,
                'subject': f"Candidate Shortlist for {job.title}",
                'body': f"Dear Hiring Manager,\n\nWe are pleased to present the following shortlisted candidates for the {job.title} position:\n\n" +
                        "\n".join([f"- {c.full_name}: {c.current_designation or 'Professional'} with {c.total_experience} years of experience." for c in candidates]) +
                        "\n\nPlease review their profiles and let us know your availability for interviews.\n\nBest regards,\nTalentVault Team"
            })

        try:
            from openai import OpenAI
            client = OpenAI(api_key=openai_api_key, timeout=30.0)
            
            candidate_summaries = "\n".join([
                f"Name: {c.full_name}\nDesignation: {c.current_designation} at {c.current_company}\nExperience: {c.total_experience} years\nSkills: {', '.join([s.skill_name for s in c.skills.all()[:8]])}\nSummary: {c.summary[:200]}"
                for c in candidates
            ])

            prompt = f"""
            Job Title: {job.title}
            Job Location: {job.location}
            Job Description Summary: {job.description[:600]}

            Selected Candidates:
            {candidate_summaries}

            Task: Write a professional email presentation subject and body for a client highlighting why these candidates are a great fit for the position. Return JSON with keys 'subject' and 'body'.
            """

            completion = client.chat.completions.create(
                model=getattr(settings, "OPENAI_MODEL_NAME", "gpt-4.1-mini"),
                messages=[
                    {"role": "system", "content": "You are an expert technical recruiter writing professional candidate presentation emails to hiring clients. Output valid JSON with 'subject' and 'body'."},
                    {"role": "user", "content": prompt}
                ],
                response_format={"type": "json_object"},
                temperature=0.7
            )

            result = json.loads(completion.choices[0].message.content)
            return JsonResponse({
                'success': True,
                'subject': result.get('subject', f"Candidate Profiles for {job.title}"),
                'body': result.get('body', "Dear Client,\n\nPlease find attached the candidate profiles.")
            })
        except Exception as exc:
            logger.error(f"AI suggest email generation error: {exc}")
            return JsonResponse({
                'success': True,
                'subject': f"Candidate Shortlist for {job.title}",
                'body': f"Dear Hiring Manager,\n\nWe are pleased to present the shortlisted candidates for {job.title}:\n\n" +
                        "\n".join([f"- {c.full_name} ({c.current_designation})" for c in candidates]) +
                        "\n\nBest regards,\nTalentVault"
            })


class CandidateRetryInvitationView(RecruiterRequiredMixin, View):
    """
    Allows recruiter to manually send or retry sending the candidate profile invitation email.
    Manual sends bypass the queue and send immediately.
    """
    def post(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(CandidateProfile, pk=pk)
        from apps.accounts.services.email_service import send_candidate_profile_invitation_email
        success, message = send_candidate_profile_invitation_email(
            profile=candidate,
            request=request,
            force_resend=True,
            queue_email=False
        )
        if success:
            sent_at_str = candidate.profile_invitation_sent_at.strftime('%b %d, %Y %H:%M') if candidate.profile_invitation_sent_at else ''
            return JsonResponse({
                "success": True,
                "message": "Candidate profile invitation email sent successfully.",
                "sent_at": sent_at_str
            })
        else:
            return JsonResponse({
                "success": False,
                "message": message
            }, status=400)


class SaveCandidateNotesView(RecruiterRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(CandidateProfile, pk=pk)
        notes = request.POST.get('notes', '').strip()
        profile.recruiter_notes = notes
        profile.save()
        
        # Add to audit log
        profile.audit_logs.append({
            "action": "Updated recruiter notes",
            "timestamp": timezone.now().isoformat(),
            "user": request.user.email
        })
        profile.save()
        
        messages.success(request, "Recruiter notes saved successfully.")
        
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('frontend:candidate_detail', pk=pk)


class MockQuerySet:
    def __init__(self, items):
        self.items = items
    def all(self):
        return self.items
    def exists(self):
        return len(self.items) > 0
    def count(self):
        return len(self.items)

class CandidateProfileWrapper:
    def __init__(self, original, data_overrides, rel_overrides):
        self._original = original
        self._data_overrides = data_overrides
        self._rel_overrides = rel_overrides

    def __getattr__(self, name):
        if name in self._rel_overrides:
            return self._rel_overrides[name]
        if name in self._data_overrides:
            return self._data_overrides[name]
        return getattr(self._original, name)

    def __str__(self):
        return str(self._original)


def find_duplicate_candidates(profile, limit=25):
    """
    Bounded duplicate detection.

    Only candidates sharing an exact identifier (email / phone / LinkedIn /
    resume hash) with `profile` are compared and scored. This avoids scanning
    and scoring every candidate row on a normal page request, which is a major
    cause of Render worker timeouts / OOM.
    """
    from services.resume_intelligence import ResumeIntelligenceService
    from django.db.models import Q

    identifier_q = Q()
    obj_user = getattr(profile, 'user', None)
    if obj_user:
        if obj_user.email:
            identifier_q |= Q(user__email__iexact=obj_user.email)
        if getattr(obj_user, 'phone_number', None):
            identifier_q |= Q(user__phone_number=obj_user.phone_number)
    if profile.linkedin_url and profile.linkedin_url.strip():
        identifier_q |= Q(linkedin_url__iexact=profile.linkedin_url.strip())
    if profile.sha256:
        identifier_q |= Q(sha256=profile.sha256)

    if not identifier_q:
        return []

    other_candidates = (
        CandidateProfile.objects.exclude(id=profile.id)
        .filter(identifier_q)
        .select_related('user')
        .prefetch_related('skills')
        .distinct()[:limit]
    )
    duplicates = []
    for c in other_candidates:
        res = ResumeIntelligenceService.calculate_duplicate_similarity(profile, c)
        if res["is_duplicate"]:
            duplicates.append(res)
    return duplicates


class CandidateDetailView(RecruiterRequiredMixin, DetailView):
    model = CandidateProfile
    template_name = 'candidate_detail.html'
    context_object_name = 'candidate'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('candidate_login')}?next={request.path}")
        if request.user.role == User.Role.CANDIDATE:
            candidate_id = kwargs.get('pk')
            user_profile = getattr(request.user, 'candidate_profile', None)
            is_owner = False
            if user_profile and str(user_profile.id) == str(candidate_id):
                is_owner = True
            elif CandidateProfile.objects.filter(pk=candidate_id, user=request.user).exists():
                is_owner = True

            if is_owner:
                return redirect('frontend:candidate_profile')
            return redirect('frontend:candidate_dashboard')
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        from apps.applications.models import Application
        return get_tenant_candidates_qs(self.request.user).select_related(
            'user', 'uploaded_by', 'created_by', 'edited_by'
        ).prefetch_related(
            'skills', 'experiences', 'educations', 'projects', 'certifications', 'candidate_tags',
            Prefetch(
                'job_applications',
                queryset=Application.objects.select_related('job', 'recruiter').prefetch_related(
                    'status_history', 'interview_rounds'
                ),
            ),
        )

    def get_context_data(self, **kwargs):
        from apps.jobs.models import Job
        from apps.applications.models import Application
        from datetime import datetime, date
        
        context = super().get_context_data(**kwargs)
        
        logger.info(f"[DETAIL_VIEW] Recruiter {self.request.user.email} accessed candidate profile: {self.object.id} ({self.object.full_name})")
        context['can_edit_candidate'] = can_edit_candidate(self.request.user, self.object)
        context['can_delete_candidate'] = is_admin_user(self.request.user)
        context['active_jobs'] = get_tenant_jobs_qs(self.request.user).filter(status='ACTIVE')
        context['stage_choices'] = Application.ApplicationStage.choices
        context['recruitment_stage_choices'] = Application.RecruitmentStage.choices
        context['recruitment_sub_status_choices'] = Application.RecruitmentSubStatus.choices
        context['recruitment_sub_status_by_stage_json'] = json.dumps({
            stage: [sub for sub in subs]
            for stage, subs in Application.RECRUITMENT_SUB_STATUS_BY_STAGE.items()
        })
        context['recruitment_sub_status_labels_json'] = json.dumps({
            value: str(label)
            for value, label in Application.RecruitmentSubStatus.choices
        })
        
        job_id = self.request.GET.get('job_id')
        selected_job = None
        match_details = None
        is_in_pipeline = False
        application_id = None
        
        if job_id:
            selected_job = get_tenant_jobs_qs(self.request.user).filter(id=job_id).first()
            if selected_job:
                from services.candidate_matching_service import CandidateMatchingService
                match_details = CandidateMatchingService.calculate_job_ats_score(self.object, selected_job)
                app = Application.objects.filter(candidate=self.object, job=selected_job).first()
                if app:
                    is_in_pipeline = app.in_pipeline
                    application_id = app.id
                
        context['selected_job'] = selected_job
        context['match_details'] = match_details
        context['is_in_pipeline'] = is_in_pipeline
        context['application_id'] = application_id
        
        # Duplicate detection is bounded to exact-identifier matches (see
        # find_duplicate_candidates) so opening a profile never scans and
        # scores the entire candidate table.
        context['duplicates'] = find_duplicate_candidates(self.object)
        
        # Determine which version to preview (default to self.object.current_version or latest available)
        version_param = self.request.GET.get('version')
        selected_version_id = None
        if version_param:
            try:
                selected_version_id = int(version_param)
            except ValueError:
                selected_version_id = None
                
        if selected_version_id is None:
            selected_version_id = self.object.current_version or 1

        version_str = str(selected_version_id)
        if self.object.resume_versions and version_str in self.object.resume_versions:
            version_data = self.object.resume_versions[version_str]["data"]
        else:
            current_ver_str = str(self.object.current_version) if self.object.current_version else "1"
            if self.object.resume_versions and current_ver_str in self.object.resume_versions:
                version_data = self.object.resume_versions[current_ver_str]["data"]
                selected_version_id = self.object.current_version
            elif self.object.resume_versions:
                available_keys = [int(k) for k in self.object.resume_versions.keys() if str(k).isdigit()]
                if available_keys:
                    latest_key = str(max(available_keys))
                    version_data = self.object.resume_versions[latest_key]["data"]
                    selected_version_id = int(latest_key)
                else:
                    version_data = {}
                    selected_version_id = self.object.current_version or 1
            else:
                # Reconstruct version data from database fields if versions are empty
                reconstructed_experiences = [
                    {
                        "company": e.company_name,
                        "designation": e.designation,
                        "start_date": e.start_date.strftime("%Y-%m-%d") if e.start_date else "",
                        "end_date": e.end_date.strftime("%Y-%m-%d") if e.end_date else ("Present" if e.is_current else ""),
                        "description": e.description,
                    } for e in self.object.experiences.all()
                ]
                if not reconstructed_experiences and isinstance(self.object.parsed_json, dict):
                    reconstructed_experiences = (
                        self.object.parsed_json.get('experience')
                        or self.object.parsed_json.get('work_experience')
                        or []
                    )
                version_data = {
                    "personal_info": {
                        "name": self.object.full_name,
                        "current_company": self.object.current_company,
                        "current_designation": self.object.current_designation,
                        "total_experience": float(self.object.total_experience) if self.object.total_experience is not None else 0.0,
                        "location": self.object.location,
                    },
                    "summary": self.object.summary,
                    "skills": [s.skill_name for s in self.object.skills.all()],
                    "experience": reconstructed_experiences,
                    "education": [
                        {
                            "institution": ed.institution,
                            "degree": ed.degree,
                            "field_of_study": ed.field_of_study,
                            "start_date": ed.start_date.strftime("%Y-%m-%d") if ed.start_date else "",
                            "end_date": ed.end_date.strftime("%Y-%m-%d") if ed.end_date else "",
                        } for ed in self.object.educations.all()
                    ],
                    "projects": [
                        {
                            "title": p.title,
                            "description": p.description,
                            "link": p.link,
                        } for p in self.object.projects.all()
                    ],
                    "certifications": [
                        {
                            "name": c.name,
                            "issuing_organization": c.issuing_organization,
                            "issue_date": c.issue_date.strftime("%Y-%m-%d") if c.issue_date else "",
                        } for c in self.object.certifications.all()
                    ]
                }
                selected_version_id = self.object.current_version or 1

        context['selected_version_id'] = selected_version_id

        def str_to_date(date_str):
            if not date_str:
                return None
            if isinstance(date_str, date):
                return date_str
            if isinstance(date_str, datetime):
                return date_str.date()
            try:
                return datetime.strptime(date_str, "%Y-%m-%d").date()
            except Exception:
                from apps.candidates.utils import parse_date_robust
                return parse_date_robust(date_str, None)

        # The parser emits experience records using the keys
        # ``company_name`` / ``job_title`` / ``responsibilities`` / ``process``
        # and may nest them under either ``experience`` or ``work_experience``.
        # Normalize every accepted source/field name into the shape the
        # template renders so existing records are never dropped.
        raw_experiences = (
            version_data.get('experience')
            or version_data.get('work_experience')
            or []
        )
        display_experiences = []
        for exp in raw_experiences:
            if not isinstance(exp, dict):
                continue
            s_date = str_to_date(exp.get('start_date'))
            e_date = str_to_date(exp.get('end_date'))
            is_curr = exp.get('end_date') == 'Present' or e_date is None

            description = exp.get('description') or ''
            if not description:
                responsibilities = exp.get('responsibilities')
                if isinstance(responsibilities, list):
                    description = '\n'.join(
                        f"\u2022 {r}" for r in responsibilities
                        if isinstance(r, str) and r.strip()
                    )
                elif isinstance(responsibilities, str):
                    description = responsibilities
            if not description:
                description = exp.get('process') or ''

            display_experiences.append({
                'company_name': exp.get('company') or exp.get('company_name') or '',
                'designation': exp.get('designation') or exp.get('title') or exp.get('job_title') or '',
                'description': description,
                'start_date': s_date,
                'end_date': e_date,
                'is_current': is_curr,
            })

        display_educations = []
        for edu in version_data.get('education', []):
            s_date = str_to_date(edu.get('start_date'))
            e_date = str_to_date(edu.get('end_date'))
            display_educations.append({
                'institution': edu.get('institution') or '',
                'degree': edu.get('degree') or '',
                'field_of_study': edu.get('field_of_study') or '',
                'start_date': s_date,
                'end_date': e_date,
            })

        class MockSkillObj:
            def __init__(self, name):
                self.skill_name = name

        display_skills = []
        for sk in version_data.get('skills', []):
            if isinstance(sk, dict):
                display_skills.append(MockSkillObj(sk.get('skill_name') or sk.get('name') or ''))
            else:
                display_skills.append(MockSkillObj(sk))

        display_projects = []
        for proj in version_data.get('projects', []):
            display_projects.append({
                'title': proj.get('title') or '',
                'description': proj.get('description') or '',
                'link': proj.get('link') or '',
            })

        display_certifications = []
        for cert in version_data.get('certifications', []):
            i_date = str_to_date(cert.get('issue_date'))
            display_certifications.append({
                'name': cert.get('name') or '',
                'issuing_organization': cert.get('issuing_organization') or '',
                'issue_date': i_date,
            })

        info = version_data.get('personal_info', {})
        display_full_name = info.get('name') or self.object.full_name
        display_summary = version_data.get('summary') or self.object.summary
        display_current_company = info.get('current_company') or self.object.current_company
        display_current_designation = info.get('current_designation') or self.object.current_designation
        display_total_experience = info.get('total_experience') or self.object.total_experience
        display_location = info.get('location') or self.object.location

        rel_overrides = {
            'experiences': MockQuerySet(display_experiences),
            'educations': MockQuerySet(display_educations),
            'projects': MockQuerySet(display_projects),
            'certifications': MockQuerySet(display_certifications),
            'skills': MockQuerySet(display_skills),
        }
        data_overrides = {
            'full_name': display_full_name,
            'summary': display_summary,
            'current_company': display_current_company,
            'current_designation': display_current_designation,
            'total_experience': display_total_experience,
            'location': display_location,
            'parsed_json': version_data,
        }
        wrapped_candidate = CandidateProfileWrapper(self.object, data_overrides, rel_overrides)
        context['candidate'] = wrapped_candidate
        
        # Version control timeline variables
        versions_list = sorted(list(self.object.resume_versions.values()), key=lambda x: x["version"])
        context['versions_list'] = versions_list
        context['has_undo'] = str(self.object.current_version - 1) in self.object.resume_versions
        context['has_redo'] = str(self.object.current_version + 1) in self.object.resume_versions
        context['prev_version'] = self.object.current_version - 1
        context['next_version'] = self.object.current_version + 1
        
        import os
        context['resume_filename'] = os.path.basename(self.object.resume.name) if self.object.resume else ""
        context['resume_extension'] = os.path.splitext(self.object.resume.name)[1].lower().replace('.', '') if self.object.resume else ""
        
        has_ocr_data = bool(self.object.raw_resume_text.strip()) or bool(self.object.parsed_json) or self.object.experiences.exists()
        file_physically_exists = False
        if self.object.resume:
            try:
                if self.object.resume.name and self.object.resume.storage.exists(self.object.resume.name):
                    file_physically_exists = True
            except Exception:
                pass
                
        if file_physically_exists:
            resume_exists = True
            resume_missing = False
        else:
            resume_exists = False
            resume_missing = bool(self.object.resume)
        context['resume_exists'] = resume_exists
        context['resume_missing'] = resume_missing
        
        from django.urls import reverse
        context['public_share_url'] = self.request.build_absolute_uri(
            reverse('frontend:public_candidate_profile', kwargs={'pk': self.object.pk})
        )
        
        # Fetch candidate's active/latest Job Application
        latest_app = None
        if selected_job:
            latest_app = Application.objects.filter(candidate_id=self.object.id, job=selected_job).select_related('job', 'created_by').first()
        if not latest_app:
            latest_app = Application.objects.filter(candidate_id=self.object.id).select_related('job', 'created_by').order_by('-created_at').first()
        context['latest_application'] = latest_app
        
        return context

from apps.candidates.forms import CandidateProfileForm

class CandidateUpdateView(RecruiterRequiredMixin, UpdateView):
    model = CandidateProfile
    template_name = 'candidate_form.html'
    form_class = CandidateProfileForm
    success_url = reverse_lazy('frontend:candidate_search')

    def get_queryset(self):
        return get_editable_candidates_qs(self.request.user)

    def get_success_url(self):
        return reverse_lazy('frontend:candidate_detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        response = super().form_valid(form)
        from services.candidate_matching_service import CandidateMatchingService
        CandidateMatchingService.update_ats_scores(candidate_id=self.object.id)
        return response

class CandidateDeleteView(RecruiterRequiredMixin, View):
    def post(self, request, id, *args, **kwargs):
        if not is_admin_user(request.user):
            return HttpResponseForbidden("You do not have permission to delete candidates.")
        try:
            with transaction.atomic():
                queryset = get_deletable_candidates_qs(request.user).select_for_update()
                candidate = get_object_or_404(queryset, id=id)
                user = candidate.user
                if user and user.role == 'CANDIDATE':
                    user.delete()
                else:
                    candidate.delete()
            messages.success(request, "Candidate deleted successfully.")
        except (Http404, CandidateProfile.DoesNotExist):
            messages.info(request, "Candidate already deleted.")
        except Exception as e:
            messages.error(request, "An unexpected error occurred while deleting the candidate.")
        return redirect('frontend:candidate_search')

class CandidateRejectView(RecruiterRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(get_tenant_candidates_qs(request.user), pk=pk)
        job_id = request.POST.get('job_id') or request.GET.get('job_id')
        if job_id:
            applications = Application.objects.filter(candidate=candidate, job_id=job_id)
        else:
            applications = Application.objects.filter(candidate=candidate)
            
        if applications.exists():
            for app in applications:
                old_stage = app.stage
                app.stage = 'SYSTEM_REJECTED'
                app.save()
                
                # Notify Recruiter
                Notification.objects.create(
                    recipient=request.user,
                    title="Candidate Rejected",
                    message=f"Candidate {candidate.full_name or candidate.user.email} was rejected for job {app.job.title}.",
                    notification_type='APPLICATION_STATUS'
                )
                # Notify Candidate
                if candidate.user:
                    Notification.objects.create(
                        recipient=candidate.user,
                        title="Application Status Updated",
                        message=f"Your application status for '{app.job.title}' has been updated to Rejected.",
                        notification_type='APPLICATION_STATUS'
                    )
            messages.success(request, f"Candidate {candidate.full_name or candidate.user.email} has been rejected.")
        else:
            messages.warning(request, "Candidate has no active applications to reject.")
            
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('frontend:candidate_detail', pk=pk)

class UpdateApplicationStageDirectView(RecruiterRequiredMixin, View):
    def post(self, request, app_id, *args, **kwargs):
        application = get_object_or_404(Application, id=app_id)
        old_stage = application.stage
        new_stage = request.POST.get('stage')
        
        if new_stage in dict(Application.ApplicationStage.choices):
            application.stage = new_stage
            application.save()
            
            if new_stage != old_stage:
                # Notify Recruiter
                Notification.objects.create(
                    recipient=request.user,
                    title="Application Stage Updated",
                    message=f"Candidate {application.candidate.full_name or application.candidate.user.email} was moved from {old_stage} to {new_stage} for job {application.job.title}.",
                    notification_type='APPLICATION_STATUS'
                )
                # Trigger notifications on INTERVIEW_SCHEDULE, OFFER_STAGE, JOINED
                if application.candidate.user and new_stage in ['INTERVIEW_SCHEDULE', 'OFFER_STAGE', 'JOINED']:
                    Notification.objects.create(
                        recipient=application.candidate.user,
                        title=f"Application Stage: {application.get_stage_display()}",
                        message=f"Your application status for the job '{application.job.title}' has been moved to {application.get_stage_display()}.",
                        notification_type='APPLICATION_STATUS'
                    )
                messages.success(request, f"Successfully updated stage for {application.candidate.full_name or application.candidate.user.email} to {application.get_stage_display()}.")
        else:
            messages.error(request, "Invalid stage choice.")
            
        return redirect('frontend:candidate_detail', pk=application.candidate.id)

class PublicCandidateProfileView(DetailView):
    model = CandidateProfile
    template_name = 'public_candidate_profile.html'
    context_object_name = 'candidate'

    def get_queryset(self):
        return CandidateProfile.objects.select_related('user').prefetch_related(
            'skills', 'experiences', 'educations', 'projects', 'certifications'
        )

    @method_decorator(noindex_response)
    def get(self, request, *args, **kwargs):
        try:
            self.object = self.get_object()
        except (Http404, CandidateProfile.DoesNotExist):
            return render(request, '404.html', {'message': 'Candidate profile no longer available.'}, status=404)
        except Exception as e:
            logger.error(f"Error loading public candidate profile view {kwargs.get('pk')}: {e}")
            return render(request, '404.html', {'message': 'Candidate profile no longer available.'}, status=404)
        
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        import os
        candidate = self.object
        try:
            context['resume_filename'] = os.path.basename(candidate.resume.name) if candidate.resume else ""
            context['resume_extension'] = os.path.splitext(candidate.resume.name)[1].lower().replace('.', '') if candidate.resume else ""
        except Exception:
            context['resume_filename'] = ""
            context['resume_extension'] = ""
        
        file_physically_exists = False
        if candidate.resume:
            try:
                if candidate.resume.name and candidate.resume.storage.exists(candidate.resume.name):
                    file_physically_exists = True
            except Exception:
                pass
                
        if file_physically_exists:
            resume_exists = True
            resume_missing = False
        else:
            resume_exists = False
            resume_missing = bool(candidate.resume)
        context['resume_exists'] = resume_exists
        context['resume_missing'] = resume_missing
        return context

def _experience_display(job):
    mn = job.min_experience or 0
    mx = job.max_experience or 0
    if mx and mn != mx:
        return f"{mn}\u2013{mx} Years"
    if mx:
        return f"{mx} Years"
    return f"{mn} Years"


def _job_is_open(job):
    if job.status != Job.JobStatus.ACTIVE:
        return False
    if job.closed_at is not None:
        return False
    if job.application_deadline and job.application_deadline < timezone.now():
        return False
    return True


def _build_meta_description(job):
    company = job.display_company or ""
    if company:
        desc = f"Apply for the {job.title} position at {company}."
    else:
        desc = f"Apply for the {job.title} position."
    if job.location:
        desc += f" Location: {job.location}."
    exp = _experience_display(job)
    if exp:
        desc += f" Experience: {exp}."
    if job.department:
        desc += f" Department: {job.department}."
    return desc[:300]


def _build_job_json_ld(job):
    plain = re.sub(r'<[^>]+>', ' ', job.description or "")
    plain = re.sub(r'\s+', ' ', plain).strip()

    # Build a structured PostalAddress only from real client location data.
    client = job.client
    postal = {}
    if client is not None:
        if getattr(client, 'city', None):
            postal["addressLocality"] = client.city
        if getattr(client, 'state', None):
            postal["addressRegion"] = client.state
        if getattr(client, 'country', None):
            postal["addressCountry"] = client.country

    is_remote = bool(job.is_remote) or (job.work_mode == 'REMOTE')
    if postal and not is_remote:
        postal["@type"] = "PostalAddress"
        job_location = {"@type": "Place", "address": postal}
    else:
        job_location = {"@type": "Place", "address": job.location or ""}

    data = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": job.title,
        "description": plain[:1000],
        "hiringOrganization": {"@type": "Organization", "name": job.display_company},
        "jobLocation": job_location,
    }
    if job.job_type:
        _schema_emp = {
            'FULL_TIME': 'FULL_TIME',
            'PART_TIME': 'PART_TIME',
            'CONTRACT': 'CONTRACTOR',
            'FREELANCE': 'CONTRACTOR',
            'ON_SITE': 'FULL_TIME',
            'HYBRID': 'FULL_TIME',
            'WORK_FROM_HOME': 'FULL_TIME',
        }.get(job.job_type)
        data["employmentType"] = _schema_emp or job.get_job_type_display()
    if job.created_at:
        data["datePosted"] = job.created_at.isoformat()
    if job.application_deadline:
        data["validThrough"] = job.application_deadline.isoformat()
    elif job.closed_at:
        data["validThrough"] = job.closed_at.isoformat()
    if job.min_salary is not None or job.max_salary is not None:
        base = {"@type": "MonetaryAmount", "currency": job.currency or "INR"}
        if job.min_salary is not None:
            base["minValue"] = float(job.min_salary)
        if job.max_salary is not None:
            base["maxValue"] = float(job.max_salary)
        data["baseSalary"] = base
    if job.min_experience:
        data["experienceRequirements"] = {
            "@type": "OccupationalExperienceRequirements",
            "monthsOfExperience": int(job.min_experience) * 12,
        }
    return data


def _format_job_description(raw):
    """Render a job description (plain text or HTML) as clean HTML for the public page."""
    import html as _html
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    if re.search(r'<[a-zA-Z][^>]*>', text):
        return text

    known_headings = {
        'about us', 'about the company', 'about the role', 'job overview',
        'job description', 'key responsibilities', 'responsibilities',
        'roles and responsibilities', 'requirements', 'key requirements',
        'skills', 'required skills', 'preferred skills', 'education',
        'qualifications', 'benefits', 'additional information',
        'why join us', 'what we offer',
    }
    bullet_re = re.compile(r'^(\d+[.)]\s|[-*\u2022\u00b7\u2023\u25aa\u25e6]\s*)')

    out = []
    para = []
    list_items = []

    def flush_para():
        if para:
            out.append('<p>' + _html.escape(' '.join(para)) + '</p>')
            para.clear()

    def flush_list():
        if list_items:
            items = ''.join('<li>' + _html.escape(i) + '</li>' for i in list_items)
            out.append('<ul>' + items + '</ul>')
            list_items.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            flush_list()
            flush_para()
            continue

        low = stripped.lower().rstrip(':').strip()
        if stripped.endswith(':') and len(stripped) <= 60 and low in known_headings:
            flush_list()
            flush_para()
            out.append('<h3>' + _html.escape(stripped.rstrip(':')) + '</h3>')
            continue

        if bullet_re.match(stripped):
            flush_para()
            list_items.append(bullet_re.sub('', stripped, count=1))
            continue

        flush_list()
        para.append(stripped)

    flush_list()
    flush_para()
    return ''.join(out)


class PublicJobShareView(DetailView):
    model = Job
    template_name = 'public_job_share.html'
    context_object_name = 'job'

    def get_queryset(self):
        return Job.objects.select_related('company', 'client').prefetch_related('skills')

    def get(self, request, *args, **kwargs):
        try:
            self.object = self.get_object()
        except (Http404, Job.DoesNotExist):
            return render(request, '404.html', {'message': 'Job no longer available.'}, status=404)
        except Exception as e:
            logger.error(f"Error loading public job share view {kwargs.get('pk')}: {e}")
            return render(request, '404.html', {'message': 'Job no longer available.'}, status=404)
        
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        job = self.object
        try:
            share_url = self.request.build_absolute_uri(
                reverse('frontend:public_job_share', kwargs={'pk': job.pk})
            )
        except Exception:
            share_url = ""
        context['share_url'] = share_url
        
        jd_file = job.jd_file if job.jd_file else None
        context['jd_file'] = jd_file
        context['job_description_file'] = jd_file
        
        if jd_file:
            import os
            try:
                filename = os.path.basename(jd_file.name)
            except Exception:
                filename = str(jd_file)
            
            ext = os.path.splitext(filename)[1].lower() if '.' in filename else ''
            context['jd_file_name'] = filename
            context['jd_file_ext'] = ext
            context['is_pdf'] = (ext == '.pdf')
            context['is_docx'] = (ext in ['.docx', '.doc'])

            from utils.s3 import get_presigned_url
            jd_preview_url = get_presigned_url(jd_file, expires_in=7200, as_attachment=False, filename=filename)
            if not jd_preview_url:
                try:
                    jd_preview_url = reverse('frontend:share_job_jd_preview', kwargs={'pk': job.pk})
                except Exception:
                    jd_preview_url = ""
            context['jd_preview_url'] = jd_preview_url

            jd_download_url = get_presigned_url(jd_file, expires_in=7200, as_attachment=True, filename=filename)
            if not jd_download_url:
                try:
                    jd_download_url = reverse('frontend:share_job_jd_download', kwargs={'pk': job.pk})
                except Exception:
                    jd_download_url = ""
            context['jd_download_url'] = jd_download_url

            if ext in ['.docx', '.doc']:
                try:
                    import mammoth
                    with jd_file.open('rb') as docx_file:
                        result = mammoth.convert_to_html(docx_file)
                        context['jd_docx_html'] = result.value
                except Exception:
                    try:
                        import docx
                        with jd_file.open('rb') as docx_file:
                            doc = docx.Document(docx_file)
                            paras = [f"<p>{p.text.strip()}</p>" for p in doc.paragraphs if p.text.strip()]
                            context['jd_docx_html'] = "".join(paras)
                    except Exception:
                        context['jd_docx_html'] = None

        # --- Public page redesign context ---
        company = job.company
        about_text = ""
        if company and getattr(company, 'description', None):
            comp_desc = (company.description or "").strip()
            name_lower = (company.name or "").strip().lower()
            if comp_desc and comp_desc.lower() not in {
                name_lower,
                f"{name_lower} (organization)",
                "default company",
            }:
                about_text = comp_desc
        context['about_text'] = about_text

        context['experience_display'] = _experience_display(job)

        hero_meta_items = []
        if context['experience_display']:
            hero_meta_items.append(context['experience_display'])
        if job.job_type:
            hero_meta_items.append(job.get_job_type_display())
        if job.location:
            hero_meta_items.append(job.location)
        if job.work_mode:
            hero_meta_items.append(job.get_work_mode_display())
        if job.department:
            hero_meta_items.append(job.department)
        context['hero_meta_items'] = hero_meta_items

        context['is_accepting_applications'] = _job_is_open(job)
        context['job_description_html'] = _format_job_description(job.description)

        skills_list = []
        seen = set()
        for s in job.get_required_skills_list:
            if s and s not in seen:
                seen.add(s)
                skills_list.append(s)
        for s in job.get_preferred_skills_list:
            if s and s not in seen:
                seen.add(s)
                skills_list.append(s)
        if not skills_list:
            for sk in job.skills.all():
                if sk.skill_name and sk.skill_name not in seen:
                    seen.add(sk.skill_name)
                    skills_list.append(sk.skill_name)
        context['skills_list'] = skills_list
        context['education'] = (job.education or "").strip()

        similar_qs = Job.objects.filter(status=Job.JobStatus.ACTIVE).exclude(pk=job.pk)
        if job.department:
            dept_similar = similar_qs.filter(department__iexact=job.department)
            if dept_similar.exists():
                similar_qs = dept_similar
        context['similar_jobs'] = similar_qs.select_related('company', 'client').order_by('-created_at')[:5]

        context['meta_description'] = _build_meta_description(job)
        context['job_json_ld'] = json.dumps(_build_job_json_ld(job), ensure_ascii=False)

        return context

class PublicJobApplyView(View):
    """
    Public Endpoint for submitting job applications without requiring candidate login.
    """
    def post(self, request, job_id, *args, **kwargs):
        from apps.jobs.models import Job
        from apps.candidates.models import CandidateProfile, CandidateSkill, Education
        from apps.applications.models import Application, ApplicationHistory
        from apps.accounts.models import User
        from services.candidate_matching_service import CandidateMatchingService
        from apps.notifications.models import Notification
        import logging
        import os

        logger = logging.getLogger(__name__)
        job = get_object_or_404(Job, pk=job_id)
        
        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            'application/json' in request.headers.get('accept', '') or
            request.POST.get('is_ajax') == '1'
        )

        try:
            full_name = request.POST.get('full_name', '').strip()
            email = request.POST.get('email', '').strip().lower()
            phone_number = request.POST.get('phone_number', '').strip()
            current_location = request.POST.get('current_location', '').strip()
            total_experience_raw = request.POST.get('total_experience', '').strip()
            current_company = request.POST.get('current_company', '').strip()
            current_designation = request.POST.get('current_designation', '').strip()
            current_ctc_raw = request.POST.get('current_ctc', '').strip()
            expected_ctc_raw = request.POST.get('expected_ctc', '').strip()
            notice_period_raw = request.POST.get('notice_period', '').strip()
            preferred_location = request.POST.get('preferred_location', '').strip()
            highest_qualification = request.POST.get('highest_qualification', '').strip()
            skills_raw = request.POST.get('skills', '').strip()
            cover_letter = request.POST.get('cover_letter', '').strip()
            linkedin_url = request.POST.get('linkedin_url', '').strip()
            portfolio_url = request.POST.get('portfolio_url', '').strip()
            
            resume_file = request.FILES.get('resume_file')

            # Validation
            errors = []
            if not full_name:
                errors.append("Full Name is required.")
            if not email:
                errors.append("Email is required.")
            if not phone_number:
                errors.append("Phone Number is required.")
            if not current_location:
                errors.append("Current Location is required.")
            if not total_experience_raw:
                errors.append("Total Experience is required.")
            if not current_company:
                errors.append("Current Company is required.")
            if not current_designation:
                errors.append("Current Designation is required.")
            if not current_ctc_raw:
                errors.append("Current CTC is required.")
            if not expected_ctc_raw:
                errors.append("Expected CTC is required.")
            if not notice_period_raw:
                errors.append("Notice Period is required.")
            if not preferred_location:
                errors.append("Preferred Location is required.")
            if not highest_qualification:
                errors.append("Highest Qualification is required.")
            if not skills_raw:
                errors.append("Skills are required.")
            
            if not resume_file:
                errors.append("Resume upload is required (PDF Only).")
            else:
                filename_str = getattr(resume_file, 'name', '')
                ext = os.path.splitext(filename_str)[1].lower() if '.' in filename_str else ''
                if ext != '.pdf':
                    errors.append("Only PDF resumes are allowed.")
                elif resume_file.size > 10 * 1024 * 1024:
                    errors.append("Maximum file size allowed is 10 MB.")

            if errors:
                err_msg = errors[0] if len(errors) == 1 else " ".join(errors)
                if is_ajax:
                    return JsonResponse({'success': False, 'message': err_msg, 'errors': errors}, status=400)
                messages.error(request, err_msg)
                return redirect('frontend:public_job_share', pk=job.pk)

            # Numerical Parsing
            try:
                total_experience = float(total_experience_raw)
            except ValueError:
                total_experience = 0.0

            try:
                current_ctc = float(current_ctc_raw)
            except ValueError:
                current_ctc = None

            try:
                expected_ctc = float(expected_ctc_raw)
            except ValueError:
                expected_ctc = None

            try:
                notice_period = int(notice_period_raw)
            except ValueError:
                notice_period = 30

            # 1. Create or retrieve Candidate User (No candidate account login required)
            name_parts = full_name.split()
            first_name = name_parts[0] if name_parts else ''
            last_name = ' '.join(name_parts[1:]) if len(name_parts) > 1 else ''

            user, user_created = User.objects.get_or_create(
                email=email,
                defaults={
                    'role': User.Role.CANDIDATE,
                    'phone_number': phone_number,
                    'first_name': first_name,
                    'last_name': last_name,
                }
            )
            if user_created:
                user.set_unusable_password()
                user.save()
            elif phone_number and not user.phone_number:
                user.phone_number = phone_number
                user.save(update_fields=['phone_number'])

            # 2. Create Candidate Profile
            profile, _ = CandidateProfile.objects.get_or_create(user=user)

            # 3. Save Profile
            profile.full_name = full_name
            profile.location = current_location
            profile.total_experience = total_experience
            profile.current_company = current_company
            profile.current_designation = current_designation
            profile.current_salary = current_ctc
            profile.expected_salary = expected_ctc
            profile.notice_period = notice_period
            profile.preferred_location = preferred_location
            if linkedin_url:
                profile.linkedin_url = linkedin_url
            if portfolio_url:
                profile.portfolio_url = portfolio_url

            # 4. Save Resume File (No OCR/parsing - purely manual entry)
            if resume_file:
                from services.resume_storage_service import upload_and_verify_resume, copy_and_verify_original_resume
                orig_fn = getattr(resume_file, 'name', 'resume.pdf')
                saved_key, _ = upload_and_verify_resume(resume_file, orig_fn)
                profile.resume.name = saved_key
                profile.original_filename = orig_fn
                orig_key = copy_and_verify_original_resume(saved_key, orig_fn)
                if orig_key:
                    profile.original_file.name = orig_key
            profile.save()

            # 5. Save Skills
            skill_list = [s.strip() for s in skills_raw.split(',') if s.strip()]
            for sk_name in skill_list:
                CandidateSkill.objects.get_or_create(profile=profile, skill_name=sk_name)

            # 6. Save Experience
            if current_company or current_designation:
                from apps.candidates.models import Experience
                Experience.objects.get_or_create(
                    profile=profile,
                    company_name=current_company or "N/A",
                    designation=current_designation or "N/A",
                    defaults={'is_current': True}
                )

            # 7. Save Education
            if highest_qualification:
                Education.objects.get_or_create(
                    profile=profile,
                    degree=highest_qualification,
                    defaults={'institution': 'N/A'}
                )

            # Determine Recruiter User
            recruiter_user = job.created_by
            if not recruiter_user and job.company:
                member = job.company.members.first()
                if member:
                    recruiter_user = member.user

            # 8. Create or Update Application
            app, app_created = Application.objects.get_or_create(
                job=job,
                candidate=profile,
                defaults={
                    'recruiter': recruiter_user,
                    'stage': Application.ApplicationStage.OPEN,
                    'in_pipeline': True,
                    'cover_letter': cover_letter,
                    'current_company': current_company,
                    'current_designation': current_designation,
                    'total_experience': total_experience,
                    'current_ctc': current_ctc,
                    'expected_ctc': expected_ctc,
                    'notice_period': notice_period,
                    'preferred_location': preferred_location,
                    'current_location': current_location,
                    'mobile_number': phone_number,
                    'linkedin_url': linkedin_url,
                    'portfolio_url': portfolio_url,
                    'resume': profile.resume or resume_file,
                    'key_skills': skill_list,
                    'screening_answers': [],
                }
            )

            if not app_created:
                app.in_pipeline = True
                app.is_active = True
                app.stage = Application.ApplicationStage.OPEN
                app.cover_letter = cover_letter or app.cover_letter
                app.resume = profile.resume or resume_file or app.resume
                app.current_company = current_company
                app.current_designation = current_designation
                app.total_experience = total_experience
                app.current_ctc = current_ctc
                app.expected_ctc = expected_ctc
                app.notice_period = notice_period
                app.preferred_location = preferred_location
                app.current_location = current_location
                app.mobile_number = phone_number
                app.linkedin_url = linkedin_url or app.linkedin_url
                app.portfolio_url = portfolio_url or app.portfolio_url
                app.key_skills = skill_list
                app.save()

            # Create History Entry
            ApplicationHistory.objects.create(
                application=app,
                from_stage=Application.ApplicationStage.OPEN,
                to_stage=Application.ApplicationStage.OPEN,
                notes="Application submitted via Public Job Link."
            )

            # Sync & Store ATS Match Score
            try:
                CandidateMatchingService.update_ats_scores(candidate_id=profile.id, job_id=job.id)
                ats_data = CandidateMatchingService.calculate_job_ats_score(profile, job)
                app.match_score = ats_data.get('total_score', 0.0)
                app.save(update_fields=['match_score'])
            except Exception as ats_err:
                logger.warning(f"ATS score sync warning: {ats_err}")

            # Recruiter Notification
            if recruiter_user:
                try:
                    Notification.objects.create(
                        recipient=recruiter_user,
                        title="New Public Job Application",
                        message=f"{full_name} submitted an application for '{job.title}' via public link.",
                        notification_type='APPLICATION_STATUS'
                    )
                except Exception:
                    pass

            success_msg = "Application Submitted Successfully."

            if is_ajax:
                return JsonResponse({
                    'success': True,
                    'message': success_msg,
                    'application_id': str(app.id)
                })

            messages.success(request, success_msg)
            return redirect(reverse('frontend:public_job_share', kwargs={'pk': job.pk}) + '?applied=true')

        except Exception as e:
            logger.exception("Error processing public job application")
            error_message = str(e)
            if is_ajax:
                return JsonResponse({
                    'success': False,
                    'message': f"Application Error: {error_message}",
                    'error': error_message
                }, status=400)
            messages.error(request, f"Application Error: {error_message}")
            return redirect('frontend:public_job_share', pk=job_id)

class AddToPipelineView(RecruiterRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(CandidateProfile, pk=pk)
        job_id = request.POST.get('job_id')
        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json' or request.META.get('HTTP_ACCEPT') == 'application/json'
        
        if not job_id:
            if is_ajax:
                return JsonResponse({"success": False, "message": "Please select a job."}, status=400)
            messages.error(request, "Please select a job.")
            return redirect('frontend:candidate_detail', pk=pk)
            
        job = get_object_or_404(get_tenant_jobs_qs(request.user), id=job_id)
        
        # Prevent duplicate applications
        application, created = Application.objects.get_or_create(
            candidate=candidate,
            job=job,
            defaults={'stage': 'OPEN', 'in_pipeline': True, 'screening_answers': []}
        )
        if not created:
            application.in_pipeline = True
            application.save()
        
        # Calculate and sync ATS Score for this application
        from services.candidate_matching_service import CandidateMatchingService
        CandidateMatchingService.update_ats_scores(candidate_id=candidate.id, job_id=job.id)
        
        if created:
            messages.success(request, f"{candidate.full_name or candidate.user.email} added to {job.title} pipeline.")
            # Notify Recruiter
            Notification.objects.create(
                recipient=request.user,
                title="Candidate Added to Pipeline",
                message=f"Candidate {candidate.full_name or candidate.user.email} was added to the {job.title} pipeline.",
                notification_type='APPLICATION_STATUS'
            )
            # Notify Candidate
            if candidate.user:
                Notification.objects.create(
                    recipient=candidate.user,
                    title="Added to Recruitment Pipeline",
                    message=f"You have been added to the recruitment pipeline for {job.title}.",
                    notification_type='APPLICATION_STATUS'
                )
        else:
            messages.info(request, "Candidate is already in this job's pipeline.")
            
        if is_ajax:
            return JsonResponse({
                "success": True,
                "created": created,
                "message": "Candidate moved to Pipeline successfully." if created else "Candidate is already in Pipeline.",
                "in_pipeline": True
            })
            
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('frontend:ats_pipeline')


class BulkAddToPipelineView(RecruiterRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        import json
        candidate_ids = request.POST.getlist('candidate_ids') or request.POST.getlist('candidate_ids[]')
        job_id = request.POST.get('job_id')

        if not candidate_ids and request.POST.get('candidate_ids'):
            candidate_ids = [c.strip() for c in request.POST.get('candidate_ids').split(',') if c.strip()]

        if not candidate_ids and request.content_type == 'application/json':
            try:
                body = json.loads(request.body)
                job_id = job_id or body.get('job_id')
                candidate_ids = body.get('candidate_ids', [])
            except Exception:
                pass

        if not candidate_ids:
            return JsonResponse({
                "success": False,
                "message": "Please select at least one candidate."
            }, status=400)

        if not job_id:
            return JsonResponse({
                "success": False,
                "message": "Please select a job opening."
            }, status=400)

        job = get_object_or_404(get_tenant_jobs_qs(request.user), id=job_id)

        from django.db import transaction
        added_count = 0
        skipped_count = 0

        with transaction.atomic():
            candidates = CandidateProfile.objects.filter(id__in=candidate_ids)
            for candidate in candidates:
                application, created = Application.objects.get_or_create(
                    candidate=candidate,
                    job=job,
                    defaults={'stage': 'OPEN', 'in_pipeline': True, 'screening_answers': []}
                )
                if created:
                    added_count += 1
                    Notification.objects.create(
                        recipient=request.user,
                        title="Candidate Added to Pipeline",
                        message=f"Candidate {candidate.full_name or candidate.user.email} was added to the {job.title} pipeline.",
                        notification_type='APPLICATION_STATUS'
                    )
                else:
                    if not application.in_pipeline:
                        application.in_pipeline = True
                        application.save(update_fields=['in_pipeline'])
                        added_count += 1
                    else:
                        skipped_count += 1

        if added_count > 0 and skipped_count == 0:
            msg = f"{added_count} candidate{'s' if added_count > 1 else ''} added to pipeline successfully."
        elif added_count > 0 and skipped_count > 0:
            msg = f"{added_count} candidate{'s' if added_count > 1 else ''} added ({skipped_count} candidate{'s' if skipped_count > 1 else ''} already in pipeline)."
        else:
            msg = "Candidate is already in this pipeline."

        return JsonResponse({
            "success": True,
            "added_count": added_count,
            "skipped_count": skipped_count,
            "message": msg
        })


class RemoveFromPipelineView(RecruiterRequiredMixin, View):
    def post(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(CandidateProfile, pk=pk)
        job_id = request.POST.get('job_id')
        is_ajax = request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.content_type == 'application/json' or request.META.get('HTTP_ACCEPT') == 'application/json'
        
        if not job_id:
            if is_ajax:
                return JsonResponse({"success": False, "message": "Job ID is required."}, status=400)
            messages.error(request, "Job ID is required.")
            return redirect('frontend:candidate_detail', pk=pk)
            
        job = get_object_or_404(get_tenant_jobs_qs(request.user), id=job_id)
        
        application = Application.objects.filter(candidate=candidate, job=job).first()
        if application:
            application.in_pipeline = False
            application.save()
            
            # Notify Recruiter
            Notification.objects.create(
                recipient=request.user,
                title="Candidate Removed from Pipeline",
                message=f"Candidate {candidate.full_name or candidate.user.email} was removed from the {job.title} pipeline.",
                notification_type='APPLICATION_STATUS'
            )
            
            if is_ajax:
                return JsonResponse({
                    "success": True,
                    "message": "Candidate removed from Pipeline successfully.",
                    "in_pipeline": False
                })
            messages.success(request, f"{candidate.full_name or candidate.user.email} removed from {job.title} pipeline.")
        else:
            if is_ajax:
                return JsonResponse({"success": False, "message": "Application not found or not in pipeline."}, status=404)
            messages.info(request, "Candidate is not in this job's pipeline.")
            
        next_url = request.POST.get('next') or request.GET.get('next')
        if next_url:
            return redirect(next_url)
        return redirect('frontend:ats_pipeline')


import json

class UpdateApplicationStageView(RecruiterRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body)
            app_id = data.get('application_id')
            new_stage = data.get('new_stage')
            
            application = get_object_or_404(Application, id=app_id)
            old_stage = application.stage
            
            # Map frontend stage columns back to DB stage representation if applicable
            stage_mapping = {
                'APPLIED': 'OPEN',
                'SCREENING': 'SCREENING_SELECT',
                'SHORTLISTED': 'SYSTEM_SELECTED',
                'INTERVIEW': 'INTERVIEW_SCHEDULE',
                'TECHNICAL': 'INTERVIEW_SELECT',
                'HR': 'DOCUMENTATION_STAGE',
                'OFFER': 'OFFER_STAGE',
                'HIRED': 'JOINED',
                'REJECTED': 'SYSTEM_REJECTED'
            }
            if new_stage in stage_mapping:
                new_stage = stage_mapping[new_stage]
                
            application.stage = new_stage
            application.save()
            
            # Notify Recruiter
            Notification.objects.create(
                recipient=request.user,
                title="Application Stage Updated",
                message=f"Candidate {application.candidate.full_name or application.candidate.user.email} was moved from {old_stage} to {new_stage} for job {application.job.title}.",
                notification_type='APPLICATION_STATUS'
            )
            # Notify Candidate
            if application.candidate.user:
                if new_stage in ['INTERVIEW_SCHEDULE', 'OFFER_STAGE', 'JOINED']:
                    Notification.objects.create(
                        recipient=application.candidate.user,
                        title=f"Application Stage: {application.get_stage_display()}",
                        message=f"Your application status for '{application.job.title}' has been updated to {application.get_stage_display()}.",
                        notification_type='APPLICATION_STATUS'
                    )
            return JsonResponse({'status': 'success'})
        except Exception as e:
            return JsonResponse({'status': 'error', 'message': str(e)}, status=400)

class CompleteTaskView(RecruiterRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        task_type = request.POST.get('task_type')
        object_id = request.POST.get('object_id')
        
        if task_type == 'screen':
            app = get_object_or_404(Application, id=object_id)
            app.stage = 'SCREENING_FEEDBACK_PENDING'
            app.save()
            messages.success(request, f"Task complete: Screened {app.candidate.full_name or app.candidate.user.email}.")
        elif task_type == 'interview':
            interview = get_object_or_404(Interview, id=object_id)
            interview.status = 'COMPLETED'
            interview.save()
            messages.success(request, f"Task complete: Conducted interview for {interview.application.candidate.full_name or interview.application.candidate.user.email}.")
            
        return redirect('frontend:recruiter_dashboard')

class ATSPipelineView(RecruiterRequiredMixin, TemplateView):
    template_name = 'ats_pipeline.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        job_id = self.request.GET.get('job_id')
        tenant_jobs = get_tenant_jobs_qs(self.request.user)
        if not job_id:
            job = tenant_jobs.filter(status='ACTIVE').first()
        else:
            job = tenant_jobs.filter(id=job_id).first()
        
        context['selected_job'] = job
        context['all_jobs'] = tenant_jobs.filter(status='ACTIVE')
        
        if job:
            apps = Application.objects.filter(job=job, in_pipeline=True).select_related('candidate__user').prefetch_related('status_history')
            
            pipeline_columns = [
                {
                    'stage': 'APPLIED',
                    'label': 'Applied',
                    'color': '#3b82f6',
                    'db_stages': ['OPEN', 'SYSTEM_SUBMITTED']
                },
                {
                    'stage': 'SCREENING',
                    'label': 'Screening',
                    'color': '#f59e0b',
                    'db_stages': ['SCREENING_FEEDBACK_PENDING', 'SCREENING_SELECT']
                },
                {
                    'stage': 'SHORTLISTED',
                    'label': 'Shortlisted',
                    'color': '#10b981',
                    'db_stages': ['SYSTEM_SELECTED', 'AUTOMATION_SKIPPED']
                },
                {
                    'stage': 'INTERVIEW',
                    'label': 'Interview',
                    'color': '#8b5cf6',
                    'db_stages': ['INTERVIEW_SCHEDULE', 'INTERVIEW_IN_PROCESS']
                },
                {
                    'stage': 'TECHNICAL',
                    'label': 'Technical',
                    'color': '#6366f1',
                    'db_stages': ['INTERVIEW_SELECT']
                },
                {
                    'stage': 'HR',
                    'label': 'HR',
                    'color': '#ec4899',
                    'db_stages': ['DOCUMENTATION_STAGE', 'NEGOTIATION_STAGE']
                },
                {
                    'stage': 'OFFER',
                    'label': 'Offer',
                    'color': '#a855f7',
                    'db_stages': ['OFFER_STAGE', 'ACCEPTED', 'JOINING_CONFIRMATION_REQUESTED', 'JOINING_CONFIRMATION_RECEIVED']
                },
                {
                    'stage': 'HIRED',
                    'label': 'Hired',
                    'color': '#059669',
                    'db_stages': ['JOINED']
                },
                {
                    'stage': 'REJECTED',
                    'label': 'Rejected',
                    'color': '#ef4444',
                    'db_stages': ['SCREENING_REJECT', 'INTERVIEW_REJECT', 'SYSTEM_REJECTED', 'DROPOUT']
                }
            ]
            
            pipeline_data = []
            for col in pipeline_columns:
                pipeline_data.append({
                    'stage': col['stage'],
                    'label': col['label'],
                    'apps': apps.filter(stage__in=col['db_stages']),
                    'color': col['color']
                })
            context['pipeline'] = pipeline_data
        return context


class RecruitmentReportsView(RecruiterRequiredMixin, TemplateView):
    """
    Recruitment Reports: client-wise tracker, recruiter performance and the
    overall 9-stage pipeline funnel. All counts are derived from Application
    rows (not unique candidates).
    """
    template_name = 'recruitment_reports.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        apps = list(
            get_tenant_applications_qs(user)
            .select_related('job__client', 'job__company', 'recruiter')
            .prefetch_related('status_history')
        )

        ST = Application.RecruitmentStage
        SUB = Application.RecruitmentSubStatus

        def stage_of(app):
            return app.recruitment_stage or ST.SOURCED

        # ---- Client-wise Recruitment Tracker ----
        client_rows = {}
        for app in apps:
            name = None
            if app.job and app.job.client and getattr(app.job.client, 'company_name', '').strip():
                name = app.job.client.company_name.strip()
            elif app.job and app.job.company and app.job.company.name.strip():
                name = app.job.company.name.strip()
            else:
                name = 'Unassigned'

            row = client_rows.setdefault(name, {
                'name': name,
                'shared': 0, 'shortlisted': 0, 'interview': 0,
                'selected': 0, 'joined': 0, 'follow_up_due': 0, 'total': 0,
            })
            row['total'] += 1
            st = stage_of(app)
            if st == ST.SHARED_WITH_CLIENT:
                row['shared'] += 1
                if app.sub_status == SUB.AWAITING_FEEDBACK and app.is_follow_up_due():
                    row['follow_up_due'] += 1
            elif st == ST.CLIENT_SCREENING:
                row['shortlisted'] += 1
            elif st == ST.INTERVIEW_PROCESS:
                row['interview'] += 1
            elif st == ST.FINAL_DECISION:
                row['selected'] += 1
            if st == ST.JOINING_STATUS and app.sub_status == SUB.JOINED:
                row['joined'] += 1

        client_rows = sorted(client_rows.values(), key=lambda r: (-r['total'], r['name'].lower()))

        # ---- Recruiter Performance ----
        recruiter_rows = {}
        for app in apps:
            recruiter = app.recruiter
            if recruiter is None:
                key = 'unassigned'
                name = 'Unassigned'
            else:
                key = str(recruiter.id)
                name = (recruiter.get_full_name() or '').strip() or recruiter.email or 'Unknown'

            row = recruiter_rows.setdefault(key, {
                'id': key, 'name': name,
                'sourced': 0, 'shared': 0, 'selected': 0, 'joined': 0, 'total': 0,
            })
            row['total'] += 1
            st = stage_of(app)
            if st == ST.SOURCED:
                row['sourced'] += 1
            elif st == ST.SHARED_WITH_CLIENT:
                row['shared'] += 1
            elif st == ST.FINAL_DECISION:
                row['selected'] += 1
            if st == ST.JOINING_STATUS and app.sub_status == SUB.JOINED:
                row['joined'] += 1

        recruiter_rows = sorted(recruiter_rows.values(), key=lambda r: (-r['total'], r['name'].lower()))

        # ---- Rejected / On Hold / Backout Log ----
        LOG_SUB_STATUSES = {
            SUB.CLIENT_REJECTED, SUB.INTERVIEW_REJECTED, SUB.FINAL_REJECTED,
            SUB.INTERNAL_ON_HOLD, SUB.CLIENT_ON_HOLD, SUB.FINAL_ON_HOLD,
            SUB.BACKED_OUT, SUB.NO_SHOW, SUB.CANDIDATE_NO_SHOW,
        }

        def client_name_of(app):
            if app.job and app.job.client and getattr(app.job.client, 'company_name', '').strip():
                return app.job.client.company_name.strip()
            if app.job and app.job.company and app.job.company.name.strip():
                return app.job.company.name.strip()
            return 'Unassigned'

        rejection_log = []
        for app in apps:
            if app.sub_status not in LOG_SUB_STATUSES:
                continue

            reason = (app.reason or '').strip()
            if not reason:
                for h in app.status_history.all():
                    if h.remarks and h.remarks.strip():
                        reason = h.remarks.strip()
                        break

            recruiter = app.recruiter
            rejection_log.append({
                'candidate_id': app.candidate_id,
                'candidate_name': app.candidate.full_name or app.candidate.user.email,
                'client_name': client_name_of(app),
                'job_title': app.job.title if app.job else '',
                'stage_label': app.get_recruitment_stage_display(),
                'sub_status_label': app.get_sub_status_display(),
                'reason': reason,
                'recruiter_name': (recruiter.get_full_name() or recruiter.email or recruiter.username) if recruiter else 'Unassigned',
                'follow_up_date': app.follow_up_date,
                'updated_at': app.updated_at,
            })

        rejection_log.sort(key=lambda r: r['updated_at'], reverse=True)

        # ---- Overall Pipeline Funnel ----
        stage_labels = dict(ST.choices)
        funnel = []
        total = len(apps)
        for stage in ST:
            count = sum(1 for a in apps if stage_of(a) == stage.value)
            funnel.append({
                'stage': stage.value,
                'label': stage_labels[stage.value],
                'count': count,
                'pct': round((count / total) * 100) if total else 0,
            })

        context['client_rows'] = client_rows
        context['recruiter_rows'] = recruiter_rows
        context['rejection_log'] = rejection_log
        context['funnel'] = funnel
        context['total_applications'] = total
        return context


def _employee_display_name(user_obj):
    if user_obj is None:
        return 'System'
    full = (user_obj.get_full_name() or '').strip()
    if full:
        return full
    return user_obj.email or user_obj.username or 'Unknown'


class EmployeeActivityDashboardView(RecruiterRequiredMixin, TemplateView):
    """
    Employee-level activity tracking: who performed each stage action, plus a
    drill-down log of ApplicationStatusHistory entries.
    """
    template_name = 'employee_activity_dashboard.html'

    LOG_CAP = 200

    def _resolve_filters(self):
        request = self.request
        range_filter = request.GET.get('range', 'all').strip().lower()
        emp_filter = request.GET.get('employee', '').strip()
        if emp_filter:
            import uuid as _uuid
            try:
                _uuid.UUID(emp_filter)
            except (ValueError, AttributeError):
                emp_filter = ''
        start_date_str = request.GET.get('start_date', '').strip()
        end_date_str = request.GET.get('end_date', '').strip()
        return range_filter, emp_filter, start_date_str, end_date_str

    def _date_bounds(self, range_filter, start_date_str, end_date_str):
        from datetime import timedelta
        now = timezone.now()
        start = None
        end = None
        if range_filter == 'today':
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif range_filter == '7d':
            start = now - timedelta(days=7)
        elif range_filter == '30d':
            start = now - timedelta(days=30)
        elif range_filter == 'custom':
            s = parse_date(start_date_str)
            e = parse_date(end_date_str)
            if s and e and s > e:
                s, e = e, s
            if s:
                start = timezone.make_aware(datetime.combine(s, datetime.min.time()))
            if e:
                end = timezone.make_aware(datetime.combine(e, datetime.min.time())) + timedelta(days=1)
        return start, end

    def get(self, request, *args, **kwargs):
        context = self.get_context_data(**kwargs)
        if request.GET.get('format') == 'json':
            rows = []
            for r in context['activity_log']:
                rows.append({
                    'employee_name': r['employee_name'],
                    'candidate_id': str(r['candidate_id']),
                    'candidate_name': r['candidate_name'],
                    'candidate_url': r['candidate_url'],
                    'client_name': r['client_name'],
                    'job_title': r['job_title'],
                    'action': r['action'],
                    'reason': r['reason'],
                    'created_at': timezone.localtime(r['created_at']).strftime('%d %b %Y %H:%M'),
                })
            return JsonResponse({
                'employee_id': context['emp_filter'],
                'employee_name': context.get('selected_employee_name', ''),
                'count': len(rows),
                'rows': rows,
            })
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user

        range_filter, emp_filter, start_date_str, end_date_str = self._resolve_filters()
        start, end = self._date_bounds(range_filter, start_date_str, end_date_str)

        apps_qs = get_tenant_applications_qs(user)
        history_qs = ApplicationStatusHistory.objects.filter(
            application__in=apps_qs
        ).select_related(
            'application__candidate__user',
            'application__job__client',
            'application__job__company',
            'updated_by',
            'created_by',
        )
        cands_qs = get_tenant_candidates_qs(user)

        if start:
            history_qs = history_qs.filter(created_at__gte=start)
            cands_qs = cands_qs.filter(created_at__gte=start)
        if end:
            history_qs = history_qs.filter(created_at__lt=end)
            cands_qs = cands_qs.filter(created_at__lt=end)

        # ---- Gather the set of employees ----
        employee_ids = set()
        company = get_user_company(user)
        if company:
            employee_ids.update(
                User.objects.filter(company_affiliations__company=company).values_list('id', flat=True)
            )
        employee_ids.update(
            User.objects.filter(Q(is_superuser=True) | Q(is_staff=True) | Q(role=User.Role.SUPER_ADMIN)).values_list('id', flat=True)
        )
        employee_ids.update(h for h in history_qs.values_list('updated_by_id', flat=True) if h)
        employee_ids.update(h for h in history_qs.values_list('created_by_id', flat=True) if h)
        employee_ids.update(c for c in cands_qs.values_list('uploaded_by_id', flat=True) if c)
        employee_ids.update(c for c in cands_qs.values_list('created_by_id', flat=True) if c)
        employee_ids.update(a for a in apps_qs.values_list('recruiter_id', flat=True) if a)

        employees = list(
            User.objects.filter(id__in=employee_ids)
            .only('id', 'first_name', 'last_name', 'email')
            .order_by('first_name', 'email')
        )

        # ---- Summary counts (aggregated in SQL, no N+1 loops) ----
        SUB = Application.RecruitmentSubStatus
        SHARED_STAGE = Application.RecruitmentStage.SHARED_WITH_CLIENT.value

        REJECT_HOLD_SUBS = {
            SUB.CLIENT_REJECTED.value, SUB.INTERVIEW_REJECTED.value, SUB.FINAL_REJECTED.value,
            SUB.INTERNAL_ON_HOLD.value, SUB.CLIENT_ON_HOLD.value, SUB.FINAL_ON_HOLD.value,
            SUB.BACKED_OUT.value, SUB.NO_SHOW.value, SUB.CANDIDATE_NO_SHOW.value,
        }

        actor = Coalesce('updated_by_id', 'created_by_id')
        history_agg = list(
            history_qs.annotate(actor_id=actor)
            .values('actor_id')
            .annotate(
                total_actions=Count('id'),
                shared=Sum(Case(When(new_stage=SHARED_STAGE, then=1), default=0, output_field=IntegerField())),
                shortlisted=Sum(Case(When(new_sub_status=SUB.SHORTLISTED.value, then=1), default=0, output_field=IntegerField())),
                interview_scheduled=Sum(Case(When(new_sub_status=SUB.INTERVIEW_SCHEDULED.value, then=1), default=0, output_field=IntegerField())),
                selected=Sum(Case(When(new_sub_status=SUB.FINAL_SELECTED.value, then=1), default=0, output_field=IntegerField())),
                joined=Sum(Case(When(new_sub_status=SUB.JOINED.value, then=1), default=0, output_field=IntegerField())),
                rejected_hold=Sum(Case(When(new_sub_status__in=REJECT_HOLD_SUBS, then=1), default=0, output_field=IntegerField())),
            )
        )

        cand_agg = list(
            cands_qs.annotate(owner_id=Coalesce('uploaded_by_id', 'created_by_id'))
            .values('owner_id')
            .annotate(cvs_added=Count('id'))
        )

        summary = {
            e.id: {
                'id': str(e.id),
                'name': _employee_display_name(e),
                'email': e.email,
                'cvs_added': 0,
                'shared': 0,
                'shortlisted': 0,
                'interview_scheduled': 0,
                'selected': 0,
                'joined': 0,
                'rejected_hold': 0,
                'total_actions': 0,
            }
            for e in employees
        }

        for row in history_agg:
            eid = row['actor_id']
            if eid is None or eid not in summary:
                continue
            r = summary[eid]
            r['total_actions'] = row['total_actions'] or 0
            r['shared'] = row['shared'] or 0
            r['shortlisted'] = row['shortlisted'] or 0
            r['interview_scheduled'] = row['interview_scheduled'] or 0
            r['selected'] = row['selected'] or 0
            r['joined'] = row['joined'] or 0
            r['rejected_hold'] = row['rejected_hold'] or 0

        for row in cand_agg:
            eid = row['owner_id']
            if eid is not None and eid in summary:
                summary[eid]['cvs_added'] = row['cvs_added'] or 0

        summary_rows = sorted(summary.values(), key=lambda r: (-r['total_actions'], -r['cvs_added'], r['name'].lower()))

        # ---- Drill-down activity log (capped) ----
        log_qs = history_qs
        if emp_filter:
            log_qs = log_qs.filter(Q(updated_by_id=emp_filter) | Q(created_by_id=emp_filter))
        log_qs = log_qs.order_by('-created_at')[: self.LOG_CAP]

        activity_log = []
        for entry in log_qs.select_related('application__candidate__user').iterator():
            app = entry.application
            client_name = 'Unassigned'
            if app.job and app.job.client and getattr(app.job.client, 'company_name', '').strip():
                client_name = app.job.client.company_name.strip()
            elif app.job and app.job.company and app.job.company.name.strip():
                client_name = app.job.company.name.strip()

            prev_label = entry.get_previous_stage_display() or '—'
            new_label = entry.get_new_stage_display()
            action = f"{prev_label} → {new_label}"
            if entry.new_sub_status:
                action += f" ({entry.get_new_sub_status_display()})"

            reason = (entry.remarks or '').strip()
            if not reason:
                reason = (app.reason or '').strip()

            activity_log.append({
                'employee_name': entry.actor_name,
                'candidate_id': app.candidate_id,
                'candidate_name': app.candidate.full_name or app.candidate.user.email,
                'candidate_url': reverse('frontend:candidate_detail', kwargs={'pk': app.candidate_id}),
                'client_name': client_name,
                'job_title': app.job.title if app.job else '',
                'action': action,
                'reason': reason,
                'created_at': entry.created_at,
            })

        # Employee dropdown options (for the filter).
        employee_options = [
            {'id': str(e.id), 'name': _employee_display_name(e)}
            for e in employees
        ]

        selected_employee_name = ''
        if emp_filter:
            emp_map = {str(e.id): e for e in employees}
            selected = emp_map.get(emp_filter)
            if selected:
                selected_employee_name = _employee_display_name(selected)

        context['summary_rows'] = summary_rows
        context['activity_log'] = activity_log
        context['employee_options'] = employee_options
        context['range_filter'] = range_filter
        context['emp_filter'] = emp_filter
        context['start_date'] = start_date_str
        context['end_date'] = end_date_str
        context['selected_employee_name'] = selected_employee_name
        return context


class InterviewsView(LoginRequiredMixin, ListView):
    model = Interview
    template_name = 'interviews.html'
    context_object_name = 'interviews'
    
    def get_queryset(self):
        return get_tenant_interviews_qs(self.request.user).order_by('start_time')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.user.role == 'CANDIDATE':
            context['base_template'] = 'layouts/candidate_base.html'
        else:
            context['base_template'] = 'layouts/recruiter_base.html'
            context['applications'] = get_tenant_applications_qs(self.request.user).select_related('candidate__user', 'job')
            company = get_user_company(self.request.user)
            if company:
                context['recruiters'] = User.objects.filter(company_affiliations__company=company)
            else:
                context['recruiters'] = User.objects.filter(id=self.request.user.id)
        return context

    def post(self, request, *args, **kwargs):
        app_id = request.POST.get('application_id')
        start_time = request.POST.get('start_time')
        end_time = request.POST.get('end_time')
        interview_type = request.POST.get('interview_type', 'TECHNICAL')
        meeting_link = request.POST.get('meeting_link', '')
        interviewer_id = request.POST.get('interviewer_id')
        round_name = request.POST.get('round', '')
        notes = request.POST.get('notes', '')
        
        try:
            application = Application.objects.get(id=app_id)
            interview = Interview.objects.create(
                application=application,
                start_time=start_time,
                end_time=end_time,
                interview_type=interview_type,
                meeting_link=meeting_link,
                round=round_name,
                notes=notes,
                status='SCHEDULED'
            )
            if interviewer_id:
                interviewer = User.objects.get(id=interviewer_id)
                interview.interviewers.add(interviewer)
                # Notify Interviewer
                Notification.objects.create(
                    recipient=interviewer,
                    title="Interview Assigned",
                    message=f"You have been assigned to interview {application.candidate.full_name or application.candidate.user.email} for '{application.job.title}' on {start_time}.",
                    notification_type='INTERVIEW_SCHEDULED'
                )
                
            # Notify Recruiter
            Notification.objects.create(
                recipient=request.user,
                title="Interview Scheduled",
                message=f"Interview scheduled with {application.candidate.full_name or application.candidate.user.email} for '{application.job.title}' on {start_time}.",
                notification_type='INTERVIEW_SCHEDULED'
            )
            # Notify Candidate
            if application.candidate.user:
                Notification.objects.create(
                    recipient=application.candidate.user,
                    title="Interview Scheduled",
                    message=f"An interview for the job '{application.job.title}' has been scheduled on {start_time}.",
                    notification_type='INTERVIEW_SCHEDULED'
                )
                
            messages.success(request, 'Interview scheduled successfully.')
        except Exception as e:
            messages.error(request, f'Failed to schedule interview: {e}')
            
        return redirect('frontend:interviews')

class InterviewCalendarEventsView(RecruiterRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        events = []
        interviews = Interview.objects.select_related('application__candidate__user', 'application__job').all()
        for i in interviews:
            events.append({
                'title': f"{i.application.candidate.user.get_full_name() or i.application.candidate.user.email} - {i.application.job.title}",
                'start': i.start_time.isoformat(),
                'end': i.end_time.isoformat(),
                'url': reverse_lazy('frontend:candidate_detail', kwargs={'pk': i.application.candidate.id}),
                'color': '#3b82f6' if i.status == 'SCHEDULED' else '#10b981'
            })
        return JsonResponse(events, safe=False)

import csv
from django.http import HttpResponse

class ExportCandidatesView(RecruiterRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="candidates.csv"'
        writer = csv.writer(response)
        writer.writerow(['Name', 'Email', 'Phone', 'Location', 'Experience', 'Current Company', 'Designation', 'Current CTC', 'Expected CTC', 'Notice Period'])
        for c in get_tenant_candidates_qs(request.user).select_related('user'):
            writer.writerow([
                c.user.get_full_name() or c.user.email,
                c.user.email,
                c.user.phone_number,
                c.location,
                c.total_experience,
                c.current_company,
                c.current_designation,
                c.current_salary,
                c.expected_salary,
                c.notice_period
            ])
        return response

class ExportJobsView(RecruiterRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="jobs.csv"'
        writer = csv.writer(response)
        writer.writerow(['Title', 'Company', 'Location', 'Job Type', 'Experience Level', 'Salary Min', 'Salary Max', 'Status'])
        for j in get_tenant_jobs_qs(request.user).select_related('company'):
            writer.writerow([j.title, j.company.name if j.company else '', j.location, j.job_type, f"{j.min_experience}-{j.max_experience} Years", j.min_salary, j.max_salary, j.status])
        return response

class ExportInterviewsView(RecruiterRequiredMixin, View):
    def get(self, request, *args, **kwargs):
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="interviews.csv"'
        writer = csv.writer(response)
        writer.writerow(['Candidate', 'Job', 'Start Time', 'End Time', 'Round', 'Status', 'Meeting Link'])
        for i in get_tenant_interviews_qs(request.user).select_related('application__candidate__user', 'application__job'):
            writer.writerow([
                i.application.candidate.user.email if i.application and i.application.candidate and i.application.candidate.user else '',
                i.application.job.title if i.application and i.application.job else '',
                i.start_time,
                i.end_time,
                i.round,
                i.status,
                i.meeting_link
            ])
        return response

import io

CALLING_SHEET_COLUMNS = [
    ("date", "Date"),
    ("client_name", "Client Name"),
    ("role", "Role"),
    ("sourcing_ta", "Sourcing TA"),
    ("portal", "Portal"),
    ("location", "Location"),
    ("candidate_name", "Candidate Name"),
    ("phone", "Phone"),
    ("current_ctc", "Current CTC"),
    ("expected_ctc", "Expected CTC"),
    ("experience", "Experience"),
    ("notice_period", "Notice Period"),
    ("screening_ta", "Screening TA"),
    ("stage_label", "Stage"),
    ("sub_status_label", "Sub-Status"),
    ("reason", "Remark / Reason"),
    ("interview_status", "Interview Status"),
    ("joining_date", "Joining Date"),
]


def _calling_sheet_base_qs(user):
    return (
        get_tenant_applications_qs(user)
        .select_related(
            "candidate",
            "candidate__user",
            "job",
            "job__client",
            "job__company",
            "recruiter",
        )
        .prefetch_related(
            Prefetch(
                "status_history",
                queryset=ApplicationStatusHistory.objects.order_by("-created_at"),
            )
        )
    )


def _calling_sheet_parse_date(value):
    if not value:
        return None
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def _calling_sheet_filtered_qs(user, params):
    qs = _calling_sheet_base_qs(user)

    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(candidate__full_name__icontains=q)
            | Q(candidate__user__phone_number__icontains=q)
        )

    client_id = params.get("client")
    if client_id:
        qs = qs.filter(job__client_id=client_id)

    role = (params.get("role") or "").strip()
    if role:
        qs = qs.filter(job__title__iexact=role)

    ta = params.get("ta")
    if ta:
        qs = qs.filter(recruiter_id=ta)

    stage = params.get("stage")
    if stage:
        qs = qs.filter(recruitment_stage=stage)

    date_from = _calling_sheet_parse_date(params.get("date_from"))
    if date_from:
        qs = qs.filter(created_at__date__gte=date_from)

    date_to = _calling_sheet_parse_date(params.get("date_to"))
    if date_to:
        qs = qs.filter(created_at__date__lte=date_to)

    return qs.order_by("-created_at")


def _calling_sheet_sub_status_map():
    data = {}
    for stage, subs in Application.RECRUITMENT_SUB_STATUS_BY_STAGE.items():
        data[str(stage)] = [
            {"value": str(s), "label": str(Application.RecruitmentSubStatus(s).label)}
            for s in subs
        ]
    return data


def _calling_sheet_sub_status_options(user):
    """Ordered Calling Sheet SUB-STATUS options.

    Returns the flat "Working Sheet" call-disposition statuses (in order),
    followed by the legacy values (New / Profile Updated / Duplicate) and any
    custom sub-statuses already stored on tenant-scoped entries. Values are
    deduplicated case-insensitively against both known values and known labels
    so free-text custom statuses merge cleanly without polluting the dropdown
    with the standardized recruitment journey sub-statuses.
    """
    from apps.applications.models import (
        CALLING_SHEET_LEGACY_SUB_STATUS_ORDER,
        CALLING_SHEET_SUB_STATUS_COLORS,
        CALLING_SHEET_SUB_STATUS_ORDER,
    )

    known_values = {str(m.value) for m in Application.RecruitmentSubStatus}
    known_labels = {str(m.label).strip().lower() for m in Application.RecruitmentSubStatus}

    options = []
    seen = set()

    def add(value, label, custom=False):
        value = (value or "").strip()
        label = (label or "").strip()
        key = value.lower()
        if not value or key in seen:
            return
        seen.add(key)
        colors = CALLING_SHEET_SUB_STATUS_COLORS.get(value, {})
        options.append({
            "value": value,
            "label": label or value,
            "custom": custom,
            "color": colors.get("bg", ""),
            "text_color": colors.get("fg", ""),
        })

    for sub in CALLING_SHEET_SUB_STATUS_ORDER:
        add(str(sub.value), str(sub.label))
    for sub in CALLING_SHEET_LEGACY_SUB_STATUS_ORDER:
        add(str(sub.value), str(sub.label))

    # Custom sub-statuses persisted on tenant-scoped entries. Skip any value
    # that is already a known enum value or matches a known label (e.g. free
    # text "not answering" vs the "Not Answering" label).
    qs = get_tenant_applications_qs(user)
    for value in qs.values_list("sub_status", flat=True).distinct():
        value = (value or "").strip()
        if not value:
            continue
        if value in known_values or value.lower() in known_labels:
            continue
        add(value, value, custom=True)

    return options


def _calling_sheet_client_options(user):
    qs = get_tenant_jobs_qs(user)
    return [
        {"id": str(item["client_id"]), "name": item["client__company_name"]}
        for item in qs.values("client_id", "client__company_name")
        .order_by("client__company_name")
        .distinct()
        if item["client_id"] and item["client__company_name"]
    ]


def _calling_sheet_role_options(user):
    qs = get_tenant_jobs_qs(user)
    return [
        item["title"]
        for item in qs.values("title").order_by("title").distinct()
        if item["title"]
    ]


def _calling_sheet_client_role_map(user):
    """Map client id -> ordered list of job titles (roles) for the dropdowns.

    Derived from tenant-scoped *jobs* (not applications) so a client's roles are
    populated whenever jobs exist — regardless of whether those jobs have
    applications yet, or whether they are DRAFT / ACTIVE / CLOSED / calling-sheet
    jobs. Keys are ``str(client_id)`` (UUID) to match the client ids emitted by
    ``_calling_sheet_client_options``.
    """
    qs = get_tenant_jobs_qs(user)
    mapping = {}
    for item in qs.values("client_id", "title").order_by("title").distinct():
        client_id = item["client_id"]
        title = item["title"]
        if not client_id or not title:
            continue
        key = str(client_id)
        roles = mapping.setdefault(key, [])
        if title not in roles:
            roles.append(title)
    return mapping


def _calling_sheet_ta_options(user):
    qs = get_tenant_applications_qs(user)
    result = []
    seen = set()

    # Always include the current user so they appear even with no applications yet.
    result.append({"id": str(user.id), "name": (user.get_full_name() or "").strip() or user.email})
    seen.add(user.id)

    for item in qs.values(
        "recruiter_id",
        "recruiter__first_name",
        "recruiter__last_name",
        "recruiter__email",
    ).order_by("recruiter__first_name"):
        rid = item["recruiter_id"]
        if not rid or rid in seen:
            continue
        seen.add(rid)
        first = item["recruiter__first_name"] or ""
        last = item["recruiter__last_name"] or ""
        name = f"{first} {last}".strip() or (item["recruiter__email"] or "")
        result.append({"id": str(rid), "name": name})
    return result


def _calling_sheet_export_csv(rows):
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="calling_sheet.csv"'
    writer = csv.writer(response)
    writer.writerow([label for _, label in CALLING_SHEET_COLUMNS])
    for row in rows:
        writer.writerow([row.get(key, "") for key, _ in CALLING_SHEET_COLUMNS])
    return response


def _calling_sheet_export_xlsx(rows):
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Calling Sheet"
    ws.append([label for _, label in CALLING_SHEET_COLUMNS])
    for row in rows:
        ws.append([row.get(key, "") for key, _ in CALLING_SHEET_COLUMNS])

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="calling_sheet.xlsx"'
    return response


def _calling_sheet_json_body(request):
    try:
        return json.loads(request.body or b"{}")
    except (ValueError, TypeError):
        return None


class CallingSheetView(RecruiterRequiredMixin, TemplateView):
    """Live, spreadsheet-style "Calling Sheet" rendered client-side via a JSON API."""

    template_name = "calling_sheet.html"

    def get(self, request, *args, **kwargs):
        user = request.user
        from services.calling_sheet_service import build_row, is_calling_sheet_manager

        export = request.GET.get("export")
        if export in ("csv", "xlsx"):
            rows = [build_row(app) for app in _calling_sheet_filtered_qs(user, request.GET)]
            if export == "csv":
                return _calling_sheet_export_csv(rows)
            return _calling_sheet_export_xlsx(rows)

        stages = [{"value": v, "label": str(l)} for v, l in Application.RecruitmentStage.choices]
        tas = _calling_sheet_ta_options(user)
        context = {
            "can_import": is_calling_sheet_manager(user),
            "can_edit_sourcing_ta": is_calling_sheet_manager(user),
            "stages": stages,
            "sub_status_by_stage_json": json.dumps(_calling_sheet_sub_status_map()),
            "sub_status_options_json": json.dumps(_calling_sheet_sub_status_options(user)),
            "clients": _calling_sheet_client_options(user),
            "roles": _calling_sheet_role_options(user),
            "tas": tas,
            "stages_json": json.dumps(stages),
            "tas_json": json.dumps(tas),
            "current_ta_id": str(user.id),
            "filters": {
                "q": request.GET.get("q", ""),
                "client": request.GET.get("client", ""),
                "role": request.GET.get("role", ""),
                "ta": request.GET.get("ta", ""),
                "stage": request.GET.get("stage", ""),
                "date_from": request.GET.get("date_from", ""),
                "date_to": request.GET.get("date_to", ""),
            },
        }
        return render(request, self.template_name, context)


class CallingSheetRowsAPIView(RecruiterRequiredMixin, View):
    """Paginated JSON rows for the Calling Sheet table."""

    def get(self, request, *args, **kwargs):
        from django.core.paginator import Paginator

        from services.calling_sheet_service import build_row

        qs = _calling_sheet_filtered_qs(request.user, request.GET)

        try:
            page_size = int(request.GET.get("page_size", 50))
        except (TypeError, ValueError):
            page_size = 50
        page_size = max(1, min(page_size, 200))

        try:
            page = int(request.GET.get("page", 1))
        except (TypeError, ValueError):
            page = 1

        paginator = Paginator(qs, page_size)
        try:
            page_obj = paginator.page(page)
        except Exception:
            page_obj = paginator.page(1)
            page = 1

        results = [build_row(app) for app in page_obj.object_list]
        return JsonResponse({
            "count": paginator.count,
            "total_pages": paginator.num_pages,
            "page": page,
            "page_size": page_size,
            "results": results,
        })


class CallingSheetOptionsAPIView(RecruiterRequiredMixin, View):
    """Dropdown / filter options for the Calling Sheet UI."""

    def get(self, request, *args, **kwargs):
        return JsonResponse({
            "stages": [{"value": v, "label": str(l)} for v, l in Application.RecruitmentStage.choices],
            "sub_status_by_stage": _calling_sheet_sub_status_map(),
            "sub_statuses": _calling_sheet_sub_status_options(request.user),
            "clients": _calling_sheet_client_options(request.user),
            "roles": _calling_sheet_role_options(request.user),
            "client_roles": _calling_sheet_client_role_map(request.user),
            "tas": _calling_sheet_ta_options(request.user),
        })


class CallingSheetEntryCreateView(RecruiterRequiredMixin, View):
    """POST: add a new Calling Sheet entry.

    Accepts either a JSON body or ``multipart/form-data`` (which lets the modal
    attach an uploaded resume file). A staged resume reference (``resume_key``)
    is also accepted for resumes parsed but not yet saved.
    """

    def _parse_body(self, request):
        if request.FILES or (request.content_type or "").startswith("multipart/form-data"):
            body = {key: value for key, value in request.POST.items()}
            resume_file = request.FILES.get("resume")
        else:
            body = _calling_sheet_json_body(request)
            if body is None:
                return None, None, ""
            resume_file = None

        resume_key = (body.pop("resume_key", "") or "").strip()
        body.pop("resume", None)

        resume = resume_file
        if resume is None and resume_key:
            from services.calling_sheet_resume import get_staged_resume

            resume = get_staged_resume(request, resume_key)

        return body, resume, resume_key

    def post(self, request, *args, **kwargs):
        from services.calling_sheet_service import CallingSheetValidationError, create_entry
        from apps.core.calling_sheet_serializers import CallingSheetEntrySerializer

        body, resume, resume_key = self._parse_body(request)
        if body is None:
            return JsonResponse({"status": "error", "error": "Invalid JSON body."}, status=400)

        if resume is not None and not isinstance(resume, dict):
            from services.calling_sheet_resume import ResumeValidationError, validate_resume_upload

            try:
                validate_resume_upload(resume)
            except ResumeValidationError as exc:
                return JsonResponse(
                    {"status": "error", "error": exc.message, "errors": exc.field_errors},
                    status=exc.status,
                )

        serializer = CallingSheetEntrySerializer(data=body)
        if not serializer.is_valid():
            return JsonResponse({"status": "error", "errors": serializer.errors}, status=400)

        try:
            row = create_entry(serializer.validated_data, request.user, resume=resume)
        except CallingSheetValidationError as exc:
            payload = {"status": "error", "error": exc.message}
            if exc.field_errors:
                payload["errors"] = exc.field_errors
            if exc.code:
                payload["code"] = exc.code
            if exc.extra:
                payload["extra"] = exc.extra
            return JsonResponse(payload, status=exc.status)

        if resume_key and isinstance(resume, dict):
            from services.calling_sheet_resume import cleanup_staged_resume

            cleanup_staged_resume(request, resume_key)

        return JsonResponse({"status": "success", "row": row}, status=201)


class CallingSheetResumeParseView(RecruiterRequiredMixin, View):
    """POST: parse an uploaded resume and stage it for attaching on Save Entry.

    Reuses the repo's existing resume extractor / parser. Extraction failures
    return empty fields (never a 500) so the recruiter can still save the entry
    manually.
    """

    def post(self, request, *args, **kwargs):
        from services.calling_sheet_resume import (
            ResumeValidationError,
            extract_resume_text,
            parse_resume_fields,
            stage_resume_file,
            validate_resume_upload,
        )

        uploaded = request.FILES.get("resume")
        if uploaded is None:
            return JsonResponse({"status": "error", "error": "No resume file was uploaded."}, status=400)

        try:
            validate_resume_upload(uploaded)
        except ResumeValidationError as exc:
            return JsonResponse(
                {"status": "error", "error": exc.message, "errors": exc.field_errors},
                status=exc.status,
            )

        text = extract_resume_text(uploaded)
        fields = parse_resume_fields(text)

        resume_key = ""
        try:
            resume_key = stage_resume_file(request, uploaded)
        except Exception as exc:
            logger.exception("Failed to stage resume file for calling sheet parse")
            resume_key = ""

        return JsonResponse({
            "status": "success",
            "fields": fields,
            "resume_key": resume_key,
        })


class CallingSheetEntryUpdateView(RecruiterRequiredMixin, View):
    """PATCH: inline-update an existing Calling Sheet entry."""

    def patch(self, request, *args, **kwargs):
        from services.calling_sheet_service import CallingSheetValidationError, update_entry
        from apps.core.calling_sheet_serializers import CallingSheetUpdateSerializer

        application = get_tenant_applications_qs(request.user).filter(id=kwargs["pk"]).first()
        if application is None:
            return JsonResponse({"status": "error", "error": "Entry not found."}, status=404)

        body = _calling_sheet_json_body(request)
        if body is None:
            return JsonResponse({"status": "error", "error": "Invalid JSON body."}, status=400)

        serializer = CallingSheetUpdateSerializer(data=body, partial=True)
        if not serializer.is_valid():
            return JsonResponse({"status": "error", "errors": serializer.errors}, status=400)

        try:
            row = update_entry(application, serializer.validated_data, request.user)
        except CallingSheetValidationError as exc:
            payload = {"status": "error", "error": exc.message}
            if exc.field_errors:
                payload["errors"] = exc.field_errors
            if exc.code:
                payload["code"] = exc.code
            return JsonResponse(payload, status=exc.status)

        return JsonResponse({"status": "success", "row": row})


class CallingSheetImportView(RecruiterRequiredMixin, View):
    """
    Upload a Calling Sheet (``.csv`` / ``.xlsx``) and run the same safe,
    deduplicating import logic used by the ``import_calling_sheet`` management
    command. Restricted to manager/admin roles.
    """

    def dispatch(self, request, *args, **kwargs):
        from services.calling_sheet_service import is_calling_sheet_manager

        if not is_calling_sheet_manager(request.user):
            return JsonResponse(
                {"status": "error", "error": "Only managers and admins can bulk import."},
                status=403,
            )
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        uploaded = request.FILES.get("file")
        if not uploaded:
            return JsonResponse({"status": "error", "error": "No file was uploaded."}, status=400)

        name = uploaded.name or ""
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".csv", ".xlsx", ".xlsm", ".xls"):
            return JsonResponse(
                {"status": "error", "error": "Unsupported file type. Please upload a .csv or .xlsx file."},
                status=400,
            )

        import tempfile

        from apps.candidates.management.commands.import_calling_sheet import (
            CommandError,
            run_import,
        )

        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(suffix=ext)
            with os.fdopen(fd, "wb") as fh:
                for chunk in uploaded.chunks():
                    fh.write(chunk)
            stats, errors = run_import(tmp_path, dry_run=False)
        except CommandError as exc:
            return JsonResponse({"status": "error", "error": str(exc)}, status=400)
        except Exception as exc:
            logger.exception("Calling sheet import failed")
            return JsonResponse({"status": "error", "error": f"Import failed: {exc}"}, status=500)
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        created = (
            stats["candidates_created"]
            + stats["clients_created"]
            + stats["jobs_created"]
            + stats["applications_created"]
        )

        return JsonResponse({
            "status": "success",
            "summary": {
                "total_rows": stats["total_rows"],
                "created": created,
                "updated": stats["applications_updated"],
                "unchanged": stats["applications_unchanged"],
                "errors": stats["error_rows"],
                "candidates_created": stats["candidates_created"],
                "candidates_matched": stats["candidates_matched"],
                "clients_created": stats["clients_created"],
                "jobs_created": stats["jobs_created"],
                "applications_created": stats["applications_created"],
                "applications_updated": stats["applications_updated"],
                "applications_unchanged": stats["applications_unchanged"],
                "skipped_rows": stats["skipped_rows"],
                "rows_without_role": stats["rows_without_role"],
            },
            "error_details": errors[:20],
        })


from apps.candidates.models import CandidateSkill

class AnalyticsView(RecruiterRequiredMixin, TemplateView):
    template_name = 'analytics.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # Hiring Funnel Data
        funnel_data = get_tenant_applications_qs(self.request.user).values('stage').annotate(count=Count('id'))
        context['funnel_labels'] = [s[1] for s in Application.ApplicationStage.choices]
        context['funnel_values'] = []
        for stage_code, stage_label in Application.ApplicationStage.choices:
            count = next((item['count'] for item in funnel_data if item['stage'] == stage_code), 0)
            context['funnel_values'].append(count)
            
        # Top Skills Data
        top_skills = CandidateSkill.objects.filter(profile__in=get_tenant_candidates_qs(self.request.user)).values('skill_name').annotate(count=Count('id')).order_by('-count')[:5]
        context['skill_labels'] = [item['skill_name'] for item in top_skills]
        context['skill_values'] = [item['count'] for item in top_skills]
        
        # Source Data
        context['source_labels'] = ['LinkedIn', 'Indeed', 'Naukri', 'Referral']
        context['source_values'] = [45, 30, 20, 5]
        
        return context

class SettingsView(LoginRequiredMixin, TemplateView):
    def get_template_names(self):
        if self.request.user.role == 'CANDIDATE':
            return ['candidate_settings.html']
        return ['settings.html']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        cm = user.company_affiliations.select_related('company').first()
        context['company_name'] = cm.company.name if cm and cm.company else ""
        context['designation'] = cm.designation if cm else ""
        context['email_accounts'] = user.email_accounts.all()
        return context

    def post(self, request, *args, **kwargs):
        view = ProfileSettingsUpdateView.as_view()
        response = view(request, *args, **kwargs)
        if isinstance(response, JsonResponse):
            import json
            data = json.loads(response.content)
            if data.get('success'):
                from django.contrib import messages
                messages.success(request, data.get('message', 'Profile settings saved successfully!'))
            else:
                from django.contrib import messages
                messages.error(request, data.get('error', 'Failed to update profile settings.'))
            return redirect('frontend:settings')
        return response


class ProfileSettingsUpdateView(LoginRequiredMixin, View):
    """
    AJAX endpoint to validate, save profile settings (photo, names, company, designation, phone, email).
    """
    def post(self, request, *args, **kwargs):
        user = request.user
        first_name = request.POST.get('first_name', '').strip()
        last_name = request.POST.get('last_name', '').strip()
        email = request.POST.get('email', '').strip()
        phone_number = request.POST.get('phone_number') or request.POST.get('phone', '')
        company_name = request.POST.get('company_name', '').strip()
        designation = request.POST.get('designation', '').strip()

        if not email or '@' not in email:
            return JsonResponse({'success': False, 'error': 'Please enter a valid email address.'}, status=400)

        if User.objects.filter(email__iexact=email).exclude(id=user.id).exists():
            return JsonResponse({'success': False, 'error': 'This email address is already in use by another account.'}, status=400)

        user.first_name = first_name
        user.last_name = last_name
        user.email = email
        if phone_number is not None:
            user.phone_number = phone_number.strip()

        if 'profile_picture' in request.FILES:
            photo_file = request.FILES['profile_picture']
            from django.core.files.storage import FileSystemStorage
            fs = FileSystemStorage()
            filename = fs.save(f"profile_photos/{user.id}_{photo_file.name}", photo_file)
            user.profile_picture = fs.url(filename)
        elif request.POST.get('profile_picture_url'):
            user.profile_picture = request.POST.get('profile_picture_url').strip()

        user.save()

        if company_name:
            from apps.companies.models import Company, CompanyMember
            from django.utils.text import slugify
            company, _ = Company.objects.get_or_create(
                name=company_name,
                defaults={'slug': slugify(company_name) or str(user.id)[:8]}
            )
            cm = user.company_affiliations.first()
            if cm:
                cm.company = company
                if designation:
                    cm.designation = designation
                cm.save()
            else:
                CompanyMember.objects.create(
                    company=company,
                    user=user,
                    designation=designation or "Recruiter",
                    role=CompanyMember.MemberRole.RECRUITER
                )

        from django.contrib import messages
        messages.success(request, "Profile settings updated successfully!")

        return JsonResponse({
            'success': True,
            'message': 'Profile settings updated successfully!',
            'user': {
                'first_name': user.first_name,
                'last_name': user.last_name,
                'full_name': user.get_full_name() or user.first_name or "Recruiter",
                'email': user.email,
                'phone_number': user.phone_number or '',
                'profile_picture': user.profile_picture or '',
                'company_name': company_name,
                'designation': designation
            }
        })


class CandidateMessageAPIView(LoginRequiredMixin, View):
    """
    AJAX Endpoint for Candidate Messaging (Inbox, Chat Thread, Send Message, Emoji, Attachment, Read Status).
    """
    def get(self, request, *args, **kwargs):
        user = request.user
        candidate_id = request.GET.get('candidate_id')
        recipient_user_id = request.GET.get('recipient_user_id')
        search_query = request.GET.get('q', '').strip()

        from apps.notifications.models import CandidateMessage
        from apps.candidates.models import CandidateProfile
        from django.utils import timezone as django_timezone

        total_unread_count = CandidateMessage.objects.filter(
            recipient=user,
            is_read=False
        ).count()

        if candidate_id or recipient_user_id:
            cand_profile = None
            target_user = None

            if recipient_user_id and recipient_user_id not in ['undefined', 'null', 'None']:
                try:
                    target_user = User.objects.get(id=recipient_user_id)
                except Exception:
                    target_user = None
                if not target_user:
                    try:
                        cand_profile = CandidateProfile.objects.get(id=recipient_user_id)
                        target_user = cand_profile.user
                    except Exception:
                        pass

            if not target_user and candidate_id and candidate_id not in ['undefined', 'null', 'None']:
                try:
                    cand_profile = CandidateProfile.objects.get(id=candidate_id)
                    target_user = cand_profile.user
                except Exception:
                    pass

            if target_user and not cand_profile:
                try:
                    cand_profile = target_user.candidate_profile
                except Exception:
                    cand_profile = None

            if not target_user:
                return JsonResponse({'success': False, 'error': 'Candidate user not found.'}, status=404)

            messages_qs = CandidateMessage.objects.filter(
                Q(sender=user, recipient=target_user) | Q(sender=target_user, recipient=user)
            ).order_by('created_at')

            unread_incoming = messages_qs.filter(recipient=user, is_read=False)
            if unread_incoming.exists():
                unread_incoming.update(is_read=True, read_at=django_timezone.now())

            messages_list = []
            for msg in messages_qs:
                messages_list.append({
                    'id': str(msg.id),
                    'sender_id': str(msg.sender.id),
                    'is_me': msg.sender.id == user.id,
                    'text': msg.message_text,
                    'attachment_url': msg.attachment.url if msg.attachment else None,
                    'attachment_name': msg.attachment_name or (os.path.basename(msg.attachment.name) if msg.attachment else None),
                    'timestamp': django_timezone.localtime(msg.created_at).strftime("%I:%M %p, %b %d"),
                    'is_read': msg.is_read
                })

            cand_name = cand_profile.full_name if cand_profile and cand_profile.full_name else (target_user.get_full_name() or target_user.email)

            return JsonResponse({
                'success': True,
                'candidate': {
                    'id': str(cand_profile.id) if cand_profile else '',
                    'user_id': str(target_user.id),
                    'name': cand_name,
                    'email': target_user.email,
                    'avatar': target_user.profile_picture or f"https://ui-avatars.com/api/?background=2563eb&color=fff&name={cand_name}"
                },
                'messages': messages_list,
                'total_unread_count': total_unread_count
            })

        # Search or list conversations
        candidates_qs = get_tenant_candidates_qs(user).select_related('user')
        if search_query:
            candidates_qs = candidates_qs.filter(
                Q(full_name__icontains=search_query) | Q(user__email__icontains=search_query)
            )

        conversations = []
        for cand in candidates_qs[:30]:
            last_msg = CandidateMessage.objects.filter(
                Q(sender=user, recipient=cand.user) | Q(sender=cand.user, recipient=user)
            ).order_by('-created_at').first()

            unread_count = CandidateMessage.objects.filter(
                sender=cand.user,
                recipient=user,
                is_read=False
            ).count()

            cand_name = cand.full_name or cand.user.email
            last_text = last_msg.message_text if last_msg else "Click to start chatting"
            if last_msg and last_msg.attachment and not last_text:
                last_text = "📎 Attachment"

            conversations.append({
                'candidate_id': str(cand.id),
                'recipient_user_id': str(cand.user.id),
                'candidate_name': cand_name,
                'candidate_email': cand.user.email,
                'avatar': cand.user.profile_picture or f"https://ui-avatars.com/api/?background=2563eb&color=fff&name={cand_name}",
                'last_message': last_text,
                'last_time': django_timezone.localtime(last_msg.created_at).strftime("%b %d, %I:%M %p") if last_msg else '',
                'unread_count': unread_count
            })

        return JsonResponse({
            'success': True,
            'conversations': conversations,
            'total_unread_count': total_unread_count
        })

    def post(self, request, *args, **kwargs):
        user = request.user
        
        recipient_id = request.POST.get('recipient_id') or request.POST.get('recipient_user_id')
        candidate_id = request.POST.get('candidate_id')
        message_text = request.POST.get('message_text', '').strip()
        attachment_file = request.FILES.get('attachment')

        if request.content_type and 'application/json' in request.content_type:
            import json
            try:
                data = json.loads(request.body.decode('utf-8'))
                recipient_id = recipient_id or data.get('recipient_id') or data.get('recipient_user_id')
                candidate_id = candidate_id or data.get('candidate_id')
                message_text = message_text or str(data.get('message_text') or data.get('message') or '').strip()
            except Exception:
                pass

        from apps.notifications.models import CandidateMessage
        from apps.candidates.models import CandidateProfile
        from django.utils import timezone as django_timezone

        target_user = None
        cand_profile = None

        if recipient_id in ['undefined', 'null', 'None']:
            recipient_id = None
        if candidate_id in ['undefined', 'null', 'None']:
            candidate_id = None

        if recipient_id:
            try:
                target_user = User.objects.get(id=recipient_id)
            except Exception:
                target_user = None

            if not target_user:
                try:
                    cand_profile = CandidateProfile.objects.get(id=recipient_id)
                    target_user = cand_profile.user
                except Exception:
                    pass

        if not target_user and candidate_id:
            try:
                cand_profile = CandidateProfile.objects.get(id=candidate_id)
                target_user = cand_profile.user
            except Exception:
                pass

        if target_user and not cand_profile:
            try:
                cand_profile = target_user.candidate_profile
            except Exception:
                cand_profile = None

        if not target_user:
            return JsonResponse({'success': False, 'error': 'Recipient candidate not found.'}, status=400)

        if not message_text and not attachment_file:
            return JsonResponse({'success': False, 'error': 'Message text or attachment is required.'}, status=400)

        try:
            msg = CandidateMessage.objects.create(
                sender=user,
                recipient=target_user,
                candidate=cand_profile,
                message_text=message_text,
                attachment=attachment_file,
                attachment_name=attachment_file.name if attachment_file else None
            )
        except Exception as e:
            return JsonResponse({'success': False, 'error': f'Failed to save message: {str(e)}'}, status=500)

        return JsonResponse({
            'success': True,
            'message': {
                'id': str(msg.id),
                'sender_id': str(user.id),
                'is_me': True,
                'text': msg.message_text,
                'attachment_url': msg.attachment.url if msg.attachment else None,
                'attachment_name': msg.attachment_name,
                'timestamp': django_timezone.localtime(msg.created_at).strftime("%I:%M %p, %b %d")
            }
        })


from apps.candidates.utils import handle_resume_upload
from django.contrib import messages

class ResumeParserView(RecruiterRequiredMixin, TemplateView):
    template_name = 'resume_parser.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        today = timezone.now().date()
        context['duplicates_found_today'] = DuplicateResumeLog.objects.filter(created_at__date=today).count()
        from apps.candidates.forms import ManualCandidateForm
        
        from apps.jobs.models import Job
        job_id = self.request.GET.get('job_id') or self.request.POST.get('job_id')
        if job_id:
            try:
                context['job'] = get_tenant_jobs_qs(self.request.user).get(id=job_id)
            except Exception:
                pass
        
        candidate_id = self.request.GET.get('candidate_id')
        experiences_json = '[]'
        if candidate_id:
            try:
                profile = CandidateProfile.objects.get(id=candidate_id)
                context['editing_profile'] = profile
                
                # Pre-populate manual form fields
                initial_data = {
                    "full_name": profile.full_name,
                    "email": profile.user.email,
                    "phone_number": profile.user.phone_number or '',
                    "current_company": profile.current_company,
                    "current_designation": profile.current_designation,
                    "total_experience": profile.total_experience,
                    "location": profile.location,
                    "linkedin_url": profile.linkedin_url,
                    "portfolio_url": profile.portfolio_url,
                    "summary": profile.summary,
                }
                
                # Fetch qualifications/location/etc. from parsed_json
                personal_info = profile.parsed_json.get('personal_info', {}) if profile.parsed_json else {}
                initial_data.update({
                    "relevant_experience": personal_info.get('relevant_experience', 0.0),
                    "preferred_location": personal_info.get('preferred_location', ''),
                    "current_salary": float(profile.current_salary / 100000) if profile.current_salary else None,
                    "expected_salary": float(profile.expected_salary / 100000) if profile.expected_salary else None,
                    "notice_period": 30 if profile.notice_period is None else profile.notice_period,
                    "highest_qualification": personal_info.get('highest_qualification', ''),
                    "college_university": personal_info.get('college_university', ''),
                    "github_url": personal_info.get('github_url', ''),
                })
                
                skills_list = list(profile.skills.values_list('skill_name', flat=True))
                if skills_list:
                    initial_data["primary_skills"] = ", ".join(skills_list[:len(skills_list)//2])
                    initial_data["secondary_skills"] = ", ".join(skills_list[len(skills_list)//2:])
                    
                context['manual_form'] = ManualCandidateForm(initial=initial_data)
                
                # Gather experiences
                experiences_list = []
                parsed_experiences = profile.parsed_json.get('experience', []) if profile.parsed_json else []
                if parsed_experiences:
                    for exp in parsed_experiences:
                        experiences_list.append({
                            "company": exp.get('company') or exp.get('company_name') or '',
                            "designation": exp.get('designation') or exp.get('job_title') or '',
                            "start_date": exp.get('start_date') or '',
                            "end_date": exp.get('end_date') or '',
                            "is_current": exp.get('is_current') or False,
                            "is_relevant": exp.get('is_relevant') or False,
                            "description": exp.get('description') or '',
                            "employment_type": exp.get('employment_type') or 'Full Time',
                            "location": exp.get('location') or '',
                            "industry": exp.get('industry') or '',
                            "skills_used": exp.get('skills_used') or '',
                            "job_description": exp.get('job_description') or '',
                            "responsibilities": exp.get('responsibilities') or '',
                            "achievements": exp.get('achievements') or ''
                        })
                else:
                    for exp in profile.experiences.all().order_by('-start_date'):
                        experiences_list.append({
                            "company": exp.company_name,
                            "designation": exp.designation,
                            "start_date": exp.start_date.strftime('%Y-%m') if exp.start_date else '',
                            "end_date": exp.end_date.strftime('%Y-%m') if exp.end_date else '',
                            "is_current": exp.is_current,
                            "description": exp.description,
                            "employment_type": "Full Time",
                            "location": "",
                            "industry": "",
                            "skills_used": ""
                        })
                import json as _json
                experiences_json = _json.dumps(experiences_list)
            except Exception:
                pass
        else:
            context['manual_form'] = ManualCandidateForm()
            
        context['experiences_json'] = experiences_json
        return context

    def post(self, request, *args, **kwargs):
        from apps.candidates.forms import ManualCandidateForm
        from django.http import JsonResponse
        from django.db import transaction
        
        # Check if this is a manual save request
        if request.POST.get('action') == 'manual_save':
            form = ManualCandidateForm(request.POST, request.FILES)
            if form.is_valid():
                candidate_id = request.POST.get('candidate_id')
                email = form.cleaned_data['email']
                phone = form.cleaned_data['phone_number']
                
                ignore_duplicate = request.POST.get('ignore_duplicate') == 'true'
                
                # Duplicate email/mobile verification for new candidates
                if not candidate_id and not ignore_duplicate:
                    existing_user = None
                    if phone:
                        existing_user = User.objects.filter(Q(email=email) | Q(phone_number=phone)).first()
                    else:
                        existing_user = User.objects.filter(email=email).first()
                    if existing_user:
                        existing_profile = getattr(existing_user, 'candidate_profile', None)
                        return JsonResponse({
                            "success": False,
                            "stage": "duplicate",
                            "message": "Candidate profile with this email or phone number already exists.",
                            "duplicate_candidate": {
                                "candidate_id": str(existing_profile.id) if existing_profile else "",
                                "name": existing_profile.full_name if existing_profile else "Unknown",
                                "email": existing_user.email,
                                "phone": existing_user.phone_number or "Not specified",
                                "current_company": existing_profile.current_company if existing_profile else "Not specified"
                            }
                        }, status=400)
                
                if not candidate_id and ignore_duplicate:
                    if User.objects.filter(email=email).exists():
                        import time
                        if '@' in email:
                            parts = email.split('@')
                            email = f"{parts[0]}+anyway{int(time.time())}@{parts[1]}"
                        else:
                            email = f"{email}+anyway{int(time.time())}"
                
                try:
                    with transaction.atomic():
                        if candidate_id:
                            profile = CandidateProfile.objects.get(id=candidate_id)
                            user = profile.user
                            user.email = email
                            user.phone_number = phone if phone else None
                            user.save()
                        else:
                            user = User.objects.create(
                                email=email,
                                role=User.Role.CANDIDATE,
                                phone_number=phone if phone else None
                            )
                            user.set_unusable_password()
                            user.save()
                            profile = CandidateProfile.objects.create(user=user)
                        
                        profile.full_name = form.cleaned_data.get('full_name', '')
                        profile.current_company = form.cleaned_data.get('current_company', '')
                        profile.current_designation = form.cleaned_data.get('current_designation', '')
                        profile.total_experience = form.cleaned_data.get('total_experience') or 0.0
                        profile.location = form.cleaned_data.get('location') or "Unknown"
                        
                        curr_sal = form.cleaned_data.get('current_salary')
                        if curr_sal is not None:
                            profile.current_salary = curr_sal * 100000
                        else:
                            profile.current_salary = None
                            
                        exp_sal = form.cleaned_data.get('expected_salary')
                        if exp_sal is not None:
                            profile.expected_salary = exp_sal * 100000
                        else:
                            profile.expected_salary = None
                            
                        notice_val = form.cleaned_data.get('notice_period')
                        profile.notice_period = 30 if notice_val is None else notice_val
                        profile.is_immediate_joiner = (profile.notice_period == 0)
                        profile.linkedin_url = form.cleaned_data.get('linkedin_url', '')
                        profile.portfolio_url = form.cleaned_data.get('portfolio_url', '')
                        profile.summary = form.cleaned_data.get('summary', '') or ""
                        profile.created_by = request.user
                        profile.uploaded_by = request.user
                        
                        # Store customized parsing payload in parsed_json
                        parsed_json = profile.parsed_json or {}
                        parsed_json.update({
                            "personal_info": {
                                "name": profile.full_name,
                                "email": email,
                                "phone": phone,
                                "location": profile.location,
                                "preferred_location": form.cleaned_data.get('preferred_location', ''),
                                "current_company": profile.current_company,
                                "current_designation": profile.current_designation,
                                "total_experience": float(profile.total_experience),
                                "relevant_experience": float(form.cleaned_data.get('relevant_experience') or 0.0),
                                "notice_period": profile.notice_period,
                                "highest_qualification": form.cleaned_data.get('highest_qualification', ''),
                                "college_university": form.cleaned_data.get('college_university', ''),
                                "linkedin_url": profile.linkedin_url,
                                "github_url": form.cleaned_data.get('github_url', ''),
                                "portfolio_url": profile.portfolio_url,
                            },
                            "skills": [s.strip() for s in (form.cleaned_data.get('primary_skills') or '').split(',') if s.strip()] +
                                      [s.strip() for s in (form.cleaned_data.get('secondary_skills') or '').split(',') if s.strip()],
                            "summary": profile.summary
                        })
                        profile.parsed_json = parsed_json
                        
                        resume_file = request.FILES.get('resume')
                        if resume_file:
                            from services.resume_storage_service import upload_and_verify_resume, copy_and_verify_original_resume
                            saved_key, _ = upload_and_verify_resume(resume_file, resume_file.name)
                            profile.resume.name = saved_key
                            profile.original_filename = resume_file.name
                            profile.secure_filename = resume_file.name
                            profile.parser_status = "SUCCESS"
                            profile.preview_status = "READY"
                            orig_key = copy_and_verify_original_resume(saved_key, resume_file.name)
                            if orig_key:
                                profile.original_file.name = orig_key
                            
                        profile.save()
                        
                        # Save Skills to CandidateSkill model:
                        profile.skills.all().delete()
                        for skill in parsed_json.get('skills', []):
                            CandidateSkill.objects.get_or_create(profile=profile, skill_name=skill.strip().title()[:100])
                            
                        if form.cleaned_data['highest_qualification'] or form.cleaned_data['college_university']:
                            profile.educations.all().delete()
                            Education.objects.create(
                                profile=profile,
                                institution=form.cleaned_data['college_university'] or "Unknown",
                                degree=form.cleaned_data['highest_qualification'] or "Degree",
                                field_of_study="General"
                            )
                            
                        # Save Experiences
                        from apps.candidates.utils import parse_date_robust
                        import json as _json
                        exps_data = []
                        idx = 0
                        while True:
                            company = request.POST.get(f'experience[{idx}][company]')
                            if company is None:
                                break
                            designation = request.POST.get(f'experience[{idx}][designation]')
                            start_date = request.POST.get(f'experience[{idx}][start_date]')
                            end_date = request.POST.get(f'experience[{idx}][end_date]')
                            is_current = request.POST.get(f'experience[{idx}][is_current]') in ('on', 'true', 'checked', True)
                            is_relevant = request.POST.get(f'experience[{idx}][is_relevant]') in ('on', 'true', 'checked', True) or request.POST.get(f'experience[{idx}][is_relevant]') is None
                            employment_type = request.POST.get(f'experience[{idx}][employment_type]', 'Full Time')
                            location = request.POST.get(f'experience[{idx}][location]', '')
                            skills_used = request.POST.get(f'experience[{idx}][skills_used]', '')
                            job_description = request.POST.get(f'experience[{idx}][job_description]', '')
                            responsibilities = request.POST.get(f'experience[{idx}][responsibilities]', '')
                            achievements = request.POST.get(f'experience[{idx}][achievements]', '')
                            
                            desc_parts = []
                            if job_description:
                                desc_parts.append(f"Job Description:\n{job_description}")
                            if responsibilities:
                                desc_parts.append(f"Responsibilities:\n{responsibilities}")
                            if achievements:
                                desc_parts.append(f"Achievements:\n{achievements}")
                            description = "\n\n".join(desc_parts)
                            
                            exps_data.append({
                                "company": company,
                                "designation": designation,
                                "start_date": start_date,
                                "end_date": end_date,
                                "is_current": is_current,
                                "is_relevant": is_relevant,
                                "employment_type": employment_type,
                                "location": location,
                                "skills_used": skills_used,
                                "job_description": job_description,
                                "responsibilities": responsibilities,
                                "achievements": achievements,
                                "description": description
                            })
                            idx += 1
                            
                        if not exps_data:
                            experiences_json = request.POST.get('experiences_json', '[]')
                            try:
                                exps_data = _json.loads(experiences_json)
                            except Exception:
                                exps_data = []
                            
                        from apps.candidates.utils import sanitize_recursive
                        exps_data = sanitize_recursive(exps_data, "manual_save.experiences")
                            
                        profile.experiences.all().delete()
                        for exp in exps_data:
                            description_html = ResumeIntelligenceService.parse_experience_description_to_html(exp.get('description', ''))
                            Experience.objects.create(
                                profile=profile,
                                company_name=(exp.get('company') or '')[:100],
                                designation=(exp.get('designation') or '')[:100],
                                description=description_html,
                                start_date=parse_date_robust(exp.get('start_date'), None),
                                end_date=parse_date_robust(exp.get('end_date'), None),
                                is_current=exp.get('is_current', False)
                            )
                            
                        # Store in parsed_json
                        parsed_json['experience'] = exps_data
                        parsed_json = sanitize_recursive(parsed_json, "manual_save.parsed_json")
                        profile.parsed_json = parsed_json
                        profile.save()
                        
                        # Add job mapping if job_id is present
                        job_id = request.POST.get('job_id')
                        if job_id:
                            from apps.jobs.models import Job
                            from apps.applications.models import Application
                            from services.candidate_matching_service import CandidateMatchingService
                            try:
                                job = get_tenant_jobs_qs(request.user).get(id=job_id)
                                app, created = Application.objects.get_or_create(job=job, candidate=profile)
                                CandidateMatchingService.update_ats_scores(candidate_id=profile.id, job_id=job.id)
                            except Exception as e_map:
                                logger.error(f"Error mapping manual candidate to job {job_id}: {e_map}", exc_info=True)
                            
                    # Automatically send profile invitation email if not already sent
                    if not profile.profile_invitation_sent:
                        try:
                            from apps.accounts.services.email_service import send_candidate_profile_invitation_email
                            send_candidate_profile_invitation_email(
                                profile=profile,
                                candidate_email=email,
                                candidate_name=profile.full_name,
                                request=request
                            )
                        except Exception as e_man_inv:
                            logger.error(f"[MANUAL SAVE INVITATION ERROR] Candidate {profile.id}: {e_man_inv}", exc_info=True)

                    return JsonResponse({"success": True, "candidate_id": str(profile.id), "job_id": request.POST.get('job_id', ''), "message": "Candidate saved successfully."})
                except Exception as e:
                    logger.error(f"[MANUAL SAVE FAILED] Exception: {str(e)}", exc_info=True)
                    return JsonResponse({"success": False, "message": f"Save failed: {str(e)}"}, status=400)
            else:
                return JsonResponse({"success": False, "errors": form.errors}, status=400)

        # Check if this is a manual merge request
        if request.POST.get('action') == 'manual_merge':
            form = ManualCandidateForm(request.POST, request.FILES)
            if form.is_valid():
                candidate_id = request.POST.get('candidate_id')
                if not candidate_id:
                    return JsonResponse({"success": False, "message": "Candidate ID is required for merge."}, status=400)
                try:
                    profile = CandidateProfile.objects.get(id=candidate_id)
                    from apps.candidates.utils import merge_candidate_profile_data
                    
                    idx = 0
                    exps_data = []
                    while True:
                        company = request.POST.get(f'experience[{idx}][company]')
                        if company is None:
                            break
                        designation = request.POST.get(f'experience[{idx}][designation]')
                        start_date = request.POST.get(f'experience[{idx}][start_date]')
                        end_date = request.POST.get(f'experience[{idx}][end_date]')
                        is_current = request.POST.get(f'experience[{idx}][is_current]') in ('on', 'true', 'checked', True)
                        employment_type = request.POST.get(f'experience[{idx}][employment_type]', 'Full Time')
                        location = request.POST.get(f'experience[{idx}][location]', '')
                        skills_used = request.POST.get(f'experience[{idx}][skills_used]', '')
                        job_description = request.POST.get(f'experience[{idx}][job_description]', '')
                        responsibilities = request.POST.get(f'experience[{idx}][responsibilities]', '')
                        achievements = request.POST.get(f'experience[{idx}][achievements]', '')
                        
                        desc_parts = []
                        if job_description: desc_parts.append(f"Job Description:\n{job_description}")
                        if responsibilities: desc_parts.append(f"Responsibilities:\n{responsibilities}")
                        if achievements: desc_parts.append(f"Achievements:\n{achievements}")
                        description = "\n\n".join(desc_parts)
                        
                        exps_data.append({
                            "company": company,
                            "designation": designation,
                            "start_date": start_date,
                            "end_date": end_date,
                            "is_current": is_current,
                            "description": description
                        })
                        idx += 1
                        
                    manual_parsed_data = {
                        "personal_info": {
                            "name": form.cleaned_data.get('full_name', ''),
                            "email": form.cleaned_data.get('email', ''),
                            "phone": form.cleaned_data.get('phone_number', ''),
                            "location": form.cleaned_data.get('location', ''),
                            "preferred_location": form.cleaned_data.get('preferred_location', ''),
                            "current_company": form.cleaned_data.get('current_company', ''),
                            "current_designation": form.cleaned_data.get('current_designation', ''),
                            "total_experience": float(form.cleaned_data.get('total_experience') or 0.0),
                            "relevant_experience": float(form.cleaned_data.get('relevant_experience') or 0.0),
                            "highest_qualification": form.cleaned_data.get('highest_qualification', ''),
                            "college_university": form.cleaned_data.get('college_university', ''),
                            "linkedin_url": form.cleaned_data.get('linkedin_url', ''),
                            "github_url": form.cleaned_data.get('github_url', ''),
                            "portfolio_url": form.cleaned_data.get('portfolio_url', ''),
                        },
                        "skills": [s.strip() for s in (form.cleaned_data.get('primary_skills') or '').split(',') if s.strip()] +
                                  [s.strip() for s in (form.cleaned_data.get('secondary_skills') or '').split(',') if s.strip()],
                        "summary": form.cleaned_data.get('summary', ''),
                        "experience": exps_data,
                        "education": [
                            {
                                "institution": form.cleaned_data.get('college_university', ''),
                                "degree": form.cleaned_data.get('highest_qualification', ''),
                                "field_of_study": "General"
                            }
                        ] if (form.cleaned_data.get('highest_qualification') or form.cleaned_data.get('college_university')) else []
                    }
                    
                    resume_file = request.FILES.get('resume')
                    file_bytes = resume_file.read() if resume_file else None
                    filename = resume_file.name if resume_file else "manual_entry.pdf"
                    
                    profile = merge_candidate_profile_data(
                        existing_profile=profile,
                        parsed_data=manual_parsed_data,
                        info=manual_parsed_data['personal_info'],
                        file_bytes=file_bytes,
                        filename=filename,
                        uploaded_by=request.user,
                        job_id=request.POST.get('job_id')
                    )
                    return JsonResponse({"success": True, "stage": "completed", "candidate_id": str(profile.id), "job_id": request.POST.get('job_id', ''), "message": "Resume merged successfully into existing candidate."})
                except Exception as e:
                    logger.error(f"[MANUAL MERGE FAILED] Exception: {str(e)}", exc_info=True)
                    return JsonResponse({"success": False, "message": f"Merge failed: {str(e)}"}, status=400)
            else:
                return JsonResponse({"success": False, "errors": form.errors}, status=400)

        # Check if this is a file merge resume request
        if request.POST.get('action') == 'merge_resume':
            candidate_id = request.POST.get('candidate_id')
            uploaded_file = request.FILES.get('resume') or request.FILES.get('resumes_zip')
            if not candidate_id:
                return JsonResponse({"success": False, "message": "Candidate ID is required for merge."}, status=400)
            if not uploaded_file:
                return JsonResponse({"success": False, "message": "Resume file is required for merge."}, status=400)
                
            from apps.candidates.utils import process_and_merge_resume
            try:
                profile = process_and_merge_resume(
                    file_obj=uploaded_file,
                    filename=uploaded_file.name,
                    candidate_profile_id=candidate_id,
                    uploaded_by=request.user,
                    job_id=request.POST.get('job_id') or request.GET.get('job_id')
                )
                
                try:
                    skills_count = profile.skills.count()
                except Exception:
                    skills_count = 0
                try:
                    edu_count = profile.educations.count()
                except Exception:
                    edu_count = 0
                    
                skills_list = list(profile.skills.values_list('skill_name', flat=True))
                education_first = profile.educations.first()
                personal_info = profile.parsed_json.get('personal_info', {}) if profile.parsed_json else {}
                relevant_exp = personal_info.get('relevant_experience', 0.0)
                preferred_loc = personal_info.get('preferred_location', '')
                github_url = personal_info.get('github_url', '')
                
                experiences_list = []
                parsed_experiences = profile.parsed_json.get('experience', []) if profile.parsed_json else []
                if parsed_experiences:
                    for exp in parsed_experiences:
                        co = exp.get('company') or exp.get('company_name') or ''
                        des = exp.get('designation') or exp.get('job_title') or ''
                        sd = exp.get('start_date') or ''
                        ed = exp.get('end_date') or ''
                        isc = exp.get('is_current') or False
                        if not ed and isc:
                            isc = True
                        desc = exp.get('description') or ''
                        loc = exp.get('location') or ''
                        ind = exp.get('industry') or ''
                        emp_type = exp.get('employment_type') or 'Full Time'
                        skills = exp.get('skills_used') or exp.get('key_skills') or ''
                        if isinstance(skills, list):
                            skills = ", ".join(skills)
                        
                        experiences_list.append({
                            "company": co,
                            "designation": des,
                            "start_date": sd,
                            "end_date": ed,
                            "is_current": isc,
                            "description": desc,
                            "employment_type": emp_type,
                            "location": loc,
                            "industry": ind,
                            "skills_used": skills
                        })
                else:
                    for exp in profile.experiences.all().order_by('-start_date'):
                        experiences_list.append({
                            "company": exp.company_name,
                            "designation": exp.designation,
                            "start_date": exp.start_date.strftime('%Y-%m') if exp.start_date else '',
                            "end_date": exp.end_date.strftime('%Y-%m') if exp.end_date else '',
                            "is_current": exp.is_current,
                            "description": exp.description,
                            "employment_type": "Full Time",
                            "location": "",
                            "industry": "",
                            "skills_used": ""
                        })
                
                return JsonResponse({
                    "success": True,
                    "stage": "completed",
                    "message": "Resume merged successfully into existing candidate.",
                    "candidate_id": str(profile.id),
                    "job_id": request.POST.get('job_id', '') or request.GET.get('job_id', ''),
                    "name": profile.full_name or '',
                    "email": profile.user.email or '',
                    "phone": profile.user.phone_number or '',
                    "experience": float(profile.total_experience or 0.0),
                    "relevant_experience": float(relevant_exp),
                    "skills_count": skills_count,
                    "education_count": edu_count,
                    "current_company": profile.current_company or '',
                    "current_designation": profile.current_designation or '',
                    "location": profile.location or '',
                    "preferred_location": preferred_loc or '',
                    "current_salary": float(profile.current_salary / 100000) if profile.current_salary else '',
                    "expected_salary": float(profile.expected_salary / 100000) if profile.expected_salary else '',
                    "notice_period": 30 if profile.notice_period is None else profile.notice_period,
                    "highest_qualification": education_first.degree if education_first else '',
                    "college_university": education_first.institution if education_first else '',
                    "primary_skills": ", ".join(skills_list[:len(skills_list)//2]) if skills_list else '',
                    "secondary_skills": ", ".join(skills_list[len(skills_list)//2:]) if skills_list else '',
                    "linkedin_url": profile.linkedin_url or '',
                    "github_url": github_url or '',
                    "portfolio_url": profile.portfolio_url or '',
                    "summary": profile.summary or '',
                    "resume_name": profile.original_filename or '',
                    "confidence": float(profile.ocr_confidence or 95.0),
                    "experiences": experiences_list
                })
            except Exception as e_merge:
                logger.error(f"[MERGE RESUME FAILED] Error: {e_merge}", exc_info=True)
                return JsonResponse({"success": False, "message": f"Merge failed: {str(e_merge)}"}, status=400)

        # Standard file/ZIP upload action
        overwrite = request.POST.get('overwrite') == 'on'
        file_uploaded = 'resume' in request.FILES or 'resumes_zip' in request.FILES
        if not file_uploaded:
            return JsonResponse({"stage": "error", "message": "No file was uploaded."}, status=400)
            
        uploaded_file = request.FILES.get('resume') or request.FILES.get('resumes_zip')
        file_bytes = uploaded_file.read()
        file_name = uploaded_file.name
        content_type = getattr(uploaded_file, 'content_type', '')
        
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.http import StreamingHttpResponse
        import threading
        import queue
        import json
        
        in_memory_file = SimpleUploadedFile(file_name, file_bytes, content_type=content_type)
        q = queue.Queue()
        
        def progress_cb(stage, profile=None):
            data = {"stage": stage}
            if stage == "completed" and profile:
                try:
                    skills_count = profile.skills.count()
                except Exception:
                    skills_count = 0
                try:
                    edu_count = profile.educations.count()
                except Exception:
                    edu_count = 0
                
                skills_list = list(profile.skills.values_list('skill_name', flat=True))
                education_first = profile.educations.first()
                personal_info = profile.parsed_json.get('personal_info', {}) if profile.parsed_json else {}
                relevant_exp = personal_info.get('relevant_experience', 0.0)
                preferred_loc = personal_info.get('preferred_location', '')
                github_url = personal_info.get('github_url', '')
                
                # Fetch and format experiences
                experiences_list = []
                parsed_experiences = profile.parsed_json.get('experience', []) if profile.parsed_json else []
                if parsed_experiences:
                    for exp in parsed_experiences:
                        co = exp.get('company') or exp.get('company_name') or ''
                        des = exp.get('designation') or exp.get('job_title') or ''
                        sd = exp.get('start_date') or ''
                        ed = exp.get('end_date') or ''
                        isc = exp.get('is_current') or False
                        if not ed and isc:
                            isc = True
                        desc = exp.get('description') or ''
                        loc = exp.get('location') or ''
                        ind = exp.get('industry') or ''
                        emp_type = exp.get('employment_type') or 'Full Time'
                        skills = exp.get('skills_used') or exp.get('key_skills') or ''
                        if isinstance(skills, list):
                            skills = ", ".join(skills)
                        
                        experiences_list.append({
                            "company": co,
                            "designation": des,
                            "start_date": sd,
                            "end_date": ed,
                            "is_current": isc,
                            "description": desc,
                            "employment_type": emp_type,
                            "location": loc,
                            "industry": ind,
                            "skills_used": skills
                        })
                else:
                    for exp in profile.experiences.all().order_by('-start_date'):
                        experiences_list.append({
                            "company": exp.company_name,
                            "designation": exp.designation,
                            "start_date": exp.start_date.strftime('%Y-%m') if exp.start_date else '',
                            "end_date": exp.end_date.strftime('%Y-%m') if exp.end_date else '',
                            "is_current": exp.is_current,
                            "description": exp.description,
                            "employment_type": "Full Time",
                            "location": "",
                            "industry": "",
                            "skills_used": ""
                        })
                
                data.update({
                    "candidate_id": str(profile.id),
                    "name": profile.full_name or '',
                    "email": profile.user.email or '',
                    "phone": profile.user.phone_number or '',
                    "experience": float(profile.total_experience or 0.0),
                    "relevant_experience": float(relevant_exp),
                    "skills_count": skills_count,
                    "education_count": edu_count,
                    "current_company": profile.current_company or '',
                    "current_designation": profile.current_designation or '',
                    "location": profile.location or '',
                    "preferred_location": preferred_loc or '',
                    "current_salary": float(profile.current_salary / 100000) if profile.current_salary else '',
                    "expected_salary": float(profile.expected_salary / 100000) if profile.expected_salary else '',
                    "notice_period": 30 if profile.notice_period is None else profile.notice_period,
                    "highest_qualification": education_first.degree if education_first else '',
                    "college_university": education_first.institution if education_first else '',
                    "primary_skills": ", ".join(skills_list[:len(skills_list)//2]) if skills_list else '',
                    "secondary_skills": ", ".join(skills_list[len(skills_list)//2:]) if skills_list else '',
                    "linkedin_url": profile.linkedin_url or '',
                    "github_url": github_url or '',
                    "portfolio_url": profile.portfolio_url or '',
                    "summary": profile.summary or '',
                    "resume_name": profile.original_filename or '',
                    "confidence": float(profile.ocr_confidence or 90.0),
                    "experiences": experiences_list,
                    "profile_invitation_sent": getattr(profile, 'profile_invitation_sent', False),
                    "profile_invitation_sent_at": profile.profile_invitation_sent_at.strftime('%b %d, %Y %H:%M') if getattr(profile, 'profile_invitation_sent_at', None) else ''
                })
            q.put(data)
            
        job_id = request.POST.get('job_id') or request.GET.get('job_id')
        
        def run_parser_thread():
            from django.db import connection
            try:
                connection.close()
                results = handle_resume_upload(in_memory_file, overwrite=overwrite, progress_callback=progress_cb, user=request.user)
                created_profiles = results['created']
                
                # Automatically map newly created profiles to Job if job_id is provided
                if job_id and created_profiles:
                    from apps.jobs.models import Job
                    from apps.applications.models import Application
                    from services.candidate_matching_service import CandidateMatchingService
                    try:
                        job = get_tenant_jobs_qs(request.user).get(id=job_id)
                        for profile in created_profiles:
                            app, created = Application.objects.get_or_create(job=job, candidate=profile)
                            CandidateMatchingService.update_ats_scores(candidate_id=profile.id, job_id=job.id)
                    except Exception as e_map:
                        logger.error(f"Error mapping uploaded candidate to job {job_id}: {e_map}", exc_info=True)
                
                duplicates = results['duplicates']
                error_reasons = results.get('error_reasons', [])
                
                if not created_profiles:
                    if duplicates > 0:
                        dup_profiles = results.get('duplicate_profiles', [])
                        dup_data = None
                        if dup_profiles:
                            dp = dup_profiles[0]
                            dup_data = {
                                "candidate_id": str(dp.id),
                                "name": dp.full_name or "Unknown",
                                "email": dp.user.email,
                                "phone": dp.user.phone_number or "Not specified",
                                "current_company": dp.current_company or "Not specified"
                            }
                        q.put({
                            "stage": "duplicate", 
                            "message": "Candidate profile with this email or phone number already exists.",
                            "duplicate_candidate": dup_data
                        })
                    else:
                        reason = error_reasons[0] if error_reasons else "Resume could not be parsed automatically. Please use Manual Parsing to enter the candidate details."
                        q.put({"stage": "error", "message": reason})
            except Exception as e:
                logger.error(f"[BACKGROUND PARSER THREAD ERROR] Exception: {str(e)}", exc_info=True)
                logger.info(f"[RESUME PARSER] Automatic parsing failed — manual parsing available")
                q.put({"stage": "error", "message": "Resume could not be parsed automatically. Please use Manual Parsing to enter the candidate details."})
            finally:
                connection.close()
                q.put(None)
                
        t = threading.Thread(target=run_parser_thread)
        t.start()
        
        import time
        stream_start_time = time.time()
        max_stream_duration = 90.0

        def stream_generator():
            yield json.dumps({"stage": "upload_complete"}) + " " * 1024 + "\n"
            
            while True:
                if time.time() - stream_start_time > max_stream_duration:
                    logger.warning("[RESUME PARSER] Automatic parsing failed — manual parsing available")
                    yield json.dumps({"stage": "error", "message": "Resume could not be parsed automatically. Please use Manual Parsing to enter the candidate details."}) + " " * 1024 + "\n"
                    break

                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    yield " "
                    continue
                    
                if item is None:
                    break
                    
                yield json.dumps(item) + " " * 1024 + "\n"
                
        response = StreamingHttpResponse(stream_generator(), content_type="application/x-ndjson")
        response['X-Accel-Buffering'] = 'no'
        response['Cache-Control'] = 'no-cache'
        return response


class BulkResumeValidateAPIView(RecruiterRequiredMixin, View):
    """
    Validates ZIP containing resumes (.pdf, .doc, .docx) and optional Excel sheet.
    Safely stages files and returns validation summary without blocking the web server.
    """
    def post(self, request, *args, **kwargs):
        from services.bulk_resume_parser_service import BulkResumeParserService
        from apps.jobs.models import Job

        zip_file = request.FILES.get('resumes_zip')
        excel_file = request.FILES.get('candidates_excel')

        if not zip_file and not excel_file:
            return JsonResponse({"success": False, "message": "Please select a ZIP file of resumes or an Excel file of candidate data."}, status=400)
        overwrite = request.POST.get('overwrite') in ['true', '1', 'on', True]
        
        job_target = None
        job_id = request.POST.get('job_id') or request.GET.get('job_id')
        if job_id:
            try:
                job_target = get_tenant_jobs_qs(request.user).get(id=job_id)
            except Exception:
                pass

        try:
            summary = BulkResumeParserService.validate_and_stage_upload(
                zip_file=zip_file,
                excel_file=excel_file,
                user=request.user,
                job=job_target,
                overwrite=overwrite
            )
            return JsonResponse(summary)
        except ValueError as ve:
            return JsonResponse({"success": False, "message": str(ve)}, status=400)
        except Exception as e:
            logger.error(f"[BULK VALIDATE ERROR] Exception: {e}", exc_info=True)
            return JsonResponse({"success": False, "message": f"Validation error: {str(e)}"}, status=500)


class BulkResumeStartAPIView(RecruiterRequiredMixin, View):
    """
    Starts asynchronous background parsing for a staged bulk job.
    """
    def post(self, request, *args, **kwargs):
        from services.bulk_resume_parser_service import BulkResumeParserService
        import json

        job_id = request.POST.get('job_id')
        if not job_id and request.body:
            try:
                payload = json.loads(request.body.decode('utf-8'))
                job_id = payload.get('job_id')
                overwrite = payload.get('overwrite')
            except Exception:
                overwrite = None
        else:
            overwrite = request.POST.get('overwrite') in ['true', '1', 'on', True] if request.POST.get('overwrite') is not None else None

        if not job_id:
            return JsonResponse({"success": False, "message": "Missing job_id parameter."}, status=400)

        sync = request.POST.get('sync') in ['true', '1', True] or (request.headers.get('X-Test-Sync') == '1')

        try:
            BulkResumeParserService.start_background_processing(job_id, overwrite=overwrite, sync=sync, user=request.user)
            return JsonResponse({
                "success": True,
                "job_id": job_id,
                "message": "Bulk Parsing Started"
            })
        except Exception as e:
            logger.error(f"[BULK START ERROR] Exception: {e}", exc_info=True)
            return JsonResponse({"success": False, "message": str(e)}, status=400)


class BulkResumeStatusAPIView(RecruiterRequiredMixin, View):
    """
    Polls real-time progress and item statistics for an active or completed bulk job.
    """
    def get(self, request, job_number, *args, **kwargs):
        from apps.candidates.models import BulkResumeJob, BulkResumeItem
        from services.bulk_resume_parser_service import BulkResumeParserService
        job = BulkResumeParserService.get_job(job_number)
        if not job:
            return JsonResponse({"success": False, "message": "Job not found."}, status=404)

        items_qs = job.items.all().order_by('id')
        items_data = []
        for it in items_qs[:200]:  # Limit payload size
            items_data.append({
                "id": str(it.id),
                "filename": it.filename,
                "status": it.status,
                "action": it.action_taken,
                "candidate_id": str(it.candidate_id) if it.candidate_id else "",
                "candidate_name": it.candidate_name,
                "candidate_email": it.candidate_email,
                "candidate_phone": it.candidate_phone,
                "reason": it.reason
            })

        return JsonResponse({
            "success": True,
            "job_number": job.job_number,
            "status": job.status,
            "total_files": job.total_files,
            "processed_files": job.processed_files,
            "percent": job.progress_percentage,
            "successful_count": job.successful_count,
            "updated_count": job.updated_count,
            "skipped_count": job.skipped_count,
            "failed_count": job.failed_count,
            "current_file": job.current_file,
            "validation_summary": job.validation_summary,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
            "items": items_data
        })


class BulkResumeReportAPIView(RecruiterRequiredMixin, View):
    """
    Generates and downloads a CSV report for a bulk resume parsing job.
    """
    def get(self, request, job_number, *args, **kwargs):
        from django.http import HttpResponse
        from services.bulk_resume_parser_service import BulkResumeParserService

        try:
            csv_content = BulkResumeParserService.generate_csv_report(job_number)
            response = HttpResponse(csv_content, content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="bulk_parsing_report_{job_number}.csv"'
            return response
        except Exception as e:
            return JsonResponse({"success": False, "message": str(e)}, status=400)


from django.core.mail import send_mail
from django.conf import settings
from apps.notifications.models import EmailLog

class EmailCampaignsView(RecruiterRequiredMixin, TemplateView):
    template_name = 'email_campaigns.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['recent_emails'] = EmailLog.objects.filter(sender=self.request.user)[:10]
        context['candidates'] = CandidateProfile.objects.select_related('user').all()
        return context

    def post(self, request, *args, **kwargs):
        subject = request.POST.get('subject')
        body = request.POST.get('body')
        recipients = request.POST.getlist('recipients')
        
        if not subject or not body or not recipients:
            messages.error(request, 'Please fill all required fields.')
            return redirect('frontend:email_campaigns')
            
        success_count = 0
        for rec_id in recipients:
            try:
                candidate = CandidateProfile.objects.get(id=rec_id)
                email = candidate.user.email
                
                # Mock sending email using Django's console backend (or SMTP if configured)
                send_mail(
                    subject,
                    body,
                    settings.DEFAULT_FROM_EMAIL if hasattr(settings, 'DEFAULT_FROM_EMAIL') else 'noreply@talentvault.com',
                    [email],
                    fail_silently=False,
                )
                
                EmailLog.objects.create(
                    sender=request.user,
                    recipient_email=email,
                    subject=subject,
                    body=body,
                    status='SENT'
                )
                success_count += 1
            except Exception as e:
                print(f"Failed to send email to {rec_id}: {e}")
                
        messages.success(request, f'Successfully sent {success_count} emails.')
        return redirect('frontend:email_campaigns')


class CandidateJSONEditView(LoginRequiredMixin, View):
    """
    Saves recruiter manual edits, synchronizing CandidateProfile model,
    relational lists, updating version history, and recalculating ATS scores.
    """
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(get_editable_candidates_qs(request.user), pk=pk)
        try:
            data = json.loads(request.body)
        except Exception:
            return JsonResponse({'status': 'error', 'message': 'Invalid JSON body'}, status=400)
            
        # Update parsed_json data
        profile.parsed_json = data
        
        # Sync CandidateProfile
        info = data.get("personal_info", {})
        profile.full_name = info.get("name", profile.full_name)[:255] if info.get("name") else profile.full_name
        profile.summary = data.get("summary", profile.summary)
        profile.location = info.get("location", profile.location)[:100] if info.get("location") is not None else profile.location
        profile.current_company = info.get("current_company", profile.current_company)[:255] if info.get("current_company") is not None else profile.current_company
        profile.current_designation = info.get("current_designation", profile.current_designation)[:255] if info.get("current_designation") is not None else profile.current_designation
        
        try:
            profile.total_experience = Decimal(str(info.get("total_experience", profile.total_experience)))
        except Exception:
            pass
            
        current_sal = info.get("current_salary")
        expected_sal = info.get("expected_salary")
        if current_sal is not None and str(current_sal).strip() != "":
            try:
                profile.current_salary = Decimal(str(current_sal)) * 100000
            except Exception:
                pass
        elif current_sal is None or str(current_sal).strip() == "":
            profile.current_salary = None

        if expected_sal is not None and str(expected_sal).strip() != "":
            try:
                profile.expected_salary = Decimal(str(expected_sal)) * 100000
            except Exception:
                pass
        elif expected_sal is None or str(expected_sal).strip() == "":
            profile.expected_salary = None

        raw_notice = info.get("notice_period")
        if raw_notice is not None and str(raw_notice).strip() != "":
            try:
                np_val = int(raw_notice)
                profile.notice_period = np_val
                profile.is_immediate_joiner = (np_val == 0)
            except Exception:
                pass
            
        # Update user email / phone if provided
        new_email = info.get("email")
        new_phone = info.get("phone")
        if profile.user:
            user_changed = False
            if new_email and new_email.strip() and new_email.strip() != profile.user.email:
                from apps.accounts.models import User
                if not User.objects.filter(email__iexact=new_email.strip()).exclude(id=profile.user.id).exists():
                    profile.user.email = new_email.strip()
                    user_changed = True
            if new_phone is not None and new_phone != profile.user.phone_number:
                profile.user.phone_number = new_phone.strip() if new_phone else ""
                user_changed = True
            if user_changed:
                profile.user.save()
            
        profile.edited_by = request.user
        profile.edited_at = timezone.now()
        
        # Save new version
        new_ver_num = profile.current_version + 1
        v_data = {
            "version": new_ver_num,
            "label": f"Recruiter Edited (v{new_ver_num})",
            "data": data,
            "created_at": timezone.now().isoformat(),
            "created_by": request.user.email
        }
        profile.resume_versions[str(new_ver_num)] = v_data
        profile.current_version = new_ver_num
        
        # Add to audit log
        profile.audit_logs.append({
            "action": f"Manual profile edit by {request.user.email}",
            "timestamp": timezone.now().isoformat(),
            "user": request.user.email
        })
        
        profile.save()
        
        # Sync Skills relation
        profile.skills.all().delete()
        for sk in data.get("skills", []):
            CandidateSkill.objects.get_or_create(profile=profile, skill_name=sk.strip().title()[:100])
            
        # Sync Experiences relation
        profile.experiences.all().delete()
        for exp in data.get("experience", []):
            try:
                s_date = datetime.strptime(exp.get("start_date"), "%Y-%m-%d").date() if exp.get("start_date") else None
                e_date = datetime.strptime(exp.get("end_date"), "%Y-%m-%d").date() if exp.get("end_date") else None
            except Exception:
                s_date, e_date = None, None
            from services.resume_intelligence import ResumeIntelligenceService
            description_html = ResumeIntelligenceService.parse_experience_description_to_html(exp.get("description", ""))
            Experience.objects.create(
                profile=profile,
                company_name=exp.get("company", "Company")[:100],
                designation=exp.get("designation", "Role")[:100],
                description=description_html,
                start_date=s_date,
                end_date=e_date
            )
            
        # Sync Education relation
        profile.educations.all().delete()
        for edu in data.get("education", []):
            try:
                s_date = datetime.strptime(edu.get("start_date"), "%Y-%m-%d").date() if edu.get("start_date") else None
                e_date = datetime.strptime(edu.get("end_date"), "%Y-%m-%d").date() if edu.get("end_date") else None
            except Exception:
                s_date, e_date = None, None
            Education.objects.create(
                profile=profile,
                institution=edu.get("institution", "Institution")[:100],
                degree=edu.get("degree", "Degree")[:100],
                field_of_study=edu.get("field_of_study", "")[:100],
                start_date=s_date,
                end_date=e_date
            )
            
        # Sync Projects relation
        profile.projects.all().delete()
        for proj in data.get("projects", []):
            Project.objects.create(
                profile=profile,
                title=proj.get("title", "Project")[:255],
                description=ResumeIntelligenceService.parse_experience_description_to_html(proj.get("description", "")),
                link=proj.get("link", "")
            )
            
        # Sync Certifications relation
        profile.certifications.all().delete()
        for cert in data.get("certifications", []):
            try:
                i_date = datetime.strptime(cert.get("issue_date"), "%Y-%m-%d").date() if cert.get("issue_date") else None
            except Exception:
                i_date = None
            Certification.objects.create(
                profile=profile,
                name=ResumeIntelligenceService.parse_experience_description_to_html(cert.get("name", "Certification")[:255]),
                issuing_organization=cert.get("issuing_organization", "")[:255],
                issue_date=i_date
            )
            
        # Recalculate ATS Scores & Refresh Candidate Tags
        CandidateMatchingService.update_ats_scores(candidate_id=profile.id)
        try:
            from services.candidate_tagging_service import CandidateTaggingService
            CandidateTaggingService.tag_candidate_profile(profile, source='manual')
        except Exception as e:
            logger.error(f"[TAGGING ERROR] Failed to update candidate tags on manual edit: {e}")
        
        return JsonResponse({'status': 'success', 'current_version': new_ver_num})


class CandidateAIAssistView(LoginRequiredMixin, View):
    """
    AI Assist engine triggering entity normalization, OCR error correction,
    ATS bullet formatting, and suggestion lists.
    """
    def post(self, request, pk, *args, **kwargs):
        from services.candidate_matching_service import CandidateMatchingService
        from services.resume_intelligence import ResumeIntelligenceService
        
        profile = get_object_or_404(get_editable_candidates_qs(request.user), pk=pk)
        action = request.POST.get("action", "preview") # preview or accept
        
        # 1. Re-read original uploaded CV using existing resume extraction/OCR pipeline if resume exists
        cv_data = profile.parsed_json or {}
        if profile.resume and hasattr(profile.resume, 'name') and profile.resume.name:
            try:
                profile.resume.open('rb')
                file_bytes = profile.resume.read()
                filename = os.path.basename(profile.resume.name)
                profile.resume.close()
                if file_bytes:
                    ocr_res = ResumeIntelligenceService.run_ocr_pipeline(file_bytes, filename)
                    extracted_text = ocr_res.get("text", "") if isinstance(ocr_res, dict) else str(ocr_res)
                    if extracted_text and len(extracted_text.strip()) > 10:
                        parsed_cv = ResumeIntelligenceService.parse_resume_nlp(extracted_text)
                        if isinstance(parsed_cv, dict) and parsed_cv:
                            cv_data = parsed_cv
            except Exception as e:
                logger.warning(f"[AI ASSIST] Could not re-read resume file for candidate {profile.id}: {e}")

        improved_data = ResumeIntelligenceService.ai_improve_resume_data(cv_data)
        
        # Determine job for ATS score and match percentage recommendations
        job_id = request.POST.get('job_id') or request.GET.get('job_id')
        job = None
        if job_id:
            job = get_tenant_jobs_qs(request.user).filter(id=job_id).first()
        if not job:
            app = Application.objects.filter(candidate=profile).first()
            if app:
                job = app.job
        if not job:
            job = Job.objects.filter(status='ACTIVE').first() or Job.objects.first()

        # Identify missing information by comparing extracted CV info against database profile
        existing_exp_keys = set((e.company_name.strip().lower(), e.designation.strip().lower()) for e in profile.experiences.all())
        missing_experience = [exp for exp in improved_data.get('experience', []) if (exp.get('company', '').strip().lower(), exp.get('designation', '').strip().lower()) not in existing_exp_keys]

        existing_edu_keys = set((e.institution.strip().lower(), e.degree.strip().lower()) for e in profile.educations.all())
        missing_education = [edu for edu in improved_data.get('education', []) if (edu.get('institution', '').strip().lower(), edu.get('degree', '').strip().lower()) not in existing_edu_keys]

        current_skills = set(s.skill_name.strip().title() for s in profile.skills.all())
        suggested_skills = [s for s in improved_data.get('skills', []) if s.strip().title() not in current_skills]

        existing_proj_keys = set(p.title.strip().lower() for p in profile.projects.all())
        missing_projects = [p for p in improved_data.get('projects', []) if (p.get('title') or '').strip().lower() not in existing_proj_keys]

        existing_cert_keys = set(c.name.strip().lower() for c in profile.certifications.all())
        missing_certifications = [c for c in improved_data.get('certifications', []) if (c.get('name') or '').strip().lower() not in existing_cert_keys]

        missing_summary = improved_data.get('summary', '') if not profile.summary else ''
            
        if action == 'preview':
            # Calculate mock improved candidate ATS/match score
            improved_ats_analysis = None
            if job:
                # Helper class to mock django managers for in-memory score calculation
                class MockRelatedManager:
                    def __init__(self, items):
                        self.items = items
                    def all(self):
                        return self
                    def exists(self):
                        return len(self.items) > 0
                    def count(self):
                        return len(self.items)
                    def values_list(self, field, flat=False):
                        if flat:
                            return [getattr(x, field) for x in self.items]
                        return [(getattr(x, field),) for x in self.items]
                    def __iter__(self):
                        return iter(self.items)

                class MockSkill:
                    def __init__(self, name):
                        self.skill_name = name

                class MockExperience:
                    def __init__(self, company, designation, description, start_date, end_date):
                        self.company_name = company
                        self.designation = designation
                        self.description = description
                        self.start_date = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else None
                        self.end_date = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else None

                class MockEducation:
                    def __init__(self, institution, degree, field_of_study, start_date, end_date):
                        self.institution = institution
                        self.degree = degree
                        self.field_of_study = field_of_study
                        self.start_date = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else None
                        self.end_date = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else None

                class MockProject:
                    def __init__(self, title, description):
                        self.title = title
                        self.description = description

                class MockCertification:
                    def __init__(self, name, issuing_organization, issue_date):
                        self.name = name
                        self.issuing_organization = issuing_organization
                        self.issue_date = datetime.strptime(issue_date, "%Y-%m-%d").date() if issue_date else None

                class MockCandidate:
                    def __init__(self, data, original_candidate):
                        self.resume = original_candidate.resume
                        self.is_immediate_joiner = original_candidate.is_immediate_joiner
                        self.notice_period = original_candidate.notice_period
                        
                        info = data.get("personal_info", {})
                        self.full_name = info.get("name", "")
                        self.summary = data.get("summary", "")
                        self.location = info.get("location", "Unknown")
                        self.current_company = info.get("current_company", "")
                        self.current_designation = info.get("current_designation", "")
                        try:
                            self.total_experience = Decimal(str(info.get("total_experience", 0)))
                        except Exception:
                            self.total_experience = Decimal('0.0')

                        self.skills = MockRelatedManager([MockSkill(s) for s in data.get("skills", [])])
                        self.experiences = MockRelatedManager([
                            MockExperience(
                                exp.get("company", ""),
                                exp.get("designation", ""),
                                exp.get("description", ""),
                                exp.get("start_date"),
                                exp.get("end_date")
                            ) for exp in data.get("experience", [])
                        ])
                        self.educations = MockRelatedManager([
                            MockEducation(
                                edu.get("institution", ""),
                                edu.get("degree", ""),
                                edu.get("field_of_study", ""),
                                edu.get("start_date"),
                                edu.get("end_date")
                            ) for edu in data.get("education", [])
                        ])
                        self.projects = MockRelatedManager([
                            MockProject(
                                proj.get("title", ""),
                                proj.get("description", "")
                            ) for proj in data.get("projects", [])
                        ])
                        self.certifications = MockRelatedManager([
                            MockCertification(
                                cert.get("name", ""),
                                cert.get("issuing_organization", ""),
                                cert.get("issue_date")
                            ) for cert in data.get("certifications", [])
                        ])

                mock_cand = MockCandidate(improved_data, profile)
                improved_ats_analysis = CandidateMatchingService.calculate_job_ats_score(mock_cand, job)
            
            # Calculate current candidate ATS/match score for comparison
            current_ats_analysis = None
            if job:
                current_ats_analysis = CandidateMatchingService.calculate_job_ats_score(profile, job)

            ats_score = improved_ats_analysis['total_score'] if improved_ats_analysis else 0
            job_match_percentage = improved_ats_analysis['total_score'] if improved_ats_analysis else 0
            
            return JsonResponse({
                'status': 'success',
                'preview_data': improved_data,
                'current_ats_score': current_ats_analysis['total_score'] if current_ats_analysis else 0,
                'improved_ats_score': ats_score,
                'suggested_skills': suggested_skills,
                'missing_experience': missing_experience,
                'missing_education': missing_education,
                'missing_projects': missing_projects,
                'missing_certifications': missing_certifications,
                'missing_summary': missing_summary,
                'improved_summary': improved_data.get('summary', ''),
                'job_match_percentage': job_match_percentage,
                'job_title': job.title if job else None
            })
            
        elif action == 'accept':
            # Save as V3 or next version
            profile.parsed_json = improved_data
            
            info = improved_data.get("personal_info", {})
            if info.get("name"):
                profile.full_name = info.get("name", profile.full_name)[:255]
            if improved_data.get("summary") and not profile.summary:
                profile.summary = improved_data.get("summary")
            if info.get("current_company"):
                profile.current_company = info.get("current_company")[:255]
            if info.get("current_designation"):
                profile.current_designation = info.get("current_designation")[:255]
            
            # Save AI Improved fields separately
            profile.ai_summary = improved_data.get("summary", "")
            profile.ai_skills = improved_data.get("skills", [])
            profile.ai_experience_rewrite = improved_data.get("experience", [])
            
            new_ver_num = profile.current_version + 1
            v_data = {
                "version": new_ver_num,
                "label": "AI Improved Resume",
                "data": improved_data,
                "created_at": timezone.now().isoformat(),
                "created_by": "System AI Assistant"
            }
            profile.resume_versions[str(new_ver_num)] = v_data
            profile.current_version = new_ver_num
            
            profile.audit_logs.append({
                "action": "Applied AI Assist improvements and recovered missing info",
                "timestamp": timezone.now().isoformat(),
                "user": "System AI"
            })
            profile.save()
            
            from apps.candidates.utils import parse_date_robust
            
            # Sync Skills relation with duplicate prevention
            for sk in improved_data.get("skills", []):
                sk_clean = sk.strip()
                if sk_clean:
                    CandidateSkill.objects.get_or_create(profile=profile, skill_name=sk_clean.title()[:100])
                
            # Sync Experiences relation with duplicate prevention (do not delete existing, add missing)
            current_exps = set((e.company_name.strip().lower(), e.designation.strip().lower()) for e in profile.experiences.all())
            for exp in improved_data.get("experience", []):
                c_name = (exp.get("company") or "Company").strip()
                desig = (exp.get("designation") or "Role").strip()
                key = (c_name.lower(), desig.lower())
                if key not in current_exps:
                    s_date = parse_date_robust(exp.get("start_date"), None)
                    e_date = parse_date_robust(exp.get("end_date"), None)
                    Experience.objects.create(
                        profile=profile,
                        company_name=c_name[:100],
                        designation=desig[:100],
                        description=exp.get("description", ""),
                        start_date=s_date,
                        end_date=e_date
                    )
                    current_exps.add(key)
                else:
                    # Update description if empty or improve if needed
                    existing_exp_obj = profile.experiences.filter(company_name__iexact=c_name, designation__iexact=desig).first()
                    if existing_exp_obj and not existing_exp_obj.description and exp.get("description"):
                        existing_exp_obj.description = exp.get("description")
                        existing_exp_obj.save(update_fields=['description'])
                
            # Sync Education relation with duplicate prevention (do not delete existing, add missing)
            current_edus = set((e.institution.strip().lower(), e.degree.strip().lower()) for e in profile.educations.all())
            for edu in improved_data.get("education", []):
                inst = (edu.get("institution") or "Institution").strip()
                deg = (edu.get("degree") or "Degree").strip()
                key = (inst.lower(), deg.lower())
                if key not in current_edus:
                    s_date = parse_date_robust(edu.get("start_date"), None)
                    e_date = parse_date_robust(edu.get("end_date"), None)
                    Education.objects.create(
                        profile=profile,
                        institution=inst[:100],
                        degree=deg[:100],
                        field_of_study=edu.get("field_of_study", "")[:100],
                        start_date=s_date,
                        end_date=e_date
                    )
                    current_edus.add(key)

            # Sync Projects relation with duplicate prevention
            current_projs = set(p.title.strip().lower() for p in profile.projects.all())
            for proj in improved_data.get("projects", []):
                p_title = (proj.get("title") or "").strip()
                if p_title and p_title.lower() not in current_projs:
                    Project.objects.create(
                        profile=profile,
                        title=p_title[:255],
                        description=proj.get("description", "")
                    )
                    current_projs.add(p_title.lower())

            # Sync Certifications relation with duplicate prevention
            current_certs = set(c.name.strip().lower() for c in profile.certifications.all())
            for cert in improved_data.get("certifications", []):
                c_name = (cert.get("name") or "").strip()
                if c_name and c_name.lower() not in current_certs:
                    try:
                        i_date = datetime.strptime(cert.get("issue_date"), "%Y-%m-%d").date() if cert.get("issue_date") else None
                    except Exception:
                        i_date = None
                    Certification.objects.create(
                        profile=profile,
                        name=c_name[:255],
                        issuing_organization=cert.get("issuing_organization", "")[:255],
                        issue_date=i_date
                    )
                    current_certs.add(c_name.lower())
                
            # Recalculate ATS
            CandidateMatchingService.update_ats_scores(candidate_id=profile.id)
            
            # Generate and save the OCR/AI resume separately
            try:
                from services.resume_intelligence import ResumeIntelligenceService
                from django.core.files.base import ContentFile
                pdf_bytes = ResumeIntelligenceService.generate_ats_friendly_pdf(profile)
                profile.generated_resume.save("generated_resume.pdf", ContentFile(pdf_bytes), save=True)
            except Exception as e:
                import logging
                logger = logging.getLogger(__name__)
                logger.error(f"[AI ASSIST] Failed to generate/save generated_resume.pdf: {str(e)}", exc_info=True)

            messages.success(request, "AI improvements accepted and missing information recovered successfully!")
            return redirect('frontend:candidate_detail', pk=profile.id)
            
        return JsonResponse({'status': 'error', 'message': 'Invalid action'}, status=400)


class CandidateVersionRollbackView(LoginRequiredMixin, View):
    """
    Rollback version tracking supporting Undo, Redo, and selected timeline rollbacks.
    """
    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(get_editable_candidates_qs(request.user), pk=pk)
        ver_id = request.POST.get("version_id")
        
        if not ver_id or str(ver_id) not in profile.resume_versions:
            messages.error(request, "Selected version does not exist.")
            return redirect('frontend:candidate_detail', pk=profile.id)
            
        version = profile.resume_versions[str(ver_id)]
        data = version["data"]
        
        profile.parsed_json = data
        
        info = data.get("personal_info", {})
        profile.full_name = info.get("name", profile.full_name)[:255] if info.get("name") else profile.full_name
        profile.summary = data.get("summary", profile.summary)
        profile.location = info.get("location", profile.location)[:100] if info.get("location") is not None else profile.location
        profile.current_company = info.get("current_company", profile.current_company)[:255] if info.get("current_company") is not None else profile.current_company
        profile.current_designation = info.get("current_designation", profile.current_designation)[:255] if info.get("current_designation") is not None else profile.current_designation
        
        try:
            profile.total_experience = Decimal(str(info.get("total_experience", profile.total_experience)))
        except Exception:
            pass
            
        profile.current_version = int(ver_id)
        profile.audit_logs.append({
            "action": f"Rolled back to version {ver_id} ({version['label']})",
            "timestamp": timezone.now().isoformat(),
            "user": request.user.email
        })
        profile.save()
        
        # Sync relational models
        profile.skills.all().delete()
        for sk in data.get("skills", []):
            CandidateSkill.objects.get_or_create(profile=profile, skill_name=sk.strip().title()[:100])
            
        from apps.candidates.utils import parse_date_robust

        profile.experiences.all().delete()
        for exp in data.get("experience", []):
            s_date = parse_date_robust(exp.get("start_date"), None)
            e_date = parse_date_robust(exp.get("end_date"), None)
            Experience.objects.create(
                profile=profile,
                company_name=exp.get("company", "Company")[:100],
                designation=exp.get("designation", "Role")[:100],
                description=exp.get("description", ""),
                start_date=s_date,
                end_date=e_date
            )
            
        profile.educations.all().delete()
        for edu in data.get("education", []):
            s_date = parse_date_robust(edu.get("start_date"), None)
            e_date = parse_date_robust(edu.get("end_date"), None)
            Education.objects.create(
                profile=profile,
                institution=edu.get("institution", "Institution")[:100],
                degree=edu.get("degree", "Degree")[:100],
                field_of_study=edu.get("field_of_study", "")[:100],
                start_date=s_date,
                end_date=e_date
            )
            
        profile.projects.all().delete()
        for proj in data.get("projects", []):
            Project.objects.create(
                profile=profile,
                title=proj.get("title", "Project")[:255],
                description=proj.get("description", ""),
                link=proj.get("link", "")
            )
            
        profile.certifications.all().delete()
        for cert in data.get("certifications", []):
            i_date = parse_date_robust(cert.get("issue_date"), None)
            Certification.objects.create(
                profile=profile,
                name=cert.get("name", "Certification")[:255],
                issuing_organization=cert.get("issuing_organization", "")[:255],
                issue_date=i_date
            )
            
        # Recalculate ATS
        CandidateMatchingService.update_ats_scores(candidate_id=profile.id)
        
        # Generate and save the OCR/AI resume separately
        try:
            from services.resume_intelligence import ResumeIntelligenceService
            from django.core.files.base import ContentFile
            pdf_bytes = ResumeIntelligenceService.generate_ats_friendly_pdf(profile)
            profile.generated_resume.save("generated_resume.pdf", ContentFile(pdf_bytes), save=True)
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.error(f"[ROLLBACK] Failed to generate/save generated_resume.pdf: {str(e)}", exc_info=True)

        messages.success(request, f"Successfully rolled back to version {ver_id} ({version['label']})")
        return redirect('frontend:candidate_detail', pk=profile.id)


class CandidateDuplicateView(LoginRequiredMixin, View):
    """
    Handles similarity check listings, ignores, and candidate merge actions.
    """
    def get(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(get_editable_candidates_qs(request.user), pk=pk)
        return JsonResponse({'status': 'success', 'duplicates': find_duplicate_candidates(profile)})

    def post(self, request, pk, *args, **kwargs):
        profile = get_object_or_404(get_editable_candidates_qs(request.user), pk=pk)
        action = request.POST.get("action")
        target_id = request.POST.get("target_id")
        
        if not target_id:
            messages.error(request, "Target candidate ID is required.")
            return redirect('frontend:candidate_detail', pk=profile.id)
            
        target = get_object_or_404(get_editable_candidates_qs(request.user), pk=target_id)
        
        if action == 'merge':
            # Merge target details into profile
            profile.audit_logs.append({
                "action": f"Merged data from duplicate candidate {target.full_name or target.user.email}",
                "timestamp": timezone.now().isoformat(),
                "user": request.user.email
            })
            
            # Merge skills
            for sk in target.skills.all():
                CandidateSkill.objects.get_or_create(profile=profile, skill_name=sk.skill_name)
            # Merge experiences
            for exp in target.experiences.all():
                Experience.objects.create(
                    profile=profile,
                    company_name=exp.company_name,
                    designation=exp.designation,
                    description=exp.description,
                    start_date=exp.start_date,
                    end_date=exp.end_date
                )
            # Merge educations
            for edu in target.educations.all():
                Education.objects.create(
                    profile=profile,
                    institution=edu.institution,
                    degree=edu.degree,
                    field_of_study=edu.field_of_study,
                    start_date=edu.start_date,
                    end_date=edu.end_date
                )
            
            # Delete duplicate candidate
            t_user = target.user
            target.delete()
            if t_user and t_user.role == 'CANDIDATE':
                t_user.delete()
                
            profile.save()
            messages.success(request, f"Successfully merged candidate profiles and removed duplicate entry.")
            
        elif action == 'ignore':
            # Ignore duplicate alert
            profile.audit_logs.append({
                "action": f"Ignored duplicate warning for candidate {target.full_name or target.user.email}",
                "timestamp": timezone.now().isoformat(),
                "user": request.user.email
            })
            profile.save()
            messages.success(request, "Duplicate candidate alert ignored.")
            
        return redirect('frontend:candidate_detail', pk=profile.id)


class CandidateExportPDFView(LoginRequiredMixin, View):
    """
    Downloads custom generated ATS friendly PDF utilizing ReportLab Flowables.
    """
    def get(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(CandidateProfile, pk=pk)
        
        pdf_bytes = ResumeIntelligenceService.generate_ats_friendly_pdf(candidate)
        
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        filename = f"{candidate.full_name or 'Resume'}_ATS_Friendly.pdf"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        # Log to audit history
        candidate.audit_logs.append({
            "action": "Exported ATS Friendly PDF",
            "timestamp": timezone.now().isoformat(),
            "user": request.user.email
        })
        candidate.save()
        
        return response


def user_can_access_candidate_resume(user, candidate):
    """
    Checks if a user is authorized to preview or download a candidate's resume.
    Recruiters, Company Admins, Super Admins, and the candidate themselves are authorized.
    """
    if not user or not user.is_authenticated:
        return False
    if getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False):
        return True
    role = getattr(user, 'role', None)
    if role in [User.Role.SUPER_ADMIN, User.Role.RECRUITER, User.Role.COMPANY_ADMIN]:
        return True
    if role == User.Role.CANDIDATE and candidate.user_id == user.id:
        return True
    return False


@method_decorator(xframe_options_sameorigin, name='dispatch')
class CandidateResumePreviewView(LoginRequiredMixin, View):
    """
    Renders inline candidate resume in browser for PDF, JPG, PNG, DOC, DOCX, RTF, TXT previews.
    Only displays the original uploaded file stored in CandidateProfile.resume.
    Enforces role/candidate authorization.
    """
    @method_decorator(noindex_response)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk, *args, **kwargs):
        candidate = get_object_or_404(CandidateProfile, pk=pk)
        
        if not user_can_access_candidate_resume(request.user, candidate):
            return HttpResponseForbidden("You do not have permission to view this candidate's resume.")

        candidate.preview_status = 'VIEWED'
        try:
            candidate.save(update_fields=['preview_status'])
        except Exception:
            pass
        
        from utils.preview import generate_resume_preview_response
        return generate_resume_preview_response(candidate)


class CandidateResumeDownloadView(LoginRequiredMixin, View):
    """
    Forces download of the original candidate resume file stored in CandidateProfile.resume, preserving filename.
    Generates a temporary S3 presigned GET URL (15 minutes expiry) with correct Content-Type and Content-Disposition.
    Enforces role/candidate authorization.
    """
    @method_decorator(noindex_response)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk, *args, **kwargs):
        import os
        import mimetypes
        try:
            candidate = get_object_or_404(CandidateProfile, pk=pk)
            
            if not user_can_access_candidate_resume(request.user, candidate):
                return HttpResponseForbidden("You do not have permission to download this candidate's resume.")

            if not candidate.resume or not candidate.resume.name:
                return HttpResponse("No resume file found for this candidate.", status=404)
                
            resume_file = candidate.resume
            filename = candidate.original_filename or os.path.basename(resume_file.name)
            
            from utils.s3 import get_presigned_url, get_content_type
            content_type = get_content_type(filename)
            
            # Local storage support
            if getattr(settings, 'USE_LOCAL_STORAGE', '0') == '1':
                if hasattr(resume_file.storage, 'path') and resume_file.storage.exists(resume_file.name):
                    f = resume_file.open('rb')
                    return FileResponse(f, as_attachment=True, filename=filename, content_type=content_type)

            presigned_url = get_presigned_url(
                resume_file,
                expires_in=900,
                as_attachment=True,
                filename=filename,
                content_type=content_type
            )
            if presigned_url and presigned_url.startswith('http'):
                return redirect(presigned_url)

            if hasattr(resume_file.storage, 'path') and resume_file.storage.exists(resume_file.name):
                f = resume_file.open('rb')
                return FileResponse(f, as_attachment=True, filename=filename, content_type=content_type)

        except Exception as e:
            logger.error(f"Error downloading candidate resume {pk}: {e}", exc_info=True)
            
        return HttpResponse("Resume file is not available.", status=404)


@method_decorator(xframe_options_sameorigin, name='dispatch')
class PublicCandidateResumePreviewView(View):
    """
    Renders inline candidate resume publicly in browser.
    Only displays the original uploaded file stored in CandidateProfile.resume.
    """
    @method_decorator(noindex_response)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk, *args, **kwargs):
        try:
            candidate = CandidateProfile.objects.filter(pk=pk).first()
            if not candidate or not candidate.resume:
                return render(request, '404.html', {'message': 'Candidate profile no longer available.'}, status=404)
            
            candidate.preview_status = 'VIEWED'
            try:
                candidate.save(update_fields=['preview_status'])
            except Exception:
                pass
            
            from utils.preview import generate_resume_preview_response
            return generate_resume_preview_response(candidate)
        except Exception as e:
            logger.error(f"Error in public candidate resume preview {pk}: {e}")
            return render(request, '404.html', {'message': 'Resume preview no longer available.'}, status=404)


class PublicCandidateResumeDownloadView(View):
    """
    Forces public download of candidate resume file stored in CandidateProfile.resume,
    supporting both local media storage and AWS S3 media storage gracefully without error.
    """
    @method_decorator(noindex_response)
    def dispatch(self, *args, **kwargs):
        return super().dispatch(*args, **kwargs)

    def get(self, request, pk, *args, **kwargs):
        import os
        try:
            candidate = CandidateProfile.objects.filter(pk=pk).first()
            if not candidate or not candidate.resume or not candidate.resume.name:
                return render(request, '404.html', {'message': 'Resume file no longer available.'}, status=404)
            
            resume_file = candidate.resume
            filename = candidate.original_filename or os.path.basename(resume_file.name)
            
            from utils.s3 import get_presigned_url, get_content_type
            content_type = get_content_type(filename)
            
            # Local storage support
            if getattr(settings, 'USE_LOCAL_STORAGE', '0') == '1':
                if hasattr(resume_file.storage, 'path') and resume_file.storage.exists(resume_file.name):
                    f = resume_file.open('rb')
                    return FileResponse(f, as_attachment=True, filename=filename, content_type=content_type)

            presigned_url = get_presigned_url(
                resume_file,
                expires_in=900,
                as_attachment=True,
                filename=filename,
                content_type=content_type
            )
            if presigned_url and presigned_url.startswith('http'):
                return redirect(presigned_url)

            if hasattr(resume_file.storage, 'path') and resume_file.storage.exists(resume_file.name):
                f = resume_file.open('rb')
                return FileResponse(f, as_attachment=True, filename=filename, content_type=content_type)

        except Exception as e:
            logger.error(f"Error downloading candidate resume {pk}: {e}")
            
        return render(request, '404.html', {'message': 'Resume file is no longer available in cloud storage.'}, status=404)


@method_decorator(xframe_options_sameorigin, name='dispatch')
class PublicJobJDPreviewView(View):
    """
    Renders/serves inline Job Description file publicly for preview in iframes or browser.
    Generates a secure AWS S3 presigned URL with inline disposition (no AccessDenied) or serves locally.
    """
    def get(self, request, pk, *args, **kwargs):
        import os
        import mimetypes
        try:
            job = get_object_or_404(Job, pk=pk)
            if not job.jd_file or not job.jd_file.name:
                return render(request, '404.html', {'message': 'Job description document is not available.'}, status=404)
            
            jd_file = job.jd_file
            filename = os.path.basename(jd_file.name)
            content_type, _ = mimetypes.guess_type(filename)
            if not content_type:
                content_type = 'application/pdf' if filename.lower().endswith('.pdf') else 'application/octet-stream'

            from utils.s3 import get_presigned_url
            presigned_url = get_presigned_url(jd_file, expires_in=7200, as_attachment=False, filename=filename, content_type=content_type)
            if presigned_url and presigned_url.startswith('http'):
                return redirect(presigned_url)

            # Local storage or streaming fallback
            if jd_file.storage.exists(jd_file.name):
                f = jd_file.open('rb')
                response = FileResponse(f, content_type=content_type)
                response['Content-Disposition'] = f'inline; filename="{filename}"'
                return response

        except Exception as e:
            logger.error(f"Error serving JD preview for job {pk}: {e}")
            
        return render(request, '404.html', {'message': 'Job description preview is not available.'}, status=404)


class PublicJobJDDownloadView(View):
    """
    Forces public download of Job Description document stored in Job.jd_file,
    generating a secure temporary presigned S3 URL or direct stream without AccessDenied.
    """
    def get(self, request, pk, *args, **kwargs):
        import os
        import mimetypes
        try:
            job = get_object_or_404(Job, pk=pk)
            if not job.jd_file or not job.jd_file.name:
                return render(request, '404.html', {'message': 'Job description document is not available.'}, status=404)

            jd_file = job.jd_file
            filename = os.path.basename(jd_file.name)
            content_type, _ = mimetypes.guess_type(filename)
            if not content_type:
                content_type = 'application/octet-stream'

            from utils.s3 import get_presigned_url
            presigned_url = get_presigned_url(jd_file, expires_in=7200, as_attachment=True, filename=filename, content_type=content_type)
            if presigned_url and presigned_url.startswith('http'):
                return redirect(presigned_url)

            # Local storage or streaming fallback
            if jd_file.storage.exists(jd_file.name):
                f = jd_file.open('rb')
                return FileResponse(f, as_attachment=True, filename=filename, content_type=content_type)

        except Exception as e:
            logger.error(f"Error downloading JD file for job {pk}: {e}")

        return render(request, '404.html', {'message': 'Job description file is not available.'}, status=404)


# --- NEW CANDIDATE PORTAL VIEWS ---
from apps.core.permissions import CandidateRequiredMixin

class CandidateProfileView(CandidateRequiredMixin, TemplateView):
    template_name = 'candidate_profile.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['edit_mode'] = self.request.GET.get('edit') == 'true'
        return context

    def post(self, request, *args, **kwargs):
        user = request.user
        profile = getattr(user, 'candidate_profile', None)
        
        if profile:
            # Update user details
            full_name = request.POST.get('full_name', '').strip()
            if full_name:
                parts = full_name.split(' ', 1)
                user.first_name = parts[0]
                user.last_name = parts[1] if len(parts) > 1 else ''
            
            # Email is kept read-only by default, but if allowed:
            # email = request.POST.get('email', '').strip()
            # if email: user.email = email
            
            phone = request.POST.get('phone_number', '').strip()
            if phone:
                user.phone_number = phone
                
            user.save()
            
            # Update profile details
            profile.full_name = full_name
            profile.current_designation = request.POST.get('current_designation', '').strip()
            profile.location = request.POST.get('location', '').strip()
            profile.summary = request.POST.get('summary', '').strip()
            profile.save()
            
        return redirect('frontend:candidate_profile')


class CandidateResumeUploadView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        if 'resume' not in request.FILES:
            return JsonResponse({'success': False, 'message': 'No file uploaded.'}, status=400)
        
        uploaded_file = request.FILES['resume']
        try:
            profile = request.user.candidate_profile
            from services.resume_storage_service import save_candidate_resume_atomic, ResumeUploadError
            save_candidate_resume_atomic(profile, uploaded_file, uploaded_file.name, is_replacement=True, user=request.user)

            # Recalculate recommendations so the dashboard reflects the new resume intent.
            from services.candidate_matching_service import CandidateMatchingService
            CandidateMatchingService.invalidate_recommendations(profile)

            return JsonResponse({
                'success': True, 
                'message': 'Resume uploaded successfully!',
                'filename': profile.original_filename or uploaded_file.name
            })
        except ResumeUploadError as e:
            return JsonResponse({'success': False, 'message': str(e)}, status=400)
        except Exception as e:
            return JsonResponse({'success': False, 'message': f'Resume upload failed: {str(e)}'}, status=400)

class CandidateResumeDeleteView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            profile = request.user.candidate_profile
            if profile.resume:
                try:
                    profile.resume.delete(save=False)
                except Exception:
                    pass
                profile.resume = None
                profile.original_filename = None
                profile.save()
            return JsonResponse({'success': True, 'message': 'Resume deleted successfully.'})
        except Exception as e:
            return JsonResponse({'success': False, 'message': str(e)}, status=400)

class CandidateProfilePhotoUploadView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        if 'profile_photo' not in request.FILES:
            return JsonResponse({'success': False, 'message': 'No photo uploaded.'}, status=400)

        photo_file = request.FILES['profile_photo']

        try:
            profile = request.user.candidate_profile
        except CandidateProfile.DoesNotExist:
            return JsonResponse({'success': False, 'message': 'Candidate profile not found.'}, status=400)

        import os
        import uuid
        import io
        from django.core.files.base import ContentFile
        from django.core.files.storage import default_storage

        ALLOWED_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
        ext = os.path.splitext(photo_file.name or '')[1].lower()
        if ext not in ALLOWED_EXTS:
            return JsonResponse({'success': False, 'message': 'Only JPG, PNG or WEBP images are allowed.'}, status=400)

        content_type = (photo_file.content_type or '').lower()
        if content_type and not content_type.startswith('image/'):
            return JsonResponse({'success': False, 'message': 'Uploaded file is not a valid image.'}, status=400)

        if photo_file.size > 5 * 1024 * 1024:
            return JsonResponse({'success': False, 'message': 'Image must be smaller than 5 MB.'}, status=400)

        try:
            photo_file.seek(0)
            file_bytes = photo_file.read()
        except Exception:
            return JsonResponse({'success': False, 'message': 'Could not read uploaded photo.'}, status=400)

        if not file_bytes:
            return JsonResponse({'success': False, 'message': 'Uploaded photo is empty.'}, status=400)

        try:
            from PIL import Image
            img = Image.open(io.BytesIO(file_bytes))
            img.verify()
        except Exception:
            return JsonResponse({'success': False, 'message': 'Uploaded file is not a valid image.'}, status=400)

        old_photo = profile.profile_photo.name if (profile.profile_photo and profile.profile_photo.name) else None
        filename = f"{uuid.uuid4().hex}{ext}"

        try:
            profile.profile_photo.save(filename, ContentFile(file_bytes), save=True)
        except Exception as e:
            logger.error(f"Error saving candidate profile photo: {e}")
            return JsonResponse({'success': False, 'message': 'Failed to save photo. Please try again.'}, status=400)

        if old_photo and old_photo != profile.profile_photo.name:
            try:
                default_storage.delete(old_photo)
            except Exception:
                pass

        return JsonResponse({
            'success': True,
            'message': 'Profile photo updated successfully!',
            'photo_url': profile.profile_photo_url,
        })


class CandidateProfilePhotoDeleteView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            profile = request.user.candidate_profile
            if profile.profile_photo:
                try:
                    profile.profile_photo.delete(save=False)
                except Exception:
                    pass
                profile.profile_photo = None
                profile.save(update_fields=['profile_photo'])
            return JsonResponse({'success': True, 'message': 'Profile photo removed.'})
        except Exception as e:
            return JsonResponse({'success': False, 'message': str(e)}, status=400)


class CandidateOnboardingUpdateView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        try:
            user = request.user
            profile, _ = CandidateProfile.objects.get_or_create(user=user)
            
            if request.content_type == 'application/json':
                import json
                try:
                    data = json.loads(request.body)
                except Exception:
                    data = {}
            else:
                data = request.POST

            first_name = data.get('first_name', '').strip()
            last_name = data.get('last_name', '').strip()
            if first_name: user.first_name = first_name
            if last_name: user.last_name = last_name

            phone = data.get('phone_number', '').strip()
            if phone: user.phone_number = phone
            user.save()

            full_name = f"{user.first_name} {user.last_name}".strip()
            if full_name: profile.full_name = full_name

            if data.get('location'): profile.location = data.get('location').strip()
            if data.get('date_of_birth'): profile.date_of_birth = data.get('date_of_birth').strip()
            if data.get('current_company'): profile.current_company = data.get('current_company').strip()
            if data.get('current_designation'): profile.current_designation = data.get('current_designation').strip()
            if data.get('preferred_job_role'): profile.preferred_job_role = data.get('preferred_job_role').strip()
            if data.get('preferred_location'): profile.preferred_location = data.get('preferred_location').strip()

            if data.get('total_experience') is not None and str(data.get('total_experience')).strip() != '':
                try: profile.total_experience = float(data.get('total_experience'))
                except (ValueError, TypeError): pass

            if data.get('expected_salary') is not None and str(data.get('expected_salary')).strip() != '':
                try: profile.expected_salary = float(data.get('expected_salary'))
                except (ValueError, TypeError): pass

            if data.get('current_salary') is not None and str(data.get('current_salary')).strip() != '':
                try: profile.current_salary = float(data.get('current_salary'))
                except (ValueError, TypeError): pass

            if data.get('notice_period') is not None and str(data.get('notice_period')).strip() != '':
                try: profile.notice_period = int(data.get('notice_period'))
                except (ValueError, TypeError): pass

            if data.get('summary') is not None:
                profile.summary = data.get('summary').strip()

            profile.save()

            # Recalculate recommendations after profile/preferences change.
            from services.candidate_matching_service import CandidateMatchingService
            CandidateMatchingService.invalidate_recommendations(profile)

            # Update Skills
            skills_data = data.get('skills', [])
            if isinstance(skills_data, str):
                skills_data = [s.strip() for s in skills_data.split(',') if s.strip()]
            if isinstance(skills_data, list) and len(skills_data) > 0:
                profile.skills.all().delete()
                for sk_name in skills_data:
                    sk_clean = str(sk_name).strip()
                    if sk_clean:
                        CandidateSkill.objects.create(profile=profile, skill_name=sk_clean)

            # Update Education
            institution = data.get('education_institution', '').strip()
            degree = data.get('education_degree', '').strip()
            if institution or degree:
                edu = profile.educations.first()
                if not edu:
                    Education.objects.create(
                        profile=profile,
                        institution=institution or "University",
                        degree=degree or "Bachelor's Degree",
                        field_of_study=data.get('education_field', '').strip()
                    )
                else:
                    if institution: edu.institution = institution
                    if degree: edu.degree = degree
                    if data.get('education_field'): edu.field_of_study = data.get('education_field').strip()
                    edu.save()

            # Update Experience
            exp_company = data.get('experience_company', '').strip()
            exp_designation = data.get('experience_designation', '').strip()
            if exp_company or exp_designation:
                exp = profile.experiences.first()
                if not exp:
                    Experience.objects.create(
                        profile=profile,
                        company_name=exp_company or "Company",
                        designation=exp_designation or "Role"
                    )
                else:
                    if exp_company: exp.company_name = exp_company
                    if exp_designation: exp.designation = exp_designation
                    exp.save()

            completion_pct = profile.profile_completion_percentage

            return JsonResponse({
                'success': True,
                'message': 'Profile details updated successfully!',
                'completion_percentage': completion_pct,
                'has_resume': profile.has_resume,
                'resume_name': profile.original_filename or (profile.resume.name if profile.resume else '')
            })

        except Exception as err:
            logger.error(f"Error updating candidate onboarding profile: {err}")
            return JsonResponse({'success': False, 'message': str(err)}, status=400)


class CandidateCareerResourcesView(CandidateRequiredMixin, TemplateView):
    template_name = 'career_resources.html'

class CandidateSavedJobsView(CandidateRequiredMixin, TemplateView):
    template_name = 'candidate_saved_jobs.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        candidate_profile = getattr(user, 'candidate_profile', None)
        if candidate_profile:
            saved_items = list(candidate_profile.saved_jobs.select_related('job', 'job__company').all())
            from services.candidate_matching_service import CandidateMatchingService
            for item in saved_items:
                analysis = CandidateMatchingService.calculate_job_ats_score(candidate_profile, item.job)
                item.match_score = analysis['total_score']
            context['saved_jobs'] = saved_items
            context['applied_job_ids'] = list(candidate_profile.job_applications.values_list('job_id', flat=True))
        else:
            context['saved_jobs'] = []
            context['applied_job_ids'] = []
        return context

class CandidateRecommendedJobsView(CandidateRequiredMixin, TemplateView):
    template_name = 'candidate_recommended_jobs.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        candidate_profile = getattr(user, 'candidate_profile', None)
        if candidate_profile:
            from services.candidate_matching_service import CandidateMatchingService
            recommended = CandidateMatchingService.get_recommended_jobs(candidate_profile, limit=10)
            context['recommended_jobs'] = recommended
            
            # Aggregate all unique missing skills across these recommended jobs
            missing_skills_list = []
            seen_skills = set()
            for rec in recommended:
                for skill in rec['missing_skills']:
                    skill_lower = skill.lower()
                    if skill_lower not in seen_skills:
                        seen_skills.add(skill_lower)
                        missing_skills_list.append({
                            'name': skill,
                            'job_title': rec['job'].title,
                            'company_name': rec['job'].company.name,
                            'job_id': rec['job'].id
                        })
            context['missing_skills'] = missing_skills_list[:5] # top 5 missing skills
            
            # Retrieve applied/saved job ids to toggle buttons
            context['applied_job_ids'] = list(candidate_profile.job_applications.values_list('job_id', flat=True))
            context['saved_job_ids'] = list(candidate_profile.saved_jobs.values_list('job_id', flat=True))
        else:
            context['recommended_jobs'] = []
            context['missing_skills'] = []
            context['applied_job_ids'] = []
            context['saved_job_ids'] = []
        return context

class CandidateApplicationsView(CandidateRequiredMixin, TemplateView):
    template_name = 'candidate_applications.html'
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        profile = getattr(self.request.user, 'candidate_profile', None)
        if profile:
            context['applications'] = profile.job_applications.select_related('job', 'job__company').order_by('-created_at')
        else:
            context['applications'] = []
        return context

class JobApplyView(CandidateRequiredMixin, View):
    def get(self, request, job_id, *args, **kwargs):
        from apps.jobs.models import Job
        from apps.applications.models import Application
        from django.contrib import messages
        
        job = get_object_or_404(Job, id=job_id)
        if Application.objects.filter(job=job, candidate=request.user.candidate_profile).exists():
            messages.warning(request, "You have already applied for this job.")
            return redirect('frontend:candidate_applications')
            
        context = {
            'job': job,
            'profile': request.user.candidate_profile
        }
        return render(request, 'candidate_apply.html', context)
        
    def post(self, request, job_id, *args, **kwargs):
        from apps.jobs.models import Job
        from services.application_service import ApplicationService
        from django.contrib import messages
        
        job = get_object_or_404(Job, id=job_id)
        profile = request.user.candidate_profile
        
        try:
            cover_letter = request.POST.get('cover_letter', '')
            current_company = request.POST.get('current_company', '')
            current_designation = request.POST.get('current_designation', '')
            total_experience = request.POST.get('total_experience') or None
            relevant_experience = request.POST.get('relevant_experience') or None
            current_ctc = request.POST.get('current_ctc') or None
            expected_ctc = request.POST.get('expected_ctc') or None
            notice_period = request.POST.get('notice_period') or None
            is_immediate_joiner = request.POST.get('is_immediate_joiner') == 'on'
            preferred_location = request.POST.get('preferred_location', '')
            preferred_work_mode = request.POST.get('preferred_work_mode', '')
            available_joining_date = request.POST.get('available_joining_date') or None
            
            screening_answers = []
            if job.screening_questions:
                for i, q in enumerate(job.screening_questions):
                    q_id = f"question_{i}"
                    ans = request.POST.get(q_id, '')
                    q_text = q.get('question', '') if isinstance(q, dict) else str(q)
                    screening_answers.append({
                        'question': q_text,
                        'answer': ans
                    })
                
            ApplicationService.apply_for_job(
                job_id=str(job.id),
                candidate_id=str(profile.id),
                cover_letter=cover_letter,
                current_company=current_company,
                current_designation=current_designation,
                total_experience=total_experience,
                relevant_experience=relevant_experience,
                current_ctc=current_ctc,
                expected_ctc=expected_ctc,
                notice_period=notice_period,
                is_immediate_joiner=is_immediate_joiner,
                preferred_location=preferred_location,
                preferred_work_mode=preferred_work_mode,
                available_joining_date=available_joining_date,
                screening_answers=screening_answers
            )
            messages.success(request, f"Successfully applied for {job.title} at {job.display_company}")
            return redirect('frontend:candidate_applications')
        except Exception as e:
            messages.error(request, str(e))
            return redirect('frontend:job_apply', job_id=job.id)


class ToggleSaveJobView(CandidateRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        import json
        try:
            data = json.loads(request.body)
            job_id = data.get('job_id')
        except Exception:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
            
        if not job_id:
            return JsonResponse({'error': 'Missing job_id'}, status=400)
            
        candidate_profile = getattr(request.user, 'candidate_profile', None)
        if not candidate_profile:
            return JsonResponse({'error': 'Candidate profile not found'}, status=400)
            
        from apps.candidates.models import SavedJob
        saved_job = SavedJob.objects.filter(candidate=candidate_profile, job_id=job_id)
        
        if saved_job.exists():
            saved_job.delete()
            return JsonResponse({'status': 'removed'})
        else:
            from apps.jobs.models import Job
            job = get_object_or_404(Job, id=job_id)
            SavedJob.objects.create(candidate=candidate_profile, job=job)
            return JsonResponse({'status': 'saved'})


# --- CUSTOM PRODUCTION ERROR HANDLERS ---

def custom_bad_request_view(request, exception=None):
    logger.error(f"400 Bad Request at {request.path}: {exception}")
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
        return JsonResponse({'error': 'Bad Request', 'message': str(exception) if exception else 'Invalid request parameters.'}, status=400)
    return render(request, '400.html', {'message': str(exception) if exception else 'Invalid request.'}, status=400)

def custom_permission_denied_view(request, exception=None):
    logger.warning(f"403 Permission Denied at {request.path}: {exception}")
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
        return JsonResponse({'error': 'Permission Denied', 'message': 'You do not have permission to perform this action.'}, status=403)
    return render(request, '403.html', {'message': 'You do not have permission to access this resource.'}, status=403)

def custom_page_not_found_view(request, exception=None):
    logger.info(f"404 Not Found at {request.path}")
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
        return JsonResponse({'error': 'Not Found', 'message': 'The requested resource was not found.'}, status=404)
    return render(request, '404.html', {'message': 'The page you requested could not be found.'}, status=404)

def custom_server_error_view(request):
    import traceback
    logger.error(f"500 Internal Server Error at {request.path}\n{traceback.format_exc()}")
    if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.path.startswith('/api/'):
        return JsonResponse({'error': 'Server Error', 'message': 'An internal error occurred. Our team has been notified.'}, status=500)
    return render(request, '500.html', {'message': 'An unexpected error occurred. Please try again later.'}, status=500)

