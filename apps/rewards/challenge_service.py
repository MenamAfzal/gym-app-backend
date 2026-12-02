from django.db.models import Count
from django.utils import timezone

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.rewards.dsl import ValueExtractor
from apps.rewards.models import Badge, ExecutionStatus, RewardTransaction, RuleStatus

EVENT_ACTIVITY_LABELS = {
    'booking.created': 'Book a Class',
    'booking.attended': 'Attend a Class',
    'booking.cancelled': 'Cancel a Booking',
    'facility.access': 'Check In at the Gym',
    'workout.completed': 'Complete a Workout',
    'workout.weight_logged': 'Log Body Weight',
    'nutrition.meal_logged': 'Log a Meal',
    'nutrition.water_logged': 'Log Water Intake',
    'reflection.daily_logged': 'Log a Daily Reflection',
    'cycle.daily_logged': 'Log Cycle Tracking',
    'assessment.completed': 'Complete an Assessment',
    'social.post_created': 'Share a Community Post',
    'referral.completed': 'Refer a Friend',
    'payment.succeeded': 'Complete a Purchase',
    'package.purchased': 'Purchase a Package',
    'event.enrolled': 'Join an Event',
}

SOURCE_LABELS = {
    'attendance': 'Classes attended',
    'attendance_count': 'Classes attended',
    'attendance_streak': 'Attendance streak',
    'streak': 'Activity streak',
    'workout': 'Workouts completed',
    'workout_count': 'Workouts completed',
    'payments': 'Total spend',
    'total_spend': 'Total spend',
    'membership': 'Membership',
    'package': 'Package',
    'referral': 'Referrals completed',
    'referrals': 'Referrals completed',
}

OPERATOR_LABELS = {
    'equals': 'equals',
    'eq': 'equals',
    '==': 'equals',
    'not_equals': 'is not',
    'neq': 'is not',
    '!=': 'is not',
    'gt': 'more than',
    'gte': 'at least',
    '>=': 'at least',
    '>': 'more than',
    'lt': 'less than',
    '<': 'less than',
    'lte': 'at most',
    '<=': 'at most',
    'count_at_least': 'at least',
    'count_every': 'every',
    'in': 'in',
    'contains': 'contains',
    'between': 'between',
}

PROGRESS_SOURCES = {
    'attendance',
    'attendance_count',
    'attendance_streak',
    'streak',
    'workout',
    'workout_count',
    'payments',
    'total_spend',
    'referral',
    'referrals',
}


def _activity_label(event_type):
    if event_type in EVENT_ACTIVITY_LABELS:
        return EVENT_ACTIVITY_LABELS[event_type]
    return event_type.replace('.', ' ').replace('_', ' ').title()


def _extract_conditions(raw_conditions):
    if isinstance(raw_conditions, dict):
        return raw_conditions.get('conditions', []) or []
    if isinstance(raw_conditions, list):
        return raw_conditions
    return []


def _format_condition_text(cond):
    source = str(cond.get('source', 'event_payload')).lower()
    operator = str(cond.get('operator', 'equals')).lower()
    value = cond.get('value')
    field = cond.get('field', '')
    label = SOURCE_LABELS.get(source) or (field.replace('_', ' ').title() if field else source.replace('_', ' ').title())
    op_label = OPERATOR_LABELS.get(operator, operator)

    time_window = cond.get('time_window')
    window_suffix = ''
    if isinstance(time_window, dict) and time_window.get('days'):
        window_suffix = f" (within {int(time_window['days'])} days)"

    if operator == 'between' and isinstance(value, (list, tuple)) and len(value) == 2:
        return f"{label} between {value[0]} and {value[1]}{window_suffix}"
    return f"{label} {op_label} {value}{window_suffix}"


