from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.core.tenants.context import bypass_tenant_isolation
from apps.inventory.models import Product, StockTransaction
from apps.payments.models import HealthCommitmentSignature
from apps.scheduling.models import (
    Appointment,
    Booking,
    ClassSession,
    FacilityAccessLog,
    Package,
    Payment,
    StaffAttendanceLog,
)
from apps.users.models import ClientLifecycleStatus, User, UserRole


STANDARD_LEAD_SOURCES = [
    'Walk-in',
    'Word of mouth',
    'Facebook',
    'Instagram',
    'Website',
    'Google',
    'Referral',
    'Corporate',
]


def _member_name(user) -> str:
    prof = getattr(user, 'profile', None)
    if prof and (prof.first_name or prof.last_name):
        return f"{prof.first_name} {prof.last_name}".strip()
    return user.get_full_name() or user.email


def _parse_date_range(start_raw=None, end_raw=None, default_days=30):
    today = timezone.now().date()
    end_d = parse_date(str(end_raw)) if end_raw else today
    if not end_d:
        end_d = today
    start_d = parse_date(str(start_raw)) if start_raw else (end_d - timedelta(days=default_days - 1))
    if not start_d:
        start_d = end_d - timedelta(days=default_days - 1)
    tz = timezone.get_current_timezone()
    start_dt = timezone.make_aware(datetime.combine(start_d, time.min), tz)
    end_dt = timezone.make_aware(datetime.combine(end_d, time.max), tz)
    return start_d, end_d, start_dt, end_dt


def _add_months(base_date: date, months: int) -> date:
    month = base_date.month - 1 + months
    year = base_date.year + month // 12
    month = month % 12 + 1
    return date(year, month, 1)


def _monthly_equivalent(pkg: Package) -> Decimal:
    base_price = pkg.price if pkg.price is not None else pkg.package_type.price
    discount = getattr(pkg, 'referral_discount_amount', None) or Decimal('0.00')
    net = max(Decimal(base_price) - Decimal(discount), Decimal('0.00'))
    cycle = getattr(pkg.package_type, 'billing_cycle', 'monthly')
    if cycle == 'weekly':
        return (net * Decimal('4.3333')).quantize(Decimal('0.01'))
    if cycle == 'yearly':
        return (net / Decimal('12')).quantize(Decimal('0.01'))
    return net.quantize(Decimal('0.01'))


