import decimal
import logging
import stripe
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.payments.models import PlatformLedger, TenantPayout
from apps.users.models import User, UserRole

logger = logging.getLogger(__name__)
stripe.api_key = getattr(settings, 'STRIPE_SECRET_KEY', '')

ELIGIBLE_LEDGER_TYPES = (
    PlatformLedger.TransactionType.CHARGE,
    PlatformLedger.TransactionType.REFUND,
)


def _notify_users(tenant, recipients, *, event_type, title, body, entity_id=None, data=None):
    from apps.notifications.events import NotificationEvent
    from apps.notifications.services import NotificationService

    if not recipients:
        return 0
    payload = dict(data or {})
    payload['title'] = title
    payload['body'] = body
    token = set_current_tenant(tenant)
    try:
        for user in recipients:
            NotificationService.handle_event(
                NotificationEvent(
                    tenant_id=tenant.id,
                    recipient_id=user.id,
                    entity_id=entity_id,
                    context_data=payload,
                    event_type=event_type,
                )
            )
    finally:
        reset_current_tenant(token)
    return len(recipients)


def _get_gym_owners(tenant):
    return list(User.objects.filter(tenant=tenant, role=UserRole.GYM_OWNER, is_active=True))


def _get_platform_admins():
    return list(User.objects.filter(role=UserRole.PLATFORM_ADMIN, is_active=True))


def get_connect_account_status(tenant):
    disconnected_payload = {
        'is_connected': False,
        'stripe_account_id': None,
        'payouts_enabled': False,
        'charges_enabled': False,
        'details_submitted': False,
        'requirements_currently_due': [],
    }
    if not tenant or not (tenant.stripe_account_id or '').strip():
        return disconnected_payload

    try:
        account = stripe.Account.retrieve(tenant.stripe_account_id)
    except Exception as exc:
        msg = str(exc).lower()
        code = str(getattr(exc, 'code', '') or '').lower()
        if code in ('account_invalid', 'resource_missing') or any(
            needle in msg
            for needle in (
                'not connected to your platform',
                'does not exist',
                'no such account',
                'does not have access to account',
                'account_invalid',
            )
        ):
            return disconnected_payload
        raise
    payouts_enabled = bool(getattr(account, 'payouts_enabled', False))
    charges_enabled = bool(getattr(account, 'charges_enabled', False))
    details_submitted = bool(getattr(account, 'details_submitted', False))
    requirements = getattr(account, 'requirements', None)
    currently_due = list(getattr(requirements, 'currently_due', []) or []) if requirements else []

    return {
        'is_connected': bool(tenant.stripe_account_id and payouts_enabled and details_submitted),
        'stripe_account_id': tenant.stripe_account_id,
        'payouts_enabled': payouts_enabled,
        'charges_enabled': charges_enabled,
        'details_submitted': details_submitted,
        'requirements_currently_due': currently_due,
    }


def create_express_dashboard_link(tenant):
    if not tenant or not tenant.stripe_account_id:
        raise ValidationError({'detail': 'Stripe Connect account is not set up for this gym.'})
    link = stripe.Account.create_login_link(tenant.stripe_account_id)
    return {'url': link.url}


def get_tenant_payout_balance(tenant):
    pending_unreserved = PlatformLedger.all_objects.filter(
        tenant=tenant,
        type__in=ELIGIBLE_LEDGER_TYPES,
        status=PlatformLedger.StatusChoices.PENDING,
        payout__isnull=True,
    )
    available_raw = pending_unreserved.aggregate(val=Sum('amount_net'))['val'] or decimal.Decimal('0.00')
    available_balance = max(decimal.Decimal('0.00'), available_raw).quantize(decimal.Decimal('0.01'))

    in_review = (
        TenantPayout.all_objects.filter(
            tenant=tenant,
            status__in=[TenantPayout.StatusChoices.PENDING, TenantPayout.StatusChoices.PROCESSING],
        ).aggregate(val=Sum('amount'))['val']
        or decimal.Decimal('0.00')
    ).quantize(decimal.Decimal('0.01'))

    total_paid = (
        TenantPayout.all_objects.filter(
            tenant=tenant,
            status=TenantPayout.StatusChoices.PAID,
        ).aggregate(val=Sum('amount'))['val']
        or decimal.Decimal('0.00')
    ).quantize(decimal.Decimal('0.01'))

    return {
        'currency': (tenant.currency or 'usd').lower(),
        'available_balance': str(available_balance),
        'in_review_balance': str(in_review),
        'total_paid_out': str(total_paid),
        'available_ledger_count': pending_unreserved.count(),
    }


