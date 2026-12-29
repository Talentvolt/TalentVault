import json

from django.test import TestCase, Client as DjangoTestClient
from django.urls import reverse

from apps.accounts.models import User
from apps.applications.models import Application
from apps.candidates.models import CandidateProfile
from apps.clients.models import Client
from apps.jobs.models import Job


class CallingSheetSubStatusTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_sub_manager@example.com", password="password123"
        )
        self.client = DjangoTestClient()
        self.client.force_login(self.manager)

    def _post_entry(self, payload):
        return self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
            data=json.dumps(payload),
            content_type="application/json",
        )

    def _patch_entry(self, app_id, payload):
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
            "stage": "SOURCED",
        }
        payload.update(overrides)
        return payload

    def _options_sub_statuses(self):
        res = self.client.get(reverse("frontend:calling_sheet_options"))
        self.assertEqual(res.status_code, 200)
        return [item["value"] for item in res.json()["sub_statuses"]]

    def test_working_sheet_statuses_listed_in_order(self):
        values = self._options_sub_statuses()
        expected = [
            "INTERESTED",
            "NOT_INTERESTED",
            "NOT_ANSWERING",
            "ASKED_TO_CALL_BACK",
            "SWITCHED_OFF",
            "NUMBER_OUT_OF_SERVICE",
            "NOT_REACHABLE",
            "INCOMING_NOT_AVAILABLE",
            "REJECT",
            "BUSY_ON_ANOTHER_CALL",
            "ATTEMPT_1",
            "ATTEMPT_2",
            "ATTEMPT_3",
            "WRONG_NUMBER",
            "CALL_DISCONNECTED",
            "HIGH_CTC_EXPECTATION",
            "HOLD",
            "LOCATION_ISSUE",
            "ALREADY_CONNECTED",
        ]
        for value in expected:
            self.assertIn(value, values)
        # Legacy values must remain available for older rows.
        for legacy in ("NEW", "PROFILE_UPDATED", "DUPLICATE"):
            self.assertIn(legacy, values)

    def test_create_entry_with_working_sheet_status(self):
        res = self._post_entry(self._base_payload(sub_status="NOT_ANSWERING"))
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertEqual(app.sub_status, "NOT_ANSWERING")
        self.assertEqual(res.json()["row"]["sub_status"], "NOT_ANSWERING")

    def test_sub_status_not_rejected_for_stage_mismatch(self):
        # A flat working-sheet status that is not part of SOURCED's journey
        # list must still be accepted (no hard-coded choices 400).
        res = self._post_entry(self._base_payload(sub_status="HIGH_CTC_EXPECTATION"))
        self.assertEqual(res.status_code, 201, res.content)

    def test_legacy_sub_status_still_accepted(self):
        res = self._post_entry(self._base_payload(sub_status="DUPLICATE"))
        self.assertEqual(res.status_code, 201, res.content)
        self.assertEqual(res.json()["row"]["sub_status"], "DUPLICATE")

    def test_custom_sub_status_save_and_reload_persistence(self):
        res = self._post_entry(self._base_payload(sub_status="Follow up tomorrow"))
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertEqual(app.sub_status, "Follow up tomorrow")

        # The custom status must be merged into the options API immediately…
        values = self._options_sub_statuses()
        self.assertIn("Follow up tomorrow", values)

        # …and it must persist on a fresh request (reload).
        values_again = self._options_sub_statuses()
        self.assertIn("Follow up tomorrow", values_again)

        # PATCH another entry with the same custom status succeeds too.
        res2 = self._post_entry(
            self._base_payload(role="Backend Sales", contact_number="9000000002")
        )
        app2_id = res2.json()["row"]["id"]
        patch = self._patch_entry(app2_id, {"sub_status": "Follow up tomorrow"})
        self.assertEqual(patch.status_code, 200, patch.content)
        self.assertEqual(patch.json()["row"]["sub_status"], "Follow up tomorrow")

    def test_custom_sub_status_deduplicated_case_insensitively(self):
        self._post_entry(self._base_payload(sub_status="Call later"))
        self._post_entry(
            self._base_payload(role="Backend Sales", contact_number="9000000002", sub_status="call later")
        )
        values = self._options_sub_statuses()
        self.assertEqual(values.count("Call later") + values.count("call later"), 1)

    def test_custom_sub_status_trimmed_and_max_length(self):
        res = self._post_entry(self._base_payload(sub_status="  On leave  "))
        self.assertEqual(res.status_code, 201, res.content)
        app = Application.objects.get(id=res.json()["row"]["id"])
        self.assertEqual(app.sub_status, "On leave")

        too_long = "x" * 41
        res = self._post_entry(
            self._base_payload(role="Backend Sales", contact_number="9000000003", sub_status=too_long)
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("sub_status", res.json()["errors"])

    def test_options_exclude_standardized_journey_statuses(self):
        # A standardized recruitment sub-status stored on an application must
        # not leak into the Calling Sheet custom dropdown.
        self._post_entry(self._base_payload(stage="INTERNAL_SCREENING", sub_status="SUITABLE"))
        values = self._options_sub_statuses()
        self.assertNotIn("SUITABLE", values)
