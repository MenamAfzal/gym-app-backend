"""
Celery asynchronous tasks for the multilingual translation pipeline.

Tasks:
- localization.dispatch_outbox_event: idempotent worker with exponential backoff & dead-lettering.
- localization.sweep_pending_outbox: periodic safety net for crash recovery.
- localization.backfill_language: memory-safe chunked backfill triggered when a language is activated.
- localization.retry_failed_translations: batch retry for failed/dead-letter entries.
"""
import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.localization.models import (
    BackfillStatus,
    OutboxStatus,
    TranslationBackfillRun,
    TranslationEntry,
    TranslationOutboxEvent,
    TranslationStatus,
)
from apps.localization.providers import TranslationProviderError

logger = logging.getLogger(__name__)


@shared_task(
    name='localization.dispatch_outbox_event',
    bind=True,
    max_retries=5,
    acks_late=True,
    reject_on_worker_lost=True,
)
def dispatch_outbox_event_task(self, outbox_id: str) -> dict:
    from apps.localization.services import TranslationService

    try:
        return TranslationService.process_outbox_event(outbox_id)
    except TranslationProviderError as exc:
        if exc.retryable and self.request.retries < self.max_retries:
            countdown = min(300, 10 * (2 ** self.request.retries))
            logger.warning(
                'Retrying translation outbox %s in %ss (attempt %s/%s): %s',
                outbox_id,
                countdown,
                self.request.retries + 1,
                self.max_retries,
                exc,
            )
            raise self.retry(exc=exc, countdown=countdown)
        logger.error('Translation outbox %s exhausted retries: %s', outbox_id, exc)
        TranslationOutboxEvent.objects.filter(id=outbox_id).update(
            status=OutboxStatus.DEAD_LETTER,
            last_error=str(exc)[:1000],
            updated_at=timezone.now(),
        )
        return {'status': OutboxStatus.DEAD_LETTER, 'error': str(exc)}


@shared_task(name='localization.sweep_pending_outbox')
def sweep_pending_outbox_task(batch_size: int = 100) -> dict:
    """
    Crash-recovery sweeper: picks up any PENDING or stale FAILED outbox events
    that were not dispatched (e.g., broker outage during request commit) and queues them.
    """
    cutoff = timezone.now() - timedelta(seconds=30)
    max_retries = int(getattr(settings, 'LOCALIZATION_MAX_RETRIES', 5))
    events = list(
        TranslationOutboxEvent.objects.filter(
            status__in=[OutboxStatus.PENDING, OutboxStatus.FAILED],
            attempts__lt=max_retries,
            updated_at__lte=cutoff,
        )
        .order_by('created_at')
        .values_list('id', flat=True)[:batch_size]
    )
    for oid in events:
        dispatch_outbox_event_task.delay(str(oid))
    return {'swept': len(events)}


@shared_task(name='localization.backfill_language')
def backfill_language_task(
    language_code: str,
    *,
    model_labels: list[str] | None = None,
    batch_size: int | None = None,
    run_id: str | None = None,
) -> dict:
    """
    Asynchronously backfill all registered translatable models for a newly activated language.
    Processes PKs in memory-safe batches and checkpoints progress to TranslationBackfillRun.
    """
    from apps.localization.registry import registry
    from apps.localization.services import TranslationService

    batch_size = batch_size or int(getattr(settings, 'LOCALIZATION_BATCH_SIZE', 50))
    selected_models = registry.all_models()
    if model_labels:
        allowed = {m.lower() for m in model_labels}
        selected_models = [(m, c) for m, c in selected_models if c.model_label.lower() in allowed]

    if run_id:
        run = TranslationBackfillRun.objects.get(id=run_id)
    else:
        run = TranslationBackfillRun.objects.create(
            status=BackfillStatus.RUNNING,
            model_labels=[c.model_label for _, c in selected_models],
            target_languages=[language_code],
            batch_size=batch_size,
            started_at=timezone.now(),
        )

    run.status = BackfillStatus.RUNNING
    if not run.started_at:
        run.started_at = timezone.now()
    run.save(update_fields=['status', 'started_at', 'updated_at'])

    cursor = dict(run.last_cursor or {})
    total_records = 0
    for model_cls, _ in selected_models:
        manager = getattr(model_cls, 'all_objects', None) or model_cls._default_manager
        total_records += manager.count()
    run.total_records = total_records
    run.save(update_fields=['total_records', 'updated_at'])

    for model_cls, config in selected_models:
        manager = getattr(model_cls, 'all_objects', None) or model_cls._default_manager
        qs = manager.all().order_by('pk')
        last_pk = cursor.get(config.model_label)
        if last_pk:
            qs = qs.filter(pk__gt=last_pk)

        for instance in qs.iterator(chunk_size=batch_size):
            try:
                outbox = TranslationService.enqueue_object_translation(
                    instance,
                    target_languages=[language_code],
                    dispatch_async=True,
                )
                run.processed_records += 1
                if outbox is not None:
                    run.queued_jobs += 1
                cursor[config.model_label] = str(instance.pk)
            except Exception as exc:
                run.failed_jobs += 1
                logger.warning('Backfill error for %s(%s): %s', config.model_label, instance.pk, exc)

            if run.processed_records % batch_size == 0:
                run.last_cursor = cursor
                run.save(update_fields=['processed_records', 'queued_jobs', 'failed_jobs', 'last_cursor', 'updated_at'])

    run.last_cursor = cursor
    run.finished_at = timezone.now()
    run.status = BackfillStatus.PARTIAL if run.failed_jobs > 0 else BackfillStatus.COMPLETED
    run.save()

    return {
        'run_id': str(run.id),
        'status': run.status,
        'processed_records': run.processed_records,
        'queued_jobs': run.queued_jobs,
        'failed_jobs': run.failed_jobs,
    }


@shared_task(name='localization.retry_failed_translations')
def retry_failed_translations_task(
    *,
    tenant_id: str | None = None,
    target_language: str | None = None,
    include_dead_letter: bool = False,
    limit: int = 200,
) -> dict:
    from apps.localization.services import TranslationService

    statuses = [TranslationStatus.FAILED]
    if include_dead_letter:
        statuses.append(TranslationStatus.DEAD_LETTER)

    qs = TranslationEntry.objects.filter(status__in=statuses).order_by('updated_at')
    if tenant_id:
        qs = qs.filter(tenant_id=tenant_id)
    if target_language:
        qs = qs.filter(target_language=target_language)

    queued = 0
    for entry in qs[:limit]:
        outbox = TranslationService.retry_entry(entry, dispatch_async=True)
        if outbox is not None:
            queued += 1

    return {'queued': queued}
