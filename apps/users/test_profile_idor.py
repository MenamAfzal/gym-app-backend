"""
Security regression tests for TC-CLI-004:
Prevent cross-user IDOR on /api/v1/users/profiles/<id>/ (retrieve, PATCH, PUT, DELETE).
"""
from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.users.models import User, UserProfile, UserRole
from apps.users.permission_service import PermissionService


class UserProfileIDORSecurityTests(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Secure Gym', subdomain='secure-gym', is_active=True)

        self.owner = User.objects.create_user(
            email='owner@secure.test',
            password='Password123!',
            tenant=self.tenant,
            role=UserRole.GYM_OWNER,
        )
        self.manager = User.objects.create_user(
            email='manager@secure.test',
            password='Password123!',
            tenant=self.tenant,
            role=UserRole.GYM_MANAGER,
        )
        self.client_a = User.objects.create_user(
            email='clienta@secure.test',
            password='Password123!',
            tenant=self.tenant,
            role=UserRole.CLIENT,
        )
        self.client_b = User.objects.create_user(
            email='clientb@secure.test',
            password='Password123!',
            tenant=self.tenant,
            role=UserRole.CLIENT,
        )
        UserProfile.objects.get_or_create(user=self.client_a, defaults={'first_name': 'Alice'})
        UserProfile.objects.get_or_create(user=self.client_b, defaults={'first_name': 'Bob'})

        self.api = APIClient()
        self.headers = {'HTTP_X_TENANT_ID': str(self.tenant.id)}

    def test_client_cannot_view_modify_or_delete_other_client_profile(self):
        self.api.force_authenticate(user=self.client_a)

        # GET other client -> 403
        res_get = self.api.get(f'/api/v1/users/profiles/{self.client_b.id}/', **self.headers)
        self.assertEqual(res_get.status_code, 403)

        # PATCH other client -> 403 and Bob's name untouched
        res_patch = self.api.patch(
            f'/api/v1/users/profiles/{self.client_b.id}/',
            {'first_name': 'Hacked'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_patch.status_code, 403)
        self.client_b.profile.refresh_from_db()
        self.assertEqual(self.client_b.profile.first_name, 'Bob')

        # PUT other client -> 403
        res_put = self.api.put(
            f'/api/v1/users/profiles/{self.client_b.id}/',
            {'email': self.client_b.email, 'first_name': 'Hacked'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_put.status_code, 403)

        # DELETE other client -> 403 and Bob still exists
        res_del = self.api.delete(f'/api/v1/users/profiles/{self.client_b.id}/', **self.headers)
        self.assertEqual(res_del.status_code, 403)
        self.assertTrue(User.objects.filter(id=self.client_b.id).exists())

        # List profiles as Client returns only self
        res_list = self.api.get('/api/v1/users/profiles/', **self.headers)
        self.assertEqual(res_list.status_code, 200)
        items = res_list.data.get('results', res_list.data) if isinstance(res_list.data, dict) else res_list.data
        returned_ids = {str(u['id']) for u in items}
        self.assertEqual(returned_ids, {str(self.client_a.id)})

    def test_client_can_view_and_update_own_profile(self):
        self.api.force_authenticate(user=self.client_a)

        res_get = self.api.get(f'/api/v1/users/profiles/{self.client_a.id}/', **self.headers)
        self.assertEqual(res_get.status_code, 200)

        res_patch = self.api.patch(
            f'/api/v1/users/profiles/{self.client_a.id}/',
            {'first_name': 'Alicia'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_patch.status_code, 200)

    def test_gym_owner_and_authorized_manager_can_modify_client(self):
        # Manager without edit permission -> 403
        PermissionService.update_policy(self.manager, self.tenant, {}, has_full_access=False)
        self.api.force_authenticate(user=self.manager)
        res_denied = self.api.patch(
            f'/api/v1/users/profiles/{self.client_b.id}/',
            {'first_name': 'Blocked'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_denied.status_code, 403)

        # Manager WITH staff_users.clients.edit -> 200
        PermissionService.update_policy(
            self.manager,
            self.tenant,
            {'staff_users': {'clients': ['edit']}},
            has_full_access=False,
        )
        res_allowed = self.api.patch(
            f'/api/v1/users/profiles/{self.client_b.id}/',
            {'first_name': 'UpdatedByManager'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_allowed.status_code, 200)

        # Gym Owner -> 200
        self.api.force_authenticate(user=self.owner)
        res_owner = self.api.patch(
            f'/api/v1/users/profiles/{self.client_b.id}/',
            {'first_name': 'UpdatedByOwner'},
            format='json',
            **self.headers,
        )
        self.assertEqual(res_owner.status_code, 200)
