"""
Redis-backed translation cache with bulk object lookup and automatic invalidation.
"""
import logging
from django.conf import settings
from django.core.cache import cache

from apps.localization.context import normalize_language_code

logger = logging.getLogger(__name__)

CACHE_PREFIX = 'loc:v1'


def _ttl() -> int:
    return int(getattr(settings, 'LOCALIZATION_CACHE_TTL', 3600))


def make_object_cache_key(content_type_id: int, object_id: str, target_language: str) -> str:
    lang = normalize_language_code(target_language)
    return f'{CACHE_PREFIX}:ct:{content_type_id}:obj:{object_id}:lang:{lang}'


def get_cached_object_translations(content_type_id: int, object_id: str, target_language: str) -> dict[str, str] | None:
    key = make_object_cache_key(content_type_id, str(object_id), target_language)
    try:
        return cache.get(key)
    except Exception:
        return None


def set_cached_object_translations(
    content_type_id: int,
    object_id: str,
    target_language: str,
    field_map: dict[str, str],
) -> None:
    key = make_object_cache_key(content_type_id, str(object_id), target_language)
    try:
        cache.set(key, field_map, timeout=_ttl())
    except Exception:
        pass


def invalidate_object_translations(
    content_type_id: int,
    object_id: str,
    target_languages: list[str] | None = None,
) -> None:
    """Invalidate Redis translation cache for an object across one, some, or all active languages."""
    from apps.localization.models import Language

    langs = target_languages if target_languages is not None else Language.get_active_codes()
    keys = [
        make_object_cache_key(content_type_id, str(object_id), lang)
        for lang in langs
        if lang
    ]
    if not keys:
        return
    try:
        cache.delete_many(keys)
    except Exception:
        pass


def get_translations_for_objects(
    model_cls,
    object_ids: list[str],
    target_language: str,
    *,
    tenant_id=None,
) -> dict[str, dict[str, str]]:
    """
    Bulk-fetch translated field mappings for a list of object IDs in `target_language`.
    Uses Redis MGET first, then a single PostgreSQL query for cache misses, and populates Redis.

    Returns: {str(object_id): {field_name: translated_text}}
    """
    from django.contrib.contenttypes.models import ContentType
    from apps.localization.models import TranslationEntry, TranslationStatus

    lang = normalize_language_code(target_language)
    str_ids = [str(oid) for oid in object_ids if oid is not None]
    if not lang or not str_ids:
        return {}

    ct = ContentType.objects.get_for_model(model_cls, for_concrete_model=False)
    key_by_id = {oid: make_object_cache_key(ct.id, oid, lang) for oid in str_ids}
    result: dict[str, dict[str, str]] = {}
    missed_ids: list[str] = []

    try:
        cached = cache.get_many(list(key_by_id.values()))
    except Exception:
        cached = {}

    for oid, key in key_by_id.items():
        if key in cached and isinstance(cached[key], dict):
            result[oid] = cached[key]
        else:
            missed_ids.append(oid)

    if missed_ids:
        qs = TranslationEntry.objects.filter(
            content_type=ct,
            object_id__in=missed_ids,
            target_language=lang,
            status__in=[TranslationStatus.COMPLETED, TranslationStatus.OUTDATED],
        ).exclude(translated_text='')
        if tenant_id is not None:
            qs = qs.filter(tenant_id=tenant_id) | qs.filter(tenant__isnull=True)

        fetched: dict[str, dict[str, str]] = {oid: {} for oid in missed_ids}
        for entry in qs.only('object_id', 'field_name', 'translated_text'):
            fetched[entry.object_id][entry.field_name] = entry.translated_text

        to_cache = {}
        for oid, field_map in fetched.items():
            result[oid] = field_map
            to_cache[key_by_id[oid]] = field_map

        try:
            cache.set_many(to_cache, timeout=_ttl())
        except Exception:
            pass

    return result
