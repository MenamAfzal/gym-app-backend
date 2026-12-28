from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from apps.localization.context import normalize_language_code
from apps.localization.models import (
    Language,
    TranslationBackfillRun,
    TranslationBudget,
    TranslationEntry,
    TranslationRevision,
    TranslationUsageLog,
)


class LanguageSerializer(serializers.ModelSerializer):
    skip_provider_validation = serializers.BooleanField(write_only=True, required=False, default=False)

    class Meta:
        model = Language
        fields = [
            'id',
            'code',
            'name',
            'native_name',
            'direction',
            'is_active',
            'is_default',
            'provider_code',
            'is_provider_supported',
            'translation_available',
            'sort_order',
            'metadata',
            'created_at',
            'updated_at',
            'skip_provider_validation',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_code(self, value):
        code = normalize_language_code(value)
        if not code:
            raise serializers.ValidationError(_('A valid ISO language code is required.'))
        return code


class UserLanguagePreferenceSerializer(serializers.Serializer):
    preferred_language = serializers.CharField(max_length=16, allow_blank=True, required=True)
    effective_language = serializers.CharField(read_only=True)

    def validate_preferred_language(self, value):
        code = normalize_language_code(value)
        if not code:
            return ''
        if not Language.objects.filter(code=code, is_active=True).exists():
            raise serializers.ValidationError(
                _("Language '%(code)s' is not an active supported language.") % {'code': code}
            )
        return code


class GymLanguagePreferenceSerializer(serializers.Serializer):
    default_language = serializers.CharField(max_length=16, allow_blank=True, required=True)
    effective_language = serializers.CharField(read_only=True)

    def validate_default_language(self, value):
        code = normalize_language_code(value)
        if not code:
            return ''
        if not Language.objects.filter(code=code, is_active=True).exists():
            raise serializers.ValidationError(
                _("Language '%(code)s' is not an active supported language.") % {'code': code}
            )
        return code


class TranslationRevisionSerializer(serializers.ModelSerializer):
    changed_by_email = serializers.CharField(source='changed_by.email', read_only=True, default=None)

    class Meta:
        model = TranslationRevision
        fields = [
            'id',
            'version',
            'previous_text',
            'new_text',
            'source_hash',
            'is_manual',
            'provider',
            'changed_by',
            'changed_by_email',
            'reason',
            'created_at',
        ]
        read_only_fields = fields


class TranslationEntrySerializer(serializers.ModelSerializer):
    model_label = serializers.SerializerMethodField()
    revisions = TranslationRevisionSerializer(many=True, read_only=True)

    class Meta:
        model = TranslationEntry
        fields = [
            'id',
            'tenant',
            'model_label',
            'object_id',
            'field_name',
            'source_language',
            'target_language',
            'source_text',
            'source_hash',
            'translated_text',
            'provider',
            'status',
            'is_manual',
            'is_reviewed',
            'reviewed_by',
            'reviewed_at',
            'version',
            'retry_count',
            'last_error',
            'translated_at',
            'created_at',
            'updated_at',
            'revisions',
        ]
        read_only_fields = [
            'id',
            'tenant',
            'model_label',
            'object_id',
            'field_name',
            'source_language',
            'target_language',
            'source_text',
            'source_hash',
            'provider',
            'version',
            'retry_count',
            'last_error',
            'translated_at',
            'created_at',
            'updated_at',
            'revisions',
        ]

    def get_model_label(self, obj):
        return f'{obj.content_type.app_label}.{obj.content_type.model}'


class ManualTranslationOverrideSerializer(serializers.Serializer):
    translated_text = serializers.CharField(required=True, allow_blank=False)
    reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    mark_reviewed = serializers.BooleanField(required=False, default=True)


class TranslationBudgetSerializer(serializers.ModelSerializer):
    class Meta:
        model = TranslationBudget
        fields = [
            'id',
            'tenant',
            'daily_character_limit',
            'monthly_character_limit',
            'monthly_cost_cap_usd',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class TranslationBackfillRunSerializer(serializers.ModelSerializer):
    class Meta:
        model = TranslationBackfillRun
        fields = [
            'id',
            'status',
            'model_labels',
            'target_languages',
            'batch_size',
            'total_records',
            'processed_records',
            'queued_jobs',
            'succeeded_jobs',
            'failed_jobs',
            'last_cursor',
            'started_at',
            'finished_at',
            'error_summary',
            'created_at',
        ]
        read_only_fields = fields
