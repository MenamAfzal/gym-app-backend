import decimal
import logging
from datetime import timedelta

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.payments.models import (
    BillingPayment,
    BillingRefundRequest,
    PlatformSettings,
    TenantBillingSubscription,
)
from apps.payments.payout_service import (
    _get_gym_owners,
    _get_platform_admins,
    _notify_users,
)

logger = logging.getLogger(__name__)
stripe.api_key = getattr(settings, 'STRIPE_SECRET_KEY', '')


def get_refund_window_days():
    return PlatformSettings.get_settings().billing_refund_window_days


def is_payment_within_refund_window(billing_payment, now=None):
    now = now or timezone.now()
    window_days = get_refund_window_days()
    if not billing_payment.paid_at:
        return False
    return (now - billing_payment.paid_at) <= timedelta(days=window_days)


def _to_plain_dict(obj):
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, 'to_dict_recursive'):
        try:
            return obj.to_dict_recursive()
        except Exception:
            pass
    if hasattr(obj, 'to_dict'):
        try:
            return obj.to_dict()
        except Exception:
            pass
    return {
        k: getattr(obj, k, None)
        for k in ('id', 'payment_intent', 'charge', 'invoice', 'payments', 'payment', 'data', 'status')
        if hasattr(obj, k)
    }


def _extract_id(value):
    if not value:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get('id')
    return getattr(value, 'id', None)


def _extract_target_from_invoice_obj(invoice):
    inv_dict = _to_plain_dict(invoice)

    # 1. Legacy Stripe API (< 2025-03-31.basil): top-level payment_intent / charge
    pi = _extract_id(inv_dict.get('payment_intent'))
    if pi:
        return {'payment_intent': pi}
    ch = _extract_id(inv_dict.get('charge'))
    if ch:
        return {'charge': ch}

    # 2. Stripe API >= 2025-03-31.basil: invoice.payments.data[*].payment.{payment_intent, charge}
    payments_obj = inv_dict.get('payments')
    payments_list = []
    if isinstance(payments_obj, dict):
        payments_list = payments_obj.get('data') or []
    elif isinstance(payments_obj, list):
        payments_list = payments_obj
    elif payments_obj is not None and hasattr(payments_obj, 'data'):
        payments_list = getattr(payments_obj, 'data', []) or []

    # Prefer paid InvoicePayment entries first
    ordered = sorted(
        [_to_plain_dict(item) for item in payments_list],
        key=lambda item: 0 if item.get('status') == 'paid' else 1,
    )
    for item in ordered:
        payment_info = _to_plain_dict(item.get('payment'))
        pi = _extract_id(payment_info.get('payment_intent'))
        if pi:
            return {'payment_intent': pi}
        ch = _extract_id(payment_info.get('charge'))
        if ch:
            return {'charge': ch}

    return None


def _resolve_target_from_invoice_id(invoice_id, billing_payment):
    invoice = None
    try:
        invoice = stripe.Invoice.retrieve(invoice_id, expand=['payments'])
    except Exception as first_exc:
        try:
            invoice = stripe.Invoice.retrieve(invoice_id)
        except Exception as exc:
            raise ValidationError({'detail': f'Could not retrieve Stripe invoice for refund: {exc or first_exc}'})

    target = _extract_target_from_invoice_obj(invoice)

    # Fallback: query InvoicePayment.list directly for Stripe 2025+ accounts
    if not target and hasattr(stripe, 'InvoicePayment'):
        try:
            inv_payments = stripe.InvoicePayment.list(invoice=invoice_id, limit=10)
            target = _extract_target_from_invoice_obj({'payments': _to_plain_dict(inv_payments)})
        except Exception as exc:
            logger.warning('stripe.InvoicePayment.list failed for %s: %s', invoice_id, exc)

    if target:
        if 'payment_intent' in target:
            billing_payment.stripe_payment_intent_id = target['payment_intent']
            billing_payment.save(update_fields=['stripe_payment_intent_id', 'updated_at'])
        elif 'charge' in target:
            billing_payment.stripe_charge_id = target['charge']
            billing_payment.save(update_fields=['stripe_charge_id', 'updated_at'])
        return target
    return None


