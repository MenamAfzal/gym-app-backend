"""
Core database models for the centralized multilingual infrastructure.

Design principles:
- Dynamic language registry (no schema migrations or code changes to add a language).
- Centralized polymorphic TranslationEntry table with unique constraints and indexes so
  existing production models gain full multilingual support without altering their tables.
- Optional django-parler compatibility for greenfield models.
- Reliable transactional outbox (TranslationOutboxEvent) for async Celery dispatch.
- Full revision history, manual override protection, cost/usage tracking, and resumable backfill.
"""
import hashlib
from decimal import Decimal

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import models, transaction
from django.utils.translation import gettext_lazy as _

from core_models.mixins.timestamps import TimestampMixin
from core_models.mixins.uuid_mixin import UUIDMixin
from apps.localization.context import normalize_language_code


ACTIVE_LANGUAGES_CACHE_KEY = 'localization:active_languages:v1'
DEFAULT_LANGUAGE_CACHE_KEY = 'localization:default_language:v1'
LANGUAGE_META_CACHE_TTL = 300


def compute_source_hash(text: str | None) -> str:
    """Deterministic SHA-256 hash of source content for deduplication and staleness checks."""
    normalized = (text or '').strip()
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


class TextDirection(models.TextChoices):
    LTR = 'ltr', _('Left-to-Right')
    RTL = 'rtl', _('Right-to-Left')


class TranslationStatus(models.TextChoices):
    PENDING = 'pending', _('Pending')
    PROCESSING = 'processing', _('Processing')
    COMPLETED = 'completed', _('Completed')
    FAILED = 'failed', _('Failed')
    OUTDATED = 'outdated', _('Outdated')
    DEAD_LETTER = 'dead_letter', _('Dead Letter')


class OutboxStatus(models.TextChoices):
    PENDING = 'pending', _('Pending')
    DISPATCHED = 'dispatched', _('Dispatched')
    COMPLETED = 'completed', _('Completed')
    FAILED = 'failed', _('Failed')
    DEAD_LETTER = 'dead_letter', _('Dead Letter')


class BackfillStatus(models.TextChoices):
    PENDING = 'pending', _('Pending')
    RUNNING = 'running', _('Running')
    COMPLETED = 'completed', _('Completed')
    PARTIAL = 'partial', _('Completed With Errors')
    FAILED = 'failed', _('Failed')


