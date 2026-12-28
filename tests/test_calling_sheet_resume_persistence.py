import io
import json

from unittest.mock import patch
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client as DjangoTestClient
from django.urls import reverse

from apps.accounts.models import User
from apps.applications.models import Application
from apps.candidates.models import CandidateProfile
from apps.clients.models import Client


class MockS3Storage(InMemoryStorage):
    """In-memory storage simulating S3Storage for deterministic tests."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bucket_name = "talentvault-files-india"


def _make_pdf(name="resume.pdf", text=None):
    if text is None:
        text = (
            "Rahul Kumar\n"
            "Email: rahul.kumar@example.com\n"
            "Phone: 9876543210\n"
            "Location: Bangalore\n"
            "Current CTC: 3.5\n"
            "Expected CTC: 4.5\n"
            "Notice Period: 30 days\n"
            "Experience: 2 years\n"
        )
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
    return SimpleUploadedFile(name, buf.read(), content_type="application/pdf")


class CallingSheetResumePersistenceTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_persist_manager@example.com", password="password123"
        )
        self.client = DjangoTestClient()
        self.mock_storage = MockS3Storage()
        self._storage_patches = [
            patch.object(CandidateProfile._meta.get_field("resume"), "storage", self.mock_storage),
            patch.object(Application._meta.get_field("resume"), "storage", self.mock_storage),
            patch("django.core.files.storage.default_storage", self.mock_storage),
            patch("services.resume_storage_service.default_storage", self.mock_storage),
        ]
        for p in self._storage_patches:
            p.start()

    def tearDown(self):
        for p in self._storage_patches:
            p.stop()

    def _post_multipart(self, payload, resume=None):
        self.client.force_login(self.manager)
        data = {key: value for key, value in payload.items() if value is not None}
        if resume is not None:
            data["resume"] = resume
        return self.client.post(reverse("frontend:calling_sheet_entry_create"), data=data)

    def _base_payload(self, **overrides):
        payload = {
            "client_name": "Acme Corp",
            "role": "Field Sales",
            "candidate_name": "Rahul Kumar",
            "contact_number": "9876543210",
            "location": "Bangalore",
            "stage": "SOURCED",
        }
        payload.update(overrides)
        return payload

    def test_entry_with_resume_shows_on_candidate_detail(self):
        res = self._post_multipart(self._base_payload(), resume=_make_pdf())
        self.assertEqual(res.status_code, 201, res.content)
        candidate = Application.objects.get(id=res.json()["row"]["id"]).candidate

        self.assertTrue(candidate.has_resume)
        self.assertTrue(candidate.resume.name.endswith(".pdf"))

        detail = self.client.get(
            reverse("frontend:candidate_detail", kwargs={"pk": candidate.id})
        )
        self.assertEqual(detail.status_code, 200)
        self.assertTrue(detail.context["resume_exists"])
        html = detail.content.decode()
        self.assertNotIn("No Resume File Available", html)
        self.assertNotIn("No resume document attached", html)

    def test_parsed_values_synced_to_candidate_profile(self):
        res = self._post_multipart(
            self._base_payload(
                candidate_email="rahul.kumar@example.com",
                current_ctc="3.5 LPA",
                expected_ctc="4.5 LPA",
                experience="2",
                notice_period="30",
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        candidate = Application.objects.get(id=res.json()["row"]["id"]).candidate

        self.assertEqual(float(candidate.total_experience), 2.0)
        self.assertEqual(float(candidate.current_salary), 350000.0)
        self.assertEqual(float(candidate.expected_salary), 450000.0)
        self.assertEqual(candidate.notice_period, 30)
        self.assertEqual(candidate.user.email, "rahul.kumar@example.com")

    def test_options_endpoint_returns_client_roles(self):
        self._post_multipart(self._base_payload(role="Field Sales"))
        self._post_multipart(
            self._base_payload(role="Backend Sales", contact_number="9000000002")
        )
        self._post_multipart(
            self._base_payload(
                client_name="Beta Ltd", role="Dev", contact_number="9000000003"
            )
        )

        self.client.force_login(self.manager)
        res = self.client.get(reverse("frontend:calling_sheet_options"))
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertIn("client_roles", data)
        client_by_id = {c["id"]: c["name"] for c in data["clients"]}
        roles_by_name = {
            client_by_id[cid]: roles for cid, roles in data["client_roles"].items()
        }
        self.assertIn("Field Sales", roles_by_name["Acme Corp"])
        self.assertIn("Backend Sales", roles_by_name["Acme Corp"])
        self.assertIn("Dev", roles_by_name["Beta Ltd"])

    def test_client_name_case_insensitive_no_duplicate(self):
        self._post_multipart(self._base_payload(role="Sales"))
        res = self._post_multipart(
            self._base_payload(
                client_name="acme corp", role="Marketing", contact_number="9000000002"
            )
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(
            Client.objects.filter(company_name__iexact="Acme Corp").count(), 1
        )

    def test_existing_candidate_resume_not_overwritten(self):
        first = self._post_multipart(self._base_payload(), resume=_make_pdf("first.pdf"))
        self.assertEqual(first.status_code, 201, first.content)
        candidate = Application.objects.get(id=first.json()["row"]["id"]).candidate
        first_resume_name = candidate.resume.name

        # Same phone, different role -> reuses candidate, must not overwrite resume.
        second = self._post_multipart(
            self._base_payload(role="Backend Sales"), resume=_make_pdf("second.pdf")
        )
        self.assertEqual(second.status_code, 201, second.content)
        candidate.refresh_from_db()
        self.assertEqual(candidate.resume.name, first_resume_name)