def _resolve_stripe_refund_target(billing_payment):
    if not stripe.api_key:
        stripe.api_key = getattr(settings, 'STRIPE_SECRET_KEY', '')
    if billing_payment.stripe_payment_intent_id:
        return {'payment_intent': billing_payment.stripe_payment_intent_id}
    if billing_payment.stripe_charge_id:
        return {'charge': billing_payment.stripe_charge_id}
    if billing_payment.stripe_invoice_id:
        target = _resolve_target_from_invoice_id(billing_payment.stripe_invoice_id, billing_payment)
        if target:
            return target
    if billing_payment.stripe_checkout_session_id:
        try:
            session = stripe.checkout.Session.retrieve(billing_payment.stripe_checkout_session_id)
        except Exception as exc:
            raise ValidationError({'detail': f'Could not retrieve Stripe checkout session for refund: {exc}'})
        sess_dict = _to_plain_dict(session)
        pi = _extract_id(sess_dict.get('payment_intent'))
        inv = _extract_id(sess_dict.get('invoice'))
        if pi:
            billing_payment.stripe_payment_intent_id = pi
            billing_payment.save(update_fields=['stripe_payment_intent_id', 'updated_at'])
            return {'payment_intent': pi}
        if inv:
            billing_payment.stripe_invoice_id = inv
            billing_payment.save(update_fields=['stripe_invoice_id', 'updated_at'])
            target = _resolve_target_from_invoice_id(inv, billing_payment)
            if target:
                return target
    raise ValidationError({'detail': 'No Stripe payment intent or charge is linked to this billing payment.'})


def _parse_amount(raw_amount, max_amount):
    if raw_amount is None or raw_amount == '':
        return max_amount
    try:
        amt = decimal.Decimal(str(raw_amount)).quantize(decimal.Decimal('0.01'))
    except Exception:
        raise ValidationError({'refund_amount': 'Invalid monetary amount.'})
    if amt <= decimal.Decimal('0.00'):
        raise ValidationError({'refund_amount': 'Refund amount must be greater than zero.'})
    if amt > max_amount:
        raise ValidationError({'refund_amount': f'Refund amount cannot exceed remaining refundable amount ({max_amount}).'})
    return amt


def submit_billing_refund_request(tenant, billing_payment_id, *, requested_by, reason, requested_amount=None):
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValidationError({'reason': 'Please provide a reason for requesting a refund.'})

    with transaction.atomic():
        payment = (
            BillingPayment.all_objects.select_for_update()
            .filter(id=billing_payment_id, tenant=tenant)
            .first()
        )
        if not payment:
            raise NotFound('Billing payment not found.')
        if payment.status == BillingPayment.StatusChoices.FAILED:
            raise ValidationError({'detail': 'Cannot request a refund for a failed payment.'})
        if payment.refundable_amount <= decimal.Decimal('0.00'):
            raise ValidationError({'detail': 'This payment has already been fully refunded.'})

        window_days = get_refund_window_days()
        if not is_payment_within_refund_window(payment):
            raise ValidationError({
                'detail': f'Refund requests must be submitted within {window_days} days of the payment date.'
            })

        has_open_request = BillingRefundRequest.all_objects.filter(
            billing_payment=payment,
            status__in=[
                BillingRefundRequest.StatusChoices.PENDING,
                BillingRefundRequest.StatusChoices.PROCESSING,
            ],
        ).exists()
        if has_open_request:
            raise ValidationError({'detail': 'A refund request is already pending review for this payment.'})

        parsed_requested = _parse_amount(requested_amount, payment.refundable_amount)

        refund_req = BillingRefundRequest.all_objects.create(
            tenant=tenant,
            billing_payment=payment,
            requested_by=requested_by,
            requested_amount=parsed_requested,
            currency=payment.currency,
            reason=clean_reason,
            status=BillingRefundRequest.StatusChoices.PENDING,
        )

    _notify_users(
        tenant,
        _get_platform_admins(),
        event_type='billing_refund_requested',
        title=f'Billing Refund Request from {tenant.name}',
        body=f'{tenant.name} requested a refund of {parsed_requested} {payment.currency.upper()} for {payment.plan_name}. Reason: {clean_reason}',
        entity_id=refund_req.id,
        data={
            'refund_request_id': str(refund_req.id),
            'billing_payment_id': str(payment.id),
            'tenant_id': str(tenant.id),
            'tenant_name': tenant.name,
            'plan_name': payment.plan_name,
            'requested_amount': str(parsed_requested),
            'currency': payment.currency,
            'reason': clean_reason,
        },
    )
    return refund_req


