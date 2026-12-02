import io
import json
import logging
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import (
    DataRetentionDeletionLog,
    GymDataBackup,
    Tenant,
    TenantDataRetentionPolicy,
)

logger = logging.getLogger(__name__)


@contextmanager
def _tenant_context(tenant):
    token = set_current_tenant(tenant)
    try:
        yield
    finally:
        reset_current_tenant(token)

RETENTION_CATEGORIES = {
    'scheduling_sessions': {
        'label': 'Class Sessions',
        'description': 'Completed or past class sessions.',
    },
    'bookings': {
        'label': 'Session Bookings',
        'description': 'Bookings for past class sessions.',
    },
    'appointments': {
        'label': 'Appointments',
        'description': 'Completed, cancelled, or past appointments.',
    },
    'waitlists': {
        'label': 'Waitlists',
        'description': 'Expired or past waitlist entries.',
    },
    'staff_substitutions': {
        'label': 'Staff Substitutions',
        'description': 'Past staff substitution requests.',
    },
    'events': {
        'label': 'Events & Enrollments',
        'description': 'Past events, event sessions, and event enrollments.',
    },
    'packages': {
        'label': 'Expired Packages & Credit Grants',
        'description': 'Expired or canceled client packages and expired free credit grants. Active packages are never deleted.',
    },
    'facility_access': {
        'label': 'Facility Access Logs',
        'description': 'Historical facility check-in and access logs.',
    },
    'reflection_logs': {
        'label': 'Reflection Logs',
        'description': 'Daily reflections, morning entries, evening entries, and focus reflections.',
    },
    'cycle_tracking': {
        'label': 'Cycle Tracking Records',
        'description': 'Menstrual cycle records and daily cycle logs.',
    },
    'workouts': {
        'label': 'Workout Logs & Assignments',
        'description': 'Workout logs, weight entries, exercise substitution logs, and past workout assignments.',
    },
    'nutrition_and_food': {
        'label': 'Nutrition & Food Logs',
        'description': 'Meal logs, food entries, water intake, daily nutrition progress, drink nutrients, and logged meals.',
    },
    'client_assessments': {
        'label': 'Client Assessments',
        'description': 'Historical assessment sessions and client assessment records.',
    },
    'social_network': {
        'label': 'Social Posts & Interactions',
        'description': 'Old social posts, media, comments, reactions, likes, polls, votes, and post reports.',
    },
    'notifications': {
        'label': 'Notification History',
        'description': 'Old notification inbox records and completed notification campaigns.',
    },
    'support_tickets': {
        'label': 'Support Tickets',
        'description': 'Closed or resolved support tickets and their comments.',
    },
}

PROTECTED_DATA_SUMMARY = [
    'Active user accounts and profiles',
    'Active and unexpired client packages and package type definitions',
    'Upcoming or scheduled class sessions, bookings, appointments, and events',
    'Stripe payments, billing subscriptions, platform ledger, payouts, and invoice records',
]

REMINDER_STAGES = (
    ('1_hour', timedelta(hours=1), '1 hour'),
    ('24_hours', timedelta(hours=24), '24 hours'),
    ('1_week', timedelta(days=7), '1 week'),
    ('2_weeks', timedelta(days=14), '2 weeks'),
)


