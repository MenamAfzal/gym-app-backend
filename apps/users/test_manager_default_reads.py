from datetime import timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import (
    ClassSession,
    ClassTemplate,
    Event,
    Location,
    Package,
    PackageType,
    Room,
    StaffLocation,
)
from apps.support.models import Ticket
from apps.users.models import User, UserProfile, UserRole
from apps.users.permission_service import PermissionService


class ManagerDefaultReadAPIsTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Default Reads Gym", subdomain="default-reads-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@defreads.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.manager = User.objects.create_user(
            email="manager@defreads.test", password="Password123!", role=UserRole.GYM_MANAGER, tenant=self.tenant
        )
        self.location = Location.all_objects.create(tenant=self.tenant, name="NYC Studio", address="100 Main St")
        UserProfile.objects.create(user=self.manager, nickname="Manager", primary_location=self.location)
        StaffLocation.all_objects.create(tenant=self.tenant, staff=self.manager, location=self.location)
        # Manager starts with ZERO explicit permissions
        PermissionService.update_policy(self.manager, self.tenant, permissions_data={}, has_full_access=False)

        self.trainer = User.objects.create_user(
            email="trainer@defreads.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, nickname="Trainer", primary_location=self.location)
        StaffLocation.all_objects.create(tenant=self.tenant, staff=self.trainer, location=self.location)

        self.client_user = User.objects.create_user(
            email="client@defreads.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.client_user, nickname="Client", primary_location=self.location)

        self.room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Room 1", capacity=10)
        self.template = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="HIIT", duration_min=45, default_capacity=10
        )
        start = timezone.now() + timedelta(days=1)
        self.session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=start,
            end_at=start + timedelta(minutes=45),
            capacity=10,
        )
        self.pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="10 Class Pack",
            price=Decimal("99.00"),
            credit_count=10,
            validity_days=30,
        )
        self.package = Package.all_objects.create(
            tenant=self.tenant,
            client=self.client_user,
            package_type=self.pkg_type,
            credits_remaining=10,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
        )
        self.event = Event.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            title="Mobility Workshop",
            start_at=start,
            end_at=start + timedelta(hours=2),
            capacity=15,
            is_free=True,
        )
        self.ticket = Ticket.all_objects.create(
            tenant=self.tenant,
            created_by=self.owner,
            title="Equipment issue",
            description="Treadmill #2",
        )

        self.mgr_api = APIClient()
        self.mgr_api.force_authenticate(user=self.manager)
        self.mgr_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_all_required_read_endpoints_allowed_by_default_for_manager(self):
        read_urls = [
            # Shared lookups
            "/api/v1/scheduling/locations/",
            f"/api/v1/scheduling/locations/{self.location.id}/",
            "/api/v1/users/profiles/",
            f"/api/v1/users/profiles/{self.client_user.id}/",
            "/api/v1/users/managers/my-permissions/",
            "/api/v1/payments/billing/subscription/",
            "/api/v1/notifications/inbox/",
            "/api/v1/notifications/inbox/unread-count/",
            # Schedule
            "/api/v1/scheduling/sessions/",
            f"/api/v1/scheduling/sessions/{self.session.id}/",
            f"/api/v1/scheduling/sessions/{self.session.id}/eligible-substitutes/",
            "/api/v1/scheduling/staff-availability/",
            "/api/v1/scheduling/class-templates/",
            f"/api/v1/scheduling/class-templates/{self.template.id}/",
            "/api/v1/scheduling/class-subtypes/",
            "/api/v1/scheduling/rooms/",
            f"/api/v1/scheduling/rooms/{self.room.id}/",
            "/api/v1/scheduling/layouts/",
            "/api/v1/scheduling/recurrence-rules/",
            f"/api/v1/scheduling/zoom/?session={self.session.id}",
            # Packages & pricing
            "/api/v1/scheduling/package-types/",
            f"/api/v1/scheduling/package-types/{self.pkg_type.id}/",
            "/api/v1/scheduling/package-types/stats/",
            "/api/v1/scheduling/memberships/",
            "/api/v1/scheduling/packages/",
            # Other page reads
            "/api/v1/scheduling/modalities/",
            "/api/v1/scheduling/workshops/",
            f"/api/v1/scheduling/workshops/{self.event.id}/",
            f"/api/v1/scheduling/workshops/{self.event.id}/roster/",
            "/api/v1/scheduling/appointments/",
            "/api/v1/scheduling/waitlist/",
            "/api/v1/scheduling/substitute-requests/",
            "/api/v1/scheduling/staff-locations/",
            "/api/v1/scheduling/staff-attendance/",
            "/api/v1/scheduling/booking-settings/",
            "/api/v1/users/profiles/clients-detailed-scheduling/",
            f"/api/v1/users/profiles/{self.client_user.id}/detailed-scheduling/",
            "/api/v1/reports/",
            "/api/v1/reports/operating-performance/",
            "/api/v1/reports/cancelled-members/",
            "/api/v1/reports/payroll/",
            "/api/v1/crm/config/",
            "/api/v1/support/tickets/",
            f"/api/v1/support/tickets/{self.ticket.id}/",
            "/api/v1/platform/billing/referrals/",
        ]

        for url in read_urls:
            resp = self.mgr_api.get(url)
            self.assertNotEqual(
                resp.status_code,
                status.HTTP_403_FORBIDDEN,
                f"Manager received 403 on default read endpoint {url}: {getattr(resp, 'data', '')}",
            )
            self.assertEqual(
                resp.status_code,
                status.HTTP_200_OK,
                f"Expected 200 on {url}, got {resp.status_code}: {getattr(resp, 'data', '')}",
            )

    def test_catalog_removes_default_view_permissions_and_keeps_actions(self):
        resp = self.owner_api.get("/api/v1/users/permissions/catalog/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        catalog = resp.data

        # Scheduling resources no longer expose 'view'
        for res_key, res_data in catalog["scheduling"]["resources"].items():
            self.assertNotIn("view", res_data["actions"], f"Unexpected 'view' in scheduling.{res_key}")
        self.assertNotIn("reports", catalog["scheduling"]["resources"])

        # Packages include freeze, unfreeze, cancel alongside create/edit/delete
        self.assertEqual(
            set(catalog["scheduling"]["resources"]["packages"]["actions"]),
            {"create", "edit", "delete", "freeze", "unfreeze", "cancel"},
        )
        # Support tickets, staff_users.staff/clients, payments.billing/subscriptions no longer expose 'view'
        self.assertNotIn("view", catalog["support"]["resources"]["tickets"]["actions"])
        self.assertNotIn("view", catalog["staff_users"]["resources"]["staff"]["actions"])
        self.assertNotIn("view", catalog["staff_users"]["resources"]["clients"]["actions"])
        self.assertNotIn("view", catalog["payments"]["resources"]["billing"]["actions"])
        self.assertNotIn("view", catalog["payments"]["resources"]["subscriptions"]["actions"])

    def test_package_freeze_unfreeze_cancel_are_owner_controlled_for_managers(self):
        # Without grants -> 403
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/packages/{self.package.id}/freeze/", {"reason": "Travel"}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/packages/{self.package.id}/cancel/", format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # Owner grants freeze, unfreeze, cancel
        PermissionService.update_policy(
            self.manager,
            self.tenant,
            permissions_data={"scheduling": {"packages": ["freeze", "unfreeze", "cancel"]}},
            has_full_access=False,
        )
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/packages/{self.package.id}/freeze/", {"reason": "Travel"}, format="json").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/packages/{self.package.id}/unfreeze/", format="json").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/packages/{self.package.id}/cancel/", format="json").status_code,
            status.HTTP_200_OK,
        )

    def test_billing_actions_remain_owner_controlled(self):
        # Without billing/subscription edit permission -> 403
        self.assertEqual(
            self.mgr_api.post("/api/v1/payments/billing/checkout/", {}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.mgr_api.post("/api/v1/payments/billing/subscription/cancel/", {}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.mgr_api.post(f"/api/v1/payments/billing/payments/{self.package.id}/refund-request/", {}, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_manager_with_sessions_create_can_create_single_and_recurring_sessions(self):
        start_dt = (timezone.now() + timedelta(days=5)).replace(hour=10, minute=0, second=0, microsecond=0)
        end_dt = start_dt + timedelta(hours=1)
        single_payload = {
            "template": str(self.template.id),
            "room": str(self.room.id),
            "staff": str(self.trainer.id),
            "start_at": start_dt.isoformat(),
            "end_at": end_dt.isoformat(),
            "capacity": 10,
        }
        rule_start = (timezone.now() + timedelta(days=10)).date()
        rule_end = rule_start + timedelta(days=7)
        weekday = rule_start.strftime("%A").lower()
        recurring_payload = {
            "template": str(self.template.id),
            "room": str(self.room.id),
            "staff": str(self.trainer.id),
            "days_of_week": [weekday],
            "start_time": "14:00:00",
            "start_date": rule_start.isoformat(),
            "end_date": rule_end.isoformat(),
        }

        # 1. Without scheduling.sessions.create -> 403 on both single & recurring session creation
        self.assertEqual(
            self.mgr_api.post("/api/v1/scheduling/sessions/", single_payload, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self.mgr_api.post("/api/v1/scheduling/recurrence-rules/", recurring_payload, format="json").status_code,
            status.HTTP_403_FORBIDDEN,
        )

        # 2. With ONLY scheduling.sessions.create (no scheduling.classes permission) -> 201 on both
        PermissionService.update_policy(
            self.manager,
            self.tenant,
            permissions_data={"scheduling": {"sessions": ["create"]}},
            has_full_access=False,
        )
        resp_single = self.mgr_api.post("/api/v1/scheduling/sessions/", single_payload, format="json")
        self.assertEqual(resp_single.status_code, status.HTTP_201_CREATED, resp_single.data)

        resp_recurring = self.mgr_api.post("/api/v1/scheduling/recurrence-rules/", recurring_payload, format="json")
        self.assertEqual(resp_recurring.status_code, status.HTTP_201_CREATED, resp_recurring.data)
