"""
Model lifecycle signals that enqueue asynchronous translation outbox events
whenever registered translatable models are created, updated, or deleted.
"""
import logging
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_delete, post_save

from apps.localization.cache import invalidate_object_translations
from apps.localization.context import is_auto_translation_suppressed
from apps.localization.registry import registry

logger = logging.getLogger(__name__)


def _handle_translatable_post_save(sender, instance, created, raw=False, update_fields=None, **kwargs):
    if raw:
        return
    if not getattr(settings, 'LOCALIZATION_ENABLED', True):
        return
    if not getattr(settings, 'LOCALIZATION_AUTO_TRANSLATE', True):
        return
    if is_auto_translation_suppressed():
        return

    config = registry.get_config(sender)
    if config is None:
        return

    field_names = None
    if update_fields is not None:
        valid = set(config.get_valid_fields())
        changed = [f for f in update_fields if f in valid]
        if not changed:
            return
        field_names = changed

    try:
        from apps.localization.services import TranslationService

        TranslationService.enqueue_object_translation(
            instance,
            field_names=field_names,
            dispatch_async=True,
        )
    except Exception as exc:
        # Never break normal API writes if localization queueing encounters an error
        logger.warning('Failed to enqueue translation for %s(%s): %s', sender._meta.label, instance.pk, exc)


def _handle_translatable_post_delete(sender, instance, **kwargs):
    try:
        from apps.localization.models import TranslationEntry

        ct = ContentType.objects.get_for_model(sender, for_concrete_model=False)
        obj_id = str(instance.pk)
        TranslationEntry.objects.filter(content_type=ct, object_id=obj_id).delete()
        invalidate_object_translations(ct.id, obj_id)
    except Exception as exc:
        logger.warning('Failed to clean up translations for deleted %s(%s): %s', sender._meta.label, instance.pk, exc)


def connect_translatable_signals() -> None:
    """Connect post_save and post_delete receivers for all registered translatable models."""
    for model_cls, config in registry.all_models():
        label = config.model_label.lower()
        post_save.connect(
            _handle_translatable_post_save,
            sender=model_cls,
            dispatch_uid=f'localization_post_save_{label}',
        )
        post_delete.connect(
            _handle_translatable_post_delete,
            sender=model_cls,
            dispatch_uid=f'localization_post_delete_{label}',
        )
