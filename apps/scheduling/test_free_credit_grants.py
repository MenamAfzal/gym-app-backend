from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import FreeCreditGrant, Location
from apps.users.models import User, UserProfile, UserRole


class FreeCreditGrantLocationTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="FitVerx", subdomain="fitverx-fc")
        self.other_tenant = Tenant.objects.create(name="Other Gym", subdomain="other-gym-fc")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@fitverx.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.member = User.objects.create_user(
            email="client@fitverx.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, nickname="Client")

        self.nyc_location = Location.all_objects.create(
            tenant=self.tenant,
            name="Go 2 Padel - New York City",
            address="100 Broadway, NYC",
        )
        self.miami_location = Location.all_objects.create(
            tenant=self.tenant,
            name="Go 2 Padel - Miami",
            address="200 Ocean Dr, Miami",
        )
        self.other_location = Location.all_objects.create(
            tenant=self.other_tenant,
            name="Other Gym Location",
            address="999 Elsewhere",
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_shared_pool_grant_with_location_uuid_succeeds(self):
        resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "location": str(self.nyc_location.id),
                "categories": ["sessions", "events", "appointments"],
                "credits": 4,
                "validity_days": 14,
                "limitations": "Only for New York City",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data["grants"]), 1)
        grant_data = resp.data["grants"][0]
        self.assertEqual(str(grant_data["location"]), str(self.nyc_location.id))
        self.assertEqual(grant_data["credits_granted"], 4)
        self.assertEqual(grant_data["limitations"], "Only for New York City")

        grant = FreeCreditGrant.all_objects.get(id=grant_data["id"])
        self.assertEqual(grant.location_id, self.nyc_location.id)
        self.assertEqual(grant.categories, ["sessions", "events", "appointments"])

    def test_shared_pool_grant_without_location_and_with_null_location(self):
        for payload in (
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "credits": 2,
                "validity_days": 7,
            },
            {
                "client": str(self.member.id),
                "location": None,
                "categories": ["events"],
                "credits": 3,
                "validity_days": 10,
            },
        ):
            resp = self.owner_api.post(
                "/api/v1/scheduling/free-credits/grant/",
                payload,
                format="json",
            )
            self.assertEqual(resp.status_code, 201, resp.data)
            self.assertIsNone(resp.data["grants"][0]["location"])

    def test_multi_grant_with_per_item_and_default_location_uuids(self):
        resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "location": str(self.nyc_location.id),
                "grants": [
                    {
                        "categories": ["sessions"],
                        "credits": 5,
                        "validity_days": 30,
                    },
                    {
                        "categories": ["appointments"],
                        "credits": 2,
                        "validity_days": 15,
                        "location": str(self.miami_location.id),
                    },
                ],
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertEqual(len(resp.data["grants"]), 2)
        self.assertEqual(str(resp.data["grants"][0]["location"]), str(self.nyc_location.id))
        self.assertEqual(str(resp.data["grants"][1]["location"]), str(self.miami_location.id))

    def test_cross_tenant_location_rejected(self):
        resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "location": str(self.other_location.id),
                "categories": ["sessions"],
                "credits": 4,
                "validity_days": 14,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 400, resp.data)
        self.assertIn("location", resp.data)
