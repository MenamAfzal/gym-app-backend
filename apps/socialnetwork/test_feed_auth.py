from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.users.models import User, UserProfile, UserRole


class SocialFeedAuthTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Social Auth Gym", subdomain="social-auth-gym")
        self.token = set_current_tenant(self.tenant)

        self.member = User.objects.create_user(
            email="member-soc@test.com", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, first_name="Jane", last_name="Doe")

        self.anon_api = APIClient()
        self.anon_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.auth_api = APIClient()
        self.auth_api.force_authenticate(user=self.member)
        self.auth_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_unauthenticated_feed_and_media_return_401_and_authenticated_succeeds(self):
        r_feed_anon = self.anon_api.get("/api/v1/socialnetwork/feed/")
        self.assertEqual(r_feed_anon.status_code, status.HTTP_401_UNAUTHORIZED)

        r_media_anon = self.anon_api.get("/api/v1/socialnetwork/media/")
        self.assertEqual(r_media_anon.status_code, status.HTTP_401_UNAUTHORIZED)

        r_feed_auth = self.auth_api.get("/api/v1/socialnetwork/feed/")
        self.assertEqual(r_feed_auth.status_code, status.HTTP_200_OK)
