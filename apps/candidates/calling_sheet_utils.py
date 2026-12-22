"""
Shared parsing / normalisation helpers for the Calling Sheet.

These are used by three consumers so the logic never drifts:
  1. ``apps.candidates.management.commands.import_calling_sheet`` (CLI import)
  2. ``services.calling_sheet_service`` (Add Entry / inline update API)
  3. ``apps.core.views`` (Calling Sheet list / export)

All functions are pure (no database access) except ``match_user``, which lazily
imports the User model.
"""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from apps.candidates.utils import parse_date_robust


MAX_SALARY = Decimal("9999999999.99")

PHONE_SPLIT_RE = re.compile(r"[/\n,|;]+")


def normalize_phone(value):
    """Return the digits of a phone number."""
    if value is None:
        return ""
    return re.sub(r"\D", "", str(value))


def _is_indian_mobile(digits):
    """True for a 10-digit Indian mobile number (leading 6-9)."""
    return bool(digits) and len(digits) == 10 and digits[0] in "6789"


def _extract_primary_number(digits):
    """Return the primary 10-digit mobile number from a digits-only string."""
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
    primary phone. Otherwise the value is normalised as a single number.
    """
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if not raw:
        return None

    for part in PHONE_SPLIT_RE.split(raw):
        if not part.strip():
            continue
        primary = _extract_primary_number(normalize_phone(part))
        if primary:
            return primary

    digits = normalize_phone(raw)
    if not digits:
        return None

    primary = _extract_primary_number(digits)
    if primary:
        return primary

    if len(digits) > 15:
        digits = digits[-15:]
    if len(digits) < 7:
        return None
    return digits


def phone_match_key(value):
    digits = normalize_phone(value)
    if not digits:
        return ""
    return digits[-10:] if len(digits) >= 10 else digits


def parse_ctc(value):
    """Parse a CTC value into a Decimal rupee amount.

    Handles ``"17k"`` (-> 17000), ``"6.5 lakh"/"6.5 lpa"`` (-> 650000),
    ``"3 lpa"`` (-> 300000), ``"25000"`` (-> 25000) and bare ``"3"``
    (-> 300000, treated as LPA). Percentage-only values (``"30% hike"``) and
    empty values return ``None``.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None

    text = str(value).strip().lower()
    if not text or text in ("not specified", "unknown", "n/a", "na", "none"):
        return None

    # Percentage strings (e.g. "30% hike") carry no base salary.
    if "%" in text:
        return None

    multiplier = 1
    if re.search(r"lpa|lakh|lac\b", text):
        multiplier = 100000
    elif re.search(r"\d\s*k\b|\dk\b", text):
        multiplier = 1000

    cleaned = re.sub(r"[^\d.]", "", text)
    if not cleaned:
        return None
    try:
        amount = float(cleaned)
    except ValueError:
        return None
    if amount <= 0:
        return None

    if multiplier != 1:
        amount = amount * multiplier
    elif amount <= 500:
        amount = amount * 100000

    amount = min(amount, float(MAX_SALARY))
    return Decimal(str(round(amount, 2)))


def parse_experience(value):
    """Parse an experience value into years (Decimal, 1 decimal place)."""
    if value is None or value == "":
        return None
    text = str(value).strip().lower()
    if not text or text in ("fresher", "freshers", "nil", "none"):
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


def match_user(value):
    """Match a TA name/email to an existing User (case-insensitive)."""
    from django.db.models import Q

    from apps.accounts.models import User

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