def _json_default(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    return str(value)


def _serialize_queryset(qs):
    fields = [f.attname for f in qs.model._meta.concrete_fields]
    rows = []
    for row in qs.values(*fields).iterator(chunk_size=500):
        rows.append(row)
    return rows


def _get_gym_owners(tenant):
    from apps.users.models import User, UserRole

    return list(
        User.objects.filter(
            tenant=tenant,
            role=UserRole.GYM_OWNER,
            is_active=True,
        )
    )


def _notify_gym_owners(tenant, *, event_type, title, body, data=None, entity_id=None):
    from apps.notifications.events import NotificationEvent
    from apps.notifications.services import NotificationService

    owners = _get_gym_owners(tenant)
    if not owners:
        return 0
    payload = dict(data or {})
    payload['title'] = title
    payload['body'] = body
    for owner in owners:
        event = NotificationEvent(
            tenant_id=tenant.id,
            recipient_id=owner.id,
            entity_id=entity_id,
            context_data=payload,
            event_type=event_type,
        )
        NotificationService.handle_event(event)
    return len(owners)


def _get_backup_datasets(tenant):
    from apps.client_assements.models import AssessmentSession, ClientAssessments
    from apps.food_logger.models import (
        CustomFood,
        CustomMeal,
        LoggedMeal,
        LoggedMealItem,
        UserMedication,
        UserNutritionGoal,
    )
    from apps.inventory.models import Product as InventoryProduct, StockTransaction
    from apps.notifications.models import NotificationCampaign, NotificationInbox
    from apps.nutritionX.models import (
        CustomBeverage,
        DailyNutritionProgress,
        DrinkNutrients,
        FoodEntry,
        MealLogs,
        NutritionGoal,
        WaterIntake,
    )
    from apps.payments.models import (
        HealthCommitmentSignature,
        PlatformLedger,
        TenantBillingSubscription,
        TenantPayout,
        TenantSubscription,
    )
    from apps.reflection_logger.models import (
        CycleDailyLog,
        DailyReflection,
        EveningEntry,
        EveningFocusReflection,
        MenstrualCycle,
        MorningEntry,
        MorningFocusSelection,
    )
    from apps.rewards.models import (
        RewardPointLedger,
        RewardProgram,
        RewardRedemption,
        RewardTransaction,
        RewardWallet,
        UserBadge,
        UserStreak,
    )
    from apps.scheduling.models import (
        Appointment,
        Booking,
        ClassSession,
        ClassTemplate,
        Event,
        EventEnrollment,
        EventSession,
        FacilityAccessLog,
        FreeCreditGrant,
        Location,
        Package,
        PackageType,
        Payment,
        Room,
        StaffAvailability,
        SubstituteRequest,
        Waitlist,
    )
    from apps.socialnetwork.models import (
        Comment,
        CommentReaction,
        Like,
        Poll,
        PostMedia,
        PostReport,
        SocialPost,
        Vote,
    )
    from apps.support.models import Ticket, TicketComment
    from apps.users.models import User, UserProfile
    from apps.workout.models import (
        ExerciseSubstitutionLog,
        WeightEntry,
        Workout,
        WorkoutAssignment,
        WorkoutLog,
    )

    return {
        'users/users': User.objects.filter(tenant=tenant),
        'users/profiles': UserProfile.objects.filter(user__tenant=tenant),
        'scheduling/locations': Location.objects.filter(tenant=tenant),
        'scheduling/rooms': Room.objects.filter(tenant=tenant),
        'scheduling/class_templates': ClassTemplate.objects.filter(tenant=tenant),
        'scheduling/class_sessions': ClassSession.objects.filter(tenant=tenant),
        'scheduling/bookings': Booking.objects.filter(tenant=tenant),
        'scheduling/appointments': Appointment.objects.filter(tenant=tenant),
        'scheduling/waitlists': Waitlist.objects.filter(tenant=tenant),
        'scheduling/substitute_requests': SubstituteRequest.objects.filter(tenant=tenant),
        'scheduling/staff_availability': StaffAvailability.objects.filter(tenant=tenant),
        'scheduling/events': Event.objects.filter(tenant=tenant),
        'scheduling/event_sessions': EventSession.objects.filter(tenant=tenant),
        'scheduling/event_enrollments': EventEnrollment.objects.filter(tenant=tenant),
        'scheduling/package_types': PackageType.objects.filter(tenant=tenant),
        'scheduling/packages': Package.objects.filter(tenant=tenant),
        'scheduling/free_credit_grants': FreeCreditGrant.objects.filter(tenant=tenant),
        'scheduling/facility_access_logs': FacilityAccessLog.objects.filter(tenant=tenant),
        'scheduling/payments': Payment.objects.filter(tenant=tenant),
        'reflection_logger/daily_reflections': DailyReflection.objects.filter(tenant=tenant),
        'reflection_logger/morning_entries': MorningEntry.objects.filter(tenant=tenant),
        'reflection_logger/morning_focus_selections': MorningFocusSelection.objects.filter(tenant=tenant),
        'reflection_logger/evening_entries': EveningEntry.objects.filter(tenant=tenant),
        'reflection_logger/evening_focus_reflections': EveningFocusReflection.objects.filter(tenant=tenant),
        'reflection_logger/menstrual_cycles': MenstrualCycle.objects.filter(tenant=tenant),
        'reflection_logger/cycle_daily_logs': CycleDailyLog.objects.filter(tenant=tenant),
        'workouts/workouts': Workout.objects.filter(tenant=tenant),
        'workouts/workout_logs': WorkoutLog.objects.filter(tenant=tenant),
        'workouts/weight_entries': WeightEntry.objects.filter(tenant=tenant),
        'workouts/exercise_substitution_logs': ExerciseSubstitutionLog.objects.filter(tenant=tenant),
        'workouts/workout_assignments': WorkoutAssignment.objects.filter(tenant=tenant),
        'nutrition/meal_logs': MealLogs.objects.filter(tenant=tenant),
        'nutrition/food_entries': FoodEntry.objects.filter(tenant=tenant),
        'nutrition/water_intake': WaterIntake.objects.filter(tenant=tenant),
        'nutrition/nutrition_goals': NutritionGoal.objects.filter(tenant=tenant),
        'nutrition/daily_progress': DailyNutritionProgress.objects.filter(tenant=tenant),
        'nutrition/drink_nutrients': DrinkNutrients.objects.filter(tenant=tenant),
        'nutrition/custom_beverages': CustomBeverage.objects.filter(tenant=tenant),
        'food_logger/logged_meals': LoggedMeal.objects.filter(user__tenant=tenant),
        'food_logger/logged_meal_items': LoggedMealItem.objects.filter(logged_meal__user__tenant=tenant),
        'food_logger/custom_meals': CustomMeal.objects.filter(user__tenant=tenant),
        'food_logger/custom_foods': CustomFood.objects.filter(user__tenant=tenant),
        'food_logger/user_nutrition_goals': UserNutritionGoal.objects.filter(user__tenant=tenant),
        'food_logger/user_medications': UserMedication.objects.filter(user__tenant=tenant),
        'assessments/assessment_sessions': AssessmentSession.objects.filter(tenant=tenant),
        'assessments/client_assessments': ClientAssessments.objects.filter(tenant=tenant),
        'social/posts': SocialPost.objects.filter(tenant=tenant),
        'social/post_media': PostMedia.objects.filter(tenant=tenant),
        'social/comments': Comment.objects.filter(tenant=tenant),
        'social/comment_reactions': CommentReaction.objects.filter(tenant=tenant),
        'social/likes': Like.objects.filter(tenant=tenant),
        'social/polls': Poll.objects.filter(tenant=tenant),
        'social/votes': Vote.objects.filter(tenant=tenant),
        'social/post_reports': PostReport.objects.filter(tenant=tenant),
        'notifications/inbox': NotificationInbox.objects.filter(tenant=tenant),
        'notifications/campaigns': NotificationCampaign.objects.filter(tenant=tenant),
        'support/tickets': Ticket.objects.filter(tenant=tenant),
        'support/ticket_comments': TicketComment.objects.filter(tenant=tenant),
        'inventory/products': InventoryProduct.objects.filter(tenant=tenant),
        'inventory/stock_transactions': StockTransaction.objects.filter(tenant=tenant),
        'rewards/programs': RewardProgram.objects.filter(tenant=tenant),
        'rewards/wallets': RewardWallet.objects.filter(tenant=tenant),
        'rewards/transactions': RewardTransaction.objects.filter(tenant=tenant),
        'rewards/redemptions': RewardRedemption.objects.filter(tenant=tenant),
        'rewards/point_ledger': RewardPointLedger.objects.filter(tenant=tenant),
        'rewards/user_badges': UserBadge.objects.filter(tenant=tenant),
        'rewards/user_streaks': UserStreak.objects.filter(tenant=tenant),
        'payments/tenant_subscriptions': TenantSubscription.objects.filter(tenant=tenant),
        'payments/billing_subscriptions': TenantBillingSubscription.objects.filter(tenant=tenant),
        'payments/platform_ledger': PlatformLedger.objects.filter(tenant=tenant),
        'payments/payouts': TenantPayout.objects.filter(tenant=tenant),
        'payments/health_commitments': HealthCommitmentSignature.objects.filter(tenant=tenant),
    }


def _prune_old_weekly_backups(tenant, keep_count):
    weekly_qs = GymDataBackup.objects.filter(
        tenant=tenant,
        trigger_type=GymDataBackup.TriggerType.WEEKLY,
        status=GymDataBackup.Status.COMPLETED,
    ).order_by('-created_at')
    stale_backups = list(weekly_qs[keep_count:])
    for backup in stale_backups:
        if backup.file:
            backup.file.delete(save=False)
        backup.delete()
    return len(stale_backups)


def generate_gym_backup(tenant, *, trigger_type=GymDataBackup.TriggerType.MANUAL, triggered_by=None, notify_owner=True):
    with _tenant_context(tenant):
        backup = GymDataBackup.objects.create(
            tenant=tenant,
            trigger_type=trigger_type,
            status=GymDataBackup.Status.PROCESSING,
            triggered_by=triggered_by,
        )
        try:
            datasets = _get_backup_datasets(tenant)
            record_counts = {}
            now = timezone.now()
            buffer = io.BytesIO()

            with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                for key, qs in datasets.items():
                    rows = _serialize_queryset(qs)
                    record_counts[key] = len(rows)
                    zf.writestr(f'{key}.json', json.dumps(rows, default=_json_default))

                manifest = {
                    'tenant_id': str(tenant.id),
                    'tenant_name': tenant.name,
                    'subdomain': tenant.subdomain,
                    'trigger_type': trigger_type,
                    'generated_at': now.isoformat(),
                    'total_records': sum(record_counts.values()),
                    'record_counts': record_counts,
                }
                zf.writestr('manifest.json', json.dumps(manifest, indent=2, default=_json_default))

            payload = buffer.getvalue()
            filename = f'{tenant.subdomain}_{trigger_type}_{now.strftime("%Y%m%d_%H%M%S")}.zip'
            backup.file.save(filename, ContentFile(payload), save=False)
            backup.file_size_bytes = len(payload)
            backup.record_counts = record_counts
            backup.status = GymDataBackup.Status.COMPLETED
            backup.completed_at = now
            backup.save(update_fields=['file', 'file_size_bytes', 'record_counts', 'status', 'completed_at', 'updated_at'])

            if trigger_type == GymDataBackup.TriggerType.WEEKLY:
                policy = TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)
                _prune_old_weekly_backups(tenant, policy.keep_weekly_backups_count)

            if notify_owner:
                label = {
                    GymDataBackup.TriggerType.WEEKLY: 'Weekly',
                    GymDataBackup.TriggerType.PRE_DELETION: 'Pre-Deletion Safety',
                    GymDataBackup.TriggerType.MANUAL: 'On-Demand',
                }.get(trigger_type, 'Gym')
                total = sum(record_counts.values())
                _notify_gym_owners(
                    tenant,
                    event_type='gym_backup_completed',
                    title=f'{label} Gym Backup Complete',
                    body=f'Your {label.lower()} backup for {tenant.name} ({total} records) is complete and ready to download.',
                    entity_id=backup.id,
                    data={
                        'backup_id': str(backup.id),
                        'trigger_type': trigger_type,
                        'total_records': total,
                        'file_size_bytes': backup.file_size_bytes,
                        'download_url': f'/api/v1/platform/backups/{backup.id}/download/',
                    },
                )

            return backup
        except Exception as exc:
            backup.status = GymDataBackup.Status.FAILED
            backup.error_message = str(exc)
            backup.save(update_fields=['status', 'error_message', 'updated_at'])
            logger.exception('Gym backup failed for tenant %s', tenant.id)
            raise


