from django.contrib import admin
from apps.localization.models import (
    Language,
    TranslationBackfillRun,
    TranslationBudget,
    TranslationEntry,
    TranslationOutboxEvent,
    TranslationRevision,
    TranslationUsageLog,
)


@admin.register(Language)
class LanguageAdmin(admin.ModelAdmin):
    list_display = ('code', 'name', 'native_name', 'direction', 'is_active', 'is_default', 'provider_code', 'is_provider_supported', 'sort_order')
    list_filter = ('is_active', 'is_default', 'direction', 'is_provider_supported')
    search_fields = ('code', 'name', 'native_name')
    ordering = ('sort_order', 'code')


@admin.register(TranslationEntry)
class TranslationEntryAdmin(admin.ModelAdmin):
    list_display = ('content_type', 'object_id', 'field_name', 'source_language', 'target_language', 'status', 'is_manual', 'is_reviewed', 'version', 'translated_at')
    list_filter = ('status', 'target_language', 'is_manual', 'is_reviewed', 'provider')
    search_fields = ('object_id', 'field_name', 'source_text', 'translated_text')
    readonly_fields = ('source_hash', 'translated_at', 'created_at', 'updated_at')


@admin.register(TranslationRevision)
class TranslationRevisionAdmin(admin.ModelAdmin):
    list_display = ('entry', 'version', 'is_manual', 'provider', 'changed_by', 'created_at')
    list_filter = ('is_manual', 'provider')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(TranslationOutboxEvent)
class TranslationOutboxEventAdmin(admin.ModelAdmin):
    list_display = ('content_type', 'object_id', 'source_language', 'status', 'attempts', 'created_at', 'dispatched_at')
    list_filter = ('status', 'source_language')
    search_fields = ('object_id', 'dedupe_key')


@admin.register(TranslationUsageLog)
class TranslationUsageLogAdmin(admin.ModelAdmin):
    list_display = ('provider', 'tenant', 'source_language', 'target_language', 'character_count', 'estimated_cost_usd', 'succeeded', 'created_at')
    list_filter = ('provider', 'target_language', 'succeeded')


@admin.register(TranslationBudget)
class TranslationBudgetAdmin(admin.ModelAdmin):
    list_display = ('tenant', 'daily_character_limit', 'monthly_character_limit', 'monthly_cost_cap_usd', 'is_active')
    list_filter = ('is_active',)


@admin.register(TranslationBackfillRun)
class TranslationBackfillRunAdmin(admin.ModelAdmin):
    list_display = ('id', 'status', 'processed_records', 'total_records', 'queued_jobs', 'succeeded_jobs', 'failed_jobs', 'started_at', 'finished_at')
    list_filter = ('status',)
