"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from apps.food_logger.views import AnalyzeFoodAPIView
from apps.rewards.views import ReferralJoinLandingView
from apps.core.tenants.affiliate_views import AffiliateJoinLandingView
from apps.core.views.onboarding_views import ClientOnboardingSubmissionViewSet
from apps.payments.checkout_dashboard_views import TenantWebsiteIntegrationDashboardView

from apps.users.views import (
    StaffRegistrationRequestCreateView,
    StaffRegistrationStatusView,
    StaffRegistrationRequestViewSet
)

urlpatterns = [
    path('admin/', admin.site.urls),
    path('join/<str:code>/', ReferralJoinLandingView.as_view(), name='root-referral-join-landing-code'),
    path('join/<str:code>', ReferralJoinLandingView.as_view(), name='root-referral-join-landing-code-no-slash'),
    path('join/', ReferralJoinLandingView.as_view(), name='root-referral-join-landing'),
    path('join', ReferralJoinLandingView.as_view(), name='root-referral-join-landing-no-slash'),
    path('join-gym/<str:code>/', AffiliateJoinLandingView.as_view(), name='root-affiliate-join-landing-code'),
    path('join-gym/<str:code>', AffiliateJoinLandingView.as_view(), name='root-affiliate-join-landing-code-no-slash'),
    path('join-gym/', AffiliateJoinLandingView.as_view(), name='root-affiliate-join-landing'),
    path('join-gym', AffiliateJoinLandingView.as_view(), name='root-affiliate-join-landing-no-slash'),
    path('portal/integrations/website/', TenantWebsiteIntegrationDashboardView.as_view(), name='portal-website-integration'),
    path('api/v1/checkout/', include('apps.payments.checkout_urls')),
 
    path('ai/analyze-food/', AnalyzeFoodAPIView.as_view(), name='top-ai-analyze-food'),
    path('api/v1/ai/analyze-food/', AnalyzeFoodAPIView.as_view(), name='v1-ai-analyze-food'),
    path('api/v1/ai/scan-meal/', AnalyzeFoodAPIView.as_view(), name='v1-ai-scan-meal'),
    path('api/v1/ai/scan-food/', AnalyzeFoodAPIView.as_view(), name='v1-ai-scan-food'),

    path('api/v1/auth/staff-register/', StaffRegistrationRequestCreateView.as_view(), name='top-staff-register'),
    path('api/v1/auth/staff-register/status/', StaffRegistrationStatusView.as_view(), name='top-staff-register-status'),
    path('api/v1/staff-requests/', include([
        path('', StaffRegistrationRequestViewSet.as_view({'get': 'list'}), name='top-staff-requests-list'),
        path('<uuid:pk>/', StaffRegistrationRequestViewSet.as_view({'get': 'retrieve', 'delete': 'destroy'}), name='top-staff-requests-detail'),
        path('<uuid:pk>/approve/', StaffRegistrationRequestViewSet.as_view({'post': 'approve'}), name='top-staff-requests-approve'),
        path('<uuid:pk>/reject/', StaffRegistrationRequestViewSet.as_view({'post': 'reject'}), name='top-staff-requests-reject'),
    ])),

    path('api/v1/platform/', include('apps.core.urls')),
    path('api/v1/onboarding/', include([
        path('', ClientOnboardingSubmissionViewSet.as_view({'get': 'list', 'post': 'create'}), name='public-onboarding-list'),
        path('<str:identifier>/', ClientOnboardingSubmissionViewSet.as_view({'get': 'retrieve', 'put': 'update', 'patch': 'partial_update', 'delete': 'destroy'}), name='public-onboarding-detail'),
    ])), 
    path('api/v1/affiliates/', include('apps.core.tenants.affiliate_urls')),
    path('api/v1/users/', include('apps.users.urls')),

    path('api/v1/scheduling/', include('apps.scheduling.urls')),  
    path('api/v1/', include('apps.reflection_logger.urls')),
    path('api/v1/reflection_logger/', include('apps.reflection_logger.urls')),
    path('api/v1/nutritionx/', include('apps.nutritionX.urls')),
    path('api/v1/nutrition/', include('apps.nutritionX.urls')),
    path('api/v1/foodlogger/', include('apps.food_logger.urls')),
    path('api/v1/foodloger/', include('apps.food_logger.urls')),
    path('api/v1/food/', include('apps.food_logger.urls')),
    path('api/v1/support/', include('apps.support.urls')),
    path('api/v1/inventory/', include('apps.inventory.urls')),
    path("api/v1/socialnetwork/", include("apps.socialnetwork.urls")),
    path('api/v1/payments/', include('apps.payments.urls')),
    path('api/v1/reports/', include('apps.payments.reports.urls')),
    path('api/v1/workout/', include('apps.workout.urls')),
    path('api/v1/workouts/', include('apps.workout.urls')),
    path('api/v1/assesments/', include('apps.client_assements.urls')),
    path('api/v1/notifications/', include('apps.notifications.urls')),
    path('api/v1/rewards/', include('apps.rewards.urls')),
    path('api/v1/retention/', include('apps.retention.urls')),
    path('api/v1/crm/', include('apps.crm.urls')),
    path('api/v1/localization/', include('apps.localization.urls')),
    path('api/v1/platform/', include('apps.ghl.urls')),

    # Root fallback aliases for Postman collections where BASE_URL has no api/v1 suffix
    path('food/', include('apps.food_logger.urls')),
    path('rewards/', include('apps.rewards.urls')),
    path('scheduling/', include('apps.scheduling.urls')),
    path('api/scheduling/', include('apps.scheduling.urls')),
    path('retention/', include('apps.retention.urls')),
]


from django.views.static import serve
from django.urls import re_path

urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', serve, {'document_root': settings.MEDIA_ROOT}),
    re_path(r'^static/(?P<path>.*)$', serve, {'document_root': settings.STATIC_ROOT}),
]
