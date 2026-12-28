"""
Reusable DRF serializer mixins for transparent multilingual output with Redis bulk prefetching
and automatic fallback to the source language.
"""
from rest_framework import serializers

from apps.localization.cache import get_translations_for_objects
from apps.localization.context import get_current_language, normalize_language_code
from apps.localization.registry import registry
from apps.localization.services import LanguageResolutionService


class LocalizedListSerializer(serializers.ListSerializer):
    """
    Bulk-prefetches translations for an entire list of model instances in a single
    Redis MGET (+ at most one DB query on cache miss) to avoid N+1 translation lookups.
    """

    def to_representation(self, data):
        iterable = data.all() if hasattr(data, 'all') else list(data)
        items = list(iterable)
        if items and hasattr(self.child, '_resolve_target_language'):
            target_lang = self.child._resolve_target_language()
            model_cls = getattr(getattr(self.child, 'Meta', None), 'model', None)
            if target_lang and model_cls is not None and registry.is_registered(model_cls):
                object_ids = [str(obj.pk) for obj in items if getattr(obj, 'pk', None) is not None]
                request = self.context.get('request') if isinstance(self.context, dict) else None
                tenant = getattr(request, 'tenant', None) if request is not None else None
                prefetched = get_translations_for_objects(
                    model_cls,
                    object_ids,
                    target_lang,
                    tenant_id=getattr(tenant, 'id', None),
                )
                self.child._prefetched_translations = prefetched
        try:
            return [self.child.to_representation(item) for item in items]
        finally:
            if hasattr(self.child, '_prefetched_translations'):
                self.child._prefetched_translations = None


class LocalizedModelSerializerMixin:
    """
    Drop-in mixin for any DRF ModelSerializer whose model is registered in
    `apps.localization.registry`.

    - Preserves all existing field names and API contracts.
    - Overlays translated text for the resolved request language.
    - Falls back cleanly to the original source field when a translation is missing.
    - Uses `LocalizedListSerializer` automatically when `many=True` to eliminate N+1 queries.
    """

    @classmethod
    def many_init(cls, *args, **kwargs):
        meta = getattr(cls, 'Meta', None)
        if meta is not None and not getattr(meta, 'list_serializer_class', None):
            kwargs.setdefault('child', cls(*args, **kwargs))
            # Filter kwargs accepted by ListSerializer
            list_kwargs = {
                k: v for k, v in kwargs.items()
                if k in serializers.LIST_SERIALIZER_KWARGS or k == 'child'
            }
            return LocalizedListSerializer(*args, **list_kwargs)
        return super().many_init(*args, **kwargs)

    def _resolve_target_language(self) -> str | None:
        request = self.context.get('request') if isinstance(self.context, dict) else None
        if request is not None:
            # Re-resolve if DRF authenticated a user after middleware ran
            if getattr(request, 'user', None) and request.user.is_authenticated:
                return LanguageResolutionService.resolve_request_language(request)
            req_lang = getattr(request, 'language_code', None)
            if req_lang:
                return normalize_language_code(req_lang)
            return LanguageResolutionService.resolve_request_language(request)
        return get_current_language()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        config = registry.get_config(instance.__class__)
        if config is None:
            return data

        target_lang = self._resolve_target_language()
        if not target_lang:
            return data

        source_lang = registry.resolve_source_language(instance, config)
        if target_lang == source_lang:
            return data

        obj_id = str(instance.pk)
        prefetched = getattr(self, '_prefetched_translations', None)
        if isinstance(prefetched, dict) and obj_id in prefetched:
            field_map = prefetched[obj_id]
        else:
            tenant = registry.resolve_tenant(instance, config)
            fetched = get_translations_for_objects(
                instance.__class__,
                [obj_id],
                target_lang,
                tenant_id=getattr(tenant, 'id', None),
            )
            field_map = fetched.get(obj_id, {})

        for fname in config.get_valid_fields():
            if fname in data and fname in field_map and field_map[fname]:
                data[fname] = field_map[fname]

        return data
