import shutil
import tempfile
from datetime import date
from unittest.mock import patch

from django.core import mail
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, Client
from django.urls import reverse

from apps.accounts.models import User
from apps.core.models import LandingIntake


class IntakeBookingsTestCase(TestCase):
    def setUp(self):
        self.client = Client()
        self.admin = User.objects.create_superuser(
            email="intake_admin@example.com", password="password123"
        )
        self.recruiter = User.objects.create_user(
            email="intake_recruiter@example.com",
            password="password123",
            role=User.Role.RECRUITER,
            recruiter_status=User.RecruiterStatus.ACTIVE,
        )

    def _make_intake(self, **overrides):
        defaults = {
            "full_name": "Rahul Verma",
            "email": "rahul@example.com",
            "phone": "9876543210",
            "desired_role": "Field Sales",
            "industry": "Automotive",
            "preferred_city": "Mumbai",
            "current_ctc": "3 LPA",
            "expected_ctc": "5 LPA",
            "notice_period": 30,
            "slot_date": date(2026, 12, 30),
            "slot_window": "Afternoon",
        }
        defaults.update(overrides)
        return LandingIntake.objects.create(**defaults)

    def test_sidebar_shows_slot_bookings_with_pending_badge(self):
        self._make_intake(status=LandingIntake.IntakeStatus.PENDING)
        self._make_intake(full_name="Neha Gupta", status=LandingIntake.IntakeStatus.CONFIRMED)

        self.client.force_login(self.admin)
        res = self.client.get(reverse("frontend:admin_recruiter_approvals"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        self.assertIn("Slot Bookings", html)
        self.assertIn('font-bold">1</span>', html)

    def test_sidebar_shows_slot_bookings_for_recruiter(self):
        self.client.force_login(self.recruiter)
        res = self.client.get(reverse("frontend:recruiter_dashboard"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        self.assertIn("Slot Bookings", html)

    def test_listing_requires_staff_or_recruiter(self):
        res = self.client.get(reverse("frontend:intake_bookings"))
        self.assertEqual(res.status_code, 302)

        candidate = User.objects.create_user(
            email="intake_candidate@example.com",
            password="password123",
            role=User.Role.CANDIDATE,
        )
        self.client.force_login(candidate)
        res = self.client.get(reverse("frontend:intake_bookings"))
        self.assertEqual(res.status_code, 302)

    def test_listing_shows_booked_slots(self):
        self._make_intake()
        self._make_intake(full_name="Neha Gupta", desired_role="Inside Sales")

        self.client.force_login(self.recruiter)
        res = self.client.get(reverse("frontend:intake_bookings"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        self.assertIn("Rahul Verma", html)
        self.assertIn("Neha Gupta", html)
        self.assertIn("Field Sales", html)
        self.assertIn("9876543210", html)
        self.assertIn("tel:9876543210", html)

    def test_listing_formats_exact_time_and_prefills_meeting_time(self):
        self._make_intake(slot_window="14:30")

        self.client.force_login(self.recruiter)
        res = self.client.get(reverse("frontend:intake_bookings"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        # Exact HH:MM is displayed as a 12-hour time and exposed for pre-fill.
        self.assertIn("2:30 PM", html)
        self.assertIn('data-slot-window="14:30"', html)

    def test_listing_legacy_window_still_renders(self):
        self._make_intake(slot_window="Afternoon")

        self.client.force_login(self.recruiter)
        res = self.client.get(reverse("frontend:intake_bookings"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        self.assertIn("Afternoon", html)

    def test_listing_filters_by_status(self):
        self._make_intake(status=LandingIntake.IntakeStatus.PENDING)
        self._make_intake(
            full_name="Vikram Singh",
            status=LandingIntake.IntakeStatus.CONFIRMED,
        )

        self.client.force_login(self.recruiter)
        res = self.client.get(reverse("frontend:intake_bookings") + "?status=PENDING")
        html = res.content.decode("utf-8")
        self.assertIn("Rahul Verma", html)
        self.assertNotIn("Vikram Singh", html)

    def test_confirm_meeting_updates_status_and_sends_email(self):
        intake = self._make_intake(status=LandingIntake.IntakeStatus.PENDING)

        self.client.force_login(self.recruiter)
        res = self.client.post(
            reverse("frontend:intake_booking_confirm", kwargs={"pk": intake.id}),
            {
                "meeting_date": "2026-12-30",
                "meeting_time": "10:30",
                "meeting_mode": "GOOGLE_MEET",
                "meeting_link": "https://meet.google.com/abc-defg-hij",
                "remarks": "Confirmed with candidate",
            },
        )
        self.assertEqual(res.status_code, 302)

        intake.refresh_from_db()
        self.assertEqual(intake.status, LandingIntake.IntakeStatus.CONFIRMED)
        self.assertEqual(intake.meeting_mode, "GOOGLE_MEET")
        self.assertEqual(intake.meeting_link, "https://meet.google.com/abc-defg-hij")
        self.assertEqual(intake.recruiter_notes, "Confirmed with candidate")
        self.assertEqual(intake.assigned_recruiter, self.recruiter)
        self.assertIsNotNone(intake.confirmed_at)
        self.assertIsNotNone(intake.meeting_datetime)
        self.assertEqual(intake.meeting_datetime.date(), date(2026, 12, 30))
        self.assertEqual(intake.meeting_datetime.hour, 10)

        # The email backend was called exactly once.
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        # Profile Screening subject/wording.
        self.assertEqual(message.subject, "Profile Screening Confirmed — Field Sales | TalentVault")
        self.assertIn("Profile Screening", message.body)
        self.assertNotIn("Your TalentVault meeting is confirmed", message.subject)
        # Sender is Support@talent-vault.in and never the SMTP auth account.
        self.assertEqual(message.from_email, "TalentVault <Support@talent-vault.in>")
        self.assertIn("Support@talent-vault.in", message.from_email)
        self.assertNotIn("talentvault2020@gmail.com", message.from_email)
        self.assertEqual(message.reply_to, ["Support@talent-vault.in"])
        self.assertEqual(message.to, ["rahul@example.com"])
        # Meeting link, date/time, mode and remarks are all present.
        self.assertIn("https://meet.google.com/abc-defg-hij", message.body)
        self.assertIn("30 Dec 2026, 10:30 AM", message.body)
        self.assertIn("Google Meet", message.body)
        self.assertIn("Confirmed with candidate", message.body)
        self.assertIn("Rahul Verma", message.body)
        # HTML alternative carries the modern card layout badge.
        html_body = next((alt for alt, _ in message.alternatives if _ == "text/html"), "")
        self.assertIn("PROFILE SCREENING CONFIRMED", html_body)
        self.assertIn("Join Meeting", html_body)

    def test_reschedule_resends_updated_confirmation_email(self):
        intake = self._make_intake(status=LandingIntake.IntakeStatus.CONFIRMED)

        self.client.force_login(self.recruiter)
        first = self.client.post(
            reverse("frontend:intake_booking_confirm", kwargs={"pk": intake.id}),
            {
                "meeting_date": "2026-12-30",
                "meeting_time": "10:30",
                "meeting_mode": "PHONE_CALL",
            },
        )
        self.assertEqual(first.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)

        second = self.client.post(
            reverse("frontend:intake_booking_confirm", kwargs={"pk": intake.id}),
            {
                "meeting_date": "2026-12-31",
                "meeting_time": "14:30",
                "meeting_mode": "GOOGLE_MEET",
                "meeting_link": "https://meet.google.com/updated-link",
            },
        )
        self.assertEqual(second.status_code, 302)

        intake.refresh_from_db()
        self.assertEqual(intake.status, LandingIntake.IntakeStatus.CONFIRMED)
        self.assertEqual(intake.meeting_datetime.hour, 14)
        self.assertEqual(intake.meeting_link, "https://meet.google.com/updated-link")

        # A second (updated) notification is sent.
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn("31 Dec 2026, 02:30 PM", mail.outbox[1].body)
        self.assertIn("https://meet.google.com/updated-link", mail.outbox[1].body)

    def test_confirm_meeting_without_email_skips_email(self):
        intake = self._make_intake(email="", status=LandingIntake.IntakeStatus.PENDING)

        self.client.force_login(self.recruiter)
        res = self.client.post(
            reverse("frontend:intake_booking_confirm", kwargs={"pk": intake.id}),
            {"meeting_mode": "PHONE_CALL"},
        )
        self.assertEqual(res.status_code, 302)

        intake.refresh_from_db()
        self.assertEqual(intake.status, LandingIntake.IntakeStatus.CONFIRMED)
        self.assertEqual(len(mail.outbox), 0)

    def test_status_update_marks_no_show(self):
        intake = self._make_intake(status=LandingIntake.IntakeStatus.PENDING)

        self.client.force_login(self.recruiter)
        res = self.client.post(
            reverse("frontend:intake_booking_status", kwargs={"pk": intake.id}),
            {"status": "NO_SHOW", "notes": "Did not attend"},
        )
        self.assertEqual(res.status_code, 302)

        intake.refresh_from_db()
        self.assertEqual(intake.status, LandingIntake.IntakeStatus.NO_SHOW)
        self.assertEqual(intake.recruiter_notes, "Did not attend")

    def test_resume_download_streams_for_recruiter(self):
        tmpdir = tempfile.mkdtemp()
        try:
            storage = FileSystemStorage(location=tmpdir)
            pdf = SimpleUploadedFile("resume.pdf", b"%PDF-1.4 streamed content", content_type="application/pdf")
            with patch.object(LandingIntake._meta.get_field("resume"), "storage", storage):
                intake = self._make_intake(resume=pdf)
                self.client.force_login(self.recruiter)
                res = self.client.get(
                    reverse("frontend:intake_booking_resume", kwargs={"pk": intake.id})
                )
            self.assertEqual(res.status_code, 200)
            self.assertIn("attachment", res.headers.get("Content-Disposition", ""))
            self.assertIn("resume.pdf", res.headers.get("Content-Disposition", ""))
            body = b"".join(res.streaming_content)
            self.assertEqual(body, b"%PDF-1.4 streamed content")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_resume_download_streams_for_admin(self):
        tmpdir = tempfile.mkdtemp()
        try:
            storage = FileSystemStorage(location=tmpdir)
            pdf = SimpleUploadedFile("resume.pdf", b"%PDF-1.4 admin content", content_type="application/pdf")
            with patch.object(LandingIntake._meta.get_field("resume"), "storage", storage):
                intake = self._make_intake(resume=pdf)
                self.client.force_login(self.admin)
                res = self.client.get(
                    reverse("frontend:intake_booking_resume", kwargs={"pk": intake.id})
                )
            self.assertEqual(res.status_code, 200)
            body = b"".join(res.streaming_content)
            self.assertEqual(body, b"%PDF-1.4 admin content")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_resume_download_missing_file_returns_404(self):
        intake = self._make_intake()
        self.client.force_login(self.recruiter)
        res = self.client.get(
            reverse("frontend:intake_booking_resume", kwargs={"pk": intake.id})
        )
        self.assertEqual(res.status_code, 404)

    def test_resume_download_requires_auth(self):
        tmpdir = tempfile.mkdtemp()
        try:
            storage = FileSystemStorage(location=tmpdir)
            pdf = SimpleUploadedFile("resume.pdf", b"%PDF-1.4", content_type="application/pdf")
            with patch.object(LandingIntake._meta.get_field("resume"), "storage", storage):
                intake = self._make_intake(resume=pdf)
            url = reverse("frontend:intake_booking_resume", kwargs={"pk": intake.id})

            # Anonymous is redirected away.
            self.client.logout()
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)

            # Candidate is redirected away.
            candidate = User.objects.create_user(
                email="intake_candidate2@example.com",
                password="password123",
                role=User.Role.CANDIDATE,
            )
            self.client.force_login(candidate)
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
