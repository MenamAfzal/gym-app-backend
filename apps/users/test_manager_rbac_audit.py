from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.client_assements.models import AssessmentSession
from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.food_logger.models import CustomMeal
from apps.scheduling.models import (
    Booking,
    ClassSession,
    ClassTemplate,
    Location,
    Room,
    StaffLocation,
)
from apps.users.models import (
    StaffRegistrationRequest,
    User,
    UserProfile,
    UserRole,
)
from apps.users.permission_service import PermissionService


class ManagerRBACSecurityAuditTestCase(TestCase):
    """
    Comprehensive OFF -> ON -> Revoke verification for every endpoint flagged in the
    isolated gym_manager RBAC security audit (Sections 1-5).
    """

    def setUp(self):
        self.tenant = Tenant.objects.create(name="Audit Gym", subdomain="audit-gym-rbac")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-audit@test.com", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, first_name="Owner", last_name="One")

        self.manager = User.objects.create_user(
            email="mgr-audit@test.com", password="Password123!", role=UserRole.GYM_MANAGER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.manager, first_name="Mgr", last_name="Isolated")

        self.trainer = User.objects.create_user(
            email="trainer-audit@test.com", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, first_name="Trainer", last_name="One")

        self.client_user = User.objects.create_user(
            email="client-audit@test.com", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.client_user, first_name="Client", last_name="One")

        self.location = Location.all_objects.create(tenant=self.tenant, name="Audit Loc", address="1 Main St")
        StaffLocation.all_objects.create(tenant=self.tenant, staff=self.manager, location=self.location)
        self.room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Room 1", capacity=10)
        self.template = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="HIIT", duration_min=45, default_capacity=10
        )
        now = timezone.now()
        self.session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=now + timedelta(days=2),
            end_at=now + timedelta(days=2, minutes=45),
            capacity=10,
            status="scheduled",
        )
        self.booking = Booking.all_objects.create(
            tenant=self.tenant,
            client=self.client_user,
            session=self.session,
            status="booked",
            credits_used=1,
        )
        self.assessment = AssessmentSession.objects.create(
            tenant=self.tenant,
            user=self.client_user,
            assigned_by=self.owner,
            user_level="beginner",
        )
        self.staff_req = StaffRegistrationRequest.all_objects.create(
            tenant=self.tenant,
            email="pending-staff@test.com",
            password_hash="pbkdf2_sha256$1$salt$hash",
            role=UserRole.TRAINER,
            first_name="Pending",
            last_name="Staff",
        )

        # Baseline: zero permissions
        PermissionService.update_policy(self.manager, self.tenant, permissions_data={}, has_full_access=False)

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.mgr_api = APIClient()
        self.mgr_api.force_authenticate(user=self.manager)
        self.mgr_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def _set_perms(self, perms):
        resp = self.owner_api.put(
            f"/api/v1/users/managers/{self.manager.id}/permissions/",
            {"has_full_access": False, "permissions": perms},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        if hasattr(self.manager, "_cached_manager_policy"):
            delattr(self.manager, "_cached_manager_policy")

    def test_section_1_critical_create_delete_bypasses_blocked_when_off(self):
        # DELETE assessment session -> 403 when OFF
        resp = self.mgr_api.delete(f"/api/v1/assesments/assessment-sessions/{self.assessment.id}/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(AssessmentSession.objects.filter(id=self.assessment.id).exists())

        # POST staff recipe -> 403 when OFF
        resp = self.mgr_api.post("/api/v1/food/staff-recipes/", {"category": "Breakfast"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Enable delete assessment -> succeeds (204)
        self._set_perms({"client_assessments": {"assessments": ["delete"]}})
        resp = self.mgr_api.delete(f"/api/v1/assesments/assessment-sessions/{self.assessment.id}/")
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)

    def test_section_2_all_14_get_view_bypasses_return_403_when_off_and_200_when_on(self):
        cases = [
            ("nutrition", "goals", "/api/v1/nutrition/goals/"),
            ("staff_users", "staff_requests", "/api/v1/staff-requests/"),
            ("payments", "transactions", "/api/v1/payments/tenant-ledgers/"),
            ("client_assessments", "assessments", "/api/v1/assesments/assessment-sessions/"),
            ("nutrition", "food_items", "/api/v1/food/get-all-foods/"),
            ("nutrition", "food_logs", "/api/v1/food/staff/food-logs/"),
            ("nutrition", "recipes", "/api/v1/food/staff-recipes/"),
            ("rewards", "points", "/api/v1/rewards/admin/wallets/"),
            ("rewards", "redemptions", "/api/v1/rewards/admin/redemptions/"),
            ("workout", "workouts", "/api/v1/workout/workouts/"),
            ("workout", "exercises", "/api/v1/workout/exercises/filter/"),
            ("workout", "workout_logs", "/api/v1/workout/staff/client-workout-logs/"),
            ("workout", "playlists", "/api/v1/workout/playlists/"),
            ("workout", "assignments", "/api/v1/workout/assignments/"),
        ]
        for app, res, url in cases:
            self._set_perms({})
            r_off = self.mgr_api.get(url)
            self.assertEqual(r_off.status_code, status.HTTP_403_FORBIDDEN, f"OFF {url} returned {r_off.status_code}")

            self._set_perms({app: {res: ["view"]}})
            r_on = self.mgr_api.get(url)
            self.assertEqual(r_on.status_code, status.HTTP_200_OK, f"ON {url} returned {r_on.status_code}: {getattr(r_on, 'data', '')}")

            self._set_perms({})
            r_rev = self.mgr_api.get(url)
            self.assertEqual(r_rev.status_code, status.HTTP_403_FORBIDDEN, f"Revoke {url} returned {r_rev.status_code}")

    def test_section_3_unauthorized_writes_return_403_before_serializer_validation(self):
        self._set_perms({})
        write_endpoints = [
            ("post", "/api/v1/scheduling/appointments/", {}),
            ("post", "/api/v1/scheduling/staff-assignments/", {}),
            ("post", "/api/v1/users/profiles/", {"role": "client"}),
            ("post", "/api/v1/users/profiles/", {"role": "trainer"}),
            ("post", "/api/v1/nutrition/goals/", {}),
            ("patch", "/api/v1/food/staff-recipie-update/", {}),
            ("post", "/api/v1/workout/staff/workouts/create/", {}),
            ("post", "/api/v1/workout/add-exercises/", {}),
            ("post", "/api/v1/workout/log-completion/", {}),
            ("post", "/api/v1/workout/playlists/", {}),
            ("post", "/api/v1/workout/assignments/", {}),
        ]
        for method, url, payload in write_endpoints:
            resp = getattr(self.mgr_api, method)(url, payload, format="json")
            self.assertEqual(
                resp.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Expected 403 (not 400) on {method.upper()} {url}, got {resp.status_code}: {getattr(resp, 'data', '')}",
            )

    def test_section_4_enabled_toggles_grant_access_and_revoke_denies(self):
        # 1. payments / gateways / view -> GET /api/v1/payments/connect/status/
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/payments/connect/status/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"payments": {"gateways": ["view"]}})
        with patch("apps.payments.payout_views.get_connect_account_status", return_value={"connected": False}):
            self.assertEqual(self.mgr_api.get("/api/v1/payments/connect/status/").status_code, status.HTTP_200_OK)

        # 2. payments / refunds / view -> GET /api/v1/payments/billing/refund-requests/
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/payments/billing/refund-requests/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"payments": {"refunds": ["view"]}})
        self.assertEqual(self.mgr_api.get("/api/v1/payments/billing/refund-requests/").status_code, status.HTTP_200_OK)

        # 3. nutrition / food_items / create -> POST /api/v1/food/custom-food/
        self._set_perms({})
        self.assertEqual(self.mgr_api.post("/api/v1/food/custom-food/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"nutrition": {"food_items": ["create"]}})
        r_food = self.mgr_api.post("/api/v1/food/custom-food/", {}, format="json")
        self.assertNotEqual(r_food.status_code, status.HTTP_403_FORBIDDEN)

        # 4. nutrition / meals -> GET/POST/PATCH/DELETE /api/v1/food/custom-meals/
        meal = CustomMeal.objects.create(user=self.manager, name="Oats", directions="Mix")
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/food/custom-meals/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"nutrition": {"meals": ["view", "create", "edit", "delete"]}})
        self.assertEqual(self.mgr_api.get("/api/v1/food/custom-meals/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.mgr_api.patch(f"/api/v1/food/custom-meals/{meal.id}/", {"name": "Oats 2"}, format="json").status_code, status.HTTP_200_OK)
        self.assertEqual(self.mgr_api.delete(f"/api/v1/food/custom-meals/{meal.id}/").status_code, status.HTTP_200_OK)

        # 5. rewards / points / grant_points -> POST /api/v1/rewards/admin/transactions/ (no longer 403)
        self._set_perms({})
        self.assertEqual(self.mgr_api.post("/api/v1/rewards/admin/transactions/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"rewards": {"points": ["grant_points"]}})
        self.assertNotEqual(self.mgr_api.post("/api/v1/rewards/admin/transactions/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)

        # 6. rewards / referrals / view, edit -> GET/PATCH /api/v1/rewards/referral-discount/config/
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/referral-discount/config/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"rewards": {"referrals": ["view", "edit"]}})
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/referral-discount/config/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.mgr_api.patch("/api/v1/rewards/referral-discount/config/", {"is_enabled": True}, format="json").status_code, status.HTTP_200_OK)

        # 7. rewards / rules & store_items
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/admin/rules/").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/admin/catalog/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"rewards": {"rules": ["view"], "store_items": ["view"]}})
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/admin/rules/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.mgr_api.get("/api/v1/rewards/admin/catalog/").status_code, status.HTTP_200_OK)

        # 8. scheduling / bookings / check_in -> POST /api/v1/scheduling/bookings/<id>/check_in/
        self._set_perms({})
        self.assertEqual(self.mgr_api.post(f"/api/v1/scheduling/bookings/{self.booking.id}/check_in/", format="json").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"scheduling": {"bookings": ["check_in"]}})
        r_ci = self.mgr_api.post(f"/api/v1/scheduling/bookings/{self.booking.id}/check_in/", format="json")
        self.assertNotEqual(r_ci.status_code, status.HTTP_403_FORBIDDEN, getattr(r_ci, "data", ""))

        # 9. scheduling / sessions / cancel_session -> PATCH /api/v1/scheduling/sessions/<id>/ without edit
        self._set_perms({})
        self.assertEqual(
            self.mgr_api.patch(f"/api/v1/scheduling/sessions/{self.session.id}/", {"status": "cancelled"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self._set_perms({"scheduling": {"sessions": ["cancel_session"]}})
        # Non-cancel edit must still be 403
        self.assertEqual(
            self.mgr_api.patch(f"/api/v1/scheduling/sessions/{self.session.id}/", {"capacity": 20}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        # Cancel via PATCH succeeds without edit
        r_cancel = self.mgr_api.patch(f"/api/v1/scheduling/sessions/{self.session.id}/", {"status": "cancelled"}, format="json")
        self.assertEqual(r_cancel.status_code, status.HTTP_200_OK, getattr(r_cancel, "data", ""))

        # 10. socialnetwork / moderation / view, moderate -> GET /api/v1/socialnetwork/admin/reports/
        self._set_perms({})
        self.assertEqual(self.mgr_api.get("/api/v1/socialnetwork/admin/reports/").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"socialnetwork": {"moderation": ["view"]}})
        self.assertEqual(self.mgr_api.get("/api/v1/socialnetwork/admin/reports/").status_code, status.HTTP_200_OK)

        # 11. staff_users / staff_requests / reject, delete
        self._set_perms({})
        self.assertEqual(self.mgr_api.post(f"/api/v1/staff-requests/{self.staff_req.id}/reject/", {}, format="json").status_code, status.HTTP_403_FORBIDDEN)
        self._set_perms({"staff_users": {"staff_requests": ["reject", "delete"]}})
        r_rej = self.mgr_api.post(f"/api/v1/staff-requests/{self.staff_req.id}/reject/", {"rejection_reason": "No"}, format="json")
        self.assertEqual(r_rej.status_code, status.HTTP_200_OK, getattr(r_rej, "data", ""))
        r_del = self.mgr_api.delete(f"/api/v1/staff-requests/{self.staff_req.id}/")
        self.assertEqual(r_del.status_code, status.HTTP_204_NO_CONTENT, getattr(r_del, "data", ""))

    def test_section_5_stability_malformed_json_and_assessment_post(self):
        # Malformed non-dict JSON on PUT /api/v1/users/managers/<id>/permissions/ -> 400 (not 500)
        resp = self.owner_api.put(
            f"/api/v1/users/managers/{self.manager.id}/permissions/",
            data='"not-a-dict"',
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST, getattr(resp, "data", ""))

        # POST /api/v1/assesments/assessment-sessions/ with zero permissions -> 403 (not 500)
        self._set_perms({})
        resp_assess = self.mgr_api.post("/api/v1/assesments/assessment-sessions/", {}, format="json")
        self.assertEqual(resp_assess.status_code, status.HTTP_403_FORBIDDEN)

        # With create permission ON and missing user -> safe 400 (not 500)
        self._set_perms({"client_assessments": {"assessments": ["create"]}})
        resp_bad = self.mgr_api.post("/api/v1/assesments/assessment-sessions/", {}, format="json")
        self.assertEqual(resp_bad.status_code, status.HTTP_400_BAD_REQUEST)