def _cancel_active_subscription_if_needed(billing_payment):
    sub = billing_payment.subscription
    if not sub or sub.status != TenantBillingSubscription.StatusChoices.ACTIVE:
        return False
    if sub.stripe_subscription_id:
        try:
            stripe.Subscription.delete(sub.stripe_subscription_id)
        except Exception as exc:
            logger.warning(
                'Stripe subscription cancellation failed for %s during billing refund: %s',
                sub.stripe_subscription_id,
                exc,
            )
    sub.status = TenantBillingSubscription.StatusChoices.CANCELED
    sub.cancel_at_period_end = False
    sub.save(update_fields=['status', 'cancel_at_period_end', 'updated_at'])
    return True


def approve_billing_refund(refund_request_id, *, admin_user, refund_amount=None, admin_notes=''):
    if not stripe.api_key:
        stripe.api_key = getattr(settings, 'STRIPE_SECRET_KEY', '')

    with transaction.atomic():
        refund_req = (
            BillingRefundRequest.all_objects.select_for_update(of=('self',))
            .select_related('tenant', 'billing_payment', 'billing_payment__subscription')
            .filter(id=refund_request_id)
            .first()
        )
        if not refund_req:
            raise NotFound('Billing refund request not found.')
        if refund_req.status not in (
            BillingRefundRequest.StatusChoices.PENDING,
            BillingRefundRequest.StatusChoices.FAILED,
        ):
            raise ValidationError({'detail': f'Cannot approve a refund request in "{refund_req.status}" status.'})

        payment = BillingPayment.all_objects.select_for_update().get(id=refund_req.billing_payment_id)
        if payment.refundable_amount <= decimal.Decimal('0.00'):
            raise ValidationError({'detail': 'This payment has no remaining refundable balance.'})

        default_amount = (
            min(refund_req.requested_amount, payment.refundable_amount)
            if refund_req.requested_amount
            else payment.refundable_amount
        )
        approved_amount = _parse_amount(
            refund_amount if refund_amount is not None else default_amount,
            payment.refundable_amount,
        )
        target_kwargs = _resolve_stripe_refund_target(payment)

        refund_req.status = BillingRefundRequest.StatusChoices.PROCESSING
        refund_req.approved_amount = approved_amount
        refund_req.reviewed_by = admin_user
        refund_req.reviewed_at = timezone.now()
        refund_req.admin_notes = (admin_notes or '').strip()
        refund_req.failure_reason = ''
        refund_req.save(
            update_fields=[
                'status',
                'approved_amount',
                'reviewed_by',
                'reviewed_at',
                'admin_notes',
                'failure_reason',
                'updated_at',
            ]
        )

    amount_cents = int((approved_amount * decimal.Decimal('100')).quantize(decimal.Decimal('1')))
    try:
        stripe_refund = stripe.Refund.create(
            **target_kwargs,
            amount=amount_cents,
            reason='requested_by_customer',
            metadata={
                'refund_request_id': str(refund_req.id),
                'billing_payment_id': str(payment.id),
                'tenant_id': str(refund_req.tenant_id),
            },
            idempotency_key=f'billing-refund-{refund_req.id}-{amount_cents}',
        )
    except Exception as exc:
        err_msg = str(exc)
        with transaction.atomic():
            refund_req.status = BillingRefundRequest.StatusChoices.FAILED
            refund_req.failure_reason = err_msg
            refund_req.save(update_fields=['status', 'failure_reason', 'updated_at'])

        _notify_users(
            refund_req.tenant,
            _get_gym_owners(refund_req.tenant),
            event_type='billing_refund_failed',
            title='Billing Refund Failed',
            body=f'Your approved refund of {approved_amount} {payment.currency.upper()} for {payment.plan_name} failed on Stripe: {err_msg}',
            entity_id=refund_req.id,
            data={
                'refund_request_id': str(refund_req.id),
                'billing_payment_id': str(payment.id),
                'failure_reason': err_msg,
            },
        )
        logger.exception('Stripe refund failed for BillingRefundRequest %s', refund_req.id)
        return refund_req

    now = timezone.now()
    subscription_canceled = False
    with transaction.atomic():
        payment = BillingPayment.all_objects.select_for_update(of=('self',)).select_related('subscription').get(id=payment.id)
        payment.refunded_amount = (
            decimal.Decimal(str(payment.refunded_amount)) + approved_amount
        ).quantize(decimal.Decimal('0.01'))
        if payment.refunded_amount >= payment.amount:
            payment.status = BillingPayment.StatusChoices.REFUNDED
        else:
            payment.status = BillingPayment.StatusChoices.PARTIALLY_REFUNDED
        payment.save(update_fields=['refunded_amount', 'status', 'updated_at'])

        refund_req.status = BillingRefundRequest.StatusChoices.REFUNDED
        refund_req.stripe_refund_id = stripe_refund.id
        refund_req.processed_at = now
        refund_req.save(update_fields=['status', 'stripe_refund_id', 'processed_at', 'updated_at'])

        subscription_canceled = _cancel_active_subscription_if_needed(payment)

    notes_suffix = f' Note: {refund_req.admin_notes}' if refund_req.admin_notes else ''
    _notify_users(
        refund_req.tenant,
        _get_gym_owners(refund_req.tenant),
        event_type='billing_refund_approved',
        title='Billing Refund Processed',
        body=(
            f'A refund of {approved_amount} {payment.currency.upper()} for your {payment.plan_name} payment '
            f'has been processed via Stripe (Refund ID: {stripe_refund.id}).{notes_suffix}'
        ),
        entity_id=refund_req.id,
        data={
            'refund_request_id': str(refund_req.id),
            'billing_payment_id': str(payment.id),
            'plan_name': payment.plan_name,
            'approved_amount': str(approved_amount),
            'currency': payment.currency,
            'stripe_refund_id': stripe_refund.id,
            'subscription_canceled': subscription_canceled,
            'admin_notes': refund_req.admin_notes,
        },
    )
    return refund_req


