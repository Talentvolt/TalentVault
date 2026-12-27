import json

from django.test import TestCase, Client as DjangoTestClient
from django.urls import reverse

from apps.accounts.models import User
from apps.applications.models import Application
from apps.clients.models import Client
from apps.jobs.models import Job


class CallingSheetClientRoleTestCase(TestCase):
    def setUp(self):
        self.manager = User.objects.create_superuser(
            email="cs_cr_manager@example.com", password="password123"
        )
        self.client = DjangoTestClient()
        self.client.force_login(self.manager)

    def _post_entry(self, payload):
        return self.client.post(
            reverse("frontend:calling_sheet_entry_create"),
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

    def test_client_roles_keys_match_client_ids(self):
        self._post_entry(self._base_payload(role="Field Sales"))
        self._post_entry(
            self._base_payload(role="Backend Sales", contact_number="9000000002")
        )

        res = self.client.get(reverse("frontend:calling_sheet_options"))
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertIn("client_roles", data)
        acme = next(c for c in data["clients"] if c["name"] == "Acme Corp")
        # The client id exposed in the dropdown must be an exact key of client_roles.
        self.assertIn(acme["id"], data["client_roles"])
        self.assertIn("Field Sales", data["client_roles"][acme["id"]])
        self.assertIn("Backend Sales", data["client_roles"][acme["id"]])

    def test_add_new_role_submits_valid_role(self):
        self._post_entry(self._base_payload(role="Field Sales"))

        res = self._post_entry(
            self._base_payload(role="Brand New Role", contact_number="9000000003")
        )
        self.assertEqual(res.status_code, 201, res.content)
        data = res.json()
        self.assertEqual(data["status"], "success")
        self.assertNotIn("Role is required", res.content.decode())

        self.assertTrue(
            Job.objects.filter(
                client__company_name="Acme Corp", title="Brand New Role"
            ).exists()
        )
        self.assertEqual(Application.objects.count(), 2)

    def test_add_new_client_submits_valid_client(self):
        res = self._post_entry(
            self._base_payload(client_name="Brand New Client", role="Sales Lead")
        )
        self.assertEqual(res.status_code, 201, res.content)
        self.assertTrue(
            Client.objects.filter(company_name="Brand New Client").exists()
        )

    def test_client_with_jobs_populates_roles_without_applications(self):
        client = Client.objects.create(
            company_name="Cars 24", spoc_name="", status=Client.Status.ACTIVE
        )
        Job.objects.create(
            client=client,
            title="RA",
            description="RA",
            location="Mumbai",
            created_by=self.manager,
            updated_by=self.manager,
        )
        Job.objects.create(
            client=client,
            title="CJ",
            description="CJ",
            location="Mumbai",
            created_by=self.manager,
            updated_by=self.manager,
        )

        res = self.client.get(reverse("frontend:calling_sheet_options"))
        self.assertEqual(res.status_code, 200)
        data = res.json()

        cars = next(c for c in data["clients"] if c["name"] == "Cars 24")
        self.assertIn("RA", data["client_roles"][cars["id"]])
        self.assertIn("CJ", data["client_roles"][cars["id"]])
