from datetime import datetime, timedelta, timezone as dt_timezone

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import ClassSession, ClassTemplate, Location, Room
from apps.users.models import User, UserProfile, UserRole


class DynamicAvailabilitySlotTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Slot Gym", subdomain="slot-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@slotgym.test",
            password="Password123!",
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.trainer = User.objects.create_user(
            email="trainer@slotgym.test",
            password="Password123!",
            role=UserRole.TRAINER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.trainer, nickname="Coach")

        self.location = Location.all_objects.create(
            tenant=self.tenant, name="Main", address="123 St"
        )

        self.client = APIClient()
        self.client.force_authenticate(user=self.owner)

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_30_minute_dynamic_slots_created_and_returned(self):
        today = timezone.now().date()
        today_str = today.isoformat()

        # Create a 2-hour availability window with 30-minute slot duration (via alias `slot_duration`)
        create_resp = self.client.post(
            "/api/v1/scheduling/staff-availability/",
            {
                "staff": str(self.trainer.id),
                "location": str(self.location.id),
                "weekday_or_date": today_str,
                "start_time": "09:00:00",
                "end_time": "11:00:00",
                "slot_duration": "30 min",
                "is_blackout": False,
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.data)
        self.assertEqual(create_resp.data["slot_duration_minutes"], 30)
        self.assertEqual(create_resp.data["duration_min"], 30)
        avail_id = create_resp.data["id"]

        # Fetch availability WITHOUT duration query param -> must generate 4 x 30-min slots (NOT 2 x 60-min)
        slots_resp = self.client.get(
            f"/api/v1/scheduling/appointments/availability/?provider={self.trainer.id}"
        )
        self.assertEqual(slots_resp.status_code, 200, slots_resp.data)
        slots = slots_resp.data["availability"]
        self.assertEqual(len(slots), 4)
        for s in slots:
            self.assertEqual(s["duration_min"], 30)
            self.assertEqual(s["slot_duration_minutes"], 30)

        # Update to 45-minute slots via PATCH -> 09:00-11:00 produces 2 x 45-min slots (09:00-09:45, 09:45-10:30)
        patch_resp = self.client.patch(
            f"/api/v1/scheduling/staff-availability/{avail_id}/",
            {"slot_duration_minutes": 45},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.data)
        self.assertEqual(patch_resp.data["slot_duration_minutes"], 45)

        slots_45 = self.client.get(
            f"/api/v1/scheduling/appointments/availability/?provider={self.trainer.id}"
        ).data["availability"]
        self.assertEqual(len(slots_45), 2)
        self.assertEqual(slots_45[0]["duration_min"], 45)

        # Query param override (?duration_min=15) still works -> 8 x 15-min slots
        slots_15 = self.client.get(
            f"/api/v1/scheduling/appointments/availability/?provider={self.trainer.id}&duration_min=15"
        ).data["availability"]
        self.assertEqual(len(slots_15), 8)
        self.assertEqual(slots_15[0]["duration_min"], 15)

    def test_working_hours_update_and_delete_independent_of_scheduled_class_sessions(self):
        target_date = (timezone.now() + timedelta(days=3)).date()
        room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Studio 1", capacity=10)
        tpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Morning Yoga", duration_min=60, default_capacity=10
        )
        sess_start = datetime(target_date.year, target_date.month, target_date.day, 10, 0, tzinfo=dt_timezone.utc)
        sess_end = sess_start + timedelta(hours=1)
        session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=tpl,
            room=room,
            staff=self.trainer,
            start_at=sess_start,
            end_at=sess_end,
            capacity=10,
            status="scheduled",
        )

        # Create working hours covering 09:00 - 17:00 on that date
        create_resp = self.client.post(
            "/api/v1/scheduling/staff-availability/",
            {
                "staff": str(self.trainer.id),
                "location": str(self.location.id),
                "weekday_or_date": target_date.isoformat(),
                "start_time": "09:00:00",
                "end_time": "17:00:00",
                "is_blackout": False,
            },
            format="json",
        )
        self.assertEqual(create_resp.status_code, 201, create_resp.data)
        avail_id = create_resp.data["id"]

        # 1. Updating working hours so it no longer covers 10:00-11:00 must succeed and keep session intact
        patch_resp = self.client.patch(
            f"/api/v1/scheduling/staff-availability/{avail_id}/",
            {"start_time": "13:00:00", "end_time": "17:00:00"},
            format="json",
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.data)
        session.refresh_from_db()
        self.assertEqual(session.status, "scheduled")

        # 2. Deleting working hours must succeed and keep session intact
        del_resp = self.client.delete(f"/api/v1/scheduling/staff-availability/{avail_id}/")
        self.assertEqual(del_resp.status_code, 204, getattr(del_resp, "data", ""))
        session.refresh_from_db()
        self.assertEqual(session.status, "scheduled")

        # 3. Adding a BLACKOUT overlapping the scheduled class session must still be blocked
        blackout_resp = self.client.post(
            "/api/v1/scheduling/staff-availability/",
            {
                "staff": str(self.trainer.id),
                "location": str(self.location.id),
                "weekday_or_date": target_date.isoformat(),
                "start_time": "09:30:00",
                "end_time": "11:30:00",
                "is_blackout": True,
            },
            format="json",
        )
        self.assertEqual(blackout_resp.status_code, 400, blackout_resp.data)
        self.assertIn("Cannot add blackout", str(blackout_resp.data))