def reject_billing_refund(refund_request_id, *, admin_user, rejection_reason):
    clean_reason = (rejection_reason or '').strip()
    if not clean_reason:
        raise ValidationError({'rejection_reason': 'A rejection reason is required.'})

    with transaction.atomic():
        refund_req = (
            BillingRefundRequest.all_objects.select_for_update(of=('self',))
            .select_related('tenant', 'billing_payment')
            .filter(id=refund_request_id)
            .first()
        )
        if not refund_req:
            raise NotFound('Billing refund request not found.')
        if refund_req.status not in (
            BillingRefundRequest.StatusChoices.PENDING,
            BillingRefundRequest.StatusChoices.FAILED,
        ):
            raise ValidationError({'detail': f'Cannot reject a refund request in "{refund_req.status}" status.'})

        refund_req.status = BillingRefundRequest.StatusChoices.REJECTED
        refund_req.rejection_reason = clean_reason
        refund_req.reviewed_by = admin_user
        refund_req.reviewed_at = timezone.now()
        refund_req.save(update_fields=['status', 'rejection_reason', 'reviewed_by', 'reviewed_at', 'updated_at'])

    _notify_users(
        refund_req.tenant,
        _get_gym_owners(refund_req.tenant),
        event_type='billing_refund_rejected',
        title='Billing Refund Request Rejected',
        body=(
            f'Your refund request for {refund_req.billing_payment.plan_name} was rejected. '
            f'Reason: {clean_reason}'
        ),
        entity_id=refund_req.id,
        data={
            'refund_request_id': str(refund_req.id),
            'billing_payment_id': str(refund_req.billing_payment_id),
            'rejection_reason': clean_reason,
        },
    )
    return refund_req


def super_admin_direct_refund(billing_payment_id, *, admin_user, reason, refund_amount=None, admin_notes=''):
    clean_reason = (reason or '').strip()
    if not clean_reason:
        raise ValidationError({'reason': 'A refund reason is required.'})

    payment = BillingPayment.all_objects.select_related('tenant').filter(id=billing_payment_id).first()
    if not payment:
        raise NotFound('Billing payment not found.')
    if payment.refundable_amount <= decimal.Decimal('0.00'):
        raise ValidationError({'detail': 'This payment has already been fully refunded.'})

    target_amount = _parse_amount(refund_amount, payment.refundable_amount)
    refund_req = BillingRefundRequest.all_objects.create(
        tenant=payment.tenant,
        billing_payment=payment,
        requested_by=admin_user,
        requested_amount=target_amount,
        currency=payment.currency,
        reason=clean_reason,
        status=BillingRefundRequest.StatusChoices.PENDING,
    )
    return approve_billing_refund(
        refund_req.id,
        admin_user=admin_user,
        refund_amount=target_amount,
        admin_notes=admin_notes,
    )
