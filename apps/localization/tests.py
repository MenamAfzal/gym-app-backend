"""
Comprehensive test suite for apps.localization covering all 17 required areas.
All external Google Cloud Translation v3 calls are mocked — zero network access.
"""
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.localization.cache import get_cached_object_translations, get_translations_for_objects
from apps.localization.communications import CommunicationLocalizer
from apps.localization.context import override_language, suppress_auto_translation
from apps.localization.models import (
    BackfillStatus,
    Language,
    OutboxStatus,
    TranslationBackfillRun,
    TranslationBudget,
    TranslationEntry,
    TranslationOutboxEvent,
    TranslationRevision,
    TranslationStatus,
    TranslationUsageLog,
)
from apps.localization.providers import (
    TranslationBudgetExceededError,
    TranslationProviderError,
    TranslationRateLimitError,
)
from apps.localization.providers.google_cloud import GoogleCloudTranslationV3Provider
from apps.localization.services import LanguageResolutionService, TranslationService
from apps.notifications.models import (
    AutomationEventTrigger,
    NotificationAutomation,
    NotificationInbox,
    NotificationTemplate,
)
from apps.notifications.services import NotificationService
from apps.scheduling.models import ClassTemplate, Location
from apps.scheduling.serializers import ClassTemplateSerializer, LocationSerializer
from apps.users.models import User, UserProfile, UserRole


