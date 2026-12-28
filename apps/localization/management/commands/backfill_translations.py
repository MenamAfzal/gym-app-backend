"""
Management command: python manage.py backfill_translations

Discovers registered translatable models, iterates existing database records in
memory-safe chunks, identifies missing or outdated translations, and queues (or
synchronously executes) translation jobs with resumable checkpoints.
"""
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.localization.context import normalize_language_code
from apps.localization.models import BackfillStatus, Language, TranslationBackfillRun
from apps.localization.registry import registry
from apps.localization.services import TranslationService


class Command(BaseCommand):
    help = 'Backfill translations for existing records across registered translatable models.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--models',
            type=str,
            default='',
            help='Comma-separated model labels (e.g. scheduling.ClassTemplate,rewards.Badge). Defaults to all registered.',
        )
        parser.add_argument(
            '--languages',
            type=str,
            default='',
            help='Comma-separated target language codes (e.g. es,ar,fr). Defaults to all active languages.',
        )
        parser.add_argument(
            '--batch-size',
            type=int,
            default=100,
            help='Number of records per DB iterator chunk and checkpoint interval (default: 100).',
        )
        parser.add_argument(
            '--resume',
            type=str,
            default='',
            help='UUID of an existing TranslationBackfillRun to resume from its last checkpoint.',
        )
        parser.add_argument(
            '--sync',
            action='store_true',
            help='Execute translations synchronously instead of queuing Celery tasks.',
        )
        parser.add_argument(
            '--force',
            action='store_true',
            help='Force retranslation even for completed or manual entries.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Inspect what would be backfilled without writing outbox events or calling providers.',
        )

    def handle(self, *args, **options):
        batch_size = max(1, int(options['batch_size']))
        sync_mode = bool(options['sync'])
        force = bool(options['force'])
        dry_run = bool(options['dry_run'])
        resume_id = (options['resume'] or '').strip()

        requested_models = [m.strip() for m in (options['models'] or '').split(',') if m.strip()]
        requested_langs = [
            normalize_language_code(c) for c in (options['languages'] or '').split(',') if c.strip()
        ]

        selected = registry.all_models()
        if requested_models:
            allowed = {m.lower() for m in requested_models}
            selected = [(m, c) for m, c in selected if c.model_label.lower() in allowed]
            if not selected:
                raise CommandError(f'No registered translatable models matched: {requested_models}')

        if requested_langs:
            target_langs = list(
                Language.objects.filter(code__in=requested_langs, is_active=True).values_list('code', flat=True)
            )
            if not target_langs:
                raise CommandError(f'No active languages matched: {requested_langs}')
        else:
            default_code = Language.get_default_code()
            target_langs = [c for c in Language.get_active_codes() if c != default_code]
            if not target_langs:
                self.stdout.write(self.style.WARNING('No active non-default target languages found. Nothing to backfill.'))
                return

        if resume_id:
            try:
                run = TranslationBackfillRun.objects.get(id=resume_id)
            except TranslationBackfillRun.DoesNotExist as exc:
                raise CommandError(f'TranslationBackfillRun {resume_id} not found.') from exc
            cursor = dict(run.last_cursor or {})
            self.stdout.write(f'Resuming backfill run {run.id} from cursor {cursor}')
        elif not dry_run:
            run = TranslationBackfillRun.objects.create(
                status=BackfillStatus.RUNNING,
                model_labels=[c.model_label for _, c in selected],
                target_languages=target_langs,
                batch_size=batch_size,
                started_at=timezone.now(),
            )
            cursor = {}
        else:
            run = None
            cursor = {}

        total_records = 0
        for model_cls, _ in selected:
            manager = getattr(model_cls, 'all_objects', None) or model_cls._default_manager
            total_records += manager.count()

        if run is not None:
            run.status = BackfillStatus.RUNNING
            run.total_records = total_records
            if not run.started_at:
                run.started_at = timezone.now()
            run.save(update_fields=['status', 'total_records', 'started_at', 'updated_at'])

        self.stdout.write(
            f'Backfilling {len(selected)} model(s) ({total_records} total records) '
            f'into languages {target_langs} (batch_size={batch_size}, sync={sync_mode}, dry_run={dry_run})'
        )

        processed = run.processed_records if run else 0
        queued = run.queued_jobs if run else 0
        succeeded = run.succeeded_jobs if run else 0
        failed = run.failed_jobs if run else 0

        for model_cls, config in selected:
            manager = getattr(model_cls, 'all_objects', None) or model_cls._default_manager
            qs = manager.all().order_by('pk')
            last_pk = cursor.get(config.model_label)
            if last_pk:
                qs = qs.filter(pk__gt=last_pk)

            for instance in qs.iterator(chunk_size=batch_size):
                processed += 1
                if dry_run:
                    cursor[config.model_label] = str(instance.pk)
                    continue

                try:
                    outbox = TranslationService.enqueue_object_translation(
                        instance,
                        target_languages=target_langs,
                        force_retranslate=force,
                        dispatch_async=not sync_mode,
                    )
                    if outbox is not None:
                        queued += 1
                        if sync_mode:
                            res = TranslationService.process_outbox_event(str(outbox.id))
                            succeeded += int(res.get('translated', 0))
                            failed += int(res.get('failed', 0))
                    cursor[config.model_label] = str(instance.pk)
                except Exception as exc:
                    failed += 1
                    self.stderr.write(f'Error on {config.model_label}({instance.pk}): {exc}')

                if run is not None and processed % batch_size == 0:
                    run.processed_records = processed
                    run.queued_jobs = queued
                    run.succeeded_jobs = succeeded
                    run.failed_jobs = failed
                    run.last_cursor = cursor
                    run.save(
                        update_fields=[
                            'processed_records',
                            'queued_jobs',
                            'succeeded_jobs',
                            'failed_jobs',
                            'last_cursor',
                            'updated_at',
                        ]
                    )

        if run is not None:
            run.processed_records = processed
            run.queued_jobs = queued
            run.succeeded_jobs = succeeded
            run.failed_jobs = failed
            run.last_cursor = cursor
            run.finished_at = timezone.now()
            run.status = BackfillStatus.PARTIAL if failed > 0 else BackfillStatus.COMPLETED
            run.save()

        summary = (
            f'Backfill complete: run_id={run.id if run else "dry-run"} '
            f'processed={processed} queued={queued} succeeded={succeeded} failed={failed}'
        )
        if failed > 0:
            self.stdout.write(self.style.WARNING(summary))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
