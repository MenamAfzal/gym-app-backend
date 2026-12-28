"""
Core localization services:
- LanguageResolutionService: request & recipient language resolution with strict priority.
- TranslationService: transactional outbox enqueue, async batch processing, manual override
  protection, staleness tracking, provider validation, and ad-hoc communication translation.
"""
import hashlib
import logging
import re

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.localization.cache import invalidate_object_translations
from apps.localization.context import normalize_language_code
from apps.localization.models import (
    Language,
    OutboxStatus,
    TranslationEntry,
    TranslationOutboxEvent,
    TranslationRevision,
    TranslationStatus,
    compute_source_hash,
)
from apps.localization.providers import (
    TranslationProviderError,
    get_translation_provider,
)
from apps.localization.registry import registry

logger = logging.getLogger(__name__)

_PLACEHOLDER_RE = re.compile(r'(\{\{[^}]+\}\}|\{[^}]+\}|%\([^)]+\)[sd])')


class LanguageResolutionService:
    """
    Centralized language resolution.

    Request priority:
    1. Explicit Accept-Language header
    2. Authenticated user's saved language preference (UserProfile.preferred_language)
    3. Gym's default language (Tenant.default_language)
    4. System default language (Language.get_default_code())

    Recipient (communication) priority:
    1. Recipient user's saved language preference
    2. Recipient's / notification's gym default language
    3. System default language
    """

    @staticmethod
    def parse_accept_language(header_value: str | None) -> list[str]:
        """Parse an HTTP Accept-Language header into a quality-ordered list of normalized codes."""
        if not header_value:
            return []
        parsed: list[tuple[float, int, str]] = []
        for idx, raw_part in enumerate(str(header_value).split(',')):
            part = raw_part.strip()
            if not part:
                continue
            pieces = part.split(';')
            code = normalize_language_code(pieces[0])
            if not code or code == '*':
                continue
            quality = 1.0
            for param in pieces[1:]:
                param = param.strip()
                if param.startswith('q='):
                    try:
                        quality = float(param[2:])
                    except ValueError:
                        quality = 0.0
            parsed.append((quality, -idx, code))
        parsed.sort(reverse=True)
        return [code for _, _, code in parsed]

    @classmethod
    def match_active_language(cls, candidate: str | None, active_codes: list[str] | None = None) -> str | None:
        """Match a candidate code (exact or base-language prefix) against active DB languages."""
        code = normalize_language_code(candidate)
        if not code:
            return None
        actives = active_codes if active_codes is not None else Language.get_active_codes()
        active_set = {normalize_language_code(c) for c in actives}
        if code in active_set:
            return code
        base = code.split('-', 1)[0]
        if base in active_set:
            return base
        return None

    @classmethod
    def resolve_request_language(cls, request, *, user=None, tenant=None) -> str:
        active_codes = Language.get_active_codes()

        # 1. Explicit Accept-Language header
        accept_header = None
        if request is not None:
            accept_header = (
                request.headers.get('Accept-Language')
                if hasattr(request, 'headers')
                else request.META.get('HTTP_ACCEPT_LANGUAGE')
            )
        for candidate in cls.parse_accept_language(accept_header):
            matched = cls.match_active_language(candidate, active_codes)
            if matched:
                return matched

        # 2. Authenticated user's saved language preference
        resolved_user = user if user is not None else getattr(request, 'user', None)
        if resolved_user is not None and getattr(resolved_user, 'is_authenticated', False):
            user_lang = cls._get_user_language(resolved_user)
            matched = cls.match_active_language(user_lang, active_codes)
            if matched:
                return matched

        # 3. Gym's default language
        resolved_tenant = tenant if tenant is not None else getattr(request, 'tenant', None)
        if resolved_tenant is None and resolved_user is not None and getattr(resolved_user, 'is_authenticated', False):
            resolved_tenant = getattr(resolved_user, 'tenant', None)
        if resolved_tenant is not None:
            tenant_lang = getattr(resolved_tenant, 'default_language', '')
            matched = cls.match_active_language(tenant_lang, active_codes)
            if matched:
                return matched

        # 4. System default language
        return Language.get_default_code()

    @classmethod
    def resolve_recipient_language(cls, recipient, tenant=None) -> str:
        """Resolve language for outbound communications (always recipient-centric, never admin request)."""
        active_codes = Language.get_active_codes()

        if recipient is not None:
            user_lang = cls._get_user_language(recipient)
            matched = cls.match_active_language(user_lang, active_codes)
            if matched:
                return matched
            if tenant is None:
                tenant = getattr(recipient, 'tenant', None)

        if tenant is not None:
            tenant_lang = getattr(tenant, 'default_language', '')
            matched = cls.match_active_language(tenant_lang, active_codes)
            if matched:
                return matched

        return Language.get_default_code()

    @staticmethod
    def _get_user_language(user) -> str:
        try:
            profile = getattr(user, 'profile', None)
            if profile is not None:
                return getattr(profile, 'preferred_language', '') or ''
        except Exception:
            pass
        return ''


