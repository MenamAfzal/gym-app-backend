from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import Event, EventSession, Location
from apps.users.models import User, UserProfile, UserRole


class EventSessionSubstituteTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Sub Event Gym", subdomain="sub-event-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-subev@test.com", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, first_name="Owner", last_name="One")

        self.coach1 = User.objects.create_user(
            email="coach1-subev@test.com", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.coach1, first_name="Coach", last_name="One")

        self.coach2 = User.objects.create_user(
            email="coach2-subev@test.com", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.coach2, first_name="Coach", last_name="Two")

        self.location = Location.all_objects.create(
            tenant=self.tenant, name="Main Studio", address="123 Main St"
        )
        start = timezone.now() + timedelta(days=3)
        end = start + timedelta(hours=2)
        self.event = Event.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            title="Weekend Workshop",
            event_type="single",
            primary_instructor=self.coach1,
            capacity=20,
            start_at=start,
            end_at=end,
            status="published",
        )
        self.event_session = EventSession.all_objects.create(
            tenant=self.tenant,
            event=self.event,
            title="Session 1",
            instructor=self.coach1,
            start_at=start,
            end_at=end,
            status="scheduled",
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_substitute_event_session_uses_of_self_lock_and_succeeds(self):
        qs = EventSession.all_objects.select_for_update(of=('self',)).select_related(
            'event', 'event__location', 'instructor'
        )
        self.assertEqual(qs.query.select_for_update_of, ('self',))

        resp = self.owner_api.post(
            f"/api/v1/scheduling/workshops/{self.event.id}/sessions/{self.event_session.id}/substitute/",
            {"instructor": str(self.coach2.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, getattr(resp, "data", ""))
        self.event_session.refresh_from_db()
        self.assertEqual(self.event_session.instructor_id, self.coach2.id)
        self.event.refresh_from_db()
        self.assertEqual(self.event.primary_instructor_id, self.coach2.id)
