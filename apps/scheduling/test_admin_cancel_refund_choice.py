from datetime import timedelta
from decimal import Decimal
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import (
    Appointment,
    Booking,
    ClassSession,
    ClassTemplate,
    Location,
    Package,
    PackageType,
    Room,
)
from apps.users.models import User, UserProfile, UserRole


class AdminCancelRefundChoiceTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Refund Gym", subdomain="refund-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@refundgym.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.trainer = User.objects.create_user(
            email="trainer@refundgym.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, nickname="Trainer")

        self.member = User.objects.create_user(
            email="member@refundgym.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, nickname="Member")

        self.location = Location.all_objects.create(tenant=self.tenant, name="Main Studio", address="1 Main St")
        self.room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Room 1", capacity=10)
        self.template = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Pilates", duration_min=60, default_capacity=10
        )

        self.pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="10 Class Pack",
            price=Decimal("100.00"),
            credit_count=10,
            validity_days=30,
        )
        self.pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=self.member,
            package_type=self.pkg_type,
            credits_remaining=8,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.member_api = APIClient()
        self.member_api.force_authenticate(user=self.member)
        self.member_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def _make_session(self, hours_from_now, credit_cost=1):
        start = timezone.now() + timedelta(hours=hours_from_now)
        return ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=start,
            end_at=start + timedelta(minutes=60),
            capacity=10,
            credit_cost=credit_cost,
        )

    def test_admin_cancel_booking_respects_refund_credits_true_and_false(self):
        # 1. Late window (2h before start) + admin passes refund_credits=True -> refunded!
        late_session = self._make_session(hours_from_now=2, credit_cost=2)
        booking_late = Booking.all_objects.create(
            tenant=self.tenant,
            session=late_session,
            client=self.member,
            status="booked",
            credit_source=self.pkg,
            credits_used=2,
        )
        res_refund = self.owner_api.post(
            f"/api/v1/scheduling/bookings/{booking_late.id}/cancel/",
            {"refund_credits": True, "reason": "Admin courtesy refund"},
            format="json",
        )
        self.assertEqual(res_refund.status_code, 200, res_refund.data)
        self.assertTrue(res_refund.data["refunded"])
        self.assertEqual(res_refund.data["credits_refunded"], 2)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 10)  # 8 + 2

        # 2. Early window (48h before start) + admin passes refund_credits=False -> NOT refunded!
        early_session = self._make_session(hours_from_now=48, credit_cost=1)
        booking_early = Booking.all_objects.create(
            tenant=self.tenant,
            session=early_session,
            client=self.member,
            status="booked",
            credit_source=self.pkg,
            credits_used=1,
        )
        res_no_refund = self.owner_api.delete(
            f"/api/v1/scheduling/bookings/{booking_early.id}/?refund_credits=false"
        )
        self.assertEqual(res_no_refund.status_code, 200, res_no_refund.data)
        self.assertFalse(res_no_refund.data["refunded"])
        self.assertEqual(res_no_refund.data["credits_refunded"], 0)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 10)  # unchanged

        # 3. Client cannot override late-cancel policy with refund_credits=True
        late_session2 = self._make_session(hours_from_now=2, credit_cost=1)
        booking_client = Booking.all_objects.create(
            tenant=self.tenant,
            session=late_session2,
            client=self.member,
            status="booked",
            credit_source=self.pkg,
            credits_used=1,
        )
        res_client = self.member_api.post(
            f"/api/v1/scheduling/bookings/{booking_client.id}/cancel/",
            {"refund_credits": True},
            format="json",
        )
        self.assertEqual(res_client.status_code, 200, res_client.data)
        self.assertFalse(res_client.data["refunded"])
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 10)  # unchanged

    def test_admin_cancel_entire_session_respects_refund_credits_choice(self):
        # 1. Cancel session with refund_credits=True -> refunds actual credits_used (2)
        sess1 = self._make_session(hours_from_now=2, credit_cost=2)
        Booking.all_objects.create(
            tenant=self.tenant,
            session=sess1,
            client=self.member,
            status="booked",
            credit_source=self.pkg,
            credits_used=2,
        )
        r1 = self.owner_api.post(
            f"/api/v1/scheduling/sessions/{sess1.id}/cancel/",
            {"refund_credits": True},
            format="json",
        )
        self.assertEqual(r1.status_code, 200, r1.data)
        self.assertTrue(r1.data["refunded"])
        self.assertEqual(r1.data["bookings_refunded"], 1)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 10)  # 8 + 2

        # 2. Cancel session with refund_credits=False -> cancels booking without refund
        sess2 = self._make_session(hours_from_now=48, credit_cost=2)
        b2 = Booking.all_objects.create(
            tenant=self.tenant,
            session=sess2,
            client=self.member,
            status="booked",
            credit_source=self.pkg,
            credits_used=2,
        )
        r2 = self.owner_api.post(
            f"/api/v1/scheduling/sessions/{sess2.id}/cancel/",
            {"refund_credits": False},
            format="json",
        )
        self.assertEqual(r2.status_code, 200, r2.data)
        self.assertFalse(r2.data["refunded"])
        self.assertEqual(r2.data["bookings_refunded"], 0)
        b2.refresh_from_db()
        self.assertEqual(b2.status, "cancelled")
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 10)  # unchanged

    def test_admin_cancel_appointment_respects_refund_credits_choice(self):
        # 1. Late appointment + refund_credits=True -> refunded
        start_late = timezone.now() + timedelta(hours=2)
        appt_late = Appointment.all_objects.create(
            tenant=self.tenant,
            client=self.member,
            provider=self.trainer,
            location=self.location,
            room=self.room,
            start_at=start_late,
            end_at=start_late + timedelta(hours=1),
            status="scheduled",
            credit_source=self.pkg,
            credits_used=1,
        )
        r_yes = self.owner_api.post(
            f"/api/v1/scheduling/appointments/{appt_late.id}/cancel/",
            {"refund_credits": True},
            format="json",
        )
        self.assertEqual(r_yes.status_code, 200, r_yes.data)
        self.assertTrue(r_yes.data["refunded"])
        self.assertEqual(r_yes.data["credits_refunded"], 1)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 9)  # 8 + 1

        # 2. Early appointment + refund_credits=False -> NOT refunded
        start_early = timezone.now() + timedelta(hours=48)
        appt_early = Appointment.all_objects.create(
            tenant=self.tenant,
            client=self.member,
            provider=self.trainer,
            location=self.location,
            room=self.room,
            start_at=start_early,
            end_at=start_early + timedelta(hours=1),
            status="scheduled",
            credit_source=self.pkg,
            credits_used=1,
        )
        r_no = self.owner_api.post(
            f"/api/v1/scheduling/appointments/{appt_early.id}/cancel/",
            {"refund_credits": False},
            format="json",
        )
        self.assertEqual(r_no.status_code, 200, r_no.data)
        self.assertFalse(r_no.data["refunded"])
        self.assertEqual(r_no.data["credits_refunded"], 0)
        self.pkg.refresh_from_db()
        self.assertEqual(self.pkg.credits_remaining, 9)  # unchanged

    def test_client_notifications_include_reason_refund_status_and_work_on_repeated_cycles(self):
        from apps.notifications.models import NotificationInbox

        session = self._make_session(hours_from_now=48, credit_cost=1)

        # Cycle 1: Admin books on client's behalf, then Admin cancels with reason + refund_credits=True
        b1 = self.owner_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(session.id), "client": str(self.member.id)},
            format="json",
        )
        self.assertEqual(b1.status_code, 201, b1.data)
        booking_id = b1.data["id"]

        c1 = self.owner_api.post(
            f"/api/v1/scheduling/bookings/{booking_id}/cancel/",
            {"refund_credits": True, "reason": "Coach had an emergency"},
            format="json",
        )
        self.assertEqual(c1.status_code, 200, c1.data)

        notifs = list(
            NotificationInbox.all_objects.filter(recipient=self.member).order_by("created_at")
        )
        self.assertEqual(len(notifs), 2)
        self.assertEqual(notifs[0].title, "Booking Confirmed")
        self.assertEqual(notifs[1].title, "Booking Cancelled")
        self.assertIn("Coach had an emergency", notifs[1].body)
        self.assertIn("Your credits have been refunded.", notifs[1].body)
        self.assertEqual(notifs[1].action_payload.get("cancellation_reason"), "Coach had an emergency")
        self.assertTrue(notifs[1].action_payload.get("refunded"))

        # Cycle 2: Client re-books SAME session, then Admin cancels with reason + refund_credits=False
        b2 = self.member_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(session.id)},
            format="json",
        )
        self.assertEqual(b2.status_code, 201, b2.data)
        self.assertEqual(b2.data["id"], booking_id)  # Reuses same Booking row!

        c2 = self.owner_api.post(
            f"/api/v1/scheduling/bookings/{booking_id}/cancel/",
            {"refund_credits": False, "reason": "Late policy violation"},
            format="json",
        )
        self.assertEqual(c2.status_code, 200, c2.data)

        notifs = list(
            NotificationInbox.all_objects.filter(recipient=self.member).order_by("created_at")
        )
        self.assertEqual(len(notifs), 4)
        self.assertEqual(notifs[2].title, "Booking Confirmed")
        self.assertEqual(notifs[3].title, "Booking Cancelled")
        self.assertIn("Late policy violation", notifs[3].body)
        self.assertNotIn("refund", notifs[3].body.lower())
        self.assertFalse(notifs[3].action_payload.get("refunded"))

        # Cycle 3: Client re-books SAME session a 3rd time, then Client cancels (early -> auto-refund)
        b3 = self.member_api.post(
            "/api/v1/scheduling/bookings/",
            {"session": str(session.id)},
            format="json",
        )
        self.assertEqual(b3.status_code, 201, b3.data)

        c3 = self.member_api.delete(f"/api/v1/scheduling/bookings/{booking_id}/")
        self.assertEqual(c3.status_code, 200, c3.data)

        notifs = list(
            NotificationInbox.all_objects.filter(recipient=self.member).order_by("created_at")
        )
        self.assertEqual(len(notifs), 6)
        self.assertEqual(notifs[4].title, "Booking Confirmed")
        self.assertEqual(notifs[5].title, "Booking Cancelled")
        self.assertIn("Your credits have been refunded.", notifs[5].body)
        self.assertNotIn("Reason:", notifs[5].body)
