"""
API Views for the Multilingual Infrastructure (/api/v1/localization/).

Permissions:
- Language listing & detail: AllowAny (needed by login/onboarding/public apps)
- Language create/update/activate/deactivate: Platform Admin only
- User preferred language: any authenticated user (own profile only)
- Gym default language: Gym Owner or Platform Admin
- Translation inspection, manual override, retry & retranslate: Platform Admin (all)
  or Gym Owner / Gym Manager (strictly tenant-isolated to their own gym)
"""
from django.conf import settings
from django.db.models import Count, Sum
from django.utils.translation import gettext as _
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.localization.models import (
    Language,
    TranslationBackfillRun,
    TranslationEntry,
    TranslationStatus,
    TranslationUsageLog,
)
from apps.localization.providers import TranslationProviderError
from apps.localization.registry import registry
from apps.localization.serializers import (
    GymLanguagePreferenceSerializer,
    LanguageSerializer,
    ManualTranslationOverrideSerializer,
    TranslationBackfillRunSerializer,
    TranslationEntrySerializer,
    UserLanguagePreferenceSerializer,
)
from apps.localization.services import LanguageResolutionService, TranslationService
from apps.users.models import UserProfile, UserRole


class IsPlatformAdmin(permissions.BasePermission):
    message = _('Only platform administrators can perform this action.')

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        return bool(
            user
            and user.is_authenticated
            and (user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN)
        )


class IsGymAdminOrPlatformAdmin(permissions.BasePermission):
    message = _('Only gym owners, managers, or platform administrators can manage translations.')

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN:
            return True
        return getattr(user, 'role', None) in (UserRole.GYM_OWNER, UserRole.GYM_MANAGER)


class IsGymOwnerOrPlatformAdmin(permissions.BasePermission):
    message = _('Only gym owners or platform administrators can update the gym default language.')

    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not (user and user.is_authenticated):
            return False
        if user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN:
            return True
        return getattr(user, 'role', None) == UserRole.GYM_OWNER