def _assert_stripe_payouts_ready(tenant):
    if not tenant.stripe_account_id:
        raise ValidationError({'detail': 'Stripe Connect onboarding must be completed before requesting or receiving payouts.'})
    try:
        connect_status = get_connect_account_status(tenant)
    except Exception as exc:
        raise ValidationError({'detail': f'Unable to verify Stripe Connect account: {exc}'})
    if not connect_status['payouts_enabled']:
        raise ValidationError({
            'detail': 'Stripe Connect onboarding is incomplete. Please finish connecting your payout bank account in Stripe first.',
            'requirements_currently_due': connect_status['requirements_currently_due'],
        })


def request_payout(tenant, *, requested_by, notes=''):
    _assert_stripe_payouts_ready(tenant)

    with transaction.atomic():
        ledgers = list(
            PlatformLedger.all_objects.select_for_update().filter(
                tenant=tenant,
                type__in=ELIGIBLE_LEDGER_TYPES,
                status=PlatformLedger.StatusChoices.PENDING,
                payout__isnull=True,
            )
        )
        if not ledgers:
            raise ValidationError({'detail': 'No available earnings to request for payout.'})

        total_amount = sum((l.amount_net for l in ledgers), decimal.Decimal('0.00')).quantize(decimal.Decimal('0.01'))
        if total_amount <= decimal.Decimal('0.00'):
            raise ValidationError({'detail': 'Available payout balance must be greater than zero.'})

        currency = (tenant.currency or 'usd').lower()
        payout = TenantPayout.all_objects.create(
            tenant=tenant,
            amount=total_amount,
            currency=currency,
            status=TenantPayout.StatusChoices.PENDING,
            requested_by=requested_by,
            notes=(notes or '').strip(),
        )
        PlatformLedger.all_objects.filter(id__in=[l.id for l in ledgers]).update(payout=payout)

    _notify_users(
        tenant,
        _get_platform_admins(),
        event_type='payout_requested',
        title=f'Payout Request from {tenant.name}',
        body=f'{tenant.name} requested a payout of {payout.amount} {payout.currency.upper()} for review.',
        entity_id=payout.id,
        data={
            'payout_id': str(payout.id),
            'tenant_id': str(tenant.id),
            'tenant_name': tenant.name,
            'amount': str(payout.amount),
            'currency': payout.currency,
        },
    )
    return payout


