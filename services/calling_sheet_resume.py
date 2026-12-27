"""
Resume upload / parsing / staging helpers for the Calling Sheet "Add Entry" modal.

These reuse TalentVault's existing text extraction and structured resume
parsers (``services.resume_parser``, ``apps.candidates.utils``,
``utils.preview``) so the modal never depends on a separate parsing stack.

Every extraction step is wrapped so that corrupt or unreadable files degrade
gracefully to empty fields instead of raising — the parse endpoint never
returns a 500.
"""
import logging
import os
import re
import tempfile
import uuid

from django.core.files.base import ContentFile

logger = logging.getLogger(__name__)

MAX_RESUME_BYTES = 10 * 1024 * 1024  # 10 MB
ALLOWED_RESUME_EXTENSIONS = {".pdf", ".doc", ".docx"}

_SESSION_KEY = "calling_sheet_staged_resumes"
STAGING_DIR = os.path.join(tempfile.gettempdir(), "talentvault_calling_sheet_staging")

_PLACEHOLDER_NAMES = {
    "unknown", "unknown candidate", "candidate", "resume", "curriculum vitae",
    "cv", "name", "profile", "not specified", "n/a", "na",
}


class ResumeValidationError(Exception):
    """A controlled, user-facing resume upload error (never a 500)."""

    def __init__(self, message, status=400, field_errors=None):
        self.message = message
        self.status = status
        self.field_errors = field_errors or {}
        super().__init__(message)


# ---------------------------------------------------------------- validation
def validate_resume_upload(uploaded):
    """Validate extension and size; raise ``ResumeValidationError`` on failure."""
    if not uploaded:
        raise ResumeValidationError(
            "No resume file was uploaded.",
            field_errors={"resume": ["This field is required."]},
        )
    name = getattr(uploaded, "name", "") or ""
    ext = os.path.splitext(name)[1].lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        raise ResumeValidationError(
            "Unsupported file type. Please upload a PDF, DOC or DOCX resume.",
            field_errors={"resume": ["Only PDF, DOC and DOCX files are supported."]},
        )
    if getattr(uploaded, "size", 0) > MAX_RESUME_BYTES:
        raise ResumeValidationError(
            "Resume file is too large. Maximum size is 10 MB.",
            field_errors={"resume": ["File must be 10 MB or smaller."]},
        )
    return ext


def _read_bytes(uploaded):
    try:
        if hasattr(uploaded, "seek"):
            uploaded.seek(0)
        return uploaded.read()
    except Exception:
        return b""


# ------------------------------------------------------------- text extraction
def extract_resume_text(uploaded):
    """Extract plain text from a PDF/DOC/DOCX upload; returns "" on failure."""
    name = getattr(uploaded, "name", "") or ""
    ext = os.path.splitext(name)[1].lower()
    file_bytes = _read_bytes(uploaded)
    text = ""

    try:
        from apps.candidates.utils import clean_extracted_text, is_parser_error_text

        if ext == ".pdf":
            text = _extract_pdf(file_bytes, uploaded)
        elif ext == ".docx":
            text = _extract_docx(file_bytes)
        elif ext == ".doc":
            text = _extract_doc(file_bytes)

        text = clean_extracted_text(text or "")
        if is_parser_error_text(text):
            text = ""
    except Exception as exc:
        logger.warning("Resume text extraction failed for %s: %s", name, exc)
        text = ""
    return text


def _extract_pdf(file_bytes, uploaded):
    import io

    from services.resume_parser import extract_pdf_text

    try:
        if hasattr(uploaded, "seek"):
            uploaded.seek(0)
        return extract_pdf_text(uploaded)
    except Exception:
        from apps.candidates.utils import extract_text_from_pdf

        return extract_text_from_pdf(io.BytesIO(file_bytes))


def _extract_docx(file_bytes):
    import io

    from apps.candidates.utils import extract_text_from_docx

    return extract_text_from_docx(io.BytesIO(file_bytes))


def _extract_doc(file_bytes):
    from utils.preview import extract_text_from_doc

    return extract_text_from_doc(file_bytes)


# ---------------------------------------------------------------- field parsing
def _clean_candidate_name(name):
    name = (name or "").strip()
    if not name:
        return ""
    low = name.lower()
    if low in _PLACEHOLDER_NAMES:
        return ""
    if "@" in name:
        return ""
    if re.match(r"^\+?\d[\d\s-]{8,}$", name):
        return ""
    if re.match(r"^(curriculum\s*vitae|resume|profile)\b", low):
        return ""
    return name[:255]


def _format_experience(value):
    try:
        years = float(value or 0)
    except (TypeError, ValueError):
        return ""
    if years <= 0:
        return ""
    if years == int(years):
        return str(int(years))
    return f"{years:.1f}"


def _format_ctc(value):
    from utils.salary_formatter import format_salary_lpa

    try:
        amount = float(value or 0)
    except (TypeError, ValueError):
        return ""
    if amount <= 0:
        return ""
    return format_salary_lpa(amount)


