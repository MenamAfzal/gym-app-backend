from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import StaffClientAssignment
from apps.users.models import User, UserProfile, UserRole


class DedicatedCoachAssignmentTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Coach Gym", subdomain="coach-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@coachgym.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner", first_name="Gym", last_name="Owner")

        self.coach_a = User.objects.create_user(
            email="coacha@coachgym.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.coach_a, nickname="CoachA", first_name="Alice", last_name="Coach")

        self.coach_b = User.objects.create_user(
            email="coachb@coachgym.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.coach_b, nickname="CoachB", first_name="Bob", last_name="Coach")

        self.client_user = User.objects.create_user(
            email="member@coachgym.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.client_user, nickname="MemberOne", first_name="Jane", last_name="Doe")

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_assign_reassign_and_clear_coach_via_user_patch_syncs_coach_profile(self):
        # 1. Assign Coach A via PATCH /api/v1/users/profiles/{client_id}/
        r_patch = self.owner_api.patch(
            f"/api/v1/users/profiles/{self.client_user.id}/",
            {"assigned_trainer": str(self.coach_a.id)},
            format="json",
        )
        self.assertEqual(r_patch.status_code, 200, r_patch.data)
        self.assertEqual(str(r_patch.data["assigned_trainer"]), str(self.coach_a.id))
        self.assertEqual(str(r_patch.data["profile"]["assigned_trainer"]), str(self.coach_a.id))
        self.assertEqual(r_patch.data["assigned_trainer_details"]["email"], self.coach_a.email)

        # 2. Refresh client profile & detailed-scheduling -> coach persists
        r_get = self.owner_api.get(f"/api/v1/users/profiles/{self.client_user.id}/")
        self.assertEqual(r_get.status_code, 200, r_get.data)
        self.assertEqual(str(r_get.data["assigned_trainer"]), str(self.coach_a.id))
        self.assertEqual(str(r_get.data["profile"]["assigned_trainer"]), str(self.coach_a.id))

        r_client_detail = self.owner_api.get(f"/api/v1/users/profiles/{self.client_user.id}/detailed-scheduling/")
        self.assertEqual(r_client_detail.status_code, 200, r_client_detail.data)
        self.assertEqual(str(r_client_detail.data["assigned_trainer"]), str(self.coach_a.id))
        self.assertEqual(r_client_detail.data["assigned_trainer_details"]["id"], str(self.coach_a.id))

        # 3. Coach A's profile shows count=1 and lists the client
        r_coach_a = self.owner_api.get(f"/api/v1/users/profiles/{self.coach_a.id}/detailed-scheduling/")
        self.assertEqual(r_coach_a.status_code, 200, r_coach_a.data)
        self.assertEqual(r_coach_a.data["stats"]["total_assigned_clients"], 1)
        self.assertEqual(len(r_coach_a.data["assigned_clients"]), 1)
        self.assertEqual(r_coach_a.data["assigned_clients"][0]["client_id"], str(self.client_user.id))

        # 4. Reassign client to Coach B using nested profile payload
        r_reassign = self.owner_api.patch(
            f"/api/v1/users/profiles/{self.client_user.id}/",
            {"profile": {"assigned_trainer": str(self.coach_b.id)}},
            format="json",
        )
        self.assertEqual(r_reassign.status_code, 200, r_reassign.data)
        self.assertEqual(str(r_reassign.data["assigned_trainer"]), str(self.coach_b.id))

        r_coach_a_after = self.owner_api.get(f"/api/v1/users/profiles/{self.coach_a.id}/detailed-scheduling/")
        self.assertEqual(r_coach_a_after.data["stats"]["total_assigned_clients"], 0)
        self.assertEqual(r_coach_a_after.data["assigned_clients"], [])

        r_coach_b = self.owner_api.get(f"/api/v1/users/profiles/{self.coach_b.id}/detailed-scheduling/")
        self.assertEqual(r_coach_b.data["stats"]["total_assigned_clients"], 1)
        self.assertEqual(r_coach_b.data["assigned_clients"][0]["client_id"], str(self.client_user.id))

        # 5. Clear coach via empty string / null
        r_clear = self.owner_api.patch(
            f"/api/v1/users/profiles/{self.client_user.id}/",
            {"assigned_trainer": None},
            format="json",
        )
        self.assertEqual(r_clear.status_code, 200, r_clear.data)
        self.assertIsNone(r_clear.data["assigned_trainer"])
        self.assertIsNone(r_clear.data["assigned_trainer_details"])

        r_coach_b_after = self.owner_api.get(f"/api/v1/users/profiles/{self.coach_b.id}/detailed-scheduling/")
        self.assertEqual(r_coach_b_after.data["stats"]["total_assigned_clients"], 0)

    def test_staff_assignments_endpoint_syncs_with_client_profile_and_coach_profile(self):
        # 1. Assign via POST /api/v1/scheduling/staff-assignments/
        r_assign = self.owner_api.post(
            "/api/v1/scheduling/staff-assignments/",
            {"staff": str(self.coach_a.id), "client": str(self.client_user.id)},
            format="json",
        )
        self.assertEqual(r_assign.status_code, 201, r_assign.data)
        assignment_id = r_assign.data["id"]

        # 2. Client profile reflects assigned_trainer
        r_client = self.owner_api.get(f"/api/v1/users/profiles/{self.client_user.id}/")
        self.assertEqual(str(r_client.data["assigned_trainer"]), str(self.coach_a.id))
        self.assertEqual(str(r_client.data["profile"]["assigned_trainer"]), str(self.coach_a.id))

        # 3. Coach staff-detailed-scheduling list reflects count=1 and client
        r_staff_list = self.owner_api.get(f"/api/v1/users/profiles/staff-detailed-scheduling/?id={self.coach_a.id}")
        self.assertEqual(r_staff_list.status_code, 200, r_staff_list.data)
        results = r_staff_list.data["results"] if isinstance(r_staff_list.data, dict) else r_staff_list.data
        self.assertEqual(results[0]["stats"]["total_assigned_clients"], 1)
        self.assertEqual(results[0]["assigned_clients"][0]["client_id"], str(self.client_user.id))

        # 4. Delete assignment -> clears client profile & coach count
        r_del = self.owner_api.delete(f"/api/v1/scheduling/staff-assignments/{assignment_id}/")
        self.assertEqual(r_del.status_code, 204)
        self.assertFalse(StaffClientAssignment.all_objects.filter(id=assignment_id).exists())

        r_client_after = self.owner_api.get(f"/api/v1/users/profiles/{self.client_user.id}/")
        self.assertIsNone(r_client_after.data["assigned_trainer"])