def approve_payout(payout_id, *, admin_user):
    with transaction.atomic():
        payout = (
            TenantPayout.all_objects.select_for_update(of=('self',))
            .select_related('tenant', 'requested_by')
            .filter(id=payout_id)
            .first()
        )
        if not payout:
            raise NotFound('Payout request not found.')
        if payout.status not in (TenantPayout.StatusChoices.PENDING, TenantPayout.StatusChoices.FAILED):
            raise ValidationError({'detail': f'Cannot approve a payout in "{payout.status}" status.'})

        _assert_stripe_payouts_ready(payout.tenant)

        payout.status = TenantPayout.StatusChoices.PROCESSING
        payout.reviewed_by = admin_user
        payout.reviewed_at = timezone.now()
        payout.failure_reason = ''
        payout.save(update_fields=['status', 'reviewed_by', 'reviewed_at', 'failure_reason', 'updated_at'])

    amount_cents = int((payout.amount * decimal.Decimal('100')).quantize(decimal.Decimal('1')))
    try:
        transfer = stripe.Transfer.create(
            amount=amount_cents,
            currency=payout.currency.lower(),
            destination=payout.tenant.stripe_account_id,
            transfer_group=f'payout_{payout.id}',
            metadata={
                'payout_id': str(payout.id),
                'tenant_id': str(payout.tenant_id),
                'tenant_name': payout.tenant.name,
            },
            idempotency_key=f'tenant-payout-{payout.id}',
        )
    except Exception as exc:
        err_msg = str(exc)
        with transaction.atomic():
            payout.status = TenantPayout.StatusChoices.FAILED
            payout.failure_reason = err_msg
            payout.save(update_fields=['status', 'failure_reason', 'updated_at'])

        _notify_users(
            payout.tenant,
            _get_gym_owners(payout.tenant),
            event_type='payout_failed',
            title='Payout Transfer Failed',
            body=f'Your approved payout of {payout.amount} {payout.currency.upper()} failed during Stripe transfer: {err_msg}',
            entity_id=payout.id,
            data={
                'payout_id': str(payout.id),
                'amount': str(payout.amount),
                'currency': payout.currency,
                'failure_reason': err_msg,
            },
        )
        logger.exception('Stripe transfer failed for TenantPayout %s', payout.id)
        return payout

    now = timezone.now()
    with transaction.atomic():
        payout.status = TenantPayout.StatusChoices.PAID
        payout.stripe_payout_id = transfer.id
        payout.paid_at = now
        payout.save(update_fields=['status', 'stripe_payout_id', 'paid_at', 'updated_at'])
        PlatformLedger.all_objects.filter(payout=payout).update(status=PlatformLedger.StatusChoices.PAID)

    _notify_users(
        payout.tenant,
        _get_gym_owners(payout.tenant),
        event_type='payout_approved',
        title='Payout Approved & Transferred',
        body=f'Your payout request of {payout.amount} {payout.currency.upper()} has been approved and sent via Stripe (Transfer ID: {transfer.id}).',
        entity_id=payout.id,
        data={
            'payout_id': str(payout.id),
            'amount': str(payout.amount),
            'currency': payout.currency,
            'stripe_payout_id': transfer.id,
        },
    )
    return payout


def reject_payout(payout_id, *, admin_user, rejection_reason):
    clean_reason = (rejection_reason or '').strip()
    if not clean_reason:
        raise ValidationError({'rejection_reason': 'A rejection reason is required so the gym owner knows why the payout was rejected.'})

    with transaction.atomic():
        payout = (
            TenantPayout.all_objects.select_for_update(of=('self',))
            .select_related('tenant', 'requested_by')
            .filter(id=payout_id)
            .first()
        )
        if not payout:
            raise NotFound('Payout request not found.')
        if payout.status not in (TenantPayout.StatusChoices.PENDING, TenantPayout.StatusChoices.FAILED):
            raise ValidationError({'detail': f'Cannot reject a payout in "{payout.status}" status.'})

        payout.status = TenantPayout.StatusChoices.REJECTED
        payout.rejection_reason = clean_reason
        payout.reviewed_by = admin_user
        payout.reviewed_at = timezone.now()
        payout.save(update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at', 'updated_at'])

        PlatformLedger.all_objects.filter(payout=payout).update(
            payout=None,
            status=PlatformLedger.StatusChoices.PENDING,
        )

    _notify_users(
        payout.tenant,
        _get_gym_owners(payout.tenant),
        event_type='payout_rejected',
        title='Payout Request Rejected',
        body=f'Your payout request of {payout.amount} {payout.currency.upper()} was rejected. Reason: {clean_reason}',
        entity_id=payout.id,
        data={
            'payout_id': str(payout.id),
            'amount': str(payout.amount),
            'currency': payout.currency,
            'rejection_reason': clean_reason,
        },
    )
    return payout