class Language(UUIDMixin, TimestampMixin):
    """
    Dynamic language registry.
    Adding or activating a language requires only a DB record — no migrations or code changes.
    """
    code = models.CharField(
        max_length=16,
        unique=True,
        db_index=True,
        help_text=_("ISO 639-1 / BCP-47 language code (e.g., 'en', 'es', 'ar', 'zh-cn')."),
    )
    name = models.CharField(
        max_length=100,
        help_text=_("English display name of the language (e.g., 'Arabic')."),
    )
    native_name = models.CharField(
        max_length=100,
        help_text=_("Native display name of the language (e.g., 'العربية')."),
    )
    direction = models.CharField(
        max_length=3,
        choices=TextDirection.choices,
        default=TextDirection.LTR,
        help_text=_("Text direction: 'ltr' or 'rtl'."),
    )
    is_active = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_("Whether this language is active for API responses and automatic translation."),
    )
    is_default = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_("Whether this is the system-wide default fallback language."),
    )
    provider_code = models.CharField(
        max_length=32,
        blank=True,
        default='',
        help_text=_("Provider-specific language code mapping (defaults to ISO code if blank)."),
    )
    is_provider_supported = models.BooleanField(
        default=True,
        help_text=_("Whether the configured translation provider supports this language."),
    )
    translation_available = models.BooleanField(
        default=True,
        help_text=_("Whether automated machine translation is enabled for this language."),
    )
    sort_order = models.PositiveIntegerField(default=100)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ['sort_order', 'name']
        verbose_name = _('Language')
        verbose_name_plural = _('Languages')
        indexes = [
            models.Index(fields=['is_active', 'sort_order'], name='loc_lang_active_sort_idx'),
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"

    def get_provider_code(self) -> str:
        return (self.provider_code or self.code).strip()

    @classmethod
    def invalidate_cache(cls) -> None:
        try:
            cache.delete_many([ACTIVE_LANGUAGES_CACHE_KEY, DEFAULT_LANGUAGE_CACHE_KEY])
        except Exception:
            pass

    @classmethod
    def get_default_code(cls) -> str:
        fallback = normalize_language_code(getattr(settings, 'LOCALIZATION_DEFAULT_LANGUAGE', 'en')) or 'en'
        try:
            cached = cache.get(DEFAULT_LANGUAGE_CACHE_KEY)
            if cached:
                return cached
        except Exception:
            pass

        default_lang = cls.objects.filter(is_default=True).values_list('code', flat=True).first()
        code = normalize_language_code(default_lang) or fallback
        try:
            cache.set(DEFAULT_LANGUAGE_CACHE_KEY, code, LANGUAGE_META_CACHE_TTL)
        except Exception:
            pass
        return code

    @classmethod
    def get_active_codes(cls) -> list[str]:
        try:
            cached = cache.get(ACTIVE_LANGUAGES_CACHE_KEY)
            if cached is not None:
                return list(cached)
        except Exception:
            pass

        codes = list(
            cls.objects.filter(is_active=True)
            .order_by('sort_order', 'code')
            .values_list('code', flat=True)
        )
        if not codes:
            codes = [cls.get_default_code()]
        try:
            cache.set(ACTIVE_LANGUAGES_CACHE_KEY, codes, LANGUAGE_META_CACHE_TTL)
        except Exception:
            pass
        return codes

    def save(self, *args, **kwargs):
        self.code = normalize_language_code(self.code)
        if self.is_default:
            self.is_active = True
        with transaction.atomic():
            if self.is_default:
                Language.objects.exclude(pk=self.pk).filter(is_default=True).update(is_default=False)
            super().save(*args, **kwargs)
        self.invalidate_cache()

    def delete(self, *args, **kwargs):
        res = super().delete(*args, **kwargs)
        self.invalidate_cache()
        return res


class TranslationEntry(UUIDMixin, TimestampMixin):
    """
    Centralized persistent translation store for any registered Django model field.
    Preserves original model columns untouched while supporting full versioned translations,
    manual overrides, staleness tracking, and tenant isolation.
    """
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='translation_entries',
        db_index=True,
        help_text=_("Owning tenant for tenant-scoped content; NULL for global/platform models."),
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        db_index=True,
    )
    object_id = models.CharField(max_length=64, db_index=True)
    content_object = GenericForeignKey('content_type', 'object_id')

    field_name = models.CharField(max_length=100, db_index=True)
    source_language = models.CharField(max_length=16, default='en', db_index=True)
    target_language = models.CharField(max_length=16, db_index=True)

    source_text = models.TextField(blank=True, default='')
    source_hash = models.CharField(max_length=64, db_index=True)
    translated_text = models.TextField(blank=True, default='')

    provider = models.CharField(max_length=64, blank=True, default='google_cloud_v3')
    status = models.CharField(
        max_length=20,
        choices=TranslationStatus.choices,
        default=TranslationStatus.PENDING,
        db_index=True,
    )

    is_manual = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_("True when edited/approved by a human; protected from automatic overwrites."),
    )
    is_reviewed = models.BooleanField(
        default=False,
        db_index=True,
        help_text=_("True when reviewed by a translator or admin."),
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_translations',
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    version = models.PositiveIntegerField(default=1)
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    translated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _('Translation Entry')
        verbose_name_plural = _('Translation Entries')
        ordering = ['-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['content_type', 'object_id', 'field_name', 'target_language'],
                name='uniq_translation_entry_obj_field_lang',
            ),
        ]
        indexes = [
            models.Index(
                fields=['content_type', 'object_id', 'target_language'],
                name='loc_entry_ct_obj_lang_idx',
            ),
            models.Index(
                fields=['tenant', 'status', 'target_language'],
                name='loc_entry_tenant_status_idx',
            ),
            models.Index(
                fields=['status', 'retry_count'],
                name='loc_entry_status_retry_idx',
            ),
        ]

    def __str__(self):
        return f"{self.content_type.model}({self.object_id}).{self.field_name} [{self.source_language}->{self.target_language}] ({self.status})"

    def save(self, *args, **kwargs):
        self.source_language = normalize_language_code(self.source_language) or 'en'
        self.target_language = normalize_language_code(self.target_language)
        if self.source_text and not self.source_hash:
            self.source_hash = compute_source_hash(self.source_text)
        super().save(*args, **kwargs)


class TranslationRevision(UUIDMixin, TimestampMixin):
    """Immutable audit log of translation text revisions (machine and manual)."""
    entry = models.ForeignKey(
        TranslationEntry,
        on_delete=models.CASCADE,
        related_name='revisions',
    )
    version = models.PositiveIntegerField(default=1)
    previous_text = models.TextField(blank=True, default='')
    new_text = models.TextField(blank=True, default='')
    source_hash = models.CharField(max_length=64, blank=True, default='')
    is_manual = models.BooleanField(default=False)
    provider = models.CharField(max_length=64, blank=True, default='')
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='translation_revisions',
    )
    reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-version', '-created_at']
        verbose_name = _('Translation Revision')
        verbose_name_plural = _('Translation Revisions')
        indexes = [
            models.Index(fields=['entry', 'version'], name='loc_rev_entry_ver_idx'),
        ]

    def __str__(self):
        return f"Revision v{self.version} of {self.entry_id}"


