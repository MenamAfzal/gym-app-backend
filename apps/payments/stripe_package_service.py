import logging
import stripe
from django.conf import settings
from apps.scheduling.models import PackageType
from apps.core.tenants.context import bypass_tenant_isolation

logger = logging.getLogger(__name__)
stripe.api_key = settings.STRIPE_SECRET_KEY

ZERO_DECIMAL_CURRENCIES = {
    'bif', 'clp', 'djf', 'gnf', 'jpy', 'kmf', 'krw', 'mga',
    'pyg', 'rwf', 'ugx', 'vnd', 'vuv', 'xaf', 'xof', 'xpf',
}

class StripePackageService:
    @staticmethod
    def extract_subscription_id_from_invoice(invoice: dict) -> str:
        """
        Extracts the Stripe subscription ID from an Invoice payload across all Stripe API versions:
        - Legacy / 2024: invoice['subscription']
        - 2025+ (basil): invoice['parent']['subscription_details']['subscription']
        - Fallback: invoice['lines']['data'][0]['subscription'] or
                    invoice['lines']['data'][0]['parent']['subscription_item_details']['subscription']
        """
        if not isinstance(invoice, dict):
            invoice = invoice.to_dict() if hasattr(invoice, 'to_dict') else dict(invoice)

        sub_id = invoice.get('subscription')
        if sub_id:
            return sub_id.get('id') if isinstance(sub_id, dict) else str(sub_id)

        parent = invoice.get('parent')
        if isinstance(parent, dict):
            sub_details = parent.get('subscription_details')
            if isinstance(sub_details, dict):
                sub_id = sub_details.get('subscription')
                if sub_id:
                    return sub_id.get('id') if isinstance(sub_id, dict) else str(sub_id)

        lines = invoice.get('lines', {})
        lines_data = lines.get('data', []) if isinstance(lines, dict) else []
        for line in lines_data:
            if not isinstance(line, dict):
                continue
            line_sub = line.get('subscription')
            if line_sub:
                return line_sub.get('id') if isinstance(line_sub, dict) else str(line_sub)
            line_parent = line.get('parent')
            if isinstance(line_parent, dict):
                item_details = line_parent.get('subscription_item_details')
                if isinstance(item_details, dict):
                    line_sub = item_details.get('subscription')
                    if line_sub:
                        return line_sub.get('id') if isinstance(line_sub, dict) else str(line_sub)

        return None

    @staticmethod
    def extract_current_period_end_from_subscription(subscription: dict) -> int:
        """
        Extracts current_period_end unix timestamp from a Stripe Subscription object
        across legacy and 2025+ Stripe API versions (where it lives on items.data[*].current_period_end).
        """
        if not isinstance(subscription, dict):
            subscription = subscription.to_dict() if hasattr(subscription, 'to_dict') else dict(subscription)

        ts = subscription.get('current_period_end')
        if ts:
            return int(ts)

        items = subscription.get('items')
        items_data = items.get('data', []) if isinstance(items, dict) else []
        item_ends = [
            int(item.get('current_period_end'))
            for item in items_data
            if isinstance(item, dict) and item.get('current_period_end')
        ]
        if item_ends:
            return max(item_ends)

        return None

    @staticmethod
    def sync_package_to_stripe(package_type: PackageType, currency: str = None, archive_existing: bool = False) -> str:
        stripe.api_key = settings.STRIPE_SECRET_KEY
        tenant = package_type.tenant
        if not tenant:
            logger.warning(f"PackageType {package_type.id} is missing a tenant.")
            return package_type.stripe_price_id

        old_product_id = package_type.stripe_product_id
        old_price_id = package_type.stripe_price_id

        if hasattr(package_type, 'get_stripe_recurring_config'):
            stripe_interval, stripe_interval_count = package_type.get_stripe_recurring_config()
            billing_label = getattr(package_type, 'billing_period_display', None) or f"{stripe_interval_count} {stripe_interval}(s)"
        else:
            interval_map = {
                'weekly': 'week',
                'monthly': 'month',
                'yearly': 'year'
            }
            cycle_str = str(package_type.billing_cycle or 'monthly').strip().lower()
            stripe_interval = interval_map.get(cycle_str, 'month')
            stripe_interval_count = 1
            billing_label = cycle_str.title()

        custom_desc = (getattr(package_type, 'description', '') or '').strip()
        desc = custom_desc if custom_desc else f"{package_type.credit_count} credits | Valid for {package_type.validity_days} days | Billing: {billing_label}"

        target_curr = (currency or (tenant.currency if tenant and hasattr(tenant, 'currency') and tenant.currency else None) or 'usd').strip().lower()
        price_val = package_type.price if package_type.price is not None else 0
        if target_curr in ZERO_DECIMAL_CURRENCIES:
            amount_cents = int(round(price_val))
        else:
            amount_cents = int(round(price_val * 100))

        if archive_existing:
            if old_price_id:
                try:
                    stripe.Price.modify(old_price_id, active=False)
                except Exception:
                    pass
            if old_product_id:
                try:
                    stripe.Product.modify(old_product_id, active=False)
                except Exception:
                    pass
            old_product_id = None
            old_price_id = None

        try:
            product_id = old_product_id
            if product_id:
                try:
                    existing_product = stripe.Product.retrieve(product_id)
                    if not getattr(existing_product, 'active', True):
                        product_id = None
                    else:
                        stripe.Product.modify(
                            product_id,
                            name=package_type.name,
                            description=desc,
                            active=package_type.is_active,
                            metadata={
                                "tenant_id": str(tenant.id),
                                "package_type_id": str(package_type.id)
                            }
                        )
                except Exception:
                    product_id = None

            if not product_id:
                product = stripe.Product.create(
                    name=package_type.name,
                    description=desc,
                    active=package_type.is_active,
                    metadata={
                        "tenant_id": str(tenant.id),
                        "package_type_id": str(package_type.id)
                    }
                )
                product_id = product.id
                package_type.stripe_product_id = product_id

            should_create_price = False
            price_id = old_price_id
            if not price_id:
                should_create_price = True
            else:
                try:
                    existing_price = stripe.Price.retrieve(price_id)
                    existing_curr = (existing_price.currency or '').lower()
                    existing_rec = getattr(existing_price, 'recurring', None)
                    existing_interval = existing_rec.get('interval') if existing_rec else None
                    existing_interval_count = int(existing_rec.get('interval_count') or 1) if existing_rec else 1
                    if (
                        existing_price.unit_amount != amount_cents
                        or not existing_price.active
                        or existing_interval != stripe_interval
                        or existing_interval_count != stripe_interval_count
                        or existing_curr != target_curr
                    ):
                        try:
                            stripe.Price.modify(price_id, active=False)
                        except Exception:
                            pass
                        should_create_price = True
                except Exception as e:
                    logger.error(f"Error retrieving Stripe Price {price_id}: {str(e)}")
                    should_create_price = True

            if should_create_price:
                price_payload = {
                    "product": product_id,
                    "unit_amount": amount_cents,
                    "currency": target_curr,
                    "metadata": {
                        "tenant_id": str(tenant.id),
                        "package_type_id": str(package_type.id)
                    }
                }
                if stripe_interval:
                    price_payload["recurring"] = {
                        "interval": stripe_interval,
                        "interval_count": stripe_interval_count,
                    }

                try:
                    new_price = stripe.Price.create(**price_payload)
                except stripe.error.StripeError as e:
                    logger.error(f"Failed to create price on product {product_id}: {str(e)}. Creating fresh product.")
                    if product_id:
                        try:
                            stripe.Product.modify(product_id, active=False)
                        except Exception:
                            pass
                    fresh_product = stripe.Product.create(
                        name=package_type.name,
                        description=desc,
                        active=package_type.is_active,
                        metadata={
                            "tenant_id": str(tenant.id),
                            "package_type_id": str(package_type.id)
                        }
                    )
                    product_id = fresh_product.id
                    price_payload["product"] = product_id
                    new_price = stripe.Price.create(**price_payload)

                if new_price:
                    price_id = new_price.id
                    package_type.stripe_product_id = product_id
                    package_type.stripe_price_id = price_id

            package_type.save(update_fields=['stripe_product_id', 'stripe_price_id'])
            return package_type.stripe_price_id

        except stripe.error.StripeError as e:
            logger.error(f"Stripe error syncing PackageType {package_type.id}: {str(e)}")
            if currency:
                raise
            return package_type.stripe_price_id
        except Exception as e:
            logger.error(f"Unexpected error syncing PackageType {package_type.id}: {str(e)}")
            if currency:
                raise
            return package_type.stripe_price_id

    @staticmethod
    def archive_package_on_stripe(package_type: PackageType) -> None:
        stripe.api_key = settings.STRIPE_SECRET_KEY
        product_id = package_type.stripe_product_id
        price_id = package_type.stripe_price_id

        try:
            if price_id:
                stripe.Price.modify(price_id, active=False)
                logger.info(f"Deactivated Price {price_id} on Stripe")
            if product_id:
                stripe.Product.modify(product_id, active=False)
                logger.info(f"Deactivated Product {product_id} on Stripe")
        except stripe.error.StripeError as e:
            logger.error(f"Stripe error archiving PackageType {package_type.id}: {str(e)}")
            pass
        except Exception as e:
            logger.error(f"Unexpected error archiving PackageType {package_type.id}: {str(e)}")
            pass

    @staticmethod
    def sync_all_tenant_packages_to_stripe(tenant, currency: str = None):
        if not tenant:
            return
        packages = PackageType.all_objects.filter(tenant=tenant, is_active=True)
        target_curr = currency or getattr(tenant, 'currency', None)
        for package in packages:
            StripePackageService.sync_package_to_stripe(package, currency=target_curr, archive_existing=True)

    @staticmethod
    def handle_checkout_session_completed(session) -> None:
        """
        Handles successful package purchase checkout session.
        Creates the local Package and Payment records.
        """
        if not isinstance(session, dict):
            session = session.to_dict()

        metadata = session.get('metadata', {})
        package_type_id = metadata.get('package_type_id')
        client_id = metadata.get('client_id')
        tenant_id = metadata.get('tenant_id')

        if not package_type_id or not client_id:
            logger.warning("Checkout session missing package_type_id or client_id in metadata.")
            return

        from apps.scheduling.models import PackageType, Package, Payment
        from apps.users.models import User

        with bypass_tenant_isolation():
            try:
                package_type = PackageType.objects.get(id=package_type_id)
                client = User.objects.get(id=client_id)
            except (PackageType.DoesNotExist, User.DoesNotExist) as e:
                logger.error(f"PackageType or Client not found: {str(e)}")
                return

            subscription_id = session.get('subscription')
            if not subscription_id:
                logger.warning(f"Checkout session {session.get('id')} has no subscription ID.")
                return

            # Check if we already created it (idempotency)
            if Package.objects.filter(stripe_subscription_id=subscription_id).exists():
                logger.info(f"Package for subscription {subscription_id} already exists.")
                return

            from django.utils import timezone
            from datetime import timedelta

            # Create Package
            package = Package.objects.create(
                tenant_id=tenant_id,
                client=client,
                package_type=package_type,
                credits_remaining=package_type.credit_count,
                expires_at=timezone.now() + timedelta(days=package_type.validity_days),
                stripe_subscription_id=subscription_id,
                status='active'
            )

            # Create Payment record
            amount_total = session.get('amount_total', 0)
            currency_code = (session.get('currency') or getattr(package_type.tenant, 'currency', 'usd') or 'usd').lower()
            from decimal import Decimal
            if amount_total:
                if currency_code in ZERO_DECIMAL_CURRENCIES:
                    payment_amount = Decimal(str(round(float(amount_total), 2)))
                else:
                    payment_amount = Decimal(str(round(float(amount_total) / 100.0, 2)))
            else:
                payment_amount = Decimal(str(package_type.price or '0.00'))

            payment = Payment.objects.create(
                tenant_id=tenant_id,
                client=client,
                amount=payment_amount,
                type='package_purchase',
                package=package,
                package_type=package_type,
                status='completed',
                provider_ref=session.get('id'),
                idempotency_key=session.get('id')
            )
            logger.info(f"Created Package {package.id} and Payment for checkout session {session.get('id')}")

            try:
                from apps.payments.models import PlatformLedger
                from apps.payments.services import LedgerService
                tx_id = session.get('id') or f"pkg_init_{package.id}"
                if package.tenant and payment_amount > Decimal('0.00') and not PlatformLedger.all_objects.filter(transaction_id=tx_id).exists():
                    LedgerService.record_transaction(
                        tenant=package.tenant,
                        amount_gross=payment_amount,
                        transaction_id=tx_id,
                        description=f"Package Purchase: {package_type.name} ({client.email})",
                    )
            except Exception as ledger_exc:
                logger.warning("Failed recording PlatformLedger for checkout session %s: %s", session.get('id'), ledger_exc)

            try:
                from apps.retention.tasks import (
                    recalculate_single_client_metrics,
                    attribute_conversion_task,
                    trigger_day_zero_onboarding_email_task,
                )
                recalculate_single_client_metrics.delay(str(tenant_id), str(client_id))
                attribute_conversion_task.delay(str(tenant_id), str(client_id), 'package_purchase', str(payment.id))
                trigger_day_zero_onboarding_email_task.delay(str(tenant_id), str(client_id))
            except Exception:
                pass

            try:
                from apps.crm.services import CRMIntegrationService
                if subscription_id:
                    CRMIntegrationService.dispatch_subscription_created_event(package, payment)
                CRMIntegrationService.dispatch_payment_succeeded_event(payment)
            except Exception as crm_exc:
                logger.warning("CRM checkout session event dispatch failed for package %s: %s", package.id, crm_exc)

            try:
                from apps.ghl.services import GHLIntegrationService
                GHLIntegrationService.dispatch_purchase_event(package=package, payment=payment)
            except Exception as ghl_exc:
                logger.warning("GHL checkout session event dispatch failed for package %s: %s", package.id, ghl_exc)

            try:
                from apps.rewards.referral_discount_service import ReferralDiscountService
                ReferralDiscountService.recalculate_for_referee(package.client)
            except Exception as ref_exc:
                logger.warning("Referral discount recalculation failed for package %s: %s", package.id, ref_exc)

    @staticmethod
    def handle_invoice_payment_succeeded(invoice) -> None:
        """
        Handles successful invoice payment for packages (especially recurring monthly renewals).
        Refills client credits, advances expiration date, and records the renewal payment.
        """
        if not isinstance(invoice, dict):
            invoice = invoice.to_dict() if hasattr(invoice, 'to_dict') else dict(invoice)

        subscription_id = StripePackageService.extract_subscription_id_from_invoice(invoice)
        if not subscription_id:
            return

        invoice_id = invoice.get('id')
        billing_reason = invoice.get('billing_reason') 

        from apps.scheduling.models import Package, Payment
        from django.utils import timezone
        from datetime import timedelta, datetime, timezone as dt_timezone
        from decimal import Decimal

        with bypass_tenant_isolation():
            try:
                package = Package.objects.select_related('package_type', 'client', 'tenant').get(
                    stripe_subscription_id=subscription_id
                )
            except Package.DoesNotExist:
                return

            pkg_type = package.package_type
            if not pkg_type:
                logger.warning(f"Package {package.id} has no package_type associated.")
                return
 
            if invoice_id and Payment.objects.filter(idempotency_key=invoice_id).exists():
                logger.info(f"Invoice {invoice_id} for package {package.id} already processed.")
                return
 
            if billing_reason == 'subscription_create':
                if package.status != 'active':
                    package.status = 'active'
                    package.save(update_fields=['status'])
                return
 
            now = timezone.now()
 
            lines = invoice.get('lines', {}).get('data', [])
            period_end_timestamp = None
            if lines and isinstance(lines, list) and len(lines) > 0 and isinstance(lines[0], dict):
                period_end_timestamp = lines[0].get('period', {}).get('end')

            if period_end_timestamp:
                calculated_end = datetime.fromtimestamp(period_end_timestamp, tz=dt_timezone.utc)
                if calculated_end > now:
                    new_expires_at = calculated_end
                else:
                    new_expires_at = now + timedelta(days=pkg_type.validity_days)
            else:
                base_date = package.expires_at if package.expires_at and package.expires_at > now else now
                new_expires_at = base_date + timedelta(days=pkg_type.validity_days)
 
            package.credits_remaining = pkg_type.credit_count
            package.total_credits_allocated = pkg_type.credit_count
            package.expires_at = new_expires_at
            package.status = 'active'
            package.save(update_fields=['credits_remaining', 'total_credits_allocated', 'expires_at', 'status'])
            logger.info(f"Renewed Package {package.id} for client {package.client_id}: +{pkg_type.credit_count} credits, expires_at={new_expires_at}")
 
            amount_paid = invoice.get('amount_paid', 0)
            currency_code = (invoice.get('currency') or getattr(package.tenant, 'currency', 'usd') or 'usd').lower()
            if amount_paid:
                if currency_code in ZERO_DECIMAL_CURRENCIES:
                    payment_amount = Decimal(str(round(float(amount_paid), 2)))
                else:
                    payment_amount = Decimal(str(round(float(amount_paid) / 100.0, 2)))
            else:
                payment_amount = Decimal(str(pkg_type.price or 0.0))
            idempotency_key = invoice_id or f"pkg_renew_{package.id}_{int(now.timestamp())}"

            payment = Payment.objects.create(
                tenant=package.tenant,
                client=package.client,
                amount=payment_amount,
                type='package_purchase',
                package=package,
                package_type=pkg_type,
                status='completed',
                provider_ref=invoice_id or subscription_id,
                idempotency_key=idempotency_key
            )
            logger.info(f"Created renewal Payment {payment.id} for package {package.id}")

            try:
                from apps.payments.models import PlatformLedger
                from apps.payments.services import LedgerService
                if package.tenant and payment_amount > Decimal('0.00') and not PlatformLedger.all_objects.filter(transaction_id=idempotency_key).exists():
                    LedgerService.record_transaction(
                        tenant=package.tenant,
                        amount_gross=payment_amount,
                        transaction_id=idempotency_key,
                        description=f"Package Renewal: {pkg_type.name} ({package.client.email})",
                    )
            except Exception as ledger_exc:
                logger.warning("Failed recording PlatformLedger for renewal invoice %s: %s", idempotency_key, ledger_exc)

            try:
                from apps.retention.tasks import recalculate_single_client_metrics, attribute_conversion_task
                recalculate_single_client_metrics.delay(str(package.tenant_id), str(package.client_id))
                attribute_conversion_task.delay(str(package.tenant_id), str(package.client_id), 'package_purchase', str(payment.id))
            except Exception:
                pass

            try:
                from apps.crm.services import CRMIntegrationService
                CRMIntegrationService.dispatch_subscription_renewed_event(package, payment)
                CRMIntegrationService.dispatch_payment_succeeded_event(payment)
            except Exception as crm_exc:
                logger.warning("CRM subscription renewal dispatch failed for package %s: %s", package.id, crm_exc)

    @staticmethod
    def handle_subscription_updated(subscription) -> None:
        """
        Handles package subscription renewals or status updates.
        """
        if not isinstance(subscription, dict):
            subscription = subscription.to_dict() if hasattr(subscription, 'to_dict') else dict(subscription)

        subscription_id = subscription.get('id')
        status = subscription.get('status')
        cancel_at_period_end = subscription.get('cancel_at_period_end', False)
        current_period_end = StripePackageService.extract_current_period_end_from_subscription(subscription)

        from apps.scheduling.models import Package, Payment
        from django.utils import timezone
        from datetime import datetime, timedelta, timezone as dt_timezone

        with bypass_tenant_isolation():
            try:
                package = Package.objects.select_related('package_type', 'client', 'tenant').get(stripe_subscription_id=subscription_id)
                new_status = 'active' if status == 'active' else 'past_due' if status in ['past_due', 'unpaid'] else 'canceled'
                update_fields = ['status', 'cancel_at_period_end']
                package.status = new_status
                package.cancel_at_period_end = cancel_at_period_end

                # Secondary renewal safeguard: if current_period_end advanced past current expires_at
                if current_period_end and status == 'active':
                    new_expires_at = datetime.fromtimestamp(current_period_end, tz=dt_timezone.utc)
                    if not package.expires_at or new_expires_at > package.expires_at:
                        package.expires_at = new_expires_at
                        update_fields.append('expires_at')
                        if package.package_type:
                            package.credits_remaining = package.package_type.credit_count
                            package.total_credits_allocated = package.package_type.credit_count
                            update_fields.extend(['credits_remaining', 'total_credits_allocated'])
                            logger.info(f"Safeguard renewal: Extended Package {package.id} to {new_expires_at} with {package.package_type.credit_count} credits")

                package.save(update_fields=update_fields)
                logger.info(f"Updated Package {package.id} status to {package.status}")

                try:
                    from apps.crm.services import CRMIntegrationService
                    CRMIntegrationService.dispatch_subscription_updated_event(package, new_status=new_status)
                except Exception as crm_exc:
                    logger.warning("CRM subscription update dispatch failed for package %s: %s", package.id, crm_exc)
            except Package.DoesNotExist:
                pass

    @staticmethod
    def handle_subscription_deleted(subscription) -> None:
        """
        Handles package subscription cancellations.
        """
        if not isinstance(subscription, dict):
            subscription = subscription.to_dict()

        subscription_id = subscription.get('id')
        
        from apps.scheduling.models import Package
        with bypass_tenant_isolation():
            try:
                package = Package.objects.select_related('package_type', 'client', 'tenant').get(stripe_subscription_id=subscription_id)
                package.status = 'canceled'
                package.cancelled_at = timezone.now()
                package.save(update_fields=['status', 'cancelled_at'])
                logger.info(f"Canceled Package {package.id}")
                try:
                    from apps.rewards.referral_discount_service import ReferralDiscountService
                    ReferralDiscountService.recalculate_for_referee(package.client)
                except Exception as ref_exc:
                    logger.warning("Referral discount recalculation failed on cancel for package %s: %s", package.id, ref_exc)
                try:
                    from apps.crm.services import CRMIntegrationService
                    CRMIntegrationService.dispatch_subscription_cancelled_event(package)
                except Exception as crm_exc:
                    logger.warning("CRM subscription cancellation dispatch failed for package %s: %s", package.id, crm_exc)
            except Package.DoesNotExist:
                pass

    @staticmethod
    def handle_invoice_payment_failed(invoice) -> None:
        """
        Handles failed invoice payments for packages/subscriptions.
        Updates package status to past_due and dispatches payment.failed to CRM.
        """
        if not isinstance(invoice, dict):
            invoice = invoice.to_dict() if hasattr(invoice, 'to_dict') else dict(invoice)

        subscription_id = StripePackageService.extract_subscription_id_from_invoice(invoice)
        amount_due = invoice.get('amount_due') or invoice.get('total') or 0
        currency = (invoice.get('currency') or 'USD').upper()
        reason = invoice.get('billing_reason') or 'Invoice payment failed'

        from apps.scheduling.models import Package
        with bypass_tenant_isolation():
            try:
                package = None
                if subscription_id:
                    package = Package.objects.select_related('package_type', 'client', 'tenant').filter(
                        stripe_subscription_id=subscription_id
                    ).first()

                if package and package.tenant and package.client:
                    package.status = 'past_due'
                    package.save(update_fields=['status'])
                    logger.info(f"Updated Package {package.id} status to past_due on invoice failure")

                    try:
                        from apps.crm.services import CRMIntegrationService
                        CRMIntegrationService.dispatch_payment_failed_event(
                            tenant=package.tenant,
                            user=package.client,
                            amount=float(amount_due) / 100.0 if amount_due else 0.0,
                            currency=currency,
                            reason=reason,
                            package_type=package.package_type,
                        )
                    except Exception as crm_exc:
                        logger.warning("CRM payment.failed dispatch error: %s", crm_exc)
            except Exception as exc:
                logger.exception("Error in handle_invoice_payment_failed: %s", exc)

    @staticmethod
    def handle_charge_refunded(charge) -> None:
        """
        Handles charge refunds. Dispatches refund.issued to CRM.
        """
        if not isinstance(charge, dict):
            charge = charge.to_dict() if hasattr(charge, 'to_dict') else dict(charge)

        charge_id = charge.get('id')
        amount = float(charge.get('amount') or 0) / 100.0
        amount_refunded = float(charge.get('amount_refunded') or charge.get('amount') or 0) / 100.0
        currency = (charge.get('currency') or 'USD').upper()
        reason = charge.get('reason') or 'Customer refund'

        from apps.scheduling.models import Payment
        with bypass_tenant_isolation():
            try:
                payment = Payment.objects.select_related('client', 'tenant', 'package', 'package__package_type').filter(
                    provider_ref=charge_id
                ).first()

                if not payment:
                    payment = Payment.objects.select_related('client', 'tenant', 'package', 'package__package_type').filter(
                        idempotency_key=charge_id
                    ).first()

                if payment and payment.tenant and payment.client:
                    try:
                        from apps.crm.services import CRMIntegrationService
                        CRMIntegrationService.dispatch_refund_issued_event(
                            tenant=payment.tenant,
                            user=payment.client,
                            amount=amount,
                            refund_amount=amount_refunded,
                            currency=currency,
                            reason=reason,
                            package=payment.package,
                        )
                    except Exception as crm_exc:
                        logger.warning("CRM refund.issued dispatch error: %s", crm_exc)
            except Exception as exc:
                logger.exception("Error in handle_charge_refunded: %s", exc)
