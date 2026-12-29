from django import template
from utils.url_helpers import normalize_external_url

import re

register = template.Library()

_HHMM_RE = re.compile(r"^\d{1,2}:\d{2}$")

@register.filter(name='external_url')
def external_url(value):
    """
    Template filter to format external URLs with http:// or https://.
    Usage: {{ profile.linkedin_url|external_url }}
    """
    if not value:
        return ""
    return normalize_external_url(value) or ""


@register.filter(name='user_initials')
def user_initials(user):
    """
    Returns a safe 2-letter initials string for the given user (or "CV" fallback).
    Safely handles AnonymousUser and missing candidate profiles without ever
    raising or performing subscript/index lookups on the user object.
    """
    try:
        if not getattr(user, 'is_authenticated', False):
            return "CV"
        profile = getattr(user, 'candidate_profile', None)
        name = ""
        if profile is not None:
            name = getattr(profile, 'full_name', '') or ''
        if not name:
            name = getattr(user, 'get_full_name', None)
            if callable(name):
                name = name()
        name = (name or '').strip()
        if not name:
            return "CV"
        initials = name[:2].upper()
        return initials or "CV"
    except Exception:
        return "CV"


@register.filter(name='slot_time')
def slot_time(value):
    """
    Format a LandingIntake ``slot_window`` value for display.

    HH:MM values (e.g. "14:30") are rendered as 12-hour times ("2:30 PM");
    legacy window labels ("Morning", "Afternoon", "Evening", etc.) are returned
    unchanged. Empty values return an empty string so ``default:"—"`` still works.
    """
    if not value:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    if _HHMM_RE.match(s):
        try:
            hh, mm = s.split(":")
            hour = int(hh)
            minute = int(mm)
            if 0 <= hour < 24 and 0 <= minute < 60:
                period = "AM" if hour < 12 else "PM"
                hour12 = hour % 12
                hour12 = 12 if hour12 == 0 else hour12
                return f"{hour12}:{mm} {period}"
        except (ValueError, AttributeError):
            pass
    return s
