"""
Django Management Command: python manage.py import_calling_sheet <path> [--dry-run]

Safely imports a recruitment "Calling Sheet" (CSV or XLSX) into TalentVault
without creating duplicate Candidate/Client/Job/Application records.

Supported columns (case-insensitive, trimmed):

    Date, Client Name, Role, Sourcing TA Name, Portal, Location, Candidate Name,
    Contact Number, Current CTC, Expected CTC, Experience, Notice Period,
    Resume, Screening TA Name, Screening TA Remark, Remark, Interview Status,
    Final Status, Joining Date, Joining Status

Deduplication / mapping rules
    - CandidateProfile is matched by the last 10 digits of ``Contact Number``;
      on a match, only blank fields are filled in. ``Notice Period`` is
      normalised (``Immediate`` -> 0, ``15 Days`` -> 15, ...).
    - Client is matched by ``Client Name``; Job by ``(client, role)``.
    - Sourcing / Screening TA are matched to an existing User by email, first
      name or full name (case-insensitive) and left ``None`` when unmatched.
    - Application is matched by ``(candidate, job)`` and its 9-stage
      ``recruitment_stage`` / ``sub_status`` is derived from the status columns.

Use ``--dry-run`` to run inside a transaction that is rolled back at the end.
"""
import csv
import logging
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.accounts.models import User
from apps.applications.models import (
    Application,
    ApplicationStatusHistory,
    LEGACY_STAGE_TO_RECRUITMENT_MAP,
)
from apps.candidates.models import CandidateProfile
from apps.candidates.utils import make_internal_login_email, parse_date_robust
from apps.clients.models import Client
from apps.jobs.models import Job


logger = logging.getLogger(__name__)


CANONICAL_FIELDS = [
    "date",
    "client_name",
    "role",
    "sourcing_ta_name",
    "portal",
    "location",
    "candidate_name",
    "contact_number",
    "current_ctc",
    "expected_ctc",
    "experience",
    "notice_period",
    "resume",
    "screening_ta_name",
    "screening_ta_remark",
    "remark",
    "interview_status",
    "final_status",
    "joining_date",
    "joining_status",
]

# Reverse map so the legacy ``stage`` field stays consistent with the new
# standardised (recruitment_stage, sub_status) journey.
REVERSE_LEGACY_STAGE = {}
for _legacy, _pair in LEGACY_STAGE_TO_RECRUITMENT_MAP.items():
    REVERSE_LEGACY_STAGE.setdefault(tuple(_pair), _legacy)

MAX_SALARY = Decimal("9999999999.99")


def normalize_header(value):
    """Case-insensitive, whitespace-tolerant header canonicalisation."""
    if value is None:
        return ""
    header = str(value).strip().lower()
    header = re.sub(r"[^a-z0-9]+", "_", header).strip("_")
    return header


