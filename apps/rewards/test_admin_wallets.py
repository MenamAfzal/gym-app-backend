from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.rewards.models import Badge, RewardWallet, UserBadge
from apps.users.models import User, UserProfile, UserRole


class AdminRewardWalletsListTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Wallet Gym", subdomain="wallet-gym")
        self.other_tenant = Tenant.objects.create(name="Other Gym", subdomain="other-wallet-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-wallet@test.com", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, first_name="Owner", last_name="Admin")

        self.member_a = User.objects.create_user(
            email="alice@test.com", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member_a, first_name="Alice", last_name="Smith")

        self.member_b = User.objects.create_user(
            email="bob@test.com", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member_b, nickname="Bobby")

        self.wallet_a, _ = RewardWallet.all_objects.update_or_create(
            tenant=self.tenant,
            user=self.member_a,
            defaults={"balance": 300, "lifetime_earned": 500, "lifetime_redeemed": 200},
        )
        self.wallet_b, _ = RewardWallet.all_objects.update_or_create(
            tenant=self.tenant,
            user=self.member_b,
            defaults={"balance": 100, "lifetime_earned": 100, "lifetime_redeemed": 0},
        )

        self.badge_1 = Badge.all_objects.create(
            tenant=self.tenant, name="Iron Lifter", slug="iron-lifter", description="Lifted 100kg", category="milestone"
        )
        self.badge_2 = Badge.all_objects.create(
            tenant=self.tenant, name="Early Bird", slug="early-bird", description="5 AM class", category="attendance"
        )
        self.other_badge = Badge.all_objects.create(
            tenant=self.other_tenant, name="Other Tenant Badge", slug="other-badge", description="Other", category="milestone"
        )

        UserBadge.all_objects.create(tenant=self.tenant, user=self.member_a, badge=self.badge_1)
        UserBadge.all_objects.create(tenant=self.tenant, user=self.member_a, badge=self.badge_2)
        # Cross-tenant badge for same user must NOT appear
        UserBadge.all_objects.create(tenant=self.other_tenant, user=self.member_a, badge=self.other_badge)

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_admin_wallets_returns_member_names_and_badges_per_wallet(self):
        resp = self.owner_api.get("/api/v1/rewards/admin/wallets/?page=1&page_size=10&ordering=-lifetime_earned")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, getattr(resp, "data", ""))
        results = resp.data["results"]
        self.assertGreaterEqual(len(results), 2)

        # Ordered by -lifetime_earned -> Alice (500) first, Bob (100) second
        alice = results[0]
        self.assertEqual(str(alice["user"]), str(self.member_a.id))
        self.assertEqual(alice["user_email"], "alice@test.com")
        self.assertEqual(alice["user_name"], "Alice Smith")
        self.assertEqual(alice["member_name"], "Alice Smith")
        self.assertEqual(alice["badges_count"], 2)
        badge_names = {b["name"] for b in alice["badges"]}
        self.assertEqual(badge_names, {"Iron Lifter", "Early Bird"})
        self.assertNotIn("Other Tenant Badge", badge_names)

        bob = results[1]
        self.assertEqual(str(bob["user"]), str(self.member_b.id))
        self.assertEqual(bob["user_email"], "bob@test.com")
        self.assertEqual(bob["user_name"], "Bobby")
        self.assertEqual(bob["member_name"], "Bobby")
        self.assertEqual(bob["badges_count"], 0)
        self.assertEqual(bob["badges"], [])
