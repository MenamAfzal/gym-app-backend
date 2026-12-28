from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.localization.views import (
    GymLanguagePreferenceView,
    LanguageViewSet,
    TranslatableRegistryView,
    TranslationEntryViewSet,
    TranslationUsageView,
    UserLanguagePreferenceView,
)

router = DefaultRouter()
router.register(r'languages', LanguageViewSet, basename='localization-language')
router.register(r'translations', TranslationEntryViewSet, basename='localization-translation')

urlpatterns = [
    path('', include(router.urls)),
    path('preferences/me/', UserLanguagePreferenceView.as_view(), name='localization-user-preference'),
    path('preferences/gym/', GymLanguagePreferenceView.as_view(), name='localization-gym-preference'),
    path('usage/', TranslationUsageView.as_view(), name='localization-usage'),
    path('registry/', TranslatableRegistryView.as_view(), name='localization-registry'),
]