def _get_retention_querysets(tenant, policy, now=None):
    from apps.client_assements.models import AssessmentSession, ClientAssessments
    from apps.food_logger.models import LoggedMeal, LoggedMealItem
    from apps.notifications.models import NotificationCampaign, NotificationInbox
    from apps.nutritionX.models import (
        DailyNutritionProgress,
        DrinkNutrients,
        FoodEntry,
        MealLogs,
        WaterIntake,
    )
    from apps.reflection_logger.models import (
        CycleDailyLog,
        DailyReflection,
        EveningEntry,
        EveningFocusReflection,
        MenstrualCycle,
        MorningEntry,
        MorningFocusSelection,
    )
    from apps.scheduling.models import (
        Appointment,
        Booking,
        ClassSession,
        Event,
        EventEnrollment,
        EventSession,
        FacilityAccessLog,
        FreeCreditGrant,
        Package,
        SubstituteRequest,
        Waitlist,
    )
    from apps.socialnetwork.models import (
        Comment,
        CommentReaction,
        Like,
        Poll,
        PostMedia,
        PostReport,
        SocialPost,
        Vote,
    )
    from apps.support.models import Ticket, TicketComment
    from apps.workout.models import (
        ExerciseSubstitutionLog,
        WeightEntry,
        WorkoutAssignment,
        WorkoutLog,
    )

    now = now or timezone.now()

    def cutoff_for(category):
        return now - timedelta(days=policy.get_retention_days(category))

    c_bookings = cutoff_for('bookings')
    c_waitlists = cutoff_for('waitlists')
    c_subs = cutoff_for('staff_substitutions')
    c_sessions = cutoff_for('scheduling_sessions')
    c_appts = cutoff_for('appointments')
    c_events = cutoff_for('events')
    c_packages = cutoff_for('packages')
    c_access = cutoff_for('facility_access')
    c_reflections = cutoff_for('reflection_logs')
    c_cycle = cutoff_for('cycle_tracking')
    c_workouts = cutoff_for('workouts')
    c_nutrition = cutoff_for('nutrition_and_food')
    c_assessments = cutoff_for('client_assessments')
    c_social = cutoff_for('social_network')
    c_notifications = cutoff_for('notifications')
    c_support = cutoff_for('support_tickets')

    active_pkg_filter = Q(status='active', expires_at__isnull=True) | Q(status='active', expires_at__gt=now)
    expired_packages = (
        Package.objects.filter(tenant=tenant)
        .exclude(active_pkg_filter)
        .filter(Q(expires_at__lt=c_packages) | Q(expires_at__isnull=True, updated_at__lt=c_packages))
    )

    return [
        ('bookings', 'bookings', Booking.objects.filter(tenant=tenant, session__end_at__lt=c_bookings)),
        (
            'waitlists',
            'waitlists',
            Waitlist.objects.filter(tenant=tenant).filter(
                Q(session__end_at__lt=c_waitlists)
                | Q(status__in=['expired', 'cancelled', 'converted'], created_at__lt=c_waitlists)
            ),
        ),
        (
            'staff_substitutions',
            'substitute_requests',
            SubstituteRequest.objects.filter(tenant=tenant, created_at__lt=c_subs).filter(
                Q(session__isnull=True) | Q(session__end_at__lt=c_subs)
            ),
        ),
        (
            'scheduling_sessions',
            'class_sessions',
            ClassSession.objects.filter(tenant=tenant, end_at__lt=c_sessions).exclude(start_at__gte=now),
        ),
        (
            'appointments',
            'appointments',
            Appointment.objects.filter(tenant=tenant, end_at__lt=c_appts).exclude(start_at__gte=now),
        ),
        ('events', 'event_enrollments', EventEnrollment.objects.filter(tenant=tenant, event__end_at__lt=c_events)),
        ('events', 'event_sessions', EventSession.objects.filter(tenant=tenant, end_at__lt=c_events)),
        ('events', 'events', Event.objects.filter(tenant=tenant, end_at__lt=c_events).exclude(start_at__gte=now)),
        ('packages', 'free_credit_grants', FreeCreditGrant.objects.filter(tenant=tenant, expires_at__lt=c_packages)),
        ('packages', 'packages', expired_packages),
        ('facility_access', 'facility_access_logs', FacilityAccessLog.objects.filter(tenant=tenant, created_at__lt=c_access)),
        ('reflection_logs', 'morning_focus_selections', MorningFocusSelection.objects.filter(tenant=tenant, created_at__lt=c_reflections)),
        ('reflection_logs', 'evening_focus_reflections', EveningFocusReflection.objects.filter(tenant=tenant, created_at__lt=c_reflections)),
        ('reflection_logs', 'morning_entries', MorningEntry.objects.filter(tenant=tenant, created_at__lt=c_reflections)),
        ('reflection_logs', 'evening_entries', EveningEntry.objects.filter(tenant=tenant, created_at__lt=c_reflections)),
        ('reflection_logs', 'daily_reflections', DailyReflection.objects.filter(tenant=tenant, date__lt=c_reflections.date())),
        ('cycle_tracking', 'cycle_daily_logs', CycleDailyLog.objects.filter(tenant=tenant, date__lt=c_cycle.date())),
        ('cycle_tracking', 'menstrual_cycles', MenstrualCycle.objects.filter(tenant=tenant, created_at__lt=c_cycle)),
        ('workouts', 'weight_entries', WeightEntry.objects.filter(tenant=tenant, date__lt=c_workouts.date())),
        ('workouts', 'exercise_substitution_logs', ExerciseSubstitutionLog.objects.filter(tenant=tenant, created_at__lt=c_workouts)),
        ('workouts', 'workout_assignments', WorkoutAssignment.objects.filter(tenant=tenant, date__lt=c_workouts.date())),
        ('workouts', 'workout_logs', WorkoutLog.objects.filter(tenant=tenant, completed_at__lt=c_workouts)),
        ('nutrition_and_food', 'logged_meal_items', LoggedMealItem.objects.filter(logged_meal__user__tenant=tenant, date__lt=c_nutrition.date())),
        ('nutrition_and_food', 'logged_meals', LoggedMeal.objects.filter(user__tenant=tenant, created_at__lt=c_nutrition)),
        ('nutrition_and_food', 'food_entries', FoodEntry.objects.filter(tenant=tenant, date__lt=c_nutrition.date())),
        ('nutrition_and_food', 'meal_logs', MealLogs.objects.filter(tenant=tenant, date__lt=c_nutrition.date())),
        ('nutrition_and_food', 'water_intake', WaterIntake.objects.filter(tenant=tenant, date__lt=c_nutrition.date())),
        ('nutrition_and_food', 'daily_nutrition_progress', DailyNutritionProgress.objects.filter(tenant=tenant, date__lt=c_nutrition.date())),
        ('nutrition_and_food', 'drink_nutrients', DrinkNutrients.objects.filter(tenant=tenant, date__lt=c_nutrition.date())),
        ('client_assessments', 'client_assessments', ClientAssessments.objects.filter(tenant=tenant, created_at__lt=c_assessments)),
        ('client_assessments', 'assessment_sessions', AssessmentSession.objects.filter(tenant=tenant, created_at__lt=c_assessments)),
        ('social_network', 'post_reports', PostReport.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'comment_reactions', CommentReaction.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'comments', Comment.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'likes', Like.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'votes', Vote.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'polls', Poll.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'post_media', PostMedia.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('social_network', 'social_posts', SocialPost.objects.filter(tenant=tenant, created_at__lt=c_social)),
        ('notifications', 'notification_inbox', NotificationInbox.objects.filter(tenant=tenant, created_at__lt=c_notifications)),
        (
            'notifications',
            'notification_campaigns',
            NotificationCampaign.objects.filter(
                tenant=tenant,
                status__in=['COMPLETED', 'CANCELLED', 'FAILED'],
                created_at__lt=c_notifications,
            ),
        ),
        (
            'support_tickets',
            'ticket_comments',
            TicketComment.objects.filter(
                tenant=tenant,
                ticket__status__in=['resolved', 'closed'],
                created_at__lt=c_support,
            ),
        ),
        (
            'support_tickets',
            'tickets',
            Ticket.objects.filter(
                tenant=tenant,
                status__in=['resolved', 'closed'],
                updated_at__lt=c_support,
            ),
        ),
    ]


def preview_tenant_retention_deletion(tenant, now=None):
    with _tenant_context(tenant):
        now = now or timezone.now()
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)
        querysets = _get_retention_querysets(tenant, policy, now=now)
        by_category = {}
        total = 0

        for category, model_key, qs in querysets:
            count = qs.count()
            cat_entry = by_category.setdefault(
                category,
                {
                    'label': RETENTION_CATEGORIES[category]['label'],
                    'retention_days': policy.get_retention_days(category),
                    'total': 0,
                    'models': {},
                },
            )
            cat_entry['models'][model_key] = count
            cat_entry['total'] += count
            total += count

        return {
            'tenant_id': str(tenant.id),
            'is_enabled': policy.is_enabled,
            'default_retention_days': policy.default_retention_days,
            'next_deletion_at': policy.next_deletion_at.isoformat() if policy.next_deletion_at else None,
            'total_eligible_records': total,
            'categories': by_category,
            'protected_data': PROTECTED_DATA_SUMMARY,
        }