class LanguageViewSet(viewsets.ModelViewSet):
    """
    Dynamic language registry API.
    - GET /api/v1/localization/languages/
    - GET /api/v1/localization/languages/<code>/
    - POST /api/v1/localization/languages/
    - PATCH /api/v1/localization/languages/<code>/
    - POST /api/v1/localization/languages/<code>/activate/
    - POST /api/v1/localization/languages/<code>/deactivate/
    """

    queryset = Language.objects.all().order_by('sort_order', 'code')
    serializer_class = LanguageSerializer
    lookup_field = 'code'
    lookup_value_regex = r'[a-zA-Z0-9_-]+'

    def get_permissions(self):
        if self.action in ('list', 'retrieve'):
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated(), IsPlatformAdmin()]

    def get_queryset(self):
        qs = super().get_queryset()
        user = getattr(self.request, 'user', None)
        is_admin = bool(
            user
            and user.is_authenticated
            and (user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN)
        )
        include_inactive = self.request.query_params.get('include_inactive', '').lower() in ('1', 'true', 'yes')
        if not (is_admin and include_inactive):
            if self.action == 'list':
                qs = qs.filter(is_active=True)
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        skip_validation = serializer.validated_data.pop('skip_provider_validation', False)
        code = serializer.validated_data['code']
        provider_code = serializer.validated_data.get('provider_code', '')

        if not skip_validation:
            try:
                supported = TranslationService.validate_language_with_provider(code, provider_code)
            except TranslationProviderError as exc:
                return Response(
                    {'detail': _('Could not validate language with translation provider: %(err)s') % {'err': exc}},
                    status=status.HTTP_502_BAD_GATEWAY,
                )
            if not supported:
                return Response(
                    {
                        'code': [
                            _("Language '%(code)s' is not supported by the configured translation provider.")
                            % {'code': code}
                        ]
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            serializer.validated_data['is_provider_supported'] = True

        language = serializer.save()
        return Response(self.get_serializer(language).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='activate')
    def activate(self, request, code=None):
        language = self.get_object()
        trigger_backfill = request.data.get(
            'trigger_backfill',
            getattr(settings, 'LOCALIZATION_AUTO_BACKFILL_ON_ACTIVATE', True),
        )
        skip_validation = bool(request.data.get('skip_provider_validation', False))

        if not skip_validation and not language.is_provider_supported:
            try:
                if not TranslationService.validate_language_with_provider(language.code, language.provider_code):
                    return Response(
                        {'detail': _('This language is not supported by the active translation provider.')},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                language.is_provider_supported = True
            except TranslationProviderError as exc:
                return Response(
                    {'detail': _('Provider validation failed: %(err)s') % {'err': exc}},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        language.is_active = True
        language.save()

        backfill_queued = False
        if trigger_backfill and not language.is_default:
            try:
                from apps.localization.tasks import backfill_language_task

                backfill_language_task.delay(language.code)
                backfill_queued = True
            except Exception:
                backfill_queued = False

        return Response(
            {
                'message': _("Language '%(code)s' activated successfully.") % {'code': language.code},
                'language': self.get_serializer(language).data,
                'backfill_queued': backfill_queued,
            }
        )

    @action(detail=True, methods=['post'], url_path='deactivate')
    def deactivate(self, request, code=None):
        language = self.get_object()
        if language.is_default:
            return Response(
                {'detail': _('The system default language cannot be deactivated.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        language.is_active = False
        language.save()
        return Response(
            {
                'message': _("Language '%(code)s' deactivated successfully.") % {'code': language.code},
                'language': self.get_serializer(language).data,
            }
        )


class UserLanguagePreferenceView(APIView):
    """GET / PATCH /api/v1/localization/preferences/me/"""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        profile, _created = UserProfile.objects.get_or_create(user=request.user)
        effective = LanguageResolutionService.resolve_request_language(request)
        return Response(
            {
                'preferred_language': profile.preferred_language,
                'effective_language': effective,
            }
        )

    def patch(self, request):
        serializer = UserLanguagePreferenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile, _created = UserProfile.objects.get_or_create(user=request.user)
        profile.preferred_language = serializer.validated_data['preferred_language']
        profile.save(update_fields=['preferred_language', 'updated_at'])
        effective = LanguageResolutionService.resolve_request_language(request)
        return Response(
            {
                'message': _('Language preference updated successfully.'),
                'preferred_language': profile.preferred_language,
                'effective_language': effective,
            }
        )


class GymLanguagePreferenceView(APIView):
    """GET / PATCH /api/v1/localization/preferences/gym/"""

    permission_classes = [permissions.IsAuthenticated, IsGymOwnerOrPlatformAdmin]

    def _get_tenant(self, request):
        return getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)

    def get(self, request):
        tenant = self._get_tenant(request)
        if tenant is None:
            return Response(
                {'detail': _('No gym tenant is associated with this request.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                'tenant_id': str(tenant.id),
                'default_language': tenant.default_language,
                'effective_language': tenant.default_language or Language.get_default_code(),
            }
        )

    def patch(self, request):
        tenant = self._get_tenant(request)
        if tenant is None:
            return Response(
                {'detail': _('No gym tenant is associated with this request.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        serializer = GymLanguagePreferenceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant.default_language = serializer.validated_data['default_language']
        tenant.save(update_fields=['default_language', 'updated_at'])
        return Response(
            {
                'message': _('Gym default language updated successfully.'),
                'tenant_id': str(tenant.id),
                'default_language': tenant.default_language,
                'effective_language': tenant.default_language or Language.get_default_code(),
            }
        )


class TranslationEntryViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Tenant-isolated translation inspection, manual override, status reporting, and retry API.
    """

    serializer_class = TranslationEntrySerializer
    permission_classes = [permissions.IsAuthenticated, IsGymAdminOrPlatformAdmin]

    def get_queryset(self):
        qs = TranslationEntry.objects.select_related('content_type', 'tenant', 'reviewed_by').prefetch_related('revisions')
        user = self.request.user
        is_platform_admin = user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN
        if not is_platform_admin:
            tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
            if tenant is None:
                return qs.none()
            qs = qs.filter(tenant=tenant)

        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        lang_param = self.request.query_params.get('target_language')
        if lang_param:
            qs = qs.filter(target_language=lang_param.lower())
        manual_param = self.request.query_params.get('is_manual')
        if manual_param in ('true', '1'):
            qs = qs.filter(is_manual=True)
        elif manual_param in ('false', '0'):
            qs = qs.filter(is_manual=False)
        return qs

    def partial_update(self, request, pk=None):
        """Apply a human manual translation override (protected from auto-overwrite)."""
        entry = self.get_object()
        serializer = ManualTranslationOverrideSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        updated = TranslationService.set_manual_override(
            entry,
            serializer.validated_data['translated_text'],
            user=request.user,
            reason=serializer.validated_data.get('reason', ''),
            mark_reviewed=serializer.validated_data.get('mark_reviewed', True),
        )
        return Response(self.get_serializer(updated).data)

    @action(detail=True, methods=['post'], url_path='retry')
    def retry(self, request, pk=None):
        entry = self.get_object()
        outbox = TranslationService.retry_entry(entry, force_retranslate=False, dispatch_async=True)
        if outbox is None:
            return Response(
                {'detail': _('Source object no longer exists or translation is already up to date.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(
            {
                'message': _('Translation retry queued successfully.'),
                'outbox_event_id': str(outbox.id),
            }
        )

    @action(detail=True, methods=['post'], url_path='retranslate')
    def retranslate(self, request, pk=None):
        """Controlled retranslation (explicitly allowed to replace outdated/manual translations)."""
        entry = self.get_object()
        outbox = TranslationService.retry_entry(entry, force_retranslate=True, dispatch_async=True)
        if outbox is None:
            return Response(
                {'detail': _('Source object no longer exists.')},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                'message': _('Controlled retranslation queued successfully.'),
                'outbox_event_id': str(outbox.id),
            }
        )

    @action(detail=False, methods=['get'], url_path='status')
    def summary_status(self, request):
        qs = self.get_queryset()
        by_status = dict(
            qs.values('status').annotate(count=Count('id')).values_list('status', 'count')
        )
        by_language = list(
            qs.values('target_language', 'status').annotate(count=Count('id')).order_by('target_language', 'status')
        )
        manual_count = qs.filter(is_manual=True).count()
        reviewed_count = qs.filter(is_reviewed=True).count()
        return Response(
            {
                'total': qs.count(),
                'manual_overrides': manual_count,
                'reviewed': reviewed_count,
                'by_status': by_status,
                'by_language': by_language,
            }
        )

    @action(detail=False, methods=['post'], url_path='retry-failed')
    def retry_failed(self, request):
        include_dead_letter = bool(request.data.get('include_dead_letter', False))
        target_language = request.data.get('target_language')
        statuses = [TranslationStatus.FAILED]
        if include_dead_letter:
            statuses.append(TranslationStatus.DEAD_LETTER)

        qs = self.get_queryset().filter(status__in=statuses)
        if target_language:
            qs = qs.filter(target_language=str(target_language).lower())

        queued = 0
        for entry in qs[:200]:
            outbox = TranslationService.retry_entry(entry, dispatch_async=True)
            if outbox is not None:
                queued += 1

        return Response(
            {
                'message': _('Queued %(count)d failed translation(s) for retry.') % {'count': queued},
                'queued': queued,
            }
        )


class TranslationUsageView(APIView):
    """GET /api/v1/localization/usage/ — Character volume and cost analytics."""

    permission_classes = [permissions.IsAuthenticated, IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        qs = TranslationUsageLog.objects.all()
        user = request.user
        is_platform_admin = user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN
        if not is_platform_admin:
            tenant = getattr(request, 'tenant', None) or getattr(user, 'tenant', None)
            if tenant is None:
                qs = qs.none()
            else:
                qs = qs.filter(tenant=tenant)

        totals = qs.aggregate(
            total_characters=Sum('character_count'),
            total_requests=Sum('request_count'),
            total_estimated_cost_usd=Sum('estimated_cost_usd'),
        )
        by_language = list(
            qs.values('target_language').annotate(
                characters=Sum('character_count'),
                requests=Sum('request_count'),
                estimated_cost_usd=Sum('estimated_cost_usd'),
            ).order_by('-characters')
        )
        recent_runs = TranslationBackfillRunSerializer(
            TranslationBackfillRun.objects.all()[:10], many=True
        ).data if is_platform_admin else []

        return Response(
            {
                'total_characters': totals['total_characters'] or 0,
                'total_requests': totals['total_requests'] or 0,
                'total_estimated_cost_usd': str(totals['total_estimated_cost_usd'] or '0.000000'),
                'by_language': by_language,
                'recent_backfill_runs': recent_runs,
            }
        )


class TranslatableRegistryView(APIView):
    """GET /api/v1/localization/registry/ — Lists all models and fields registered for translation."""

    permission_classes = [permissions.IsAuthenticated, IsGymAdminOrPlatformAdmin]

    def get(self, request):
        items = [
            {
                'model_label': cfg.model_label,
                'fields': list(cfg.get_valid_fields()),
                'html_fields': list(cfg.html_fields),
                'tenant_scoped': bool(cfg.tenant_field),
            }
            for _, cfg in registry.all_models()
        ]
        return Response({'count': len(items), 'models': items})