def _compute_rule_progress(rule, user, executions_completed):
    conditions = _extract_conditions(rule.conditions)
    for cond in conditions:
        source = str(cond.get('source', '')).lower()
        operator = str(cond.get('operator', '')).lower()
        target_raw = cond.get('value')
        if source in PROGRESS_SOURCES and operator in ('gte', '>=', 'gt', '>', 'count_at_least', 'count_every', 'equals', 'eq', '=='):
            try:
                target = float(target_raw)
            except (TypeError, ValueError):
                continue
            if target <= 0:
                continue
            current_raw = ValueExtractor.extract_value(source, cond, {}, user, rule.tenant_id)
            try:
                current = float(current_raw or 0)
            except (TypeError, ValueError):
                current = 0.0
            if operator == 'count_every':
                remainder = current % target
                current_display = target if (current > 0 and remainder == 0) else remainder
            else:
                current_display = min(current, target)
            pct = int(min(100, round((current_display / target) * 100)))
            return {
                'current': int(current_display) if current_display.is_integer() else round(current_display, 2),
                'target': int(target) if target.is_integer() else round(target, 2),
                'percentage': pct,
            }

    if rule.max_executions_per_user:
        target = rule.max_executions_per_user
        current = min(executions_completed, target)
        return {
            'current': current,
            'target': target,
            'percentage': int(min(100, round((current / target) * 100))),
        }

    return None


def _resolve_badge_url(badge, request=None):
    url = badge.icon_url
    if not url and badge.image:
        try:
            url = badge.image.url
        except Exception:
            url = None
    if url and request and not str(url).startswith(('http://', 'https://')):
        return request.build_absolute_uri(url)
    return url


def _format_action_reward(action, badge_map, request=None):
    action_type = str(action.get('type', '')).upper()
    if action_type == 'POINTS':
        amount = int(action.get('amount', 0) or 0)
        return {
            'type': 'POINTS',
            'label': f'+{amount} Points',
            'amount': amount,
            'description': action.get('description', ''),
        }

    if action_type == 'BADGE':
        badge_key = str(action.get('badge_id') or action.get('badge_slug') or '')
        badge = badge_map.get(badge_key)
        badge_payload = None
        label = 'Achievement Badge'
        if badge:
            label = f'Badge: {badge.name}'
            badge_payload = {
                'id': str(badge.id),
                'name': badge.name,
                'slug': badge.slug,
                'description': badge.description,
                'icon_url': _resolve_badge_url(badge, request=request),
            }
        return {
            'type': 'BADGE',
            'label': label,
            'badge': badge_payload,
        }

    if action_type in ('FREE_CLASS', 'PACKAGE_CREDIT'):
        credits = int(action.get('credits') or action.get('amount') or 1)
        noun = 'Free Class Credit' if action_type == 'FREE_CLASS' else 'Package Credit'
        suffix = 's' if credits != 1 else ''
        return {
            'type': action_type,
            'label': f'{credits} {noun}{suffix}',
            'credits': credits,
        }

    if action_type == 'DISCOUNT_CODE':
        pct = action.get('discount_percent') or action.get('percent')
        amt = action.get('discount_amount') or action.get('amount')
        if pct:
            label = f'{pct}% Discount Voucher'
        elif amt:
            label = f'{amt} Off Discount Voucher'
        else:
            label = 'Discount Voucher'
        return {
            'type': 'DISCOUNT_CODE',
            'label': label,
            'details': {k: v for k, v in action.items() if k != 'type'},
        }

    if action_type == 'TIER_UPGRADE':
        return {
            'type': 'TIER_UPGRADE',
            'label': action.get('description') or 'VIP Tier Upgrade',
            'details': {k: v for k, v in action.items() if k != 'type'},
        }

    return None


def _build_requirement_summary(rule):
    activity = _activity_label(rule.event_type)
    conditions = _extract_conditions(rule.conditions)
    parts = [_format_condition_text(c) for c in conditions]
    if rule.trigger_config and isinstance(rule.trigger_config, dict):
        for key, val in rule.trigger_config.items():
            parts.append(f"{key.replace('_', ' ').title()}: {val}")
    if parts:
        return f"{activity} — {'; '.join(parts)}"
    return activity


def serialize_client_challenges(programs, user, tenant, request=None):
    program_list = list(programs)
    if not program_list:
        return []

    token = set_current_tenant(tenant)
    try:
        return _serialize_client_challenges_in_context(program_list, user, tenant, request=request)
    finally:
        reset_current_tenant(token)