def send_due_retention_reminders(tenant=None, now=None):
    now = now or timezone.now()
    if tenant is not None:
        policies = [TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)]
    else:
        policies = list(
            TenantDataRetentionPolicy.objects.select_related('tenant').filter(
                is_enabled=True,
                tenant__is_active=True,
                next_deletion_at__isnull=False,
            )
        )

    sent_results = []
    for policy in policies:
        if not policy.is_enabled or not policy.next_deletion_at:
            continue
        remaining = policy.next_deletion_at - now
        if remaining <= timedelta(0):
            continue

        matched_stage = None
        for stage_key, delta, label in REMINDER_STAGES:
            if remaining <= delta:
                matched_stage = (stage_key, label)
                break

        if not matched_stage:
            continue

        stage_key, stage_label = matched_stage
        reminders_sent = dict(policy.reminders_sent or {})
        if stage_key in reminders_sent:
            continue

        with _tenant_context(policy.tenant):
            preview = preview_tenant_retention_deletion(policy.tenant, now=now)
            deletion_iso = policy.next_deletion_at.strftime('%Y-%m-%d %H:%M UTC')
            _notify_gym_owners(
                policy.tenant,
                event_type='data_retention_reminder',
                title=f'Data Deletion in {stage_label}',
                body=(
                    f'Scheduled data retention cleanup for {policy.tenant.name} will permanently delete '
                    f'{preview["total_eligible_records"]} expired record(s) in {stage_label} ({deletion_iso}). '
                    f'Please download your latest backup before deletion.'
                ),
                data={
                    'stage': stage_key,
                    'time_remaining': stage_label,
                    'next_deletion_at': policy.next_deletion_at.isoformat(),
                    'eligible_records_count': preview['total_eligible_records'],
                },
            )
            reminders_sent[stage_key] = now.isoformat()
            policy.reminders_sent = reminders_sent
            policy.save(update_fields=['reminders_sent', 'updated_at'])
            sent_results.append({'tenant_id': str(policy.tenant_id), 'stage': stage_key})

    return sent_results