class TranslationService:
    """Orchestrates outbox queueing, provider execution, manual overrides, and cache invalidation."""

    @staticmethod
    def get_target_languages(source_language: str, explicit_targets: list[str] | None = None) -> list[Language]:
        src = normalize_language_code(source_language)
        qs = Language.objects.filter(
            is_active=True,
            translation_available=True,
            is_provider_supported=True,
        )
        if explicit_targets:
            normalized = [normalize_language_code(c) for c in explicit_targets if c]
            qs = qs.filter(code__in=normalized)
        return [lang for lang in qs.order_by('sort_order', 'code') if lang.code != src]

    @classmethod
    def enqueue_object_translation(
        cls,
        instance,
        *,
        field_names: list[str] | None = None,
        target_languages: list[str] | None = None,
        force_retranslate: bool = False,
        dispatch_async: bool = True,
    ) -> TranslationOutboxEvent | None:
        """
        Detect changed translatable fields on `instance`, mark any impacted manual overrides as
        OUTDATED (never overwriting them), and write a transactional outbox event.
        """
        config = registry.get_config(instance.__class__)
        if config is None:
            return None

        valid_fields = list(config.get_valid_fields())
        if field_names:
            requested = set(field_names)
            valid_fields = [f for f in valid_fields if f in requested]
        if not valid_fields:
            return None

        # Extract non-empty source values
        field_values: dict[str, str] = {}
        for fname in valid_fields:
            val = getattr(instance, fname, None)
            if isinstance(val, str) and val.strip():
                field_values[fname] = val

        if not field_values:
            return None

        source_lang = registry.resolve_source_language(instance, config)
        targets = cls.get_target_languages(source_lang, explicit_targets=target_languages)
        if not targets:
            return None

        ct = ContentType.objects.get_for_model(instance.__class__, for_concrete_model=False)
        obj_id = str(instance.pk)
        tenant = registry.resolve_tenant(instance, config)
        target_codes = [t.code for t in targets]

        existing_entries = {
            (e.field_name, e.target_language): e
            for e in TranslationEntry.objects.filter(
                content_type=ct,
                object_id=obj_id,
                field_name__in=list(field_values.keys()),
                target_language__in=target_codes,
            )
        }

        fields_needing_work: set[str] = set()
        langs_needing_work: set[str] = set()
        outdated_ids: list = []

        for fname, src_text in field_values.items():
            src_hash = compute_source_hash(src_text)
            for tcode in target_codes:
                entry = existing_entries.get((fname, tcode))
                if entry is None:
                    fields_needing_work.add(fname)
                    langs_needing_work.add(tcode)
                    continue

                hash_changed = entry.source_hash != src_hash
                if entry.is_manual and not force_retranslate:
                    # Manual translations are NEVER overwritten automatically; mark outdated if source changed
                    if hash_changed and entry.status != TranslationStatus.OUTDATED:
                        outdated_ids.append(entry.id)
                    continue

                if force_retranslate or hash_changed or entry.status in (
                    TranslationStatus.PENDING,
                    TranslationStatus.FAILED,
                    TranslationStatus.OUTDATED,
                ):
                    fields_needing_work.add(fname)
                    langs_needing_work.add(tcode)

        if outdated_ids:
            TranslationEntry.objects.filter(id__in=outdated_ids).update(
                status=TranslationStatus.OUTDATED,
                updated_at=timezone.now(),
            )
            invalidate_object_translations(ct.id, obj_id, target_codes)

        if not fields_needing_work:
            return None

        sorted_fields = sorted(fields_needing_work)
        sorted_langs = sorted(langs_needing_work)
        hash_material = '|'.join(
            f'{f}:{compute_source_hash(field_values[f])}' for f in sorted_fields
        ) + '|' + ','.join(sorted_langs) + f'|{force_retranslate}'
        dedupe_key = hashlib.sha256(f'{ct.id}:{obj_id}:{hash_material}'.encode('utf-8')).hexdigest()

        # Duplicate prevention: avoid queuing identical pending/dispatched outbox event
        existing_outbox = TranslationOutboxEvent.objects.filter(
            dedupe_key=dedupe_key,
            status__in=[OutboxStatus.PENDING, OutboxStatus.DISPATCHED],
        ).first()
        if existing_outbox:
            return existing_outbox

        outbox = TranslationOutboxEvent.objects.create(
            tenant=tenant,
            content_type=ct,
            object_id=obj_id,
            field_names=sorted_fields,
            source_language=source_lang,
            target_languages=sorted_langs,
            force_retranslate=force_retranslate,
            dedupe_key=dedupe_key,
            status=OutboxStatus.PENDING,
        )

        if dispatch_async:
            outbox_id = str(outbox.id)
            transaction.on_commit(lambda oid=outbox_id: cls._dispatch_outbox_async(oid))

        return outbox

    @staticmethod
    def _dispatch_outbox_async(outbox_id: str) -> None:
        from apps.localization.tasks import dispatch_outbox_event_task

        try:
            dispatch_outbox_event_task.delay(outbox_id)
        except Exception as exc:
            # Outbox row stays PENDING so the Celery Beat sweep picks it up reliably
            logger.warning('Could not immediately enqueue outbox %s (will be swept): %s', outbox_id, exc)

    @classmethod
    def _load_object(cls, content_type: ContentType, object_id: str):
        model_cls = content_type.model_class()
        if model_cls is None:
            return None
        manager = getattr(model_cls, 'all_objects', None) or model_cls._default_manager
        return manager.filter(pk=object_id).first()

    @classmethod
    def process_outbox_event(cls, outbox_id: str, *, provider=None) -> dict:
        """
        Execute a TranslationOutboxEvent synchronously (called by Celery worker or --sync backfill).
        Batches fields per target language, respects manual overrides, updates statuses, and
        invalidates Redis caches.
        """
        outbox = TranslationOutboxEvent.objects.select_related('content_type', 'tenant').filter(id=outbox_id).first()
        if outbox is None:
            return {'status': 'missing', 'translated': 0, 'failed': 0}

        if outbox.status == OutboxStatus.COMPLETED:
            return {'status': 'already_completed', 'translated': 0, 'failed': 0}

        outbox.status = OutboxStatus.DISPATCHED
        outbox.attempts += 1
        outbox.dispatched_at = timezone.now()
        outbox.save(update_fields=['status', 'attempts', 'dispatched_at', 'updated_at'])

        instance = cls._load_object(outbox.content_type, outbox.object_id)
        if instance is None:
            outbox.status = OutboxStatus.COMPLETED
            outbox.completed_at = timezone.now()
            outbox.save(update_fields=['status', 'completed_at', 'updated_at'])
            return {'status': 'object_deleted', 'translated': 0, 'failed': 0}

        config = registry.get_config(instance.__class__)
        if config is None:
            outbox.status = OutboxStatus.COMPLETED
            outbox.completed_at = timezone.now()
            outbox.save(update_fields=['status', 'completed_at', 'updated_at'])
            return {'status': 'unregistered', 'translated': 0, 'failed': 0}

        provider = provider or get_translation_provider()
        max_retries = int(getattr(settings, 'LOCALIZATION_MAX_RETRIES', 5))
        source_lang = normalize_language_code(outbox.source_language) or registry.resolve_source_language(instance, config)
        targets = cls.get_target_languages(source_lang, explicit_targets=outbox.target_languages or None)
        tenant = outbox.tenant or registry.resolve_tenant(instance, config)
        html_field_set = set(config.html_fields)

        translated_count = 0
        failed_count = 0
        retryable_failure = False
        last_error = ''
        invalidated_langs: set[str] = set()

        for lang_obj in targets:
            tcode = lang_obj.code
            provider_target = lang_obj.get_provider_code()

            # Group fields by mime_type ('text/plain' vs 'text/html') for clean batching
            batches_by_mime: dict[str, list[tuple[str, str, str, TranslationEntry]]] = {}

            for fname in outbox.field_names:
                raw_val = getattr(instance, fname, None)
                if not isinstance(raw_val, str) or not raw_val.strip():
                    continue
                src_hash = compute_source_hash(raw_val)

                entry, _ = TranslationEntry.objects.get_or_create(
                    content_type=outbox.content_type,
                    object_id=outbox.object_id,
                    field_name=fname,
                    target_language=tcode,
                    defaults={
                        'tenant': tenant,
                        'source_language': source_lang,
                        'source_text': raw_val,
                        'source_hash': src_hash,
                        'provider': provider.provider_name,
                        'status': TranslationStatus.PENDING,
                    },
                )

                # Respect manual overrides unless explicitly forced
                if entry.is_manual and not outbox.force_retranslate:
                    if entry.source_hash != src_hash and entry.status != TranslationStatus.OUTDATED:
                        entry.status = TranslationStatus.OUTDATED
                        entry.save(update_fields=['status', 'updated_at'])
                        invalidated_langs.add(tcode)
                    continue

                # Idempotency: skip if already completed for the exact same source hash
                if (
                    not outbox.force_retranslate
                    and entry.status == TranslationStatus.COMPLETED
                    and entry.source_hash == src_hash
                    and entry.translated_text
                ):
                    continue

                mime = 'text/html' if fname in html_field_set else 'text/plain'
                batches_by_mime.setdefault(mime, []).append((fname, raw_val, src_hash, entry))

            for mime_type, items in batches_by_mime.items():
                texts = [item[1] for item in items]
                entry_ids = [item[3].id for item in items]
                TranslationEntry.objects.filter(id__in=entry_ids).update(
                    status=TranslationStatus.PROCESSING,
                    updated_at=timezone.now(),
                )

                try:
                    batch_res = provider.translate_batch(
                        texts,
                        target_language=provider_target,
                        source_language=source_lang,
                        mime_type=mime_type,
                        tenant=tenant,
                    )
                except TranslationProviderError as exc:
                    failed_count += len(items)
                    last_error = str(exc)
                    if exc.retryable:
                        retryable_failure = True
                    for _, raw_val, src_hash, entry in items:
                        entry.retry_count += 1
                        entry.last_error = str(exc)[:1000]
                        entry.source_text = raw_val
                        entry.source_hash = src_hash
                        entry.status = (
                            TranslationStatus.DEAD_LETTER
                            if (not exc.retryable or entry.retry_count >= max_retries)
                            else TranslationStatus.FAILED
                        )
                        entry.save(
                            update_fields=['retry_count', 'last_error', 'source_text', 'source_hash', 'status', 'updated_at']
                        )
                    continue

                now = timezone.now()
                for (_, raw_val, src_hash, entry), res in zip(items, batch_res.translations):
                    previous_text = entry.translated_text
                    entry.tenant = tenant
                    entry.source_language = source_lang
                    entry.source_text = raw_val
                    entry.source_hash = src_hash
                    entry.translated_text = res.translated_text
                    entry.provider = res.provider or provider.provider_name
                    entry.status = TranslationStatus.COMPLETED
                    entry.last_error = ''
                    entry.translated_at = now
                    if outbox.force_retranslate:
                        entry.is_manual = False
                        entry.is_reviewed = False
                    if previous_text and previous_text != res.translated_text:
                        entry.version += 1
                    entry.save()

                    if previous_text != res.translated_text:
                        TranslationRevision.objects.create(
                            entry=entry,
                            version=entry.version,
                            previous_text=previous_text,
                            new_text=res.translated_text,
                            source_hash=src_hash,
                            is_manual=False,
                            provider=entry.provider,
                            reason='Automatic translation' if not outbox.force_retranslate else 'Controlled retranslation',
                        )
                    translated_count += 1
                    invalidated_langs.add(tcode)

        if invalidated_langs:
            invalidate_object_translations(outbox.content_type_id, outbox.object_id, list(invalidated_langs))

        if failed_count == 0:
            outbox.status = OutboxStatus.COMPLETED
            outbox.completed_at = timezone.now()
            outbox.last_error = ''
        elif not retryable_failure or outbox.attempts >= max_retries:
            outbox.status = OutboxStatus.DEAD_LETTER
            outbox.last_error = last_error[:1000]
        else:
            outbox.status = OutboxStatus.FAILED
            outbox.last_error = last_error[:1000]
        outbox.save(update_fields=['status', 'completed_at', 'last_error', 'updated_at'])

        if failed_count > 0 and retryable_failure and outbox.attempts < max_retries:
            raise TranslationProviderError(last_error or 'Transient translation failure.', retryable=True)

        return {
            'status': outbox.status,
            'translated': translated_count,
            'failed': failed_count,
        }

    @classmethod
    @transaction.atomic
    def set_manual_override(
        cls,
        entry: TranslationEntry,
        translated_text: str,
        *,
        user=None,
        reason: str = '',
        mark_reviewed: bool = True,
    ) -> TranslationEntry:
        """Apply a human translation override, record revision history, and invalidate Redis cache."""
        previous_text = entry.translated_text
        entry.translated_text = translated_text
        entry.is_manual = True
        entry.is_reviewed = bool(mark_reviewed)
        entry.reviewed_by = user if mark_reviewed else entry.reviewed_by
        entry.reviewed_at = timezone.now() if mark_reviewed else entry.reviewed_at
        entry.status = TranslationStatus.COMPLETED
        entry.translated_at = timezone.now()
        entry.last_error = ''
        entry.version += 1
        # Sync source_hash with current live object if available
        live_obj = cls._load_object(entry.content_type, entry.object_id)
        if live_obj is not None:
            current_src = getattr(live_obj, entry.field_name, None)
            if isinstance(current_src, str):
                entry.source_text = current_src
                entry.source_hash = compute_source_hash(current_src)
        entry.save()

        TranslationRevision.objects.create(
            entry=entry,
            version=entry.version,
            previous_text=previous_text,
            new_text=translated_text,
            source_hash=entry.source_hash,
            is_manual=True,
            provider='manual',
            changed_by=user,
            reason=reason or 'Manual translation override',
        )
        invalidate_object_translations(entry.content_type_id, entry.object_id, [entry.target_language])
        return entry

    @classmethod
    def retry_entry(cls, entry: TranslationEntry, *, force_retranslate: bool = False, dispatch_async: bool = True) -> TranslationOutboxEvent | None:
        """Re-queue a failed, dead-letter, or outdated TranslationEntry."""
        live_obj = cls._load_object(entry.content_type, entry.object_id)
        if live_obj is None:
            return None
        if entry.status in (TranslationStatus.FAILED, TranslationStatus.DEAD_LETTER):
            entry.status = TranslationStatus.PENDING
            entry.retry_count = 0
            entry.last_error = ''
            entry.save(update_fields=['status', 'retry_count', 'last_error', 'updated_at'])

        return cls.enqueue_object_translation(
            live_obj,
            field_names=[entry.field_name],
            target_languages=[entry.target_language],
            force_retranslate=force_retranslate,
            dispatch_async=dispatch_async,
        )

    @classmethod
    def validate_language_with_provider(cls, code: str, provider_code: str = '', provider=None) -> bool:
        """Check whether the configured translation provider supports a language code."""
        provider = provider or get_translation_provider()
        check_code = (provider_code or code or '').strip()
        if not check_code:
            return False
        return provider.validate_language_pair(None, check_code)

    @classmethod
    def translate_ad_hoc_text(
        cls,
        text: str,
        target_language: str,
        *,
        source_language: str | None = None,
        tenant=None,
        mime_type: str = 'text/plain',
        provider=None,
    ) -> str:
        """
        Translate an ad-hoc communication string (e.g. system notification or email) into the
        recipient's preferred language while preserving template placeholders ({{var}}, {var})
        and caching results in Redis. Falls back safely to the original text on any error.
        """
        if not text or not text.strip():
            return text
        if not getattr(settings, 'LOCALIZATION_ENABLED', True):
            return text

        tgt = normalize_language_code(target_language)
        src = normalize_language_code(source_language) or Language.get_default_code()
        if not tgt or tgt == src:
            return text

        lang_obj = Language.objects.filter(code=tgt, is_active=True, translation_available=True).first()
        if lang_obj is None:
            return text

        cache_hash = hashlib.sha256(f'{src}:{tgt}:{mime_type}:{text}'.encode('utf-8')).hexdigest()
        cache_key = f'loc:v1:adhoc:{cache_hash}'
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception:
            pass

        # Protect placeholders from machine translation distortion
        placeholders: dict[str, str] = {}

        def _stash(match):
            token = f'__PH_{len(placeholders)}__'
            placeholders[token] = match.group(0)
            return token

        protected = _PLACEHOLDER_RE.sub(_stash, text)
        try:
            provider = provider or get_translation_provider()
            res = provider.translate_text(
                protected,
                target_language=lang_obj.get_provider_code(),
                source_language=src,
                mime_type=mime_type,
                tenant=tenant,
            )
            translated = res.translated_text or text
        except Exception as exc:
            logger.warning('Ad-hoc communication translation failed (%s -> %s): %s', src, tgt, exc)
            return text

        for token, original_ph in placeholders.items():
            translated = translated.replace(token, original_ph)

        try:
            cache.set(cache_key, translated, timeout=int(getattr(settings, 'LOCALIZATION_CACHE_TTL', 3600)))
        except Exception:
            pass

        return translated