@override_settings(
    LOCALIZATION_ENABLED=True,
    LOCALIZATION_AUTO_TRANSLATE=True,
    LOCALIZATION_PROVIDER='mock',
    LOCALIZATION_MAX_RETRIES=2,
)
class LocalizationInfrastructureTests(TestCase):
    def setUp(self):
        cache.clear()
        Language.invalidate_cache()

        # Ensure English default exists
        self.lang_en, _ = Language.objects.get_or_create(
            code='en',
            defaults={
                'name': 'English',
                'native_name': 'English',
                'direction': 'ltr',
                'is_active': True,
                'is_default': True,
                'is_provider_supported': True,
                'translation_available': True,
                'sort_order': 1,
            },
        )
        self.lang_es, _ = Language.objects.get_or_create(
            code='es',
            defaults={
                'name': 'Spanish',
                'native_name': 'Español',
                'direction': 'ltr',
                'is_active': True,
                'is_default': False,
                'is_provider_supported': True,
                'translation_available': True,
                'sort_order': 2,
            },
        )
        self.lang_ar, _ = Language.objects.get_or_create(
            code='ar',
            defaults={
                'name': 'Arabic',
                'native_name': 'العربية',
                'direction': 'rtl',
                'is_active': False,
                'is_default': False,
                'is_provider_supported': True,
                'translation_available': True,
                'sort_order': 3,
            },
        )
        Language.invalidate_cache()

        self.tenant_a = Tenant.objects.create(name='Gym Alpha', subdomain='gym-alpha', is_active=True)
        self.tenant_b = Tenant.objects.create(name='Gym Beta', subdomain='gym-beta', is_active=True)

        self.platform_admin = User.objects.create_user(
            email='admin@platform.test',
            password='Password123!',
            role=UserRole.PLATFORM_ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.owner_a = User.objects.create_user(
            email='owner@alpha.test',
            password='Password123!',
            tenant=self.tenant_a,
            role=UserRole.GYM_OWNER,
        )
        self.owner_b = User.objects.create_user(
            email='owner@beta.test',
            password='Password123!',
            tenant=self.tenant_b,
            role=UserRole.GYM_OWNER,
        )
        self.client_a = User.objects.create_user(
            email='member@alpha.test',
            password='Password123!',
            tenant=self.tenant_a,
            role=UserRole.CLIENT,
        )
        UserProfile.objects.get_or_create(user=self.owner_a)
        UserProfile.objects.get_or_create(user=self.client_a)

        self.api = APIClient()

    # ------------------------------------------------------------------
    # 1 & 2. Language registration, dynamic activation, & API permissions
    # ------------------------------------------------------------------
    def test_language_registration_and_provider_validation(self):
        # Non-admin cannot register a language
        self.api.force_authenticate(user=self.owner_a)
        res = self.api.post('/api/v1/localization/languages/', {
            'code': 'fr', 'name': 'French', 'native_name': 'Français', 'direction': 'ltr',
        }, format='json')
        self.assertEqual(res.status_code, 403)

        # Platform admin registers a supported language dynamically (no migration/code change)
        self.api.force_authenticate(user=self.platform_admin)
        res = self.api.post('/api/v1/localization/languages/', {
            'code': 'fr', 'name': 'French', 'native_name': 'Français', 'direction': 'ltr', 'is_active': False,
        }, format='json')
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data['code'], 'fr')
        self.assertTrue(res.data['is_provider_supported'])

        # Unsupported language code is rejected by provider validation
        bad = self.api.post('/api/v1/localization/languages/', {
            'code': 'xx-invalid', 'name': 'Invalid', 'native_name': 'Invalid',
        }, format='json')
        self.assertEqual(bad.status_code, 400)

    @patch('apps.localization.tasks.backfill_language_task.delay')
    def test_dynamic_language_activation_and_deactivation(self, mock_backfill_delay):
        self.api.force_authenticate(user=self.platform_admin)

        # Activate Arabic (RTL) and verify backfill task is queued
        res = self.api.post('/api/v1/localization/languages/ar/activate/', {'trigger_backfill': True}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.data['backfill_queued'])
        mock_backfill_delay.assert_called_once_with('ar')
        self.lang_ar.refresh_from_db()
        self.assertTrue(self.lang_ar.is_active)
        self.assertIn('ar', Language.get_active_codes())

        # Cannot deactivate default language
        res_def = self.api.post('/api/v1/localization/languages/en/deactivate/', format='json')
        self.assertEqual(res_def.status_code, 400)

        # Can deactivate non-default language
        res_deact = self.api.post('/api/v1/localization/languages/ar/deactivate/', format='json')
        self.assertEqual(res_deact.status_code, 200)
        self.lang_ar.refresh_from_db()
        self.assertFalse(self.lang_ar.is_active)

    # ------------------------------------------------------------------
    # 3. Language resolution priority
    # ------------------------------------------------------------------
    def test_language_resolution_priority(self):
        self.lang_ar.is_active = True
        self.lang_ar.save()

        self.tenant_a.default_language = 'ar'
        self.tenant_a.save(update_fields=['default_language'])
        profile = self.client_a.profile
        profile.preferred_language = 'es'
        profile.save(update_fields=['preferred_language'])

        class DummyReq:
            def __init__(self, accept='', user=None, tenant=None):
                self.headers = {'Accept-Language': accept} if accept else {}
                self.META = {'HTTP_ACCEPT_LANGUAGE': accept} if accept else {}
                self.user = user
                self.tenant = tenant

        # 1. Accept-Language wins over user & gym
        req1 = DummyReq(accept='ar-SA,es;q=0.8', user=self.client_a, tenant=self.tenant_a)
        self.assertEqual(LanguageResolutionService.resolve_request_language(req1), 'ar')

        # 2. User preferred_language wins over gym default
        req2 = DummyReq(accept='', user=self.client_a, tenant=self.tenant_a)
        self.assertEqual(LanguageResolutionService.resolve_request_language(req2), 'es')

        # 3. Gym default wins when user has no preference
        profile.preferred_language = ''
        profile.save(update_fields=['preferred_language'])
        req3 = DummyReq(accept='', user=self.client_a, tenant=self.tenant_a)
        self.assertEqual(LanguageResolutionService.resolve_request_language(req3), 'ar')

        # 4. System default fallback when gym has no default
        self.tenant_a.default_language = ''
        self.tenant_a.save(update_fields=['default_language'])
        req4 = DummyReq(accept='', user=self.client_a, tenant=self.tenant_a)
        self.assertEqual(LanguageResolutionService.resolve_request_language(req4), 'en')

    # ------------------------------------------------------------------
    # 4, 5, 7, 8, 9, 15. Auto translation, updates, dedupe, serializers & fallback
    # ------------------------------------------------------------------
    def test_auto_translation_outbox_updates_dedupe_and_serializer_fallback(self):
        # Create a translatable model -> post_save creates outbox event
        loc = Location.objects.create(tenant=self.tenant_a, name='Main Studio', address='100 Main St')
        tpl = ClassTemplate.objects.create(
            tenant=self.tenant_a,
            location=loc,
            name='Morning Yoga',
            description='Gentle stretching and breathwork',
            duration_min=60,
        )
        outbox_events = TranslationOutboxEvent.objects.filter(object_id=str(tpl.pk))
        self.assertEqual(outbox_events.count(), 1)
        outbox = outbox_events.first()

        # Process outbox synchronously (simulates Celery worker)
        result = TranslationService.process_outbox_event(str(outbox.id))
        self.assertEqual(result['status'], OutboxStatus.COMPLETED)
        self.assertEqual(result['translated'], 2)

        # Duplicate prevention: re-enqueueing unchanged content produces no new outbox event
        dup = TranslationService.enqueue_object_translation(tpl, dispatch_async=False)
        self.assertIsNone(dup)

        # Serializer returns Spanish when active language is 'es'
        with override_language('es'):
            data = ClassTemplateSerializer(tpl).data
            self.assertEqual(data['name'], '[es] Morning Yoga')
            self.assertEqual(data['description'], '[es] Gentle stretching and breathwork')

        # Bulk list serializer works with Redis caching
        with override_language('es'):
            list_data = ClassTemplateSerializer([tpl], many=True).data
            self.assertEqual(list_data[0]['name'], '[es] Morning Yoga')

        # Missing translation fallback: Arabic has no translation -> falls back to English source
        self.lang_ar.is_active = True
        self.lang_ar.save()
        with override_language('ar'):
            fallback_data = ClassTemplateSerializer(tpl).data
            self.assertEqual(fallback_data['name'], 'Morning Yoga')

        # Content update triggers re-translation of machine entries
        tpl.name = 'Sunrise Yoga'
        tpl.save(update_fields=['name'])
        latest_outbox = TranslationOutboxEvent.objects.filter(
            object_id=str(tpl.pk), status=OutboxStatus.PENDING
        ).first()
        self.assertIsNotNone(latest_outbox)
        TranslationService.process_outbox_event(str(latest_outbox.id))

        with override_language('es'):
            self.assertEqual(ClassTemplateSerializer(tpl).data['name'], '[es] Sunrise Yoga')

    # ------------------------------------------------------------------
    # 10 & 13. Manual overrides, outdated marking, revisions, & cache invalidation
    # ------------------------------------------------------------------
    def test_manual_override_protection_and_cache_invalidation(self):
        loc = Location.objects.create(
            tenant=self.tenant_a,
            name='Downtown Studio',
            address='123 Main St',
        )
        outbox = TranslationOutboxEvent.objects.filter(object_id=str(loc.pk)).first()
        TranslationService.process_outbox_event(str(outbox.id))

        ct = ContentType.objects.get_for_model(Location)
        entry = TranslationEntry.objects.get(
            content_type=ct, object_id=str(loc.pk), field_name='name', target_language='es'
        )

        # Populate cache
        get_translations_for_objects(Location, [str(loc.pk)], 'es', tenant_id=self.tenant_a.id)
        self.assertEqual(
            get_cached_object_translations(ct.id, str(loc.pk), 'es')['name'],
            '[es] Downtown Studio',
        )

        # Apply human override via API
        self.api.force_authenticate(user=self.owner_a)
        res = self.api.patch(
            f'/api/v1/localization/translations/{entry.id}/',
            {'translated_text': 'Estudio Centro', 'reason': 'Brand term'},
            format='json',
            HTTP_X_TENANT_ID=str(self.tenant_a.id),
        )
        self.assertEqual(res.status_code, 200)
        entry.refresh_from_db()
        self.assertTrue(entry.is_manual)
        self.assertTrue(entry.is_reviewed)
        self.assertEqual(entry.translated_text, 'Estudio Centro')
        self.assertGreaterEqual(TranslationRevision.objects.filter(entry=entry, is_manual=True).count(), 1)

        # Cache must be invalidated immediately on override
        self.assertIsNone(get_cached_object_translations(ct.id, str(loc.pk), 'es'))

        # Updating source content must NOT overwrite manual translation; must mark OUTDATED
        loc.name = 'Downtown Flagship'
        loc.save(update_fields=['name'])
        entry.refresh_from_db()
        self.assertEqual(entry.translated_text, 'Estudio Centro')
        self.assertEqual(entry.status, TranslationStatus.OUTDATED)

        # Controlled retranslation explicitly replaces the outdated manual translation
        retrans = TranslationService.retry_entry(entry, force_retranslate=True, dispatch_async=False)
        TranslationService.process_outbox_event(str(retrans.id))
        entry.refresh_from_db()
        self.assertEqual(entry.translated_text, '[es] Downtown Flagship')
        self.assertEqual(entry.status, TranslationStatus.COMPLETED)
        self.assertFalse(entry.is_manual)

    # ------------------------------------------------------------------
    # 6. Existing database backfill management command
    # ------------------------------------------------------------------
    def test_backfill_translations_management_command(self):
        with suppress_auto_translation():
            loc1 = Location.objects.create(tenant=self.tenant_a, name='North Club', address='1 North Way')
            loc2 = Location.objects.create(tenant=self.tenant_a, name='South Club', address='2 South Way')

        # No translations yet
        self.assertEqual(TranslationEntry.objects.filter(object_id__in=[str(loc1.pk), str(loc2.pk)]).count(), 0)

        out = StringIO()
        call_command(
            'backfill_translations',
            '--models=scheduling.Location',
            '--languages=es',
            '--batch-size=1',
            '--sync',
            stdout=out,
        )
        output = out.getvalue()
        self.assertIn('Backfill complete', output)

        run = TranslationBackfillRun.objects.order_by('-created_at').first()
        self.assertIsNotNone(run)
        self.assertEqual(run.status, BackfillStatus.COMPLETED)
        self.assertGreaterEqual(run.succeeded_jobs, 2)

        with override_language('es'):
            self.assertEqual(LocationSerializer(loc1).data['name'], '[es] North Club')
            self.assertEqual(LocationSerializer(loc2).data['name'], '[es] South Club')

    # ------------------------------------------------------------------
    # 11 & 12. Provider failures, Google Cloud v3 mocking, retries & dead-letter
    # ------------------------------------------------------------------
    def test_provider_failure_retries_and_dead_letter(self):
        loc = Location.objects.create(tenant=self.tenant_a, name='West Club', address='3 West Ave')
        outbox = TranslationOutboxEvent.objects.filter(object_id=str(loc.pk)).first()

        failing_provider = MagicMock()
        failing_provider.provider_name = 'google_cloud_v3'
        failing_provider.translate_batch.side_effect = TranslationProviderError(
            'Upstream 503', code='HTTP_503', retryable=True
        )

        # Attempt 1 -> FAILED + raises retryable error
        with self.assertRaises(TranslationProviderError):
            TranslationService.process_outbox_event(str(outbox.id), provider=failing_provider)
        outbox.refresh_from_db()
        self.assertEqual(outbox.status, OutboxStatus.FAILED)

        # Attempt 2 (reaches LOCALIZATION_MAX_RETRIES=2) -> DEAD_LETTER
        res = TranslationService.process_outbox_event(str(outbox.id), provider=failing_provider)
        self.assertEqual(res['status'], OutboxStatus.DEAD_LETTER)
        outbox.refresh_from_db()
        self.assertEqual(outbox.status, OutboxStatus.DEAD_LETTER)

        ct = ContentType.objects.get_for_model(Location)
        entry = TranslationEntry.objects.get(content_type=ct, object_id=str(loc.pk), field_name='name', target_language='es')
        self.assertEqual(entry.status, TranslationStatus.DEAD_LETTER)

        # Manual retry recovers once provider is healthy
        retry_outbox = TranslationService.retry_entry(entry, dispatch_async=False)
        TranslationService.process_outbox_event(str(retry_outbox.id))
        entry.refresh_from_db()
        self.assertEqual(entry.status, TranslationStatus.COMPLETED)
        self.assertEqual(entry.translated_text, '[es] West Club')

    @patch('apps.localization.providers.google_cloud.requests.request')
    @patch.object(GoogleCloudTranslationV3Provider, '_get_access_token', return_value='fake-token')
    def test_google_cloud_v3_provider_batch_usage_budget_and_rate_limit(self, _mock_token, mock_request):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            'translations': [
                {'translatedText': 'Hola Mundo', 'detectedLanguageCode': 'en'},
            ]
        }
        mock_request.return_value = mock_resp

        provider = GoogleCloudTranslationV3Provider(
            project_id='test-gcp-project',
            location='global',
            rate_limit_per_minute=2,
            cost_per_million_chars_usd=Decimal('20.00'),
        )
        batch = provider.translate_batch(['Hello World'], target_language='es', source_language='en', tenant=self.tenant_a)
        self.assertEqual(batch.translations[0].translated_text, 'Hola Mundo')
        self.assertEqual(batch.total_characters, 11)
        self.assertEqual(TranslationUsageLog.objects.filter(tenant=self.tenant_a, succeeded=True).count(), 1)

        # Budget enforcement
        TranslationBudget.objects.create(tenant=self.tenant_a, daily_character_limit=15, is_active=True)
        with self.assertRaises(TranslationBudgetExceededError):
            provider.translate_batch(['Another string exceeding budget'], target_language='es', tenant=self.tenant_a)

        # Rate limit enforcement
        TranslationBudget.objects.filter(tenant=self.tenant_a).delete()
        provider.translate_batch(['Ok 2'], target_language='es', tenant=self.tenant_a)
        with self.assertRaises(TranslationRateLimitError):
            provider.translate_batch(['Blocked 3'], target_language='es', tenant=self.tenant_a)

    # ------------------------------------------------------------------
    # 14. Tenant isolation
    # ------------------------------------------------------------------
    def test_tenant_isolation_on_translation_endpoints(self):
        loc_a = Location.objects.create(tenant=self.tenant_a, name='Alpha HQ', address='1 A')
        loc_b = Location.objects.create(tenant=self.tenant_b, name='Beta HQ', address='2 B')
        for obj in (loc_a, loc_b):
            ob = TranslationOutboxEvent.objects.filter(object_id=str(obj.pk)).first()
            TranslationService.process_outbox_event(str(ob.id))

        entry_b = TranslationEntry.objects.filter(object_id=str(loc_b.pk)).first()

        # Owner A can only see Tenant A's translations and gets 404 on Tenant B's entry
        self.api.force_authenticate(user=self.owner_a)
        list_res = self.api.get('/api/v1/localization/translations/', HTTP_X_TENANT_ID=str(self.tenant_a.id))
        self.assertEqual(list_res.status_code, 200)
        returned_ids = {item['object_id'] for item in list_res.data}
        self.assertIn(str(loc_a.pk), returned_ids)
        self.assertNotIn(str(loc_b.pk), returned_ids)

        cross_res = self.api.patch(
            f'/api/v1/localization/translations/{entry_b.id}/',
            {'translated_text': 'Hijacked'},
            format='json',
            HTTP_X_TENANT_ID=str(self.tenant_a.id),
        )
        self.assertEqual(cross_res.status_code, 404)

    # ------------------------------------------------------------------
    # 16. Communication localization (recipient language, NOT admin language)
    # ------------------------------------------------------------------
    @patch('apps.notifications.services.NotificationService._enqueue_deliver')
    def test_communication_uses_recipient_language_not_admin_language(self, _mock_deliver):
        # Recipient prefers Spanish; admin request is in English
        self.client_a.profile.preferred_language = 'es'
        self.client_a.profile.save(update_fields=['preferred_language'])

        template = NotificationTemplate.objects.create(
            tenant=self.tenant_a,
            name='Booking Confirmed',
            notification_type='BOOKING',
            title_template='Booking Confirmed',
            body_template='Hi {{first_name}}, your class is confirmed!',
        )
        NotificationAutomation.objects.create(
            tenant=self.tenant_a,
            event_trigger=AutomationEventTrigger.BOOKING_CONFIRMED,
            template=template,
            is_active=True,
        )

        from types import SimpleNamespace
        event = SimpleNamespace(
            tenant_id=self.tenant_a.id,
            recipient_id=self.client_a.id,
            event_type=AutomationEventTrigger.BOOKING_CONFIRMED,
            entity_id='booking-1',
            context_data={'first_name': 'Carlos'},
        )

        # Even if admin request is in English, recipient receives Spanish with placeholder preserved
        with override_language('en'):
            inbox = NotificationService.handle_event(event)

        self.assertIsNotNone(inbox)
        self.assertEqual(inbox.title, '[es] Booking Confirmed')
        self.assertIn('Carlos', inbox.body)
        self.assertTrue(inbox.body.startswith('[es]'))

        # SMS/WhatsApp localization helper preserves constraints & recipient language
        sms_text, sms_lang = CommunicationLocalizer.localize_sms_or_whatsapp(
            'Your membership renews tomorrow.',
            recipient=self.client_a,
            tenant=self.tenant_a,
            max_length=160,
        )
        self.assertEqual(sms_lang, 'es')
        self.assertEqual(sms_text, '[es] Your membership renews tomorrow.')

    # ------------------------------------------------------------------
    # 17. Preference & Gym Default Language APIs + Middleware Content-Language
    # ------------------------------------------------------------------
    def test_preference_apis_and_content_language_header(self):
        # Client updates own language preference
        self.api.force_authenticate(user=self.client_a)
        res = self.api.patch('/api/v1/localization/preferences/me/', {'preferred_language': 'es'}, format='json')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data['preferred_language'], 'es')

        # Client cannot update gym default language
        forbid = self.api.patch(
            '/api/v1/localization/preferences/gym/',
            {'default_language': 'es'},
            format='json',
            HTTP_X_TENANT_ID=str(self.tenant_a.id),
        )
        self.assertEqual(forbid.status_code, 403)

        # Gym Owner can update gym default language
        self.api.force_authenticate(user=self.owner_a)
        ok = self.api.patch(
            '/api/v1/localization/preferences/gym/',
            {'default_language': 'es'},
            format='json',
            HTTP_X_TENANT_ID=str(self.tenant_a.id),
        )
        self.assertEqual(ok.status_code, 200)
        self.tenant_a.refresh_from_db()
        self.assertEqual(self.tenant_a.default_language, 'es')

        # Middleware sets Content-Language header honoring Accept-Language
        lang_list = self.api.get('/api/v1/localization/languages/', HTTP_ACCEPT_LANGUAGE='es-ES,en;q=0.5')
        self.assertEqual(lang_list.status_code, 200)
        self.assertEqual(lang_list['Content-Language'], 'es')
