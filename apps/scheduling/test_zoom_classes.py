from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import ClassSession, ClassTemplate, Location, Room, ZoomClass
from apps.users.models import User, UserProfile, UserRole


class ZoomClassAndSessionMeetingLinkTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Zoom Studio", subdomain="zoom-studio")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@zoom.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.trainer = User.objects.create_user(
            email="coach@zoom.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, nickname="Coach")

        self.member = User.objects.create_user(
            email="member@zoom.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, nickname="Member")

        self.location = Location.all_objects.create(tenant=self.tenant, name="Studio NYC", address="100 Main St")
        self.room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Room A", capacity=12)
        self.template = ClassTemplate.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="Virtual Pilates",
            duration_min=60,
            default_capacity=12,
        )
        start = timezone.now() + timedelta(days=1)
        self.session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=start,
            end_at=start + timedelta(minutes=60),
            capacity=12,
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.trainer_api = APIClient()
        self.trainer_api.force_authenticate(user=self.trainer)
        self.trainer_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.member_api = APIClient()
        self.member_api.force_authenticate(user=self.member)
        self.member_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_zoom_link_only_crud_and_member_read(self):
        # 1. Portal creates link-only Zoom record (empty meeting id and passcode)
        r_create = self.owner_api.post(
            "/api/v1/scheduling/zoom/",
            {
                "session": str(self.session.id),
                "link": "https://zoom.us/j/123456789",
                "zoom_meeting_id": "",
                "passcode": "",
            },
            format="json",
        )
        self.assertEqual(r_create.status_code, 201, r_create.data)
        zoom_id = r_create.data["id"]
        self.assertEqual(r_create.data["link"], "https://zoom.us/j/123456789")
        self.assertEqual(r_create.data["zoom_meeting_id"], "")
        self.assertEqual(r_create.data["passcode"], "")

        # 2. Portal reads GET /scheduling/zoom/?session=<id> (root alias & v1)
        r_list = self.owner_api.get(f"/scheduling/zoom/?session={self.session.id}")
        self.assertEqual(r_list.status_code, 200, r_list.data)
        items = r_list.data["results"] if isinstance(r_list.data, dict) else r_list.data
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], zoom_id)

        # 3. Portal updates only link via PATCH /scheduling/zoom/{id}/
        r_patch = self.owner_api.patch(
            f"/api/v1/scheduling/zoom/{zoom_id}/",
            {"link": "https://meet.google.com/abc-defg-hij"},
            format="json",
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.data)
        self.assertEqual(r_patch.data["link"], "https://meet.google.com/abc-defg-hij")

        # 4. Member app reads session and sees zoom_class.link & meeting_link
        r_member = self.member_api.get(f"/api/v1/scheduling/sessions/{self.session.id}/")
        self.assertEqual(r_member.status_code, 200, r_member.data)
        self.assertEqual(r_member.data["meeting_link"], "https://meet.google.com/abc-defg-hij")
        self.assertEqual(r_member.data["zoom_class"]["link"], "https://meet.google.com/abc-defg-hij")
        self.assertEqual(r_member.data["zoom_class"]["id"], zoom_id)

        # 5. Member cannot write to /scheduling/zoom/
        r_member_post = self.member_api.post(
            "/api/v1/scheduling/zoom/",
            {"session": str(self.session.id), "link": "https://evil.example.com"},
            format="json",
        )
        self.assertEqual(r_member_post.status_code, 403)

        # 6. Portal clears via DELETE /scheduling/zoom/{id}/
        r_del = self.owner_api.delete(f"/api/v1/scheduling/zoom/{zoom_id}/")
        self.assertEqual(r_del.status_code, 204)
        self.assertFalse(ZoomClass.all_objects.filter(id=zoom_id).exists())

        r_after = self.member_api.get(f"/api/v1/scheduling/sessions/{self.session.id}/")
        self.assertIsNone(r_after.data["zoom_class"])
        self.assertIsNone(r_after.data["meeting_link"])

    def test_staff_full_zoom_record_and_session_meeting_link_patch(self):
        # 1. Staff app creates full Zoom record
        r_staff = self.trainer_api.post(
            "/api/v1/scheduling/zoom/",
            {
                "session": str(self.session.id),
                "zoom_meeting_id": "9988776655",
                "passcode": "FIT2026",
                "link": "https://zoom.us/j/9988776655",
            },
            format="json",
        )
        self.assertEqual(r_staff.status_code, 201, r_staff.data)
        self.assertEqual(r_staff.data["zoom_meeting_id"], "9988776655")
        self.assertEqual(r_staff.data["passcode"], "FIT2026")

        # 2. Portal PATCHes session without meeting_link -> preserves zoom_class
        r_patch_cap = self.owner_api.patch(
            f"/api/v1/scheduling/sessions/{self.session.id}/",
            {"capacity": 15},
            format="json",
        )
        self.assertEqual(r_patch_cap.status_code, 200, r_patch_cap.data)
        self.assertEqual(r_patch_cap.data["capacity"], 15)
        self.assertEqual(r_patch_cap.data["zoom_class"]["link"], "https://zoom.us/j/9988776655")
        self.assertEqual(r_patch_cap.data["zoom_class"]["passcode"], "FIT2026")

        # 3. Portal PATCHes session with meeting_link -> updates zoom_class.link & preserves passcode
        r_patch_link = self.owner_api.patch(
            f"/api/v1/scheduling/sessions/{self.session.id}/",
            {"meeting_link": "https://zoom.us/j/1111222233"},
            format="json",
        )
        self.assertEqual(r_patch_link.status_code, 200, r_patch_link.data)
        self.assertEqual(r_patch_link.data["meeting_link"], "https://zoom.us/j/1111222233")
        self.assertEqual(r_patch_link.data["zoom_class"]["link"], "https://zoom.us/j/1111222233")
        self.assertEqual(r_patch_link.data["zoom_class"]["passcode"], "FIT2026")

        # 4. Portal clears meeting_link via PATCH session with empty string
        r_clear = self.owner_api.patch(
            f"/api/v1/scheduling/sessions/{self.session.id}/",
            {"meeting_link": ""},
            format="json",
        )
        self.assertEqual(r_clear.status_code, 200, r_clear.data)
        self.assertIsNone(r_clear.data["meeting_link"])
        self.assertIsNone(r_clear.data["zoom_class"])
        self.assertFalse(ZoomClass.all_objects.filter(session=self.session).exists())