def _extract_notice_period(text):
    t = (text or "").lower()
    if not t:
        return ""
    if "immediate" in t or "serving notice" in t:
        return "Immediate"
    m = re.search(r"notice\s*period[:\-\s]*(?:is|of)?\s*(\d+)", t)
    if m:
        return m.group(1)
    m = re.search(r"\bnp\s*[:\-]?\s*(\d+)", t)
    if m:
        return m.group(1)
    return ""


def parse_resume_fields(text):
    """Map extracted resume text to the Calling Sheet modal's field shape."""
    from apps.candidates.utils import (
        extract_valid_email,
        extract_valid_phone,
        parse_resume_text,
    )

    result = {
        "candidate_name": "",
        "phone": "",
        "email": "",
        "experience": "",
        "current_ctc": "",
        "expected_ctc": "",
        "notice_period": "",
        "location": "",
        "raw_text_snippet": "",
    }

    clean = (text or "").strip()
    result["raw_text_snippet"] = clean[:500]
    if not clean:
        return result

    parsed = {}
    try:
        parsed = parse_resume_text(clean) or {}
    except Exception as exc:
        logger.warning("Structured resume parsing failed: %s", exc)
        parsed = {}

    result["candidate_name"] = _clean_candidate_name(parsed.get("name"))
    result["phone"] = extract_valid_phone(clean) or (parsed.get("phone") or "")
    result["email"] = extract_valid_email(clean) or (parsed.get("email") or "")
    result["experience"] = _format_experience(parsed.get("experience_years"))
    result["current_ctc"] = _format_ctc(parsed.get("current_ctc"))
    result["expected_ctc"] = _format_ctc(parsed.get("expected_ctc"))
    result["notice_period"] = _extract_notice_period(clean)
    result["location"] = (parsed.get("location") or "").strip()[:100]
    return result


# ---------------------------------------------------------------- file staging
def _staging_root():
    root = STAGING_DIR
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        pass
    return root


def _staged_map(request):
    return request.session.setdefault(_SESSION_KEY, {})


def stage_resume_file(request, uploaded):
    """Persist an uploaded resume to a staging dir and return a session token."""
    name = getattr(uploaded, "name", "") or "resume.pdf"
    ext = os.path.splitext(name)[1].lower() or ".pdf"
    token = uuid.uuid4().hex
    filename = f"{token}{ext}"
    path = os.path.join(_staging_root(), filename)

    with open(path, "wb") as fh:
        fh.write(_read_bytes(uploaded))

    _staged_map(request)[token] = {"path": path, "filename": name}
    request.session.modified = True
    return token


def get_staged_resume(request, token):
    """Return ``{"path", "filename"}`` for a staged resume, or ``None``."""
    entry = _staged_map(request).get(token)
    if not entry:
        return None
    path = entry.get("path")
    if not path or not os.path.isfile(path):
        return None
    return {"path": path, "filename": entry.get("filename") or os.path.basename(path)}


def cleanup_staged_resume(request, token):
    """Remove a staged resume file and its session reference (best-effort)."""
    try:
        entry = _staged_map(request).pop(token, None)
        request.session.modified = True
        if entry and entry.get("path") and os.path.isfile(entry["path"]):
            os.unlink(entry["path"])
    except Exception:
        pass


# ------------------------------------------------------------------ attaching
def _resolve_resume_source(source):
    """Return ``(filename, content_bytes)`` from an UploadedFile or staged dict."""
    if source is None:
        return None, None
    filename = None
    content = None
    if isinstance(source, dict):
        path = source.get("path")
        if path and os.path.isfile(path):
            with open(path, "rb") as fh:
                content = fh.read()
            filename = source.get("filename") or os.path.basename(path)
    elif hasattr(source, "read"):
        content = _read_bytes(source)
        filename = getattr(source, "name", "") or "resume.pdf"
    return filename, content


def attach_resume_to_application(application, source):
    """Attach a resume to an Application and its CandidateProfile.

    ``source`` is an UploadedFile or a staged ``{"path", "filename"}`` dict. The
    file is stored on both the application (``application_resumes/``) and the
    candidate profile (``resumes/``) so the candidate detail view's Resume tab /
    Resume & Documents card / preview & download endpoints all show it. Returns
    True when a file was attached to at least one record.
    """
    filename, content = _resolve_resume_source(source)
    if not content or not filename:
        return False

    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_RESUME_EXTENSIONS:
        return False

    stored_name = f"resume{ext}"
    attached = False

    try:
        application.resume.save(stored_name, ContentFile(content), save=True)
        attached = True
    except Exception as exc:
        logger.warning("Failed to attach resume to application %s: %s", application.id, exc)

    candidate = getattr(application, "candidate", None)
    if candidate is not None and not candidate.has_resume:
        try:
            from services.resume_storage_service import save_candidate_resume_atomic

            save_candidate_resume_atomic(candidate, content, filename, is_replacement=False)
            attached = True
        except Exception as exc:
            logger.warning("Failed to attach resume to candidate %s: %s", candidate.id, exc)

    return attached
