import io
import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client as DjangoTestClient
from django.urls import reverse

from apps.accounts.models import User
from apps.applications.models import Application


RESUME_TEXT = (
    "Rahul Kumar\n"
    "Email: rahul.kumar@example.com\n"
    "Phone: 9876543210\n"
    "Location: Bangalore\n"
    "Current CTC: 3.5\n"
    "Expected CTC: 4.5\n"
    "Notice Period: 30 days\n"
    "Experience: 2 years\n"
)


def _make_pdf(text=RESUME_TEXT):
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 750
    for line in text.split("\n"):
        if line.strip():
            c.drawString(100, y, line.strip())
            y -= 25
    c.save()
    buf.seek(0)
    return SimpleUploadedFile(
        "resume.pdf", buf.read(), content_type="application/pdf"
    )


def _make_docx(text=RESUME_TEXT):
    import docx

    doc = docx.Document()
    for line in text.split("\n"):
        if line.strip():
            doc.add_paragraph(line.strip())
    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return SimpleUploadedFile(
        "resume.docx",
        buf.read(),
        content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


class CallingSheetResumeParseTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_resume_manager@example.com", password="password123"
        )
        self.recruiter = User.objects.create_user(
            email="cs_resume_recruiter@example.com",
            password="password123",
            role=User.Role.RECRUITER,
            recruiter_status=User.RecruiterStatus.ACTIVE,
        )
        self.client = DjangoTestClient()

    def _parse(self, user, uploaded):
        self.client.force_login(user)
        return self.client.post(
            reverse("frontend:calling_sheet_resume_parse"),
            {"resume": uploaded},
        )

    def test_parse_valid_pdf_autofill_fields(self):
        res = self._parse(self.manager, _make_pdf())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["resume_key"])

        fields = data["fields"]
        self.assertEqual(fields["candidate_name"], "Rahul Kumar")
        self.assertEqual(fields["phone"], "9876543210")
        self.assertEqual(fields["location"], "Bangalore")
        self.assertEqual(fields["experience"], "2")
        self.assertEqual(fields["current_ctc"], "3.5 LPA")
        self.assertEqual(fields["expected_ctc"], "4.5 LPA")
        self.assertEqual(fields["notice_period"], "30")
        self.assertTrue(fields["raw_text_snippet"])

    def test_parse_valid_docx_autofill_fields(self):
        res = self._parse(self.manager, _make_docx())
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["resume_key"])

        fields = data["fields"]
        self.assertEqual(fields["candidate_name"], "Rahul Kumar")
        self.assertEqual(fields["phone"], "9876543210")
        self.assertEqual(fields["experience"], "2")
        self.assertEqual(fields["current_ctc"], "3.5 LPA")

    def test_parse_recruiter_allowed(self):
        res = self._parse(self.recruiter, _make_docx())
        self.assertEqual(res.status_code, 200, res.content)

    def test_parse_requires_auth(self):
        res = self.client.post(
            reverse("frontend:calling_sheet_resume_parse"),
            {"resume": _make_pdf()},
        )
        self.assertIn(res.status_code, (302, 403))

    def test_corrupt_file_graceful_fallback(self):
        uploaded = SimpleUploadedFile(
            "broken.pdf", b"this is not a real pdf", content_type="application/pdf"
        )
        res = self._parse(self.manager, uploaded)
        self.assertEqual(res.status_code, 200, res.content)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["resume_key"])
        # Extraction fails -> empty fields, never a 500.
        self.assertEqual(data["fields"]["candidate_name"], "")
        self.assertEqual(data["fields"]["phone"], "")

    def test_unsupported_type_rejected_400(self):
        uploaded = SimpleUploadedFile(
            "resume.txt", b"plain text", content_type="text/plain"
        )
        res = self._parse(self.manager, uploaded)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn("resume", res.json()["errors"])

    def test_oversized_file_rejected_400(self):
        uploaded = SimpleUploadedFile(
            "big.pdf",
            b"x" * (10 * 1024 * 1024 + 1),
            content_type="application/pdf",
        )
        res = self._parse(self.manager, uploaded)
        self.assertEqual(res.status_code, 400, res.content)
        self.assertIn("resume", res.json()["errors"])

    def test_missing_file_rejected_400(self):
        self.client.force_login(self.manager)
        res = self.client.post(reverse("frontend:calling_sheet_resume_parse"), {})
        self.assertEqual(res.status_code, 400)


class CallingSheetSaveEntryResumeTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_save_resume@example.com", password="password123"
        )
        self.client = DjangoTestClient()

    def _post_multipart(self, payload, resume=None):
        self.client.force_login(self.manager)
        data = {key: value for key, value in payload.items() if value is not None}
        if resume is not None:
            data["resume"] = resume
        return self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
            data=data,
        )

    def _base_payload(self):
        return {
            "client_name": "Acme Corp",
            "role": "Field Sales",
            "candidate_name": "Rahul Kumar",
            "contact_number": "9876543210",
            "location": "Bangalore",
            "portal": "Naukri",
            "stage": "SOURCED",
        }

    def test_save_entry_attaches_resume_file(self):
        resume = _make_pdf()
        res = self._post_multipart(self._base_payload(), resume=resume)
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertTrue(app.resume)
        self.assertTrue(app.resume.name.endswith(".pdf"))

    def test_save_entry_attaches_staged_resume_via_key(self):
        self.client.force_login(self.manager)
        parse_res = self.client.post(
            reverse("frontend:calling_sheet_resume_parse"),
            {"resume": _make_pdf()},
        )
        self.assertEqual(parse_res.status_code, 200, parse_res.content)
        resume_key = parse_res.json()["resume_key"]
        self.assertTrue(resume_key)

        payload = self._base_payload()
        payload["resume_key"] = resume_key
        res = self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertTrue(app.resume)
        self.assertTrue(app.resume.name.endswith(".pdf"))

    def test_save_entry_multipart_without_resume(self):
        res = self._post_multipart(self._base_payload())
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertFalse(app.resume)

    def test_save_entry_json_compatibility_preserved(self):
        self.client.force_login(self.manager)
        res = self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
            data=json.dumps(self._base_payload()),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201, res.content)

    def test_save_entry_duplicate_still_409_with_resume(self):
        self._post_multipart(self._base_payload())
        res = self._post_multipart(self._base_payload(), resume=_make_docx())
        self.assertEqual(res.status_code, 409, res.content)
        self.assertEqual(res.json()["code"], "duplicate_application")
        self.assertEqual(Application.objects.count(), 1)