class GymReportsService:
    """Tenant-scoped reporting service covering all 21 FitVorx gym backend reports."""

    # ------------------------------------------------------------------ #
    # A. Membership & Finance Reports                                     #
    # ------------------------------------------------------------------ #

    @staticmethod
    def membership_breakdown(tenant) -> dict:
        now = timezone.now()
        with bypass_tenant_isolation():
            packages = list(
                Package.all_objects.filter(tenant=tenant)
                .select_related('client', 'client__profile', 'package_type')
                .order_by('-purchased_at')
            )

        status_counts = {'live': 0, 'frozen': 0, 'cancelled': 0, 'past_due': 0, 'expired': 0}
        by_type = defaultdict(lambda: {'live': 0, 'frozen': 0, 'cancelled': 0, 'past_due': 0, 'expired': 0, 'total': 0})
        members = []

        for pkg in packages:
            if pkg.status == 'active' and pkg.expires_at >= now:
                bucket = 'live'
            elif pkg.status == 'frozen':
                bucket = 'frozen'
            elif pkg.status == 'canceled':
                bucket = 'cancelled'
            elif pkg.status == 'past_due':
                bucket = 'past_due'
            else:
                bucket = 'expired'

            status_counts[bucket] += 1
            type_name = pkg.package_type.name
            by_type[type_name][bucket] += 1
            by_type[type_name]['total'] += 1

            members.append({
                'member_id': str(pkg.client_id),
                'member_name': _member_name(pkg.client),
                'email': pkg.client.email,
                'package_id': str(pkg.id),
                'membership_type': type_name,
                'service_type': pkg.package_type.service_type,
                'status': bucket,
                'purchased_at': pkg.purchased_at.isoformat(),
                'expires_at': pkg.expires_at.isoformat(),
            })

        return {
            'summary_by_status': status_counts,
            'summary_by_membership_type': [
                {'membership_type': k, **v} for k, v in by_type.items()
            ],
            'total_records': len(members),
            'members': members,
        }

    @staticmethod
    def operating_performance(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        period_days = (end_d - start_d).days + 1
        prev_end_d = start_d - timedelta(days=1)
        prev_start_d = prev_end_d - timedelta(days=period_days - 1)
        _, _, prev_start_dt, prev_end_dt = _parse_date_range(prev_start_d.isoformat(), prev_end_d.isoformat())

        def _metrics_for(s_dt, e_dt):
            with bypass_tenant_isolation():
                pay_income = Payment.all_objects.filter(
                    tenant=tenant, status='completed', created_at__range=(s_dt, e_dt)
                ).aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

                prod_income = StockTransaction.all_objects.filter(
                    tenant=tenant, transaction_type='sale', created_at__range=(s_dt, e_dt)
                ).aggregate(total=Sum('total_amount'))['total'] or Decimal('0.00')

                sign_ups = User.objects.filter(
                    tenant=tenant, role=UserRole.CLIENT, date_joined__range=(s_dt, e_dt)
                ).count()

                cancellations = Package.all_objects.filter(
                    tenant=tenant,
                    status='canceled',
                ).filter(
                    Q(cancelled_at__range=(s_dt, e_dt))
                    | Q(cancelled_at__isnull=True, updated_at__range=(s_dt, e_dt))
                ).count()

                active_memberships = Package.all_objects.filter(
                    tenant=tenant,
                    status='active',
                    purchased_at__lte=e_dt,
                    expires_at__gte=e_dt,
                ).count()

            total_income = (pay_income + prod_income).quantize(Decimal('0.01'))
            return {
                'income': str(total_income),
                'membership_income': str(Decimal(pay_income).quantize(Decimal('0.01'))),
                'product_income': str(Decimal(prod_income).quantize(Decimal('0.01'))),
                'sign_ups': sign_ups,
                'cancellations': cancellations,
                'net_gain': sign_ups - cancellations,
                'active_memberships': active_memberships,
            }

        current = _metrics_for(start_dt, end_dt)
        previous = _metrics_for(prev_start_dt, prev_end_dt)

        def _delta_pct(cur_val, prev_val):
            c = Decimal(str(cur_val))
            p = Decimal(str(prev_val))
            if p == 0:
                return 100.0 if c > 0 else 0.0
            return float(((c - p) / abs(p) * Decimal('100')).quantize(Decimal('0.01')))

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'previous_period': {'start_date': prev_start_d.isoformat(), 'end_date': prev_end_d.isoformat()},
            'current': current,
            'previous': previous,
            'deltas_percent': {
                'income': _delta_pct(current['income'], previous['income']),
                'sign_ups': _delta_pct(current['sign_ups'], previous['sign_ups']),
                'cancellations': _delta_pct(current['cancellations'], previous['cancellations']),
                'net_gain': _delta_pct(current['net_gain'], previous['net_gain']),
                'active_memberships': _delta_pct(current['active_memberships'], previous['active_memberships']),
            },
        }

    @staticmethod
    def membership_collections(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            payments = list(
                Payment.all_objects.filter(tenant=tenant, created_at__range=(start_dt, end_dt))
                .order_by('created_at')
            )
            till_sales = list(
                StockTransaction.all_objects.filter(
                    tenant=tenant, transaction_type='sale', created_at__range=(start_dt, end_dt)
                ).order_by('created_at')
            )

        daily = defaultdict(lambda: {
            'recurring_collected': Decimal('0.00'),
            'recurring_failed': Decimal('0.00'),
            'recurring_succeeded_count': 0,
            'recurring_failed_count': 0,
            'till_amount': Decimal('0.00'),
            'till_count': 0,
        })

        total_succeeded = 0
        total_attempts = 0

        for p in payments:
            day_key = p.created_at.date().isoformat()
            if p.status == 'completed':
                daily[day_key]['recurring_collected'] += Decimal(p.amount)
                daily[day_key]['recurring_succeeded_count'] += 1
                total_succeeded += 1
                total_attempts += 1
            elif p.status in ('failed', 'past_due'):
                daily[day_key]['recurring_failed'] += Decimal(p.amount)
                daily[day_key]['recurring_failed_count'] += 1
                total_attempts += 1

        for s in till_sales:
            day_key = s.created_at.date().isoformat()
            amt = Decimal(s.total_amount or 0)
            daily[day_key]['till_amount'] += amt
            daily[day_key]['till_count'] += 1

        days_list = []
        for day_key in sorted(daily.keys()):
            row = daily[day_key]
            day_attempts = row['recurring_succeeded_count'] + row['recurring_failed_count']
            rate = round((row['recurring_succeeded_count'] / day_attempts) * 100, 2) if day_attempts else 100.0
            days_list.append({
                'date': day_key,
                'recurring_collected': str(row['recurring_collected'].quantize(Decimal('0.01'))),
                'recurring_failed': str(row['recurring_failed'].quantize(Decimal('0.01'))),
                'till_amount': str(row['till_amount'].quantize(Decimal('0.01'))),
                'till_transactions_count': row['till_count'],
                'total_collected': str((row['recurring_collected'] + row['till_amount']).quantize(Decimal('0.01'))),
                'collection_success_rate_percent': rate,
            })

        overall_rate = round((total_succeeded / total_attempts) * 100, 2) if total_attempts else 100.0
        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'overall_collection_success_rate_percent': overall_rate,
            'days': days_list,
        }

    @staticmethod
    def till_history(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            payments = list(
                Payment.all_objects.filter(
                    tenant=tenant, status='completed', created_at__range=(start_dt, end_dt)
                ).select_related('client', 'client__profile', 'handled_by', 'handled_by__profile')
            )
            sales = list(
                StockTransaction.all_objects.filter(
                    tenant=tenant, transaction_type='sale', created_at__range=(start_dt, end_dt)
                ).select_related('product', 'handled_by', 'handled_by__profile', 'client', 'client__profile')
            )

        by_method = defaultdict(lambda: {'total_amount': Decimal('0.00'), 'transaction_count': 0})
        transactions = []

        for p in payments:
            method = p.payment_method or 'card'
            amt = Decimal(p.amount)
            by_method[method]['total_amount'] += amt
            by_method[method]['transaction_count'] += 1
            transactions.append({
                'id': str(p.id),
                'source': 'payment',
                'type': p.type,
                'amount': str(amt.quantize(Decimal('0.01'))),
                'payment_method': method,
                'staff_id': str(p.handled_by_id) if p.handled_by_id else None,
                'staff_name': _member_name(p.handled_by) if p.handled_by else 'Online / Automated',
                'member_name': _member_name(p.client),
                'created_at': p.created_at.isoformat(),
            })

        for s in sales:
            method = s.payment_method or 'card'
            amt = Decimal(s.total_amount or 0)
            by_method[method]['total_amount'] += amt
            by_method[method]['transaction_count'] += 1
            transactions.append({
                'id': str(s.id),
                'source': 'product_sale',
                'type': f"Product: {s.product.name} (x{abs(s.quantity)})",
                'amount': str(amt.quantize(Decimal('0.01'))),
                'payment_method': method,
                'staff_id': str(s.handled_by_id) if s.handled_by_id else None,
                'staff_name': _member_name(s.handled_by) if s.handled_by else 'Unknown',
                'member_name': _member_name(s.client) if s.client else 'Walk-in',
                'created_at': s.created_at.isoformat(),
            })

        transactions.sort(key=lambda x: x['created_at'], reverse=True)
        grand_total = sum((v['total_amount'] for v in by_method.values()), Decimal('0.00'))

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'grand_total': str(grand_total.quantize(Decimal('0.01'))),
            'by_payment_type': {
                k: {
                    'total_amount': str(v['total_amount'].quantize(Decimal('0.01'))),
                    'transaction_count': v['transaction_count'],
                }
                for k, v in by_method.items()
            },
            'transactions': transactions,
        }

    @staticmethod
    def cancelled_members(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            pkgs = list(
                Package.all_objects.filter(tenant=tenant, status='canceled')
                .filter(
                    Q(cancelled_at__range=(start_dt, end_dt))
                    | Q(cancelled_at__isnull=True, updated_at__range=(start_dt, end_dt))
                )
                .select_related('client', 'client__profile', 'package_type')
                .order_by('-cancelled_at', '-updated_at')
            )

        grouped = defaultdict(list)
        for p in pkgs:
            plan_name = p.package_type.name
            grouped[plan_name].append({
                'member_id': str(p.client_id),
                'member_name': _member_name(p.client),
                'email': p.client.email,
                'package_id': str(p.id),
                'cancelled_at': (p.cancelled_at or p.updated_at).isoformat(),
                'purchased_at': p.purchased_at.isoformat(),
            })

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_cancelled': len(pkgs),
            'grouped_by_plan': [
                {'plan': plan, 'count': len(items), 'members': items}
                for plan, items in grouped.items()
            ],
        }

    @staticmethod
    def new_members(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        users = list(
            User.objects.filter(
                tenant=tenant, role=UserRole.CLIENT, date_joined__range=(start_dt, end_dt)
            ).select_related('profile').order_by('-date_joined')
        )
        user_ids = [u.id for u in users]
        with bypass_tenant_isolation():
            pkgs = Package.all_objects.filter(
                tenant=tenant, client_id__in=user_ids
            ).select_related('package_type').order_by('-purchased_at')
        pkg_by_user = {}
        for p in pkgs:
            pkg_by_user.setdefault(p.client_id, p)

        rows = []
        for u in users:
            pkg = pkg_by_user.get(u.id)
            rows.append({
                'member_id': str(u.id),
                'member_name': _member_name(u),
                'email': u.email,
                'lead_source': u.lead_source,
                'joined_at': u.date_joined.isoformat(),
                'membership_type': pkg.package_type.name if pkg else None,
                'membership_status': pkg.status if pkg else 'none',
            })

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_new_members': len(rows),
            'members': rows,
        }

    @staticmethod
    def frozen_members(tenant) -> dict:
        with bypass_tenant_isolation():
            pkgs = list(
                Package.all_objects.filter(tenant=tenant, status='frozen')
                .select_related('client', 'client__profile', 'package_type')
                .order_by('-frozen_at')
            )
            pkg_ids = [p.id for p in pkgs]
            last_pay_map = {}
            for pay in Payment.all_objects.filter(tenant=tenant, package_id__in=pkg_ids).order_by('-created_at'):
                last_pay_map.setdefault(pay.package_id, pay.payment_method)

        rows = [
            {
                'member_id': str(p.client_id),
                'member_name': _member_name(p.client),
                'email': p.client.email,
                'package_id': str(p.id),
                'plan': p.package_type.name,
                'payment_method': last_pay_map.get(p.id, 'direct_debit' if p.stripe_subscription_id else 'card'),
                'frozen_at': p.frozen_at.isoformat() if p.frozen_at else None,
                'freeze_end_date': p.freeze_end_date.isoformat() if p.freeze_end_date else None,
                'freeze_reason': p.freeze_reason,
            }
            for p in pkgs
        ]
        return {'total_frozen': len(rows), 'members': rows}

    @staticmethod
    def active_direct_debits(tenant) -> dict:
        now = timezone.now()
        with bypass_tenant_isolation():
            pkgs = list(
                Package.all_objects.filter(
                    tenant=tenant,
                    status='active',
                    expires_at__gte=now,
                )
                .filter(
                    Q(stripe_subscription_id__isnull=False)
                    | Q(payments__payment_method='direct_debit')
                )
                .distinct()
                .select_related('client', 'client__profile', 'package_type')
                .order_by('expires_at')
            )

        rows = []
        total_next_amount = Decimal('0.00')
        for p in pkgs:
            base = Decimal(p.price if p.price is not None else p.package_type.price)
            disc = Decimal(p.referral_discount_amount or 0)
            next_amt = max(base - disc, Decimal('0.00')).quantize(Decimal('0.01'))
            total_next_amount += next_amt
            rows.append({
                'member_id': str(p.client_id),
                'member_name': _member_name(p.client),
                'email': p.client.email,
                'reference': p.stripe_subscription_id or str(p.id),
                'plan': p.package_type.name,
                'billing_cycle': p.package_type.billing_cycle,
                'start_date': p.purchased_at.date().isoformat(),
                'next_billing_date': p.expires_at.date().isoformat(),
                'base_amount': str(base.quantize(Decimal('0.01'))),
                'referral_discount': str(disc.quantize(Decimal('0.01'))),
                'next_amount': str(next_amt),
            })

        return {
            'total_active_direct_debits': len(rows),
            'total_next_amount': str(total_next_amount.quantize(Decimal('0.01'))),
            'direct_debits': rows,
        }

    @staticmethod
    def membership_forecast(tenant, months: int = 6) -> dict:
        months = max(1, min(int(months), 24))
        now = timezone.now()
        today = now.date()
        with bypass_tenant_isolation():
            active_pkgs = list(
                Package.all_objects.filter(
                    tenant=tenant,
                    status='active',
                    expires_at__gte=now,
                ).select_related('package_type')
            )

        forecast = []
        grand_total = Decimal('0.00')
        for i in range(months):
            month_start = _add_months(today, i)
            month_end = _add_months(today, i + 1) - timedelta(days=1)
            month_expected = Decimal('0.00')
            paying_count = 0

            for p in active_pkgs:
                if p.cancel_at_period_end and p.expires_at.date() < month_start:
                    continue
                if not p.stripe_subscription_id and p.expires_at.date() < month_start:
                    continue
                month_expected += _monthly_equivalent(p)
                paying_count += 1

            month_expected = month_expected.quantize(Decimal('0.01'))
            grand_total += month_expected
            forecast.append({
                'month': month_start.strftime('%Y-%m'),
                'month_label': month_start.strftime('%B %Y'),
                'expected_amount': str(month_expected),
                'active_memberships_projected': paying_count,
            })

        return {
            'months': months,
            'total_expected_revenue': str(grand_total.quantize(Decimal('0.01'))),
            'monthly_forecast': forecast,
        }

    @staticmethod
    def member_value(tenant) -> dict:
        clients = list(
            User.objects.filter(tenant=tenant, role=UserRole.CLIENT).select_related('profile')
        )
        client_ids = [c.id for c in clients]
        with bypass_tenant_isolation():
            mem_map = dict(
                Payment.all_objects.filter(
                    tenant=tenant, client_id__in=client_ids, status='completed', type='package_purchase'
                ).values('client_id').annotate(s=Sum('amount')).values_list('client_id', 's')
            )
            act_map = dict(
                Payment.all_objects.filter(
                    tenant=tenant, client_id__in=client_ids, status='completed', type__in=['drop_in', 'fee']
                ).values('client_id').annotate(s=Sum('amount')).values_list('client_id', 's')
            )
            prod_map = dict(
                StockTransaction.all_objects.filter(
                    tenant=tenant, client_id__in=client_ids, transaction_type='sale'
                ).values('client_id').annotate(s=Sum('total_amount')).values_list('client_id', 's')
            )

        rows = []
        total_ltv = Decimal('0.00')
        for c in clients:
            m_val = Decimal(mem_map.get(c.id) or 0)
            p_val = Decimal(prod_map.get(c.id) or 0)
            a_val = Decimal(act_map.get(c.id) or 0)
            tot = (m_val + p_val + a_val).quantize(Decimal('0.01'))
            total_ltv += tot
            rows.append({
                'member_id': str(c.id),
                'member_name': _member_name(c),
                'email': c.email,
                'membership_value': str(m_val.quantize(Decimal('0.01'))),
                'product_sales_value': str(p_val.quantize(Decimal('0.01'))),
                'activity_sales_value': str(a_val.quantize(Decimal('0.01'))),
                'total_value': str(tot),
            })

        rows.sort(key=lambda r: Decimal(r['total_value']), reverse=True)
        return {
            'total_members': len(rows),
            'total_combined_value': str(total_ltv.quantize(Decimal('0.01'))),
            'members': rows,
        }

    @staticmethod
    def expiring_members(tenant, days: int = 30) -> dict:
        days = max(1, min(int(days), 365))
        now = timezone.now()
        cutoff = now + timedelta(days=days)
        with bypass_tenant_isolation():
            pkgs = list(
                Package.all_objects.filter(
                    tenant=tenant,
                    status='active',
                    expires_at__gte=now,
                    expires_at__lte=cutoff,
                ).select_related('client', 'client__profile', 'package_type').order_by('expires_at')
            )

        rows = [
            {
                'member_id': str(p.client_id),
                'member_name': _member_name(p.client),
                'email': p.client.email,
                'package_id': str(p.id),
                'membership_type': p.package_type.name,
                'credits_remaining': p.credits_remaining,
                'expires_at': p.expires_at.isoformat(),
                'days_until_expiry': max((p.expires_at.date() - now.date()).days, 0),
            }
            for p in pkgs
        ]
        return {'within_days': days, 'total_expiring': len(rows), 'members': rows}

    @staticmethod
    def outstanding_credits(tenant) -> dict:
        now = timezone.now()
        with bypass_tenant_isolation():
            pkgs = list(
                Package.all_objects.filter(
                    tenant=tenant,
                    status__in=['active', 'frozen'],
                    credits_remaining__gt=0,
                    expires_at__gte=now,
                ).select_related('client', 'client__profile', 'package_type').order_by('-credits_remaining')
            )

        total_credits = sum(p.credits_remaining for p in pkgs)
        rows = [
            {
                'member_id': str(p.client_id),
                'member_name': _member_name(p.client),
                'email': p.client.email,
                'package_id': str(p.id),
                'membership_type': p.package_type.name,
                'credits_remaining': p.credits_remaining,
                'total_credits_allocated': p.total_credits_allocated or p.package_type.credit_count,
                'expires_at': p.expires_at.isoformat(),
            }
            for p in pkgs
        ]
        return {
            'total_outstanding_credits': total_credits,
            'total_packages': len(rows),
            'members': rows,
        }

    # ------------------------------------------------------------------ #
    # B. Sales, Products & Staff Reports                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def sales_report(tenant, start_raw=None, end_raw=None) -> dict:
        now = timezone.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)

        all_clients = User.objects.filter(tenant=tenant, role=UserRole.CLIENT)
        total_leads = all_clients.count()
        enquiries_this_month = all_clients.filter(date_joined__gte=month_start).count()
        enquiries_in_period = all_clients.filter(date_joined__range=(start_dt, end_dt)).count()

        with bypass_tenant_isolation():
            appt_qs = Appointment.all_objects.filter(tenant=tenant, start_at__range=(start_dt, end_dt))
            appointments_booked = appt_qs.exclude(status='cancelled').count()
            tour_shows = appt_qs.filter(status='completed').count()

            paid_member_ids = set(
                Package.all_objects.filter(tenant=tenant).values_list('client_id', flat=True)
            )

        total_joined = all_clients.filter(
            Q(lifecycle_status=ClientLifecycleStatus.ACTIVE)
            | Q(converted_at__isnull=False)
            | Q(id__in=paid_member_ids)
        ).distinct().count()

        # Lead source breakdown (ensure all 8 standard FitVorx options are included)
        canonical_map = {s.lower(): s for s in STANDARD_LEAD_SOURCES}
        source_counts = {s: 0 for s in STANDARD_LEAD_SOURCES}
        other_counts = defaultdict(int)

        for src in all_clients.values_list('lead_source', flat=True):
            clean = (src or '').strip()
            if not clean:
                other_counts['Unspecified'] += 1
            elif clean.lower() in canonical_map:
                source_counts[canonical_map[clean.lower()]] += 1
            else:
                other_counts[clean] += 1

        breakdown = [
            {'source': k, 'count': v} for k, v in source_counts.items()
        ] + [
            {'source': k, 'count': v} for k, v in other_counts.items()
        ]

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_leads': total_leads,
            'enquiries_this_month': enquiries_this_month,
            'enquiries_in_period': enquiries_in_period,
            'appointments_booked': appointments_booked,
            'tour_shows': tour_shows,
            'total_joined': total_joined,
            'lead_source_breakdown': breakdown,
        }

    @staticmethod
    def product_sales(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            txs = list(
                StockTransaction.all_objects.filter(
                    tenant=tenant, transaction_type='sale', created_at__range=(start_dt, end_dt)
                ).select_related('product')
            )

        grouped = defaultdict(lambda: {'units_sold': 0, 'revenue': Decimal('0.00'), 'products': defaultdict(lambda: {'units_sold': 0, 'revenue': Decimal('0.00')})})
        total_revenue = Decimal('0.00')
        total_units = 0

        for tx in txs:
            units = abs(tx.quantity)
            rev = Decimal(tx.total_amount if tx.total_amount is not None else (units * tx.product.price))
            key = (tx.product.product_group or 'Uncategorized', tx.product.nominal_code or 'N/A')
            grouped[key]['units_sold'] += units
            grouped[key]['revenue'] += rev
            grouped[key]['products'][tx.product.name]['units_sold'] += units
            grouped[key]['products'][tx.product.name]['revenue'] += rev
            total_revenue += rev
            total_units += units

        groups_out = [
            {
                'product_group': grp,
                'nominal_code': nom,
                'units_sold': data['units_sold'],
                'revenue': str(data['revenue'].quantize(Decimal('0.01'))),
                'products': [
                    {
                        'product_name': pname,
                        'units_sold': pdata['units_sold'],
                        'revenue': str(pdata['revenue'].quantize(Decimal('0.01'))),
                    }
                    for pname, pdata in data['products'].items()
                ],
            }
            for (grp, nom), data in grouped.items()
        ]

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_units_sold': total_units,
            'total_revenue': str(total_revenue.quantize(Decimal('0.01'))),
            'grouped_by_product_group_and_nominal_code': groups_out,
        }

    @staticmethod
    def stock_levels(tenant) -> dict:
        with bypass_tenant_isolation():
            products = list(
                Product.all_objects.filter(tenant=tenant)
                .select_related('location')
                .annotate(annotated_stock=Sum('transactions__quantity'))
                .order_by('name')
            )

        items = []
        low_stock_count = 0
        for p in products:
            current = p.annotated_stock or 0
            is_low = current <= p.warning_level
            if is_low:
                low_stock_count += 1
            items.append({
                'product_id': str(p.id),
                'name': p.name,
                'sku': p.sku,
                'product_group': p.product_group,
                'nominal_code': p.nominal_code,
                'location_name': p.location.name if p.location else '',
                'current_stock': current,
                'warning_level': p.warning_level,
                'is_low_stock': is_low,
            })

        return {
            'total_products': len(items),
            'low_stock_count': low_stock_count,
            'products': items,
        }

    @staticmethod
    def payroll_by_attendance(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            logs = list(
                StaffAttendanceLog.all_objects.filter(
                    tenant=tenant,
                    checked_in_at__range=(start_dt, end_dt),
                    checked_out_at__isnull=False,
                ).select_related('staff', 'staff__profile', 'location')
            )

        by_staff = defaultdict(lambda: {
            'staff_name': '',
            'email': '',
            'hourly_rate': Decimal('0.00'),
            'total_hours': Decimal('0.00'),
            'total_pay': Decimal('0.00'),
            'shifts_count': 0,
        })

        grand_pay = Decimal('0.00')
        grand_hours = Decimal('0.00')

        for log in logs:
            rate = log.hourly_rate_snapshot
            if rate is None:
                prof = getattr(log.staff, 'profile', None)
                rate = getattr(prof, 'hourly_rate', None) or Decimal('0.00')
            hrs = log.hours_worked
            pay = (hrs * Decimal(rate)).quantize(Decimal('0.01'))

            entry = by_staff[str(log.staff_id)]
            entry['staff_name'] = _member_name(log.staff)
            entry['email'] = log.staff.email
            entry['hourly_rate'] = Decimal(rate)
            entry['total_hours'] += hrs
            entry['total_pay'] += pay
            entry['shifts_count'] += 1
            grand_pay += pay
            grand_hours += hrs

        staff_rows = [
            {
                'staff_id': sid,
                'staff_name': data['staff_name'],
                'email': data['email'],
                'hourly_rate': str(data['hourly_rate'].quantize(Decimal('0.01'))),
                'shifts_count': data['shifts_count'],
                'total_hours': str(data['total_hours'].quantize(Decimal('0.01'))),
                'total_pay': str(data['total_pay'].quantize(Decimal('0.01'))),
            }
            for sid, data in by_staff.items()
        ]

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_hours': str(grand_hours.quantize(Decimal('0.01'))),
            'total_payroll': str(grand_pay.quantize(Decimal('0.01'))),
            'staff': staff_rows,
        }

    # ------------------------------------------------------------------ #
    # C. Attendance & Member Care Reports                                 #
    # ------------------------------------------------------------------ #

    @staticmethod
    def class_booking_numbers(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            sessions = list(
                ClassSession.all_objects.filter(
                    tenant=tenant, start_at__range=(start_dt, end_dt)
                )
                .select_related('template', 'template__location', 'room', 'staff', 'staff__profile')
                .order_by('start_at')
            )
            session_ids = [s.id for s in sessions]
            booking_counts = defaultdict(lambda: defaultdict(int))
            for row in (
                Booking.all_objects.filter(tenant=tenant, session_id__in=session_ids)
                .values('session_id', 'status')
                .annotate(c=Count('id'))
            ):
                booking_counts[row['session_id']][row['status']] = row['c']

        rows = []
        for s in sessions:
            counts = booking_counts[s.id]
            active_booked = counts['booked'] + counts['checked_in'] + counts['attended']
            fill_rate = round((active_booked / s.capacity) * 100, 2) if s.capacity else 0.0
            rows.append({
                'session_id': str(s.id),
                'class_name': s.template.name,
                'location_name': s.template.location.name if s.template and s.template.location else '',
                'room_name': s.room.name if s.room else '',
                'instructor_name': _member_name(s.staff) if s.staff else '',
                'start_at': s.start_at.isoformat(),
                'capacity': s.capacity,
                'booked_count': active_booked,
                'attended_count': counts['attended'] + counts['checked_in'],
                'no_show_count': counts['no_show'],
                'waitlisted_count': counts['waitlisted'],
                'fill_rate_percent': fill_rate,
            })

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_classes': len(rows),
            'classes': rows,
        }

    @staticmethod
    def non_attenders(tenant, days: int = 14) -> dict:
        days = max(1, min(int(days), 365))
        now = timezone.now()
        cutoff = now - timedelta(days=days)

        clients = list(
            User.objects.filter(tenant=tenant, role=UserRole.CLIENT, is_active=True).select_related('profile')
        )
        client_ids = [c.id for c in clients]
        with bypass_tenant_isolation():
            fac_last = dict(
                FacilityAccessLog.all_objects.filter(tenant=tenant, client_id__in=client_ids)
                .values('client_id').annotate(last=Max('checked_in_at')).values_list('client_id', 'last')
            )
            bkg_last = dict(
                Booking.all_objects.filter(
                    tenant=tenant, client_id__in=client_ids, status__in=['attended', 'checked_in']
                ).values('client_id').annotate(last=Max('session__start_at')).values_list('client_id', 'last')
            )

        rows = []
        for c in clients:
            candidates = [t for t in (fac_last.get(c.id), bkg_last.get(c.id)) if t is not None]
            last_att = max(candidates) if candidates else None
            if last_att is None or last_att < cutoff:
                rows.append({
                    'member_id': str(c.id),
                    'member_name': _member_name(c),
                    'email': c.email,
                    'phone_number': getattr(getattr(c, 'profile', None), 'phone_number', ''),
                    'last_attendance_at': last_att.isoformat() if last_att else None,
                    'days_since_last_attendance': (now.date() - last_att.date()).days if last_att else None,
                })

        return {'inactive_threshold_days': days, 'total_non_attenders': len(rows), 'members': rows}

    @staticmethod
    def missed_attendance(tenant, start_raw=None, end_raw=None) -> dict:
        start_d, end_d, start_dt, end_dt = _parse_date_range(start_raw, end_raw, default_days=30)
        with bypass_tenant_isolation():
            class_no_shows = list(
                Booking.all_objects.filter(
                    tenant=tenant, status='no_show', session__start_at__range=(start_dt, end_dt)
                ).select_related('client', 'client__profile', 'session', 'session__template').order_by('-session__start_at')
            )
            appt_no_shows = list(
                Appointment.all_objects.filter(
                    tenant=tenant, status='no_show', start_at__range=(start_dt, end_dt)
                ).select_related('client', 'client__profile').order_by('-start_at')
            )

        records = [
            {
                'type': 'class',
                'booking_id': str(b.id),
                'member_id': str(b.client_id),
                'member_name': _member_name(b.client),
                'email': b.client.email,
                'class_name': b.session.template.name,
                'scheduled_at': b.session.start_at.isoformat(),
                'no_show_at': b.no_show_at.isoformat() if b.no_show_at else None,
            }
            for b in class_no_shows
        ] + [
            {
                'type': 'appointment',
                'booking_id': str(a.id),
                'member_id': str(a.client_id),
                'member_name': _member_name(a.client),
                'email': a.client.email,
                'class_name': 'Appointment',
                'scheduled_at': a.start_at.isoformat(),
                'no_show_at': a.updated_at.isoformat(),
            }
            for a in appt_no_shows
        ]

        return {
            'period': {'start_date': start_d.isoformat(), 'end_date': end_d.isoformat()},
            'total_missed': len(records),
            'missed_attendances': records,
        }

    @staticmethod
    def no_parq(tenant) -> dict:
        with bypass_tenant_isolation():
            signed_emails = set(
                HealthCommitmentSignature.all_objects.filter(tenant=tenant)
                .values_list('signer_email', flat=True)
            )
        signed_emails_lower = {e.lower() for e in signed_emails if e}

        clients = list(
            User.objects.filter(
                tenant=tenant, role=UserRole.CLIENT, is_active=True
            ).select_related('profile').order_by('-date_joined')
        )

        rows = []
        for c in clients:
            prof = getattr(c, 'profile', None)
            has_parq = bool(getattr(prof, 'parq_completed', False)) or (c.email.lower() in signed_emails_lower)
            if not has_parq:
                rows.append({
                    'member_id': str(c.id),
                    'member_name': _member_name(c),
                    'email': c.email,
                    'phone_number': getattr(prof, 'phone_number', '') if prof else '',
                    'lead_source': c.lead_source,
                    'joined_at': c.date_joined.isoformat(),
                })

        return {'total_missing_parq': len(rows), 'members': rows}

    @staticmethod
    def birthday_list(tenant, days: int = 30) -> dict:
        days = max(1, min(int(days), 365))
        today = timezone.now().date()
        clients = list(
            User.objects.filter(
                tenant=tenant,
                role=UserRole.CLIENT,
                is_active=True,
                profile__date_of_birth__isnull=False,
            ).select_related('profile')
        )

        upcoming = []
        for c in clients:
            dob = c.profile.date_of_birth
            try:
                next_bday = dob.replace(year=today.year)
            except ValueError:
                # Feb 29 on non-leap year -> Feb 28
                next_bday = date(today.year, 2, 28)
            if next_bday < today:
                try:
                    next_bday = dob.replace(year=today.year + 1)
                except ValueError:
                    next_bday = date(today.year + 1, 2, 28)

            days_until = (next_bday - today).days
            if 0 <= days_until <= days:
                upcoming.append({
                    'member_id': str(c.id),
                    'member_name': _member_name(c),
                    'email': c.email,
                    'phone_number': c.profile.phone_number,
                    'date_of_birth': dob.isoformat(),
                    'upcoming_birthday': next_bday.isoformat(),
                    'days_until_birthday': days_until,
                    'turning_age': next_bday.year - dob.year,
                })

        upcoming.sort(key=lambda r: r['days_until_birthday'])
        return {'within_days': days, 'total_upcoming_birthdays': len(upcoming), 'members': upcoming}
