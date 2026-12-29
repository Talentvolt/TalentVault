import json
from unittest.mock import patch

from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client
from django.urls import reverse

from apps.core.models import LandingIntake


class LandingIntakeTestCase(TestCase):
    def setUp(self):
        self.client = Client()

    def _post_json(self, payload, **kwargs):
        return self.client.post(
            reverse("frontend:landing_intake"),
            data=json.dumps(payload),
            content_type="application/json",
            **kwargs,
        )

    def _post_multipart(self, data):
        return self.client.post(reverse("frontend:landing_intake"), data=data)

    def _step1_payload(self, **overrides):
        payload = {
            "step": 1,
            "desired_role": "Field Sales",
            "industry": "Automotive",
            "preferred_city": "Mumbai",
            "notice_period": "30",
            "current_ctc": "3 LPA",
            "expected_ctc": "5 LPA",
        }
        payload.update(overrides)
        return payload

    def _pdf(self, name="resume.pdf"):
        return SimpleUploadedFile(name, b"%PDF-1.4 fake resume", content_type="application/pdf")

    def _create_intake(self):
        res = self._post_json(self._step1_payload())
        self.assertEqual(res.status_code, 200, res.content)
        return res.json()["intake_id"]

    def test_landing_page_renders_new_design(self):
        res = self.client.get(reverse("frontend:dashboard"))
        self.assertEqual(res.status_code, 200)
        content = res.content.decode("utf-8")
        self.assertIn("Stop applying everywhere", content)
        self.assertIn("LIMITED TIME OFFER", content)
        self.assertIn("Candidate Fee Waived", content)
        self.assertIn("Define Your Next Role", content)
        self.assertIn("Save My Preferences", content)
        self.assertIn("Contact &amp; Resume", content)
        self.assertIn("Book Your Slot", content)
        self.assertIn("TalentVault AI", content)
        self.assertIn("Rahul Verma", content)
        self.assertIn("Neha Gupta", content)
        self.assertIn("Vikram Singh", content)
        # Navbar keeps a single "For Employers" entry (no duplicate Employer Login).
        self.assertNotIn('d-none d-sm-inline-flex">Employer Login', content)

    def test_step1_requires_all_fields(self):
        res = self._post_json({"step": 1})
        self.assertEqual(res.status_code, 400, res.content)
        errors = res.json()["errors"]
        for key in ("desired_role", "industry", "preferred_city", "notice_period", "current_ctc", "expected_ctc"):
            self.assertIn(key, errors)

    def test_intake_saves_full_fields(self):
        res = self._post_json(
            self._step1_payload(
                desired_role="Inside Sales Associate",
                industry="SaaS",
                preferred_city="Mumbai",
                current_ctc="3 LPA",
                expected_ctc="5 LPA",
                notice_period="30",
            )
        )
        self.assertEqual(res.status_code, 200, res.content)
        intake = LandingIntake.objects.get()
        self.assertEqual(intake.desired_role, "Inside Sales Associate")
        self.assertEqual(intake.industry, "SaaS")
        self.assertEqual(intake.preferred_city, "Mumbai")
        self.assertEqual(intake.current_ctc, "3 LPA")
        self.assertEqual(intake.expected_ctc, "5 LPA")
        self.assertEqual(intake.notice_period, 30)

    def test_intake_lenient_notice_period(self):
        res = self._post_json(self._step1_payload(notice_period="not-a-number"))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertIsNone(LandingIntake.objects.get().notice_period)

    def test_step2_requires_name_email_phone_resume(self):
        intake_id = self._create_intake()
        res = self._post_multipart({"step": "2", "intake_id": intake_id})
        self.assertEqual(res.status_code, 400, res.content)
        errors = res.json()["errors"]
        for key in ("full_name", "email", "phone", "resume"):
            self.assertIn(key, errors)

    def test_intake_step2_updates_contact(self):
        intake_id = self._create_intake()

        res2 = self._post_multipart(
            {
                "step": "2",
                "intake_id": intake_id,
                "full_name": "Rahul Verma",
                "email": "rahul@example.com",
                "phone": "9876543210",
                "resume": self._pdf(),
            }
        )
        self.assertEqual(res2.status_code, 200, res2.content)

        intake = LandingIntake.objects.get(id=intake_id)
        self.assertEqual(intake.full_name, "Rahul Verma")
        self.assertEqual(intake.email, "rahul@example.com")
        self.assertEqual(intake.phone, "9876543210")
        self.assertEqual(intake.desired_role, "Field Sales")
        self.assertTrue(intake.resume.name.endswith(".pdf"))

    def test_intake_step2_ignores_invalid_resume(self):
        intake_id = self._create_intake()
        bad = SimpleUploadedFile("script.exe", b"evil", content_type="application/octet-stream")

        with patch.object(LandingIntake._meta.get_field("resume"), "storage", InMemoryStorage()):
            res2 = self._post_multipart(
                {
                    "step": "2",
                    "intake_id": intake_id,
                    "full_name": "Neha Gupta",
                    "email": "neha@example.com",
                    "phone": "9876543211",
                    "resume": bad,
                }
            )
        self.assertEqual(res2.status_code, 200, res2.content)

        intake = LandingIntake.objects.get(id=intake_id)
        self.assertFalse(intake.resume)

    def test_step3_requires_date_and_time(self):
        intake_id = self._create_intake()
        res = self._post_json({"step": 3, "intake_id": intake_id})
        self.assertEqual(res.status_code, 400, res.content)
        errors = res.json()["errors"]
        self.assertIn("slot_date", errors)
        self.assertIn("slot_window", errors)

    def test_intake_step3_books_exact_time(self):
        intake_id = self._create_intake()

        res2 = self._post_json(
            {"step": 3, "intake_id": intake_id, "slot_date": "2026-12-30", "slot_window": "14:30"}
        )
        self.assertEqual(res2.status_code, 200, res2.content)

        intake = LandingIntake.objects.get(id=intake_id)
        self.assertEqual(str(intake.slot_date), "2026-12-30")
        self.assertEqual(intake.slot_window, "14:30")

    def test_intake_step3_blank_time_returns_400(self):
        intake_id = self._create_intake()

        res2 = self._post_json(
            {"step": 3, "intake_id": intake_id, "slot_date": "2026-12-30", "slot_window": ""}
        )
        self.assertEqual(res2.status_code, 400, res2.content)
        self.assertIn("slot_window", res2.json()["errors"])

        intake = LandingIntake.objects.get(id=intake_id)
        self.assertEqual(intake.slot_window, "")

    def test_intake_requires_csrf(self):
        csrf_client = Client(enforce_csrf_checks=True)
        res = csrf_client.post(
            reverse("frontend:landing_intake"),
            data=json.dumps(self._step1_payload()),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 403)

        # Get the landing page first to obtain a CSRF token, then submit with it.
        csrf_client.get(reverse("frontend:dashboard"))
        token = csrf_client.cookies["csrftoken"].value
        res = csrf_client.post(
            reverse("frontend:landing_intake"),
            data=json.dumps(self._step1_payload()),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=token,
        )
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(LandingIntake.objects.count(), 1)