def _serialize_client_challenges_in_context(program_list, user, tenant, request=None):

    all_rules = []
    program_rules_map = {}
    for program in program_list:
        active_rules = [r for r in program.rules.all() if r.status == RuleStatus.ACTIVE]
        program_rules_map[program.id] = active_rules
        all_rules.extend(active_rules)

    rule_ids = [r.id for r in all_rules]
    executions_by_rule = {}
    if rule_ids:
        rows = (
            RewardTransaction.all_objects.filter(
                tenant=tenant,
                user=user,
                rule_id__in=rule_ids,
                result_status=ExecutionStatus.SUCCESS,
            )
            .values('rule_id')
            .annotate(completed_events=Count('event_record_id', distinct=True))
        )
        executions_by_rule = {row['rule_id']: row['completed_events'] for row in rows}

    badge_ids = set()
    badge_slugs = set()
    for rule in all_rules:
        for act in (rule.actions or []):
            if str(act.get('type', '')).upper() == 'BADGE':
                if act.get('badge_id'):
                    badge_ids.add(str(act['badge_id']))
                if act.get('badge_slug'):
                    badge_slugs.add(str(act['badge_slug']))

    badge_map = {}
    if badge_ids or badge_slugs:
        badges = Badge.all_objects.filter(tenant=tenant, is_active=True)
        for badge in badges:
            if str(badge.id) in badge_ids:
                badge_map[str(badge.id)] = badge
            if badge.slug in badge_slugs:
                badge_map[badge.slug] = badge

    now = timezone.now()
    serialized = []

    for program in program_list:
        rules = program_rules_map.get(program.id, [])
        requirements = []
        total_points = 0
        badges_seen = {}
        other_rewards = []
        completed_rules_count = 0

        for rule in rules:
            exec_count = executions_by_rule.get(rule.id, 0)
            rule_completed = (
                exec_count >= rule.max_executions_per_user
                if rule.max_executions_per_user
                else exec_count > 0
            )
            if rule_completed:
                completed_rules_count += 1

            rule_rewards = []
            for act in (rule.actions or []):
                formatted = _format_action_reward(act, badge_map, request=request)
                if not formatted:
                    continue
                rule_rewards.append(formatted)
                if formatted['type'] == 'POINTS':
                    total_points += formatted.get('amount', 0)
                elif formatted['type'] == 'BADGE' and formatted.get('badge'):
                    badges_seen[formatted['badge']['id']] = formatted['badge']
                else:
                    other_rewards.append(formatted)

            requirements.append({
                'rule_id': str(rule.id),
                'name': rule.name,
                'description': rule.description,
                'event_type': rule.event_type,
                'activity_label': _activity_label(rule.event_type),
                'requirement_summary': _build_requirement_summary(rule),
                'trigger_config': rule.trigger_config,
                'conditions': rule.conditions,
                'max_executions_per_user': rule.max_executions_per_user,
                'max_executions_per_period': rule.max_executions_per_period,
                'period_window_days': rule.period_window_days,
                'executions_completed': exec_count,
                'is_completed': rule_completed,
                'progress': _compute_rule_progress(rule, user, exec_count),
                'rewards': rule_rewards,
            })

        days_remaining = None
        if program.end_date:
            delta = (program.end_date - now).total_seconds()
            days_remaining = max(0, int(delta // 86400))

        total_rules = len(rules)
        serialized.append({
            'id': str(program.id),
            'name': program.name,
            'description': program.description,
            'program_type': program.program_type,
            'program_type_display': program.get_program_type_display(),
            'status': program.status,
            'start_date': program.start_date.isoformat() if program.start_date else None,
            'end_date': program.end_date.isoformat() if program.end_date else None,
            'days_remaining': days_remaining,
            'is_completed': total_rules > 0 and completed_rules_count == total_rules,
            'completed_rules_count': completed_rules_count,
            'total_rules_count': total_rules,
            'rewards_summary': {
                'total_points': total_points,
                'badges': list(badges_seen.values()),
                'other_rewards': other_rewards,
            },
            'requirements': requirements,
        })

    return serialized
