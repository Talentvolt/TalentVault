import json

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client as DjangoTestClient
from django.urls import reverse

from apps.accounts.models import User
from apps.applications.models import Application, ApplicationStatusHistory
from apps.candidates.models import CandidateProfile
from apps.clients.models import Client
from apps.jobs.models import Job


class CallingSheetEntryTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_manager@example.com", password="password123"
        )
        self.recruiter = User.objects.create_user(
            email="cs_recruiter@example.com",
            password="password123",
            role=User.Role.RECRUITER,
            recruiter_status=User.RecruiterStatus.ACTIVE,
        )
        self.client = DjangoTestClient()

    def _post_entry(self, user, payload):
        self.client.force_login(user)
        return self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _patch_entry(self, user, app_id, payload):
        self.client.force_login(user)
        return self.client.patch(
            reverse("frontend:calling_sheet_entry_update", kwargs={"pk": app_id}),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _base_payload(self, **overrides):
        payload = {
            "client_name": "Acme Corp",
            "role": "Field Sales",
            "candidate_name": "John Doe",
            "contact_number": "9876543210",
            "location": "Mumbai",
            "portal": "Naukri",
            "current_ctc": "17k",
            "expected_ctc": "3 lpa",
            "experience": "1.5 year",
            "notice_period": "immediate",
            "stage": "SOURCED",
        }
        payload.update(overrides)
        return payload

    def test_create_entry_success(self):
        res = self._post_entry(self.manager, self._base_payload())
        self.assertEqual(res.status_code, 201, res.content)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertTrue(data["row"]["id"])

        app = Application.objects.get(id=data["row"]["id"])
        self.assertEqual(app.recruiter, self.manager)
        self.assertEqual(app.created_by, self.manager)
        self.assertEqual(app.updated_by, self.manager)
        self.assertEqual(app.recruitment_stage, "SOURCED")
        self.assertEqual(app.mobile_number, "9876543210")
        self.assertEqual(app.current_ctc, 17000)
        self.assertEqual(app.expected_ctc, 300000)
        self.assertEqual(app.total_experience, 1.5)

        self.assertTrue(Client.objects.filter(company_name="Acme Corp").exists())
        self.assertTrue(Job.objects.filter(title="Field Sales").exists())
        self.assertTrue(CandidateProfile.objects.filter(full_name="John Doe").exists())
        self.assertEqual(ApplicationStatusHistory.objects.filter(application=app).count(), 1)

    def test_create_blank_joining_date_and_optional_fields(self):
        res = self._post_entry(
            self.manager,
            self._base_payload(
                joining_date="",
                resume_url="",
                current_ctc="",
                expected_ctc="",
                experience="",
                notice_period="",
                remarks="",
                location="",
                portal="",
            ),
        )
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertIsNone(app.expected_joining_date)
        self.assertIsNone(app.current_ctc)
        self.assertIsNone(app.expected_ctc)
        self.assertIsNone(app.total_experience)
        self.assertIsNone(app.notice_period)

    def test_create_null_joining_date(self):
        res = self._post_entry(self.manager, self._base_payload(joining_date=None))
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertIsNone(app.expected_joining_date)

    def test_create_minimal_candidate_info(self):
        res = self._post_entry(
            self.manager,
            {
                "client_name": "Acme Corp",
                "role": "Field Sales",
                "candidate_name": "John Doe",
            },
        )
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertEqual(app.candidate.full_name, "John Doe")
        self.assertIsNone(app.expected_joining_date)

    def test_inline_update_blank_joining_date(self):
        res = self._post_entry(self.manager, self._base_payload(joining_date="2024-01-15"))
        app_id = res.json()["row"]["id"]

        patch = self._patch_entry(self.manager, app_id, {"joining_date": ""})
        self.assertEqual(patch.status_code, 200, patch.content)
        app = Application.objects.get(id=app_id)
        self.assertIsNone(app.expected_joining_date)

    def test_create_requires_name_or_phone(self):
        res = self._post_entry(self.manager, self._base_payload(candidate_name="", contact_number=""))
        self.assertEqual(res.status_code, 400)
        errors = res.json()["errors"]
        self.assertIn("candidate_name", errors)
        self.assertIn("contact_number", errors)

    def test_create_invalid_phone(self):
        res = self._post_entry(self.manager, self._base_payload(contact_number="not-a-number"))
        self.assertEqual(res.status_code, 400)
        self.assertIn("contact_number", res.json()["errors"])

    def test_create_invalid_date(self):
        res = self._post_entry(self.manager, self._base_payload(date="not-a-date"))
        self.assertEqual(res.status_code, 400)
        self.assertIn("date", res.json()["errors"])

    def test_duplicate_application_returns_409(self):
        self._post_entry(self.manager, self._base_payload())
        res = self._post_entry(self.manager, self._base_payload())
        self.assertEqual(res.status_code, 409, res.content)
        data = res.json()
        self.assertEqual(data["code"], "duplicate_application")
        self.assertEqual(Application.objects.count(), 1)

    def test_same_phone_new_job_allowed(self):
        self._post_entry(self.manager, self._base_payload())
        res = self._post_entry(self.manager, self._base_payload(role="Backend Sales"))
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(Application.objects.count(), 2)
        self.assertEqual(CandidateProfile.objects.count(), 1)

    def test_inline_update_sets_audit_and_history(self):
        res = self._post_entry(self.manager, self._base_payload())
        app_id = res.json()["row"]["id"]

        patch = self._patch_entry(self.manager, app_id, {
            "candidate_name": "Jane Doe",
            "reason": "Shortlisted after screening",
            "stage": "INTERNAL_SCREENING",
        })
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["row"]["candidate_name"], "Jane Doe")

        app = Application.objects.get(id=app_id)
        self.assertEqual(app.updated_by, self.manager)
        self.assertEqual(app.reason, "Shortlisted after screening")
        self.assertEqual(app.recruitment_stage, "INTERNAL_SCREENING")
        self.assertEqual(ApplicationStatusHistory.objects.filter(application=app).count(), 2)

    def test_inline_update_invalid_returns_400(self):
        res = self._post_entry(self.manager, self._base_payload())
        app_id = res.json()["row"]["id"]
        patch = self._patch_entry(self.manager, app_id, {"stage": "NOT_A_STAGE"})
        self.assertEqual(patch.status_code, 400)

    def test_recruiter_sourcing_ta_forced_to_self(self):
        res = self._post_entry(
            self.recruiter,
            self._base_payload(sourcing_ta_id=str(self.manager.id)),
        )
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertEqual(app.recruiter, self.recruiter)


class CallingSheetPaginationAndFiltersTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_pag@example.com", password="password123"
        )
        self.client = DjangoTestClient()
        self.client.force_login(self.manager)
        for i in range(3):
            payload = {
                "client_name": "Acme Corp",
                "role": f"Role {i}",
                "candidate_name": f"Candidate {i}",
                "contact_number": f"900000000{i}",
            }
            self.client.post(
                reverse("frontend:calling_sheet_entry_create"),
                data=json.dumps(payload),
                content_type="application/json",
            )

    def test_pagination(self):
        res = self.client.get(reverse("frontend:calling_sheet_rows") + "?page_size=2&page=1")
        data = res.json()
        self.assertEqual(data["count"], 3)
        self.assertEqual(data["total_pages"], 2)
        self.assertEqual(len(data["results"]), 2)

    def test_search_filter(self):
        res = self.client.get(reverse("frontend:calling_sheet_rows") + "?q=Candidate+1")
        data = res.json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["results"][0]["candidate_name"], "Candidate 1")


class CallingSheetImportPermissionTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_imp_manager@example.com", password="password123"
        )
        self.recruiter = User.objects.create_user(
            email="cs_imp_recruiter@example.com",
            password="password123",
            role=User.Role.RECRUITER,
            recruiter_status=User.RecruiterStatus.ACTIVE,
        )
        self.client = DjangoTestClient()
        self.csv = SimpleUploadedFile(
            "sheet.csv",
            b"Client Name,Role,Candidate Name,Contact Number\nAcme,Role,Joe,9000000001\n",
            content_type="text/csv",
        )

    def test_manager_can_import(self):
        self.client.force_login(self.manager)
        res = self.client.post(reverse("frontend:calling_sheet_import"), {"file": self.csv})
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["status"], "success")

    def test_recruiter_blocked_from_import(self):
        self.client.force_login(self.recruiter)
        res = self.client.post(reverse("frontend:calling_sheet_import"), {"file": self.csv})
        self.assertEqual(res.status_code, 403)