def cell_to_text(value):
    """Convert an openpyxl/CSV cell value to a clean str (or date object)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        # Preserve integer-looking numbers (e.g. phone numbers / years) without
        # the trailing ``.0`` Excel produces.
        if value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, (datetime, date)):
        return value
    return str(value)


def normalize_phone(value):
    """Return the digits of a phone number."""
    if value is None:
        return ""
    digits = re.sub(r"\D", "", str(value))
    return digits


PHONE_SPLIT_RE = re.compile(r"[/\n,|;]+")


def _is_indian_mobile(digits):
    """True for a 10-digit Indian mobile number (leading 6-9)."""
    return bool(digits) and len(digits) == 10 and digits[0] in "6789"


def _extract_primary_number(digits):
    """Return the primary 10-digit mobile number from a digits-only string.

    Handles a leading Indian country code (``91``) or trunk prefix (``0``) and
    falls back to the trailing 10 digits when the value is longer. Returns
    ``None`` when no plausible mobile number is present.
    """
    if not digits:
        return None
    if len(digits) > 10 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) > 10 and digits.startswith("0"):
        digits = digits[1:]
    if _is_indian_mobile(digits):
        return digits
    if len(digits) > 10:
        last10 = digits[-10:]
        if _is_indian_mobile(last10):
            return last10
    return None


def sanitize_phone(value):
    """Return a safe, digits-only phone value for storage.

    When a cell contains multiple numbers separated by ``/``, ``\\n``, ``,``,
    ``|`` or ``;``, the first valid 10-digit Indian/mobile number is used as the
    primary phone. Otherwise the value is normalised as a single number:
    non-digits are stripped, the result is truncated to ``User.phone_number``'s
    ``max_length`` (15), and empty / implausibly short / non-numeric values
    (e.g. ``'not rel exp'``) return ``None`` with a warning instead of crashing.
    """
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if not raw:
        return None

    # Multi-number cell: prefer the first valid 10-digit mobile number.
    for part in PHONE_SPLIT_RE.split(raw):
        if not part.strip():
            continue
        primary = _extract_primary_number(re.sub(r"\D", "", part))
        if primary:
            return primary

    digits = re.sub(r"\D", "", raw)
    if not digits:
        logger.warning("Contact number %r had no digits; phone left empty.", raw)
        return None

    primary = _extract_primary_number(digits)
    if primary:
        return primary

    if len(digits) > 15:
        logger.warning("Contact number %r exceeded 15 digits; truncating to last 15.", raw)
        digits = digits[-15:]
    if len(digits) < 7:
        logger.warning("Contact number %r too short to be a valid phone; phone left empty.", raw)
        return None
    return digits


def phone_match_key(value):
    digits = normalize_phone(value)
    if not digits:
        return ""
    return digits[-10:] if len(digits) >= 10 else digits


def parse_ctc(value):
    """Parse a CTC value into a Decimal rupee amount (LPA <= 500 is scaled)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    cleaned = re.sub(r"[^\d.]", "", str(value))
    if not cleaned:
        return None
    try:
        amount = float(cleaned)
    except ValueError:
        return None
    if amount <= 0:
        return None
    if amount <= 500:
        amount = amount * 100000
    amount = min(amount, float(MAX_SALARY))
    return Decimal(str(round(amount, 2)))


def parse_experience(value):
    """Parse an experience value into years (Decimal, 1 decimal place)."""
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    if not text:
        return None

    years = None
    months = 0.0
    ym = re.search(r"(\d+(?:\.\d+)?)\s*(?:yr|yrs|year|years)", text)
    if ym:
        years = float(ym.group(1))
    mm = re.search(r"(\d+)\s*(?:month|months|mth|mths)", text)
    if mm:
        months = float(mm.group(1))

    if years is None and months == 0.0:
        fm = re.search(r"(\d+(?:\.\d+)?)", text)
        if fm:
            years = float(fm.group(1))

    total = (years or 0.0) + (months / 12.0)
    if total <= 0:
        return None
    return Decimal(str(round(min(total, 999.9), 1)))


def parse_notice_period(value):
    """Normalise notice period text into days (``Immediate`` -> 0)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 0 if value else None
    text = str(value).strip().lower()
    if not text:
        return None
    if "immediate" in text or "immediately" in text or "serving" in text:
        return 0
    m = re.search(r"(\d+)", text)
    if m:
        return int(m.group(1))
    return None


def parse_date_value(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return parse_date_robust(value)
    return None


def is_blank(value):
    if value is None:
        return True
    if isinstance(value, str):
        v = value.strip().lower()
        return v in (
            "", "not specified", "unknown", "not available", "n/a", "na",
            "imported candidate",
        )
    if isinstance(value, (int, float, Decimal)):
        return value == 0
    return False


def match_user(value):
    """Match a TA name/email to an existing User (case-insensitive)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        if "@" in value:
            user = User.objects.filter(email__iexact=value).first()
            if user:
                return user

        parts = value.split()
        query = Q(first_name__iexact=value)
        if len(parts) >= 2:
            query |= Q(first_name__iexact=parts[0], last_name__iexact=" ".join(parts[1:]))
            query |= Q(first_name__iexact=parts[-1], last_name__iexact=" ".join(parts[:-1]))

        target = value.lower()
        users = list(User.objects.filter(query)[:50])
        for user in users:
            if (user.get_full_name() or "").strip().lower() == target:
                return user
        return users[0] if users else None
    except Exception:
        return None


