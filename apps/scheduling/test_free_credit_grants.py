from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import (
    Booking,
    ClassSession,
    ClassSubtype,
    ClassTemplate,
    FreeCreditGrant,
    FreeCreditGrantSubtypeBalance,
    Location,
    Room,
)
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


class FreeCreditGrantSessionSubtypeTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="FitVerx Subtypes", subdomain="fitverx-fc-sub")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-sub@fitverx.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.coach = User.objects.create_user(
            email="coach-sub@fitverx.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.coach, nickname="Coach")

        self.member = User.objects.create_user(
            email="client-sub@fitverx.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, nickname="Client")

        self.location = Location.all_objects.create(
            tenant=self.tenant, name="Main Studio", address="123 Main St"
        )
        self.room = Room.all_objects.create(
            tenant=self.tenant, location=self.location, name="Studio A", capacity=10
        )

        self.solo_subtype = ClassSubtype.all_objects.create(tenant=self.tenant, name="Solo")
        self.semi_subtype = ClassSubtype.all_objects.create(tenant=self.tenant, name="Semi-Private")
        self.group_subtype = ClassSubtype.all_objects.create(tenant=self.tenant, name="Group")

        self.solo_tpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Solo Reformer",
            class_subtype=self.solo_subtype, duration_min=60, default_capacity=10,
        )
        self.semi_tpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Semi-Private Reformer",
            class_subtype=self.semi_subtype, duration_min=60, default_capacity=10,
        )
        self.group_tpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Group Reformer",
            class_subtype=self.group_subtype, duration_min=60, default_capacity=10,
        )
        self.generic_tpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Open Mobility",
            class_subtype=None, duration_min=60, default_capacity=10,
        )

        base = timezone.now() + timedelta(days=2)
        self.solo_session_1 = ClassSession.all_objects.create(
            tenant=self.tenant, template=self.solo_tpl, room=self.room, staff=self.coach,
            start_at=base, end_at=base + timedelta(hours=1), capacity=10, status="scheduled",
        )
        self.semi_session_1 = ClassSession.all_objects.create(
            tenant=self.tenant, template=self.semi_tpl, room=self.room, staff=self.coach,
            start_at=base + timedelta(hours=2), end_at=base + timedelta(hours=3), capacity=10, status="scheduled",
        )
        self.semi_session_2 = ClassSession.all_objects.create(
            tenant=self.tenant, template=self.semi_tpl, room=self.room, staff=self.coach,
            start_at=base + timedelta(hours=4), end_at=base + timedelta(hours=5), capacity=10, status="scheduled",
        )
        self.group_session_1 = ClassSession.all_objects.create(
            tenant=self.tenant, template=self.group_tpl, room=self.room, staff=self.coach,
            start_at=base + timedelta(hours=6), end_at=base + timedelta(hours=7), capacity=10, status="scheduled",
        )
        self.generic_session_1 = ClassSession.all_objects.create(
            tenant=self.tenant, template=self.generic_tpl, room=self.room, staff=self.coach,
            start_at=base + timedelta(hours=8), end_at=base + timedelta(hours=9), capacity=10, status="scheduled",
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.member)
        self.client_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_all_subtypes_grant_allows_booking_any_session_subtype(self):
        grant_resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "all_subtypes": True,
                "credits": 3,
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(grant_resp.status_code, 201, grant_resp.data)
        grant_data = grant_resp.data["grants"][0]
        self.assertTrue(grant_data["all_subtypes"])
        self.assertIsNone(grant_data["class_subtype"])
        self.assertEqual(grant_data["subtype_balances"], [])

        for sess in (self.solo_session_1, self.semi_session_1, self.generic_session_1):
            book_resp = self.client_api.post(
                "/api/v1/scheduling/bookings/",
                {"session": str(sess.id)},
                format="json",
            )
            self.assertEqual(book_resp.status_code, 201, book_resp.data)

        grant = FreeCreditGrant.all_objects.get(id=grant_data["id"])
        self.assertEqual(grant.credits_remaining, 0)

    def test_single_subtype_grant_restricts_booking_and_refunds_on_cancel(self):
        grant_resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "class_subtype": str(self.solo_subtype.id),
                "credits": 2,
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(grant_resp.status_code, 201, grant_resp.data)
        grant_data = grant_resp.data["grants"][0]
        self.assertFalse(grant_data["all_subtypes"])
        self.assertEqual(str(grant_data["class_subtype"]), str(self.solo_subtype.id))
        self.assertEqual(len(grant_data["subtype_balances"]), 1)
        self.assertEqual(grant_data["subtype_balances"][0]["credits_remaining"], 2)

        # Booking Semi-Private with Solo-only free credits must fail with clear subtype message
        bad_resp = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.semi_session_1.id)},
            format="json",
        )
        self.assertEqual(bad_resp.status_code, 400, bad_resp.data)
        self.assertIn("Semi-Private", bad_resp.data["detail"])

        # Booking Solo succeeds
        ok_resp = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.solo_session_1.id)},
            format="json",
        )
        self.assertEqual(ok_resp.status_code, 201, ok_resp.data)
        booking_id = ok_resp.data["id"]

        grant = FreeCreditGrant.all_objects.get(id=grant_data["id"])
        solo_bal = FreeCreditGrantSubtypeBalance.objects.get(grant=grant, class_subtype=self.solo_subtype)
        self.assertEqual(grant.credits_remaining, 1)
        self.assertEqual(solo_bal.credits_remaining, 1)

        # Early cancel refunds both grant.credits_remaining and subtype balance
        cancel_resp = self.client_api.post(
            f"/api/v1/scheduling/bookings/{booking_id}/cancel/",
            format="json",
        )
        self.assertEqual(cancel_resp.status_code, 200, cancel_resp.data)
        grant.refresh_from_db()
        solo_bal.refresh_from_db()
        self.assertEqual(grant.credits_remaining, 2)
        self.assertEqual(solo_bal.credits_remaining, 2)

    def test_multi_subtype_grant_enforces_separate_quantities_and_my_grants_breakdown(self):
        grant_resp = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "validity_days": 30,
                "subtype_credits": [
                    {"class_subtype": str(self.solo_subtype.id), "credits": 2},
                    {"class_subtype": str(self.semi_subtype.id), "credits": 1},
                ],
            },
            format="json",
        )
        self.assertEqual(grant_resp.status_code, 201, grant_resp.data)
        grant_data = grant_resp.data["grants"][0]
        self.assertFalse(grant_data["all_subtypes"])
        self.assertIsNone(grant_data["class_subtype"])
        self.assertEqual(grant_data["credits_granted"], 3)
        self.assertEqual(len(grant_data["subtype_balances"]), 2)

        # Book 1 Semi-Private (allowed, uses the 1 Semi-Private credit)
        r1 = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.semi_session_1.id)},
            format="json",
        )
        self.assertEqual(r1.status_code, 201, r1.data)

        # Book 2nd Semi-Private (rejected: Semi-Private balance is 0 even though Solo has 2)
        r2 = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.semi_session_2.id)},
            format="json",
        )
        self.assertEqual(r2.status_code, 400, r2.data)
        self.assertIn("Semi-Private", r2.data["detail"])

        # Book Group (rejected: not allocated)
        r3 = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.group_session_1.id)},
            format="json",
        )
        self.assertEqual(r3.status_code, 400, r3.data)
        self.assertIn("Group", r3.data["detail"])

        # Book Solo (allowed, deducts from Solo)
        r4 = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.solo_session_1.id)},
            format="json",
        )
        self.assertEqual(r4.status_code, 201, r4.data)

        # Check /free-credits/my/ breakdown and subtype filtering
        my_resp = self.client_api.get("/api/v1/scheduling/free-credits/my/")
        self.assertEqual(my_resp.status_code, 200, my_resp.data)
        self.assertEqual(my_resp.data["balances"]["sessions"], 1)
        self.assertEqual(my_resp.data["session_all_subtypes_credits"], 0)
        self.assertEqual(len(my_resp.data["session_subtype_balances"]), 1)
        self.assertEqual(my_resp.data["session_subtype_balances"][0]["class_subtype_name"], "Solo")
        self.assertEqual(my_resp.data["session_subtype_balances"][0]["credits_remaining"], 1)

        solo_filter = self.client_api.get(f"/api/v1/scheduling/free-credits/my/?class_subtype={self.solo_subtype.id}")
        self.assertEqual(solo_filter.data["balances"]["sessions"], 1)
        semi_filter = self.client_api.get(f"/api/v1/scheduling/free-credits/my/?class_subtype={self.semi_subtype.id}")
        self.assertEqual(semi_filter.data["balances"]["sessions"], 0)

    def test_subtype_specific_grant_prioritized_over_all_subtypes_grant(self):
        # Grant 1: All subtypes (3 credits, expires sooner)
        r_all = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "all_subtypes": True,
                "credits": 3,
                "validity_days": 10,
            },
            format="json",
        )
        self.assertEqual(r_all.status_code, 201, r_all.data)
        all_grant_id = r_all.data["grants"][0]["id"]

        # Grant 2: Solo-specific (2 credits, expires later)
        r_solo = self.owner_api.post(
            "/api/v1/scheduling/free-credits/grant/",
            {
                "client": str(self.member.id),
                "categories": ["sessions"],
                "class_subtype": str(self.solo_subtype.id),
                "credits": 2,
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(r_solo.status_code, 201, r_solo.data)
        solo_grant_id = r_solo.data["grants"][0]["id"]

        # Booking Solo should consume the Solo-specific grant first
        book_resp = self.client_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(self.solo_session_1.id)},
            format="json",
        )
        self.assertEqual(book_resp.status_code, 201, book_resp.data)
        booking = Booking.all_objects.get(id=book_resp.data["id"])
        self.assertEqual(str(booking.free_credit_grant_id), str(solo_grant_id))
        self.assertEqual(FreeCreditGrant.all_objects.get(id=solo_grant_id).credits_remaining, 1)
        self.assertEqual(FreeCreditGrant.all_objects.get(id=all_grant_id).credits_remaining, 3)
