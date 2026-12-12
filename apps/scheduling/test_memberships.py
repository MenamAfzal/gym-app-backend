from datetime import timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.event_services import cancel_enrollment, enroll_client
from apps.scheduling.models import (
    ClassSession,
    ClassTemplate,
    Event,
    Location,
    Package,
    Room,
    StaffAvailability,
)
from apps.users.models import User, UserProfile, UserRole


class MembershipEntitlementsTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Membership Gym", subdomain="membership-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@memgym.test",
            password="Password123!",
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.trainer = User.objects.create_user(
            email="coach@memgym.test",
            password="Password123!",
            role=UserRole.TRAINER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.trainer, nickname="Coach")

        self.client_user = User.objects.create_user(
            email="member@memgym.test",
            password="Password123!",
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.client_user, nickname="Member")

        self.location = Location.all_objects.create(
            tenant=self.tenant, name="Studio A", address="10 Main St"
        )
        self.room = Room.all_objects.create(
            tenant=self.tenant, location=self.location, name="Room 1", capacity=10
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.member_api = APIClient()
        self.member_api.force_authenticate(user=self.client_user)
        self.member_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_membership_classes_appointments_events_deduct_refund_and_refill(self):
        # 1. Gym Owner creates a Membership Plan: 2 classes, 1 appointment, 1 event
        plan_resp = self.owner_api.post(
            "/api/v1/scheduling/memberships/",
            {
                "location": str(self.location.id),
                "name": "Gold All-Access Membership",
                "description": "2 classes, 1 PT appointment, and 1 workshop per month",
                "class_credits": 2,
                "appointment_credits": 1,
                "event_credits": 1,
                "price": "99.00",
                "validity_days": 30,
                "billing_cycle": "monthly",
            },
            format="json",
        )
        self.assertEqual(plan_resp.status_code, 201, plan_resp.data)
        self.assertEqual(plan_resp.data["service_type"], "membership")
        self.assertEqual(plan_resp.data["class_credits"], 2)
        self.assertEqual(plan_resp.data["appointment_credits"], 1)
        self.assertEqual(plan_resp.data["event_credits"], 1)
        plan_id = plan_resp.data["id"]

        # 2. Assign membership to client
        assign_resp = self.owner_api.post(
            "/api/v1/scheduling/client-memberships/",
            {"client": str(self.client_user.id), "package_type": plan_id},
            format="json",
        )
        self.assertEqual(assign_resp.status_code, 201, assign_resp.data)
        mem_id = assign_resp.data["id"]
        self.assertEqual(assign_resp.data["class_credits_remaining"], 2)
        self.assertEqual(assign_resp.data["appointment_credits_remaining"], 1)
        self.assertEqual(assign_resp.data["event_credits_remaining"], 1)

        # Client checks combined balance
        bal = self.member_api.get("/api/v1/scheduling/client-memberships/my-balance/")
        self.assertEqual(bal.status_code, 200)
        self.assertEqual(bal.data["classes"]["remaining"], 2)
        self.assertEqual(bal.data["appointments"]["remaining"], 1)
        self.assertEqual(bal.data["events"]["remaining"], 1)

        # 3. Book a Class -> deducts ONLY class_credits_remaining (2 -> 1), then cancel -> refunds (1 -> 2)
        tmpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Pilates", duration_min=50, default_capacity=10
        )
        future_start = timezone.now() + timedelta(days=3)
        session = ClassSession.all_objects.create(
            tenant=self.tenant, template=tmpl, room=self.room, staff=self.trainer,
            start_at=future_start, end_at=future_start + timedelta(minutes=50), capacity=10, credit_cost=1,
        )
        b_resp = self.member_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(session.id)},
            format="json",
        )
        self.assertEqual(b_resp.status_code, 201, b_resp.data)
        pkg = Package.all_objects.get(id=mem_id)
        self.assertEqual(pkg.class_credits_remaining, 1)
        self.assertEqual(pkg.appointment_credits_remaining, 1)
        self.assertEqual(pkg.event_credits_remaining, 1)

        cancel_b = self.member_api.delete(f"/api/v1/scheduling/bookings/{b_resp.data['id']}/")
        self.assertEqual(cancel_b.status_code, 200, cancel_b.data)
        pkg.refresh_from_db()
        self.assertEqual(pkg.class_credits_remaining, 2)

        # 4. Book an Appointment -> deducts ONLY appointment_credits_remaining (1 -> 0), then cancel -> refunds (0 -> 1)
        appt_day = (timezone.now() + timedelta(days=4)).date()
        StaffAvailability.all_objects.create(
            tenant=self.tenant, staff=self.trainer, location=self.location,
            weekday_or_date=appt_day.isoformat(), start_time="09:00:00", end_time="17:00:00",
        )
        appt_start = timezone.make_aware(
            timezone.datetime.combine(appt_day, timezone.datetime.strptime("10:00:00", "%H:%M:%S").time())
        )
        a_resp = self.member_api.post(
            "/api/v1/scheduling/appointments/",
            {
                "provider": str(self.trainer.id),
                "location": str(self.location.id),
                "start_at": appt_start.isoformat(),
                "end_at": (appt_start + timedelta(hours=1)).isoformat(),
            },
            format="json",
        )
        self.assertEqual(a_resp.status_code, 201, a_resp.data)
        pkg.refresh_from_db()
        self.assertEqual(pkg.appointment_credits_remaining, 0)
        self.assertEqual(pkg.class_credits_remaining, 2)

        cancel_a = self.member_api.post(f"/api/v1/scheduling/appointments/{a_resp.data['id']}/cancel/")
        self.assertEqual(cancel_a.status_code, 200, cancel_a.data)
        pkg.refresh_from_db()
        self.assertEqual(pkg.appointment_credits_remaining, 1)

        # 5. Enroll in Paid Event -> deducts ONLY event_credits_remaining (1 -> 0), then cancel -> refunds (0 -> 1)
        ev_start = timezone.now() + timedelta(days=5)
        event = Event.all_objects.create(
            tenant=self.tenant, location=self.location, title="Weekend Mobility Workshop",
            start_at=ev_start, end_at=ev_start + timedelta(hours=2),
            capacity=10, is_free=False, credits_required=1, status="published",
        )
        enr, _ = enroll_client(tenant=self.tenant, event_id=event.id, client=self.client_user)
        pkg.refresh_from_db()
        self.assertEqual(pkg.event_credits_remaining, 0)
        self.assertEqual(pkg.class_credits_remaining, 2)

        cancel_enrollment(enrollment_id=enr.id, user=self.client_user, reason="Changed plans")
        pkg.refresh_from_db()
        self.assertEqual(pkg.event_credits_remaining, 1)

        # 6. Renewal refill restores all 3 balances cleanly
        pkg.class_credits_remaining = 0
        pkg.appointment_credits_remaining = 0
        pkg.event_credits_remaining = 0
        pkg.save()
        fields = pkg.refill_entitlements()
        pkg.save(update_fields=fields)
        pkg.refresh_from_db()
        self.assertEqual(pkg.class_credits_remaining, 2)
        self.assertEqual(pkg.appointment_credits_remaining, 1)
        self.assertEqual(pkg.event_credits_remaining, 1)

    def test_unlimited_classes_membership_never_deducts(self):
        plan_resp = self.owner_api.post(
            "/api/v1/scheduling/memberships/",
            {
                "location": str(self.location.id),
                "name": "Unlimited Classes VIP",
                "unlimited_classes": True,
                "appointment_credits": 0,
                "event_credits": 0,
                "price": "149.00",
                "validity_days": 30,
                "billing_cycle": "monthly",
            },
            format="json",
        )
        self.assertEqual(plan_resp.status_code, 201, plan_resp.data)

        assign_resp = self.owner_api.post(
            "/api/v1/scheduling/client-memberships/",
            {"client": str(self.client_user.id), "package_type": plan_resp.data["id"]},
            format="json",
        )
        self.assertEqual(assign_resp.status_code, 201, assign_resp.data)

        bal = self.member_api.get("/api/v1/scheduling/client-memberships/my-balance/")
        self.assertTrue(bal.data["classes"]["unlimited"])
        self.assertIsNone(bal.data["classes"]["remaining"])

        tmpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="HIIT", duration_min=45, default_capacity=10
        )
        future_start = timezone.now() + timedelta(days=3)
        session = ClassSession.all_objects.create(
            tenant=self.tenant, template=tmpl, room=self.room, staff=self.trainer,
            start_at=future_start, end_at=future_start + timedelta(minutes=45), capacity=10, credit_cost=1,
        )
        b_resp = self.member_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(session.id)},
            format="json",
        )
        self.assertEqual(b_resp.status_code, 201, b_resp.data)

    def test_freeze_reason_returned_in_client_and_admin_package_apis(self):
        plan_resp = self.owner_api.post(
            "/api/v1/scheduling/memberships/",
            {
                "location": str(self.location.id),
                "name": "Standard Monthly",
                "class_credits": 10,
                "price": "80.00",
                "validity_days": 30,
                "billing_cycle": "monthly",
            },
            format="json",
        )
        self.assertEqual(plan_resp.status_code, 201, plan_resp.data)
        assign_resp = self.owner_api.post(
            "/api/v1/scheduling/client-memberships/",
            {"client": str(self.client_user.id), "package_type": plan_resp.data["id"]},
            format="json",
        )
        self.assertEqual(assign_resp.status_code, 201, assign_resp.data)
        pkg_id = assign_resp.data["id"]

        # Not frozen initially -> is_frozen=False, freeze_reason=None
        self.assertFalse(assign_resp.data["is_frozen"])
        self.assertIsNone(assign_resp.data["freeze_reason"])

        # Admin freezes package with a reason
        freeze_resp = self.owner_api.post(
            f"/api/v1/payments/packages/{pkg_id}/freeze/",
            {"reason": "Medical recovery"},
            format="json",
        )
        self.assertEqual(freeze_resp.status_code, 200, freeze_resp.data)

        # 1. Client App: my-active-packages returns frozen status + exact freeze_reason
        client_pkgs = self.member_api.get("/api/v1/scheduling/packages/my-active-packages/")
        self.assertEqual(client_pkgs.status_code, 200)
        self.assertEqual(len(client_pkgs.data), 1)
        self.assertEqual(client_pkgs.data[0]["status"], "frozen")
        self.assertTrue(client_pkgs.data[0]["is_frozen"])
        self.assertEqual(client_pkgs.data[0]["freeze_reason"], "Medical recovery")

        # 2. Gym Admin Portal: package details endpoint returns saved freeze_reason
        admin_detail = self.owner_api.get(f"/api/v1/scheduling/packages/{pkg_id}/")
        self.assertEqual(admin_detail.status_code, 200)
        self.assertEqual(admin_detail.data["status"], "frozen")
        self.assertTrue(admin_detail.data["is_frozen"])
        self.assertEqual(admin_detail.data["freeze_reason"], "Medical recovery")

        # 3. Gym Admin Portal: clients-detailed-scheduling returns saved freeze_reason
        admin_client = self.owner_api.get(
            f"/api/v1/users/profiles/clients-detailed-scheduling/?id={self.client_user.id}"
        )
        self.assertEqual(admin_client.status_code, 200)
        pkg_in_client = admin_client.data["results"][0]["packages"][0]
        self.assertEqual(pkg_in_client["status"], "frozen")
        self.assertTrue(pkg_in_client["is_frozen"])
        self.assertEqual(pkg_in_client["freeze_reason"], "Medical recovery")

        # 4. After unfreeze -> is_frozen=False, freeze_reason=None
        self.assertEqual(self.owner_api.post(f"/api/v1/payments/packages/{pkg_id}/unfreeze/").status_code, 200)
        after_detail = self.owner_api.get(f"/api/v1/scheduling/packages/{pkg_id}/")
        self.assertEqual(after_detail.data["status"], "active")
        self.assertFalse(after_detail.data["is_frozen"])
        self.assertIsNone(after_detail.data["freeze_reason"])