def _contains(text, *keywords):
    if not text:
        return False
    t = str(text).lower()
    return any(k in t for k in keywords)


def classify_joining_status(value):
    if not value:
        return None
    t = str(value).lower()
    if _contains(t, "not joined", "yet to join", "did not join", "not onboard"):
        return None
    if _contains(t, "joined", "onboard"):
        return ("JOINING_STATUS", "JOINED")
    if _contains(t, "no show"):
        return ("JOINING_STATUS", "NO_SHOW")
    if _contains(t, "backed out", "backout", "drop"):
        return ("JOINING_STATUS", "BACKED_OUT")
    if _contains(t, "defer"):
        return ("JOINING_STATUS", "JOINING_DEFERRED")
    return None


def classify_final_status(value):
    if not value:
        return None
    t = str(value).lower()
    if _contains(t, "selected", "select") and not _contains(t, "reject", "not "):
        return ("FINAL_DECISION", "FINAL_SELECTED")
    if _contains(t, "rejected", "reject"):
        return ("FINAL_DECISION", "FINAL_REJECTED")
    if _contains(t, "on hold", "hold"):
        return ("FINAL_DECISION", "FINAL_ON_HOLD")
    if _contains(t, "offer accepted", "accepted"):
        return ("OFFER_JOINING", "OFFER_ACCEPTED")
    if _contains(t, "offer declined", "declined"):
        return ("OFFER_JOINING", "OFFER_DECLINED")
    if _contains(t, "offer pending"):
        return ("OFFER_JOINING", "OFFER_PENDING")
    if _contains(t, "offer released", "offer made", "offered"):
        return ("OFFER_JOINING", "OFFER_RELEASED")
    return None


def classify_interview_status(value):
    if not value:
        return None
    t = str(value).lower()
    if _contains(t, "no show"):
        return ("INTERVIEW_PROCESS", "CANDIDATE_NO_SHOW")
    if _contains(t, "cancelled", "canceled"):
        return ("INTERVIEW_PROCESS", "INTERVIEW_CANCELLED")
    if _contains(t, "selected", "select") and not _contains(t, "reject"):
        return ("INTERVIEW_PROCESS", "INTERVIEW_SELECTED")
    if _contains(t, "rejected", "reject"):
        return ("INTERVIEW_PROCESS", "INTERVIEW_REJECTED")
    if _contains(t, "scheduled", "schedule"):
        return ("INTERVIEW_PROCESS", "INTERVIEW_SCHEDULED")
    if _contains(t, "completed", "interviewed", "done", "in process"):
        return ("INTERVIEW_PROCESS", "INTERVIEW_COMPLETED")
    return None


def classify_screening_remark(value):
    if not value:
        return None
    t = str(value).lower()
    if _contains(t, "not interested"):
        return ("SOURCED", "NOT_INTERESTED")
    if _contains(t, "not suitable", "unsuitable"):
        return ("INTERNAL_SCREENING", "NOT_SUITABLE")
    if _contains(t, "rejected", "reject"):
        return ("INTERNAL_SCREENING", "NOT_SUITABLE")
    if _contains(t, "on hold", "hold"):
        return ("INTERNAL_SCREENING", "INTERNAL_ON_HOLD")
    if _contains(t, "suitable", "selected", "select", "shortlist"):
        return ("INTERNAL_SCREENING", "SUITABLE")
    return None


def classify_application_status(row):
    """Derive the (recruitment_stage, sub_status) from the status columns."""
    result = (
        classify_joining_status(row.get("joining_status"))
        or classify_final_status(row.get("final_status"))
        or classify_interview_status(row.get("interview_status"))
        or classify_screening_remark(row.get("screening_ta_remark"))
    )
    if result is None:
        return ("SOURCED", "NEW")
    return result


EMPTY_STATS = {
    "total_rows": 0,
    "skipped_rows": 0,
    "error_rows": 0,
    "rows_without_role": 0,
    "candidates_created": 0,
    "candidates_matched": 0,
    "clients_created": 0,
    "clients_matched": 0,
    "jobs_created": 0,
    "jobs_matched": 0,
    "applications_created": 0,
    "applications_updated": 0,
    "applications_unchanged": 0,
}


