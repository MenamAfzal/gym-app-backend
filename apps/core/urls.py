from django.urls import path, include
from rest_framework.routers import DefaultRouter
from apps.core.views.billing_views import BillingViewSet
from apps.core.views.platform_views import (
    PlatformTenantViewSet, 
    PlatformPlanViewSet, 
    PlatformFeatureViewSet,
    PlatformReferralRewardViewSet
)
from apps.core.tenants.affiliate_views import PlatformAffiliateViewSet
from apps.core.views.webhook_views import StripeWebhookView
from apps.core.views.tenant_analytics import TenantAnalyticsListView
from apps.core.views.finance_views import PlatformFinanceSummaryAPIView, PlatformTransactionListView
from apps.core.views.data_retention_views import (
    DataRetentionLogsView,
    DataRetentionPolicyView,
    DataRetentionPreviewView,
    GymDataBackupViewSet,
)
from apps.core.views.onboarding_views import ClientOnboardingSubmissionViewSet

router = DefaultRouter()
router.register(r'tenants', PlatformTenantViewSet, basename='platform-tenants')
router.register(r'plans', PlatformPlanViewSet, basename='platform-plans')
router.register(r'features', PlatformFeatureViewSet, basename='platform-features')
router.register(r'billing', BillingViewSet, basename='tenant-billing')
router.register(r'referrals', PlatformReferralRewardViewSet, basename='platform-referral-rewards')
router.register(r'affiliates', PlatformAffiliateViewSet, basename='platform-affiliates')
router.register(r'backups', GymDataBackupViewSet, basename='gym-data-backups')
router.register(r'onboarding', ClientOnboardingSubmissionViewSet, basename='client-onboarding')

urlpatterns = [

    path('tenants/analytics/', TenantAnalyticsListView.as_view(), name='tenant-analytics'),
    path('finance/summary/', PlatformFinanceSummaryAPIView.as_view(), name='finance-summary'),
    path('finance/transactions/', PlatformTransactionListView.as_view(), name='finance-transactions'),
    path('webhooks/stripe/', StripeWebhookView.as_view(), name='stripe-webhook'),
    path('data-retention/policy/', DataRetentionPolicyView.as_view(), name='data-retention-policy'),
    path('data-retention/preview/', DataRetentionPreviewView.as_view(), name='data-retention-preview'),
    path('data-retention/logs/', DataRetentionLogsView.as_view(), name='data-retention-logs'),


    path('', include(router.urls)),
]