def execute_tenant_data_deletion(tenant, now=None):
    with _tenant_context(tenant):
        now = now or timezone.now()
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)
        safety_backup = None

        if policy.pre_deletion_backup_enabled:
            safety_backup = generate_gym_backup(
                tenant,
                trigger_type=GymDataBackup.TriggerType.PRE_DELETION,
                notify_owner=True,
            )

        deleted_counts = {}
        total_deleted = 0

        try:
            querysets = _get_retention_querysets(tenant, policy, now=now)
            with transaction.atomic():
                for category, model_key, qs in querysets:
                    count, _ = qs.delete()
                    if count:
                        deleted_counts[f'{category}.{model_key}'] = count
                        total_deleted += count

                log = DataRetentionDeletionLog.objects.create(
                    tenant=tenant,
                    policy=policy,
                    safety_backup=safety_backup,
                    status=DataRetentionDeletionLog.Status.COMPLETED,
                    deleted_counts=deleted_counts,
                    total_deleted=total_deleted,
                    executed_at=now,
                )

                policy.last_deletion_at = now
                policy.next_deletion_at = now + timedelta(days=policy.default_retention_days)
                policy.reminders_sent = {}
                policy.save(update_fields=['last_deletion_at', 'next_deletion_at', 'reminders_sent', 'updated_at'])

            _notify_gym_owners(
                tenant,
                event_type='data_retention_completed',
                title='Scheduled Data Retention Cleanup Complete',
                body=(
                    f'Removed {total_deleted} expired record(s) for {tenant.name} per your retention policy. '
                    f'Next scheduled cleanup: {policy.next_deletion_at.strftime("%Y-%m-%d %H:%M UTC")}.'
                ),
                entity_id=log.id,
                data={
                    'deletion_log_id': str(log.id),
                    'total_deleted': total_deleted,
                    'safety_backup_id': str(safety_backup.id) if safety_backup else None,
                    'next_deletion_at': policy.next_deletion_at.isoformat(),
                },
            )
            return log
        except Exception as exc:
            DataRetentionDeletionLog.objects.create(
                tenant=tenant,
                policy=policy,
                safety_backup=safety_backup,
                status=DataRetentionDeletionLog.Status.FAILED,
                deleted_counts=deleted_counts,
                total_deleted=total_deleted,
                executed_at=now,
                error_message=str(exc),
            )
            logger.exception('Data retention deletion failed for tenant %s', tenant.id)
            raise


def process_all_tenants_data_retention(now=None):
    now = now or timezone.now()
    active_tenants = Tenant.objects.filter(is_active=True)
    for tenant in active_tenants:
        TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)

    reminders = send_due_retention_reminders(now=now)
    due_policies = TenantDataRetentionPolicy.objects.select_related('tenant').filter(
        is_enabled=True,
        tenant__is_active=True,
        next_deletion_at__isnull=False,
        next_deletion_at__lte=now,
    )
    deletions = []
    for policy in due_policies:
        log = execute_tenant_data_deletion(policy.tenant, now=now)
        deletions.append({'tenant_id': str(policy.tenant_id), 'total_deleted': log.total_deleted})

    return {'reminders_sent': reminders, 'deletions_executed': deletions}