def run_import(path, dry_run=False):
    """Run the calling-sheet import from a file path.

    Reusable by the management command and the web upload endpoint. Returns
    ``(stats, errors)`` where ``stats`` is the summary dict and ``errors`` is a
    list of per-row error strings suitable for display in a UI.
    """
    cmd = Command()
    if not os.path.exists(path):
        raise CommandError(f"File not found: {path}")

    records = cmd._load_records(path)
    stats = dict(EMPTY_STATS)
    if not records:
        return stats, []

    stats["total_rows"] = len(records)
    phone_index = cmd._build_phone_index()
    errors = []

    with transaction.atomic():
        for row in records:
            snapshot = dict(stats)
            try:
                with transaction.atomic():
                    cmd._process_row(row, stats, phone_index)
            except Exception as exc:
                stats.update(snapshot)
                stats["error_rows"] += 1
                label = (row.get("candidate_name") or row.get("contact_number") or "?").strip()
                errors.append(f"Row '{label}': {exc}")
        if dry_run:
            transaction.set_rollback(True)

    return stats, errors


class Command(BaseCommand):
    help = (
        "Import a recruitment Calling Sheet (CSV/XLSX) into TalentVault, "
        "deduplicating Candidates by phone and Clients/Jobs by name."
    )

    def add_arguments(self, parser):
        parser.add_argument("path", help="Path to a .csv, .xlsx or .xls Calling Sheet.")
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Run inside a transaction and roll back all changes at the end.",
        )

    def handle(self, *args, **options):
        path = options["path"]
        dry_run = bool(options["dry_run"])

        if not os.path.exists(path):
            raise CommandError(f"File not found: {path}")

        stats, errors = run_import(path, dry_run=dry_run)

        if stats["total_rows"] == 0:
            self.stdout.write(self.style.WARNING("No data rows found in the sheet."))
            return

        for error in errors:
            self.stderr.write(self.style.WARNING(f"Error on {error}"))

        self._print_summary(stats, dry_run)

    # ------------------------------------------------------------------ I/O
    def _load_records(self, path):
        rows = self._read_rows(path)
        if not rows:
            return []

        header_idx = None
        header_map = {}
        for idx in range(min(len(rows), 10)):
            row = rows[idx]
            candidates = {normalize_header(v) for v in row if v not in (None, "")}
            if len(candidates & set(CANONICAL_FIELDS)) >= 2:
                header_idx = idx
                break

        if header_idx is None:
            raise CommandError(
                "Could not locate a header row with recognised Calling Sheet columns."
            )

        header = rows[header_idx]
        for col_idx, cell in enumerate(header):
            field = normalize_header(cell)
            if field in CANONICAL_FIELDS:
                header_map[col_idx] = field

        records = []
        for raw_row in rows[header_idx + 1:]:
            if not any(v not in (None, "") for v in raw_row):
                continue
            record = {}
            for col_idx, value in enumerate(raw_row):
                field = header_map.get(col_idx)
                if not field:
                    continue
                record[field] = cell_to_text(value)
            if record:
                records.append(record)
        return records

    def _read_rows(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext == ".csv":
            with open(path, newline="", encoding="utf-8-sig") as fh:
                return [list(row) for row in csv.reader(fh)]
        if ext in (".xlsx", ".xlsm"):
            import openpyxl

            wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
            try:
                ws = wb.active
                return [list(row) for row in ws.iter_rows(values_only=True)]
            finally:
                wb.close()
        if ext == ".xls":
            try:
                import xlrd
            except ImportError as exc:  # pragma: no cover - optional dependency
                raise CommandError("Legacy .xls support requires the 'xlrd' package.") from exc
            book = xlrd.open_workbook(path)
            sheet = book.sheet_by_index(0)
            rows = []
            for r in range(sheet.nrows):
                row = []
                for c in range(sheet.ncols):
                    cell = sheet.cell(r, c)
                    value = cell.value
                    if cell.ctype == xlrd.XL_CELL_NUMBER and isinstance(value, float) and value.is_integer():
                        value = int(value)
                    row.append(value)
                rows.append(row)
            return rows
        raise CommandError("Unsupported file format. Use .csv, .xlsx, .xlsm or .xls.")

    # -------------------------------------------------------------- helpers
    def _fetch_phone_rows(self):
        """
        Load ``(id, phone_number)`` pairs for every user that has a phone.

        A plain in-memory ``list()`` is used instead of ``.iterator()`` so the
        query does not hold a server-side cursor open across the (potentially
        long) import. On a dropped/stale connection (``OperationalError``) we
        close old connections and retry, so a transient database hiccup does not
        abort the whole import.
        """
        from django.db import close_old_connections
        from django.db.utils import OperationalError

        qs = User.objects.filter(phone_number__isnull=False).exclude(phone_number="")
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                return list(qs.values_list("id", "phone_number"))
            except OperationalError:
                if attempt == max_attempts:
                    raise
                close_old_connections()
        return []

    def _build_phone_index(self):
        index = {}
        for user_id, phone_number in self._fetch_phone_rows():
            key = phone_match_key(phone_number)
            if key:
                index.setdefault(key, user_id)
        return index

    def _print_summary(self, stats, dry_run):
        self.stdout.write("")
        self.stdout.write(self.style.HTTP_INFO("Calling Sheet Import Summary"))
        if dry_run:
            self.stdout.write(self.style.WARNING("  (dry-run: no changes were committed)"))
        self.stdout.write(f"  Total rows processed:        {stats['total_rows']}")
        self.stdout.write(f"  Candidates created:          {stats['candidates_created']}")
        self.stdout.write(f"  Candidates matched:          {stats['candidates_matched']}")
        self.stdout.write(f"  Clients created:             {stats['clients_created']} (matched {stats['clients_matched']})")
        self.stdout.write(f"  Jobs created:                {stats['jobs_created']} (matched {stats['jobs_matched']})")
        self.stdout.write(f"  Applications created:        {stats['applications_created']}")
        self.stdout.write(f"  Applications updated:        {stats['applications_updated']}")
        self.stdout.write(f"  Applications unchanged:      {stats['applications_unchanged']}")
        self.stdout.write(f"  Rows skipped (no role):      {stats['rows_without_role']}")
        self.stdout.write(f"  Skipped rows:                {stats['skipped_rows']}")
        self.stdout.write(f"  Error rows:                  {stats['error_rows']}")
        self.stdout.write("")

    # ----------------------------------------------------------------- core
    def _process_row(self, row, stats, phone_index):
        candidate_name = (row.get("candidate_name") or "").strip()
        contact_number = (row.get("contact_number") or "").strip()

        if not candidate_name and not contact_number:
            stats["skipped_rows"] += 1
            return

        client_name = (row.get("client_name") or "").strip()
        role = (row.get("role") or "").strip()

        client = None
        if client_name:
            client = Client.objects.filter(company_name__iexact=client_name).first()
            if client:
                stats["clients_matched"] += 1
            else:
                client = Client.objects.create(
                    company_name=client_name,
                    spoc_name="",
                    status=Client.Status.ACTIVE,
                )
                stats["clients_created"] += 1

        job = None
        if role:
            job = Job.objects.filter(client=client, title__iexact=role).first()
            if job:
                stats["jobs_matched"] += 1
            else:
                job_location = (row.get("location") or "").strip() or "Not Specified"
                job = Job.objects.create(
                    client=client,
                    title=role,
                    description=role,
                    location=job_location[:100],
                )
                stats["jobs_created"] += 1

        sourcing_ta = match_user(row.get("sourcing_ta_name"))
        screening_ta = match_user(row.get("screening_ta_name"))
        actor = screening_ta or sourcing_ta

        profile, created = self._get_or_create_candidate(row, candidate_name, contact_number, phone_index, actor)
        if created:
            stats["candidates_created"] += 1
        else:
            stats["candidates_matched"] += 1

        if job is not None:
            app_status = self._sync_application(row, profile, job, sourcing_ta, actor)
            if app_status == "created":
                stats["applications_created"] += 1
            elif app_status == "updated":
                stats["applications_updated"] += 1
            else:
                stats["applications_unchanged"] += 1
        else:
            stats["rows_without_role"] += 1

    def _get_or_create_candidate(self, row, candidate_name, contact_number, phone_index, actor):
        phone = sanitize_phone(contact_number)
        match_key = phone_match_key(phone)

        existing_user_id = phone_index.get(match_key) if match_key else None
        existing_profile = None
        if existing_user_id is not None:
            existing_profile = CandidateProfile.objects.filter(user_id=existing_user_id).first()

        if existing_profile is not None:
            self._fill_candidate_blanks(existing_profile, row, candidate_name, phone)
            return existing_profile, False

        # A candidate profile needs a one-to-one User. Use a deterministic login
        # email so re-importing the same phone/name resolves to the same User
        # instead of creating a second User for the same person.
        seed = phone or candidate_name or "calling_sheet"
        login_email = make_internal_login_email(seed)
        user, _ = User.objects.get_or_create(
            email=login_email,
            defaults={"role": User.Role.CANDIDATE, "phone_number": phone},
        )
        if phone and not user.phone_number:
            user.phone_number = phone
            user.save(update_fields=["phone_number"])

        # Guard the OneToOne: the resolved User may already have a
        # CandidateProfile (e.g. the same phone was created earlier in this run,
        # or the deterministic login email collides with an existing no-phone
        # candidate). Never attach a second profile to an already-linked user.
        profile, created = CandidateProfile.objects.get_or_create(
            user=user,
            defaults=self._candidate_defaults(row, candidate_name, phone, actor),
        )
        if not created:
            self._fill_candidate_blanks(profile, row, candidate_name, phone)
        return profile, created

    def _candidate_defaults(self, row, candidate_name, phone, actor):
        name = candidate_name or ""
        location = (row.get("location") or "").strip() or "Not Specified"
        source = (row.get("portal") or "").strip() or "calling_sheet"
        resume_url = (row.get("resume") or "").strip()
        if not resume_url.lower().startswith(("http://", "https://")):
            resume_url = ""

        notice = parse_notice_period(row.get("notice_period"))
        defaults = {
            "full_name": name[:255] if name else "",
            "location": location[:100],
            "total_experience": parse_experience(row.get("experience")) or Decimal("0.0"),
            "current_salary": parse_ctc(row.get("current_ctc")),
            "expected_salary": parse_ctc(row.get("expected_ctc")),
            "source": source[:50],
            "source_resume_url": resume_url[:2000] or None,
            "candidate_status": "ACTIVE",
            "uploaded_by": actor,
            "created_by": actor,
        }
        if notice is not None:
            defaults["notice_period"] = notice
        return defaults

    def _fill_candidate_blanks(self, profile, row, candidate_name, phone):
        changes = []

        name = (candidate_name or "").strip()
        if name and is_blank(profile.full_name):
            profile.full_name = name[:255]
            changes.append("full_name")

        location = (row.get("location") or "").strip()
        if location and is_blank(profile.location):
            profile.location = location[:100]
            changes.append("location")

        experience = parse_experience(row.get("experience"))
        if experience is not None and is_blank(profile.total_experience):
            profile.total_experience = experience
            changes.append("total_experience")

        current_salary = parse_ctc(row.get("current_ctc"))
        if current_salary is not None and is_blank(profile.current_salary):
            profile.current_salary = current_salary
            changes.append("current_salary")

        expected_salary = parse_ctc(row.get("expected_ctc"))
        if expected_salary is not None and is_blank(profile.expected_salary):
            profile.expected_salary = expected_salary
            changes.append("expected_salary")

        source = (row.get("portal") or "").strip()
        if source and is_blank(profile.source):
            profile.source = source[:50]
            changes.append("source")

        resume_url = (row.get("resume") or "").strip()
        if resume_url.lower().startswith(("http://", "https://")) and is_blank(profile.source_resume_url):
            profile.source_resume_url = resume_url[:2000]
            changes.append("source_resume_url")

        if profile.user and phone and not profile.user.phone_number:
            profile.user.phone_number = phone
            profile.user.save(update_fields=["phone_number"])

        if changes:
            profile.save()

    def _sync_application(self, row, profile, job, sourcing_ta, actor):
        stage, sub_status = classify_application_status(row)
        joining_date = parse_date_value(row.get("joining_date"))
        is_joined = stage == "JOINING_STATUS" and sub_status == "JOINED"

        remark = (row.get("remark") or "").strip()
        screening_remark = (row.get("screening_ta_remark") or "").strip()
        history_remarks = "\n".join(filter(None, [screening_remark, remark]))

        legacy_stage = REVERSE_LEGACY_STAGE.get((stage, sub_status), Application.ApplicationStage.OPEN)

        defaults = {
            "recruiter": sourcing_ta,
            "stage": legacy_stage,
            "recruitment_stage": stage,
            "sub_status": sub_status,
            "reason": remark,
            "in_pipeline": True,
            "is_active": True,
            "current_ctc": parse_ctc(row.get("current_ctc")),
            "expected_ctc": parse_ctc(row.get("expected_ctc")),
            "total_experience": parse_experience(row.get("experience")),
            "notice_period": parse_notice_period(row.get("notice_period")),
            "mobile_number": sanitize_phone(row.get("contact_number")),
            "current_location": (row.get("location") or "").strip() or None,
        }
        if joining_date:
            defaults["expected_joining_date"] = joining_date
            if is_joined:
                defaults["actual_joining_date"] = joining_date

        application, created = Application.objects.get_or_create(
            candidate=profile, job=job, defaults=defaults
        )

        if created:
            ApplicationStatusHistory.objects.create(
                application=application,
                new_stage=stage,
                new_sub_status=sub_status,
                remarks=history_remarks,
                created_by=actor,
                updated_by=actor,
            )
            return "created"

        previous_stage = application.recruitment_stage
        previous_sub_status = application.sub_status

        changed = False

        def assign(field, value):
            nonlocal changed
            if getattr(application, field) != value:
                setattr(application, field, value)
                changed = True

        assign("stage", legacy_stage)
        assign("recruitment_stage", stage)
        assign("sub_status", sub_status)
        assign("reason", remark)

        if not application.recruiter and sourcing_ta:
            application.recruiter = sourcing_ta
            changed = True
        if not application.in_pipeline:
            application.in_pipeline = True
            changed = True
        if not application.is_active:
            application.is_active = True
            changed = True

        # Fill snapshot fields only when blank (never overwrite existing data).
        current_ctc = parse_ctc(row.get("current_ctc"))
        if current_ctc is not None and is_blank(application.current_ctc):
            application.current_ctc = current_ctc
            changed = True
        expected_ctc = parse_ctc(row.get("expected_ctc"))
        if expected_ctc is not None and is_blank(application.expected_ctc):
            application.expected_ctc = expected_ctc
            changed = True
        experience = parse_experience(row.get("experience"))
        if experience is not None and is_blank(application.total_experience):
            application.total_experience = experience
            changed = True
        notice = parse_notice_period(row.get("notice_period"))
        if notice is not None and is_blank(application.notice_period):
            application.notice_period = notice
            changed = True
        mobile = sanitize_phone(row.get("contact_number"))
        if mobile and is_blank(application.mobile_number):
            application.mobile_number = mobile
            changed = True
        location = (row.get("location") or "").strip()
        if location and is_blank(application.current_location):
            application.current_location = location
            changed = True

        if joining_date:
            if not application.expected_joining_date:
                application.expected_joining_date = joining_date
                changed = True
            if is_joined and not application.actual_joining_date:
                application.actual_joining_date = joining_date
                changed = True

        if changed:
            application.save()

        stage_changed = previous_stage != stage or previous_sub_status != sub_status
        latest = application.status_history.order_by("-created_at").first()
        remark_changed = bool(history_remarks) and (latest is None or (latest.remarks or "") != history_remarks)
        if stage_changed or remark_changed:
            ApplicationStatusHistory.objects.create(
                application=application,
                previous_stage=previous_stage,
                previous_sub_status=previous_sub_status,
                new_stage=stage,
                new_sub_status=sub_status,
                remarks=history_remarks,
                created_by=actor,
                updated_by=actor,
            )

        return "updated" if changed else "unchanged"
