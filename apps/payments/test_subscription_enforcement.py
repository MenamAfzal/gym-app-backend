from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.core.tenants.services import TenantEntitlementService
from apps.payments.billing_service import FeatureBillingService
from apps.payments.models import BillingFeature, BillingPlan, TenantBillingSubscription
from apps.users.models import User, UserProfile, UserRole


class SubscriptionRenewalEnforcementTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Sub Gate Gym", subdomain="sub-gate-gym")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner-gate@test.com", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, first_name="Owner", last_name="Gate")

        self.premium_plan, _ = BillingPlan.objects.get_or_create(
            slug="premium",
            defaults={"name": "Premium", "allowed_feature_count": None, "is_public": True},
        )
        self.feature, _ = BillingFeature.objects.get_or_create(
            code="food_logger",
            defaults={"name": "Food Logger", "is_active": True},
        )

        self.paid_sub = TenantBillingSubscription.all_objects.create(
            tenant=self.tenant,
            billing_plan=self.premium_plan,
            stripe_subscription_id="sub_test_gate_001",
            status=TenantBillingSubscription.StatusChoices.ACTIVE,
            current_period_end=timezone.now() + timedelta(days=30),
        )
        self.paid_sub.active_features.add(self.feature)

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_active_paid_plan_allows_feature_apis(self):
        for url in (
            "/api/v1/scheduling/locations/",
            "/api/v1/workout/workouts/",
            "/api/v1/food/staff-recipes/",
            "/api/v1/rewards/admin/rules/",
        ):
            resp = self.owner_api.get(url)
            self.assertEqual(resp.status_code, status.HTTP_200_OK, f"Expected 200 on {url}, got {resp.status_code}")

    def test_expired_plan_blocks_features_immediately_with_no_grace_period(self):
        # Period ended 1 minute ago (no renewal) — still marked 'active' in DB
        self.paid_sub.current_period_end = timezone.now() - timedelta(minutes=1)
        self.paid_sub.save(update_fields=["current_period_end"])

        for url in (
            "/api/v1/scheduling/locations/",
            "/api/v1/workout/workouts/",
            "/api/v1/food/staff-recipes/",
            "/api/v1/rewards/admin/rules/",
        ):
            resp = self.owner_api.get(url)
            self.assertEqual(resp.status_code, status.HTTP_402_PAYMENT_REQUIRED, f"Expected 402 on {url}, got {resp.status_code}")
            body = resp.json()
            self.assertEqual(body["code"], "subscription_inactive")
            self.assertEqual(body["subscription_status"], "expired")

        # Exempt billing & profile endpoints stay open so the owner can renew
        self.assertEqual(self.owner_api.get("/api/v1/payments/billing/subscription/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.owner_api.get("/api/v1/users/profiles/").status_code, status.HTTP_200_OK)

    def test_invoice_payment_failed_immediately_marks_past_due_and_blocks_features(self):
        # Prime entitlement cache while active
        self.assertTrue(TenantEntitlementService.has_feature(self.tenant, "food_logger"))

        # Stripe delivers invoice.payment_failed
        FeatureBillingService.handle_invoice_payment_failed({
            "id": "in_fail_001",
            "subscription": "sub_test_gate_001",
        })

        self.paid_sub.refresh_from_db()
        self.assertEqual(self.paid_sub.status, TenantBillingSubscription.StatusChoices.PAST_DUE)
        self.assertFalse(self.paid_sub.is_entitled)
        self.assertFalse(TenantEntitlementService.has_feature(self.tenant, "food_logger"))

        resp = self.owner_api.get("/api/v1/scheduling/locations/")
        self.assertEqual(resp.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(resp.json()["subscription_status"], "past_due")

        # Renewing restores access immediately
        self.paid_sub.status = TenantBillingSubscription.StatusChoices.ACTIVE
        self.paid_sub.current_period_end = timezone.now() + timedelta(days=30)
        self.paid_sub.save(update_fields=["status", "current_period_end"])
        self.assertEqual(self.owner_api.get("/api/v1/scheduling/locations/").status_code, status.HTTP_200_OK)

    def test_canceled_subscription_blocks_features_immediately(self):
        FeatureBillingService.handle_subscription_deleted({"id": "sub_test_gate_001"})
        self.paid_sub.refresh_from_db()
        self.assertEqual(self.paid_sub.status, TenantBillingSubscription.StatusChoices.CANCELED)

        resp = self.owner_api.get("/api/v1/workout/workouts/")
        self.assertEqual(resp.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(resp.json()["subscription_status"], "canceled")
