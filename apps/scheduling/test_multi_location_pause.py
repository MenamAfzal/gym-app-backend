from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.payments.models import BillingFeature, BillingPlan, TenantBillingSubscription
from apps.scheduling.models import Location, Room, StaffLocation
from apps.users.models import User, UserProfile, UserRole
from apps.users.permission_service import PermissionService


class MultiLocationBackendPauseTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="MultiLoc Gym", subdomain="multiloc-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-ml@test.com", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, first_name="Owner", last_name="ML")

        self.manager = User.objects.create_user(
            email="mgr-ml@test.com", password="Password123!", role=UserRole.GYM_MANAGER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.manager, first_name="Manager", last_name="ML")

        self.trainer = User.objects.create_user(
            email="trainer-ml@test.com", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, first_name="Trainer", last_name="ML")

        # Configure Multi-Location as a purchasable BillingFeature (matches production)
        self.ml_feature, _ = BillingFeature.objects.get_or_create(
            code="multi_location",
            defaults={"name": "Multi-Location", "is_active": True},
        )
        self.sched_feature, _ = BillingFeature.objects.get_or_create(
            code="scheduling",
            defaults={"name": "Scheduling", "is_active": True},
        )
        self.custom_plan, _ = BillingPlan.objects.get_or_create(
            slug="custom",
            defaults={"name": "Custom", "allowed_feature_count": -1, "is_public": True},
        )

        # Active paid subscription WITH Multi-Location initially
        self.sub = TenantBillingSubscription.all_objects.create(
            tenant=self.tenant,
            billing_plan=self.custom_plan,
            stripe_subscription_id="sub_ml_test_001",
            status=TenantBillingSubscription.StatusChoices.ACTIVE,
            current_period_end=timezone.now() + timedelta(days=30),
        )
        self.sub.active_features.set([self.sched_feature, self.ml_feature])

        # Create primary + additional location while Multi-Location is active
        self.primary_loc = Location.all_objects.create(
            tenant=self.tenant, name="HQ Primary", address="100 Main St", is_primary=True
        )
        self.extra_loc = Location.all_objects.create(
            tenant=self.tenant, name="Branch 2", address="200 Second Ave", is_primary=False
        )
        self.primary_room = Room.all_objects.create(
            tenant=self.tenant, location=self.primary_loc, name="HQ Room", capacity=10
        )
        self.extra_room = Room.all_objects.create(
            tenant=self.tenant, location=self.extra_loc, name="Branch 2 Room", capacity=10
        )

        # Assign manager to Branch 2 (the additional location) with full scheduling permissions
        StaffLocation.all_objects.create(tenant=self.tenant, staff=self.manager, location=self.extra_loc)
        PermissionService.update_policy(
            self.manager,
            self.tenant,
            permissions_data={
                "scheduling": {
                    "locations": ["create", "edit", "delete"],
                    "packages": ["create", "edit", "delete"],
                    "staff_availability": ["create", "edit", "delete"],
                    "rooms": ["create", "edit", "delete"],
                }
            },
            has_full_access=False,
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.mgr_api = APIClient()
        self.mgr_api.force_authenticate(user=self.manager)
        self.mgr_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def _expire_multi_location_feature(self):
        # Gym still has active Scheduling plan, but Multi-Location is removed/expired
        self.sub.active_features.set([self.sched_feature])

    def _renew_multi_location_feature(self):
        self.sub.active_features.set([self.sched_feature, self.ml_feature])

    def test_multi_location_active_allows_all_locations_and_manager_access(self):
        owner_locs = self.owner_api.get("/api/v1/scheduling/locations/")
        self.assertEqual(owner_locs.status_code, status.HTTP_200_OK)
        loc_ids = {str(item["id"]) for item in (owner_locs.data.get("results", owner_locs.data) if isinstance(owner_locs.data, dict) else owner_locs.data)}
        self.assertEqual(loc_ids, {str(self.primary_loc.id), str(self.extra_loc.id)})

        mgr_locs = self.mgr_api.get("/api/v1/scheduling/locations/")
        self.assertEqual(mgr_locs.status_code, status.HTTP_200_OK)
        mgr_loc_ids = {str(item["id"]) for item in (mgr_locs.data.get("results", mgr_locs.data) if isinstance(mgr_locs.data, dict) else mgr_locs.data)}
        self.assertEqual(mgr_loc_ids, {str(self.extra_loc.id)})

    def test_expired_multi_location_pauses_extra_location_across_all_endpoints_and_restores_on_renewal(self):
        self._expire_multi_location_feature()

        # 1. GET /locations/ hides paused additional location by default (only primary returned)
        owner_locs = self.owner_api.get("/api/v1/scheduling/locations/")
        self.assertEqual(owner_locs.status_code, status.HTTP_200_OK)
        items = owner_locs.data.get("results", owner_locs.data) if isinstance(owner_locs.data, dict) else owner_locs.data
        self.assertEqual([str(i["id"]) for i in items], [str(self.primary_loc.id)])
        self.assertTrue(items[0]["is_primary"])
        self.assertFalse(items[0]["is_paused"])

        # 2. ?include_paused=true shows paused status for management UI
        all_locs = self.owner_api.get("/api/v1/scheduling/locations/?include_paused=true")
        all_items = all_locs.data.get("results", all_locs.data) if isinstance(all_locs.data, dict) else all_locs.data
        by_id = {str(i["id"]): i for i in all_items}
        self.assertFalse(by_id[str(self.primary_loc.id)]["is_paused"])
        self.assertTrue(by_id[str(self.extra_loc.id)]["is_paused"])
        self.assertTrue(by_id[str(self.extra_loc.id)]["pause_reason"])

        # 3. Creating a new location is blocked (403)
        r_create_loc = self.owner_api.post(
            "/api/v1/scheduling/locations/",
            {"name": "Branch 3", "address": "300 Third St"},
            format="json",
        )
        self.assertEqual(r_create_loc.status_code, status.HTTP_403_FORBIDDEN)

        # 4. Package creation for paused location is blocked (403), while primary succeeds (201)
        r_pkg_paused = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.extra_loc.id),
                "name": "Paused Branch Pack",
                "service_type": "classes",
                "credit_count": 5,
                "price": "50.00",
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(r_pkg_paused.status_code, status.HTTP_403_FORBIDDEN)

        r_pkg_primary = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.primary_loc.id),
                "name": "Primary Pack",
                "service_type": "classes",
                "credit_count": 5,
                "price": "50.00",
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(r_pkg_primary.status_code, status.HTTP_201_CREATED, getattr(r_pkg_primary, "data", ""))

        # 5. Staff availability for paused location is blocked (403)
        r_avail_paused = self.owner_api.post(
            "/api/v1/scheduling/staff-availability/",
            {
                "staff": str(self.trainer.id),
                "location": str(self.extra_loc.id),
                "weekday": 0,
                "start_time": "09:00:00",
                "end_time": "17:00:00",
            },
            format="json",
        )
        self.assertEqual(r_avail_paused.status_code, status.HTTP_403_FORBIDDEN)

        # 6. Rooms list excludes paused location's room
        r_rooms = self.owner_api.get("/api/v1/scheduling/rooms/")
        room_items = r_rooms.data.get("results", r_rooms.data) if isinstance(r_rooms.data, dict) else r_rooms.data
        self.assertEqual([str(r["id"]) for r in room_items], [str(self.primary_room.id)])

        # 7. Manager assigned to paused location cannot see or access it and gets clear renewal message
        mgr_locs = self.mgr_api.get("/api/v1/scheduling/locations/")
        mgr_items = mgr_locs.data.get("results", mgr_locs.data) if isinstance(mgr_locs.data, dict) else mgr_locs.data
        self.assertEqual(mgr_items, [])

        mgr_detail = self.mgr_api.get(f"/api/v1/scheduling/locations/{self.extra_loc.id}/")
        self.assertEqual(mgr_detail.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("Multi-Location feature has expired", str(mgr_detail.data["detail"]))
        self.assertIn("contact your Gym Admin", str(mgr_detail.data["detail"]))

        mgr_rooms_paused = self.mgr_api.get(f"/api/v1/scheduling/rooms/?location={self.extra_loc.id}")
        self.assertEqual(mgr_rooms_paused.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("contact your Gym Admin", str(mgr_rooms_paused.data["detail"]))

        # 8. Renewing Multi-Location immediately restores Branch 2 and its existing room without recreating anything
        self._renew_multi_location_feature()

        r_locs_restored = self.owner_api.get("/api/v1/scheduling/locations/")
        restored_ids = {str(i["id"]) for i in (r_locs_restored.data.get("results", r_locs_restored.data) if isinstance(r_locs_restored.data, dict) else r_locs_restored.data)}
        self.assertEqual(restored_ids, {str(self.primary_loc.id), str(self.extra_loc.id)})

        r_rooms_restored = self.owner_api.get("/api/v1/scheduling/rooms/")
        restored_room_ids = {str(r["id"]) for r in (r_rooms_restored.data.get("results", r_rooms_restored.data) if isinstance(r_rooms_restored.data, dict) else r_rooms_restored.data)}
        self.assertEqual(restored_room_ids, {str(self.primary_room.id), str(self.extra_room.id)})

        mgr_detail_restored = self.mgr_api.get(f"/api/v1/scheduling/locations/{self.extra_loc.id}/")
        self.assertEqual(mgr_detail_restored.status_code, status.HTTP_200_OK)

    def test_update_primary_location_via_patch_post_and_set_primary_enforces_single_primary(self):
        # 1. PATCH extra_loc with is_primary=True -> demotes primary_loc, promotes extra_loc
        r_patch = self.owner_api.patch(
            f"/api/v1/scheduling/locations/{self.extra_loc.id}/",
            {"is_primary": True},
            format="json",
        )
        self.assertEqual(r_patch.status_code, status.HTTP_200_OK, getattr(r_patch, "data", ""))
        self.assertTrue(r_patch.data["is_primary"])
        self.primary_loc.refresh_from_db()
        self.extra_loc.refresh_from_db()
        self.assertFalse(self.primary_loc.is_primary)
        self.assertTrue(self.extra_loc.is_primary)
        self.assertEqual(Location.all_objects.filter(tenant=self.tenant, is_primary=True).count(), 1)

        # 2. Cannot unset is_primary=False on the sole primary location
        r_unset = self.owner_api.patch(
            f"/api/v1/scheduling/locations/{self.extra_loc.id}/",
            {"is_primary": False},
            format="json",
        )
        self.assertEqual(r_unset.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("is_primary", r_unset.data)

        # 3. POST /set-primary/ switches primary back to primary_loc
        r_set = self.owner_api.post(
            f"/api/v1/scheduling/locations/{self.primary_loc.id}/set-primary/",
            format="json",
        )
        self.assertEqual(r_set.status_code, status.HTTP_200_OK, getattr(r_set, "data", ""))
        self.assertTrue(r_set.data["location"]["is_primary"])
        self.primary_loc.refresh_from_db()
        self.extra_loc.refresh_from_db()
        self.assertTrue(self.primary_loc.is_primary)
        self.assertFalse(self.extra_loc.is_primary)

        # 4. Creating a new location with is_primary=True promotes it and demotes previous primary
        r_create = self.owner_api.post(
            "/api/v1/scheduling/locations/",
            {"name": "Flagship HQ", "address": "999 Flagship Blvd", "is_primary": True},
            format="json",
        )
        self.assertEqual(r_create.status_code, status.HTTP_201_CREATED, getattr(r_create, "data", ""))
        self.assertTrue(r_create.data["is_primary"])
        self.assertEqual(Location.all_objects.filter(tenant=self.tenant, is_primary=True).count(), 1)
        self.primary_loc.refresh_from_db()
        self.assertFalse(self.primary_loc.is_primary)

        # 5. Even when Multi-Location is expired, Gym Owner can promote a paused location to primary
        self._expire_multi_location_feature()
        # Manager cannot promote paused location
        r_mgr_promote = self.mgr_api.post(f"/api/v1/scheduling/locations/{self.extra_loc.id}/set-primary/")
        self.assertEqual(r_mgr_promote.status_code, status.HTTP_403_FORBIDDEN)

        # Owner can promote extra_loc to primary -> extra_loc becomes active & unpaused!
        r_owner_promote = self.owner_api.patch(
            f"/api/v1/scheduling/locations/{self.extra_loc.id}/",
            {"is_primary": True},
            format="json",
        )
        self.assertEqual(r_owner_promote.status_code, status.HTTP_200_OK, getattr(r_owner_promote, "data", ""))
        self.assertTrue(r_owner_promote.data["is_primary"])
        self.assertFalse(r_owner_promote.data["is_paused"])
        self.assertEqual(Location.all_objects.filter(tenant=self.tenant, is_primary=True).count(), 1)