class TranslationOutboxEvent(UUIDMixin, TimestampMixin):
    """
    Transactional outbox event for reliable, crash-safe async translation dispatch.
    Written atomically alongside model writes and dispatched via transaction.on_commit()
    with a Celery Beat recovery sweep for any undispatched rows.
    """
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='translation_outbox_events',
        db_index=True,
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        db_index=True,
    )
    object_id = models.CharField(max_length=64, db_index=True)
    field_names = models.JSONField(default=list)
    source_language = models.CharField(max_length=16, default='en')
    target_languages = models.JSONField(
        default=list,
        blank=True,
        help_text=_("Specific target languages; empty list means all active languages."),
    )
    force_retranslate = models.BooleanField(default=False)
    dedupe_key = models.CharField(max_length=128, blank=True, default='', db_index=True)

    status = models.CharField(
        max_length=20,
        choices=OutboxStatus.choices,
        default=OutboxStatus.PENDING,
        db_index=True,
    )
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    dispatched_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['created_at']
        verbose_name = _('Translation Outbox Event')
        verbose_name_plural = _('Translation Outbox Events')
        indexes = [
            models.Index(fields=['status', 'created_at'], name='loc_outbox_status_created_idx'),
            models.Index(fields=['content_type', 'object_id', 'status'], name='loc_outbox_obj_status_idx'),
        ]

    def __str__(self):
        return f"Outbox({self.content_type.model}:{self.object_id}, status={self.status})"


class TranslationUsageLog(UUIDMixin, TimestampMixin):
    """Tracks provider character volume and estimated cost for budgeting and observability."""
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='translation_usage_logs',
        db_index=True,
    )
    provider = models.CharField(max_length=64, db_index=True)
    source_language = models.CharField(max_length=16, blank=True, default='')
    target_language = models.CharField(max_length=16, blank=True, default='', db_index=True)
    character_count = models.PositiveIntegerField(default=0)
    request_count = models.PositiveIntegerField(default=1)
    estimated_cost_usd = models.DecimalField(
        max_digits=12,
        decimal_places=6,
        default=Decimal('0.000000'),
    )
    succeeded = models.BooleanField(default=True, db_index=True)
    error_code = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('Translation Usage Log')
        verbose_name_plural = _('Translation Usage Logs')
        indexes = [
            models.Index(fields=['tenant', 'created_at'], name='loc_usage_tenant_created_idx'),
            models.Index(fields=['provider', 'created_at'], name='loc_usage_prov_created_idx'),
        ]

    def __str__(self):
        return f"{self.provider}: {self.character_count} chars ({self.target_language})"


class TranslationBudget(UUIDMixin, TimestampMixin):
    """Optional daily/monthly character and USD cost caps (per-tenant or global when tenant=None)."""
    tenant = models.OneToOneField(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='translation_budget',
    )
    daily_character_limit = models.PositiveBigIntegerField(
        default=0,
        help_text=_("0 means unlimited."),
    )
    monthly_character_limit = models.PositiveBigIntegerField(
        default=0,
        help_text=_("0 means unlimited."),
    )
    monthly_cost_cap_usd = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=Decimal('0.00'),
        help_text=_("0.00 means unlimited."),
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = _('Translation Budget')
        verbose_name_plural = _('Translation Budgets')

    def __str__(self):
        scope = self.tenant.name if self.tenant_id else 'Global'
        return f"TranslationBudget({scope})"


class TranslationBackfillRun(UUIDMixin, TimestampMixin):
    """Tracks resumable database backfill runs and language-activation backfills."""
    status = models.CharField(
        max_length=20,
        choices=BackfillStatus.choices,
        default=BackfillStatus.PENDING,
        db_index=True,
    )
    model_labels = models.JSONField(default=list, blank=True)
    target_languages = models.JSONField(default=list, blank=True)
    batch_size = models.PositiveIntegerField(default=100)
    total_records = models.PositiveIntegerField(default=0)
    processed_records = models.PositiveIntegerField(default=0)
    queued_jobs = models.PositiveIntegerField(default=0)
    succeeded_jobs = models.PositiveIntegerField(default=0)
    failed_jobs = models.PositiveIntegerField(default=0)
    last_cursor = models.JSONField(
        default=dict,
        blank=True,
        help_text=_("Resumable checkpoint: {model_label: last_processed_pk}."),
    )
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_summary = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        verbose_name = _('Translation Backfill Run')
        verbose_name_plural = _('Translation Backfill Runs')

    def __str__(self):
        return f"BackfillRun({self.id}, {self.status}, {self.processed_records}/{self.total_records})"
