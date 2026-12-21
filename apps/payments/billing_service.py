import logging
from typing import Optional
import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from apps.core.tenants.models import Tenant
from .models import (
    BillingFeature,
    BillingPlan,
    TenantBillingSubscription,
)

logger = logging.getLogger(__name__)
stripe.api_key = settings.STRIPE_SECRET_KEY


class BillingValidationError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class FeatureBillingService:
    @classmethod
    def _validate_feature_selection(
        cls,
        plan: BillingPlan,
        feature_ids: list,
        all_features: list,
    ) -> "list[BillingFeature]":
        slug = plan.slug

        if slug == BillingPlan.PlanSlug.PREMIUM:
            return list(all_features)

        if slug == BillingPlan.PlanSlug.FREE:
            if feature_ids:
                raise BillingValidationError(
                    "The Free plan does not include any premium features."
                )
            return []

        if not feature_ids:
            raise BillingValidationError(
                f"You must select at least one feature for the {plan.name} plan."
            )

        active_feature_map = {str(f.id): f for f in all_features}
        resolved: "list[BillingFeature]" = []
        unknown_ids: "list[str]" = []

        for fid in feature_ids:
            fid_str = str(fid)
            if fid_str in active_feature_map:
                resolved.append(active_feature_map[fid_str])
            else:
                unknown_ids.append(fid_str)

        if unknown_ids:
            raise BillingValidationError(
                f"The following feature IDs are invalid or inactive: {', '.join(unknown_ids)}"
            )

        if slug == BillingPlan.PlanSlug.BASIC:
            if len(resolved) != 5:
                raise BillingValidationError(
                    f"The Basic plan requires exactly 5 features. You selected {len(resolved)}."
                )
            return resolved

        if slug == BillingPlan.PlanSlug.CUSTOM:
            return resolved

        raise BillingValidationError(f"Unknown plan slug: {slug}")

    @classmethod
    def create_checkout_session(
        cls,
        tenant: Tenant,
        plan_slug: str,
        feature_ids: list,
        customer_email: Optional[str] = None,
    ) -> dict:
        try:
            plan = BillingPlan.objects.get(slug=plan_slug)
        except BillingPlan.DoesNotExist:
            raise BillingValidationError(
                f"'{plan_slug}' is not a valid plan. Choose from: free, basic, premium, custom."
            )

        if plan.slug == BillingPlan.PlanSlug.FREE:
            raise BillingValidationError(
                "The Free plan is assigned automatically and requires no checkout."
            )

        active_features = list(BillingFeature.objects.filter(is_active=True))
        if not active_features:
            raise BillingValidationError(
                "No active premium features are currently available."
            )

        selected_features = cls._validate_feature_selection(
            plan, feature_ids, active_features
        )

        billing_cycles = {f.billing_cycle for f in selected_features}
        if len(billing_cycles) > 1:
            raise BillingValidationError(
                "You cannot purchase monthly and weekly features in the same transaction. "
                "Please checkout weekly and monthly features separately."
            )

        line_items = [
            {
                "price": feature.stripe_price_id,
                "quantity": 1,
            }
            for feature in selected_features
        ]

        selected_feature_ids = [str(f.id) for f in selected_features]
        metadata = {
            "tenant_id": str(tenant.id),
            "plan_slug": plan.slug,
            "feature_ids": ",".join(selected_feature_ids),
        }

        checkout_kwargs: dict = {
            "mode": "subscription",
            "line_items": line_items,
            "metadata": metadata,
            "success_url": (
                f"{settings.FRONTEND_URL}/billing/success"
                "?session_id={CHECKOUT_SESSION_ID}"
            ),
            "cancel_url": f"{settings.FRONTEND_URL}/billing/cancel",
            "subscription_data": {
                "metadata": metadata,
            },
        }

        if tenant.stripe_customer_id:
            try:
                existing_cust = stripe.Customer.retrieve(tenant.stripe_customer_id)
                if getattr(existing_cust, "deleted", False):
                    tenant.stripe_customer_id = None
                    tenant.save(update_fields=["stripe_customer_id"])
            except stripe.error.StripeError:
                logger.warning(
                    "Stale or missing Stripe customer '%s' for tenant %s; clearing and falling back to customer_email.",
                    tenant.stripe_customer_id,
                    tenant.id,
                )
                tenant.stripe_customer_id = None
                tenant.save(update_fields=["stripe_customer_id"])

        if tenant.stripe_customer_id:
            checkout_kwargs["customer"] = tenant.stripe_customer_id
        elif customer_email:
            checkout_kwargs["customer_email"] = customer_email

        try:
            session = stripe.checkout.Session.create(**checkout_kwargs)
        except stripe.error.StripeError as exc:
            err_msg = str(exc)
            if "No such customer" in err_msg and "customer" in checkout_kwargs:
                logger.warning(
                    "Stripe reported 'No such customer' for tenant %s (%s); clearing stripe_customer_id and retrying.",
                    tenant.id,
                    tenant.stripe_customer_id,
                )
                tenant.stripe_customer_id = None
                tenant.save(update_fields=["stripe_customer_id"])
                checkout_kwargs.pop("customer", None)
                if customer_email:
                    checkout_kwargs["customer_email"] = customer_email
                session = stripe.checkout.Session.create(**checkout_kwargs)
            elif "No such price" in err_msg:
                logger.warning(
                    "Stripe reported 'No such price' during billing checkout for tenant %s; re-syncing BillingFeatures to Stripe and retrying.",
                    tenant.id,
                )
                for feat in selected_features:
                    cls.sync_feature_to_stripe(feat, force_new_price=True)
                    feat.save()
                checkout_kwargs["line_items"] = [
                    {"price": feat.stripe_price_id, "quantity": 1}
                    for feat in selected_features
                ]
                session = stripe.checkout.Session.create(**checkout_kwargs)
            else:
                logger.error(
                    "Stripe checkout session creation failed for tenant %s: %s",
                    tenant.id,
                    err_msg,
                )
                raise

        with transaction.atomic():
            TenantBillingSubscription.all_objects.filter(
                tenant=tenant,
                status=TenantBillingSubscription.StatusChoices.INCOMPLETE,
            ).delete()

            pending_sub = TenantBillingSubscription.objects.create(
                tenant=tenant,
                billing_plan=plan,
                stripe_checkout_session_id=session.id,
                status=TenantBillingSubscription.StatusChoices.INCOMPLETE,
            )
            pending_sub.active_features.set(selected_features)

        logger.info(
            "Created Stripe Checkout Session %s for tenant %s",
            session.id,
            tenant.id,
        )

        return {
            "checkout_url": session.url,
            "session_id": session.id,
        }

    @classmethod
    @transaction.atomic
    def fulfill_checkout(cls, session_obj: dict) -> TenantBillingSubscription:
        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            if hasattr(obj, key):
                return getattr(obj, key)
            try:
                return obj[key]
            except (KeyError, TypeError, Exception):
                pass
            return default
            
        metadata = _get(session_obj, "metadata", {})
        session_id = _get(session_obj, "id", "")
        stripe_subscription_id = _get(session_obj, "subscription")
        stripe_customer_id = _get(session_obj, "customer")

        tenant_id = _get(metadata, "tenant_id")
        plan_slug = _get(metadata, "plan_slug")
        feature_ids_raw = _get(metadata, "feature_ids", "")

        if not tenant_id or not plan_slug:
            raise ValueError(
                f"Webhook session {session_id} is missing required metadata."
            )

        feature_ids = [fid for fid in feature_ids_raw.split(",") if fid]

        logger.info(
            "Fulfilling checkout session %s: tenant=%s plan=%s",
            session_id,
            tenant_id,
            plan_slug,
        )

        try:
            tenant = Tenant.objects.get(id=tenant_id)
        except Tenant.DoesNotExist:
            raise ValueError(
                f"Tenant {tenant_id} not found."
            )

        try:
            billing_plan = BillingPlan.objects.get(slug=plan_slug)
        except BillingPlan.DoesNotExist:
            raise ValueError(
                f"BillingPlan '{plan_slug}' not found."
            )

        if feature_ids:
            features = list(BillingFeature.objects.filter(id__in=feature_ids))
            if len(features) != len(feature_ids):
                found_ids = {str(f.id) for f in features}
                missing = [fid for fid in feature_ids if fid not in found_ids]
                logger.warning(
                    "Some feature IDs from webhook metadata were not found: %s",
                    missing,
                )
        else:
            features = list(BillingFeature.objects.filter(is_active=True))

        try:
            billing_sub = TenantBillingSubscription.all_objects.select_for_update().get(
                tenant=tenant,
                stripe_checkout_session_id=session_id,
            )
        except TenantBillingSubscription.DoesNotExist:
            logger.warning(
                "No pending TenantBillingSubscription found for session %s. Creating new.",
                session_id,
            )
            billing_sub = TenantBillingSubscription(
                tenant=tenant,
                stripe_checkout_session_id=session_id,
            )

        billing_sub.billing_plan = billing_plan
        billing_sub.stripe_subscription_id = stripe_subscription_id
        billing_sub.status = TenantBillingSubscription.StatusChoices.ACTIVE

        if stripe_subscription_id:
            try:
                import stripe
                stripe.api_key = settings.STRIPE_SECRET_KEY
                stripe_sub = stripe.Subscription.retrieve(stripe_subscription_id)
                current_period_end_ts = getattr(stripe_sub, "current_period_end", None)
                if not current_period_end_ts:
                    items = getattr(stripe_sub, "items", None)
                    if items and hasattr(items, "data"):
                        current_period_end_ts = max(
                            [getattr(item, "current_period_end", None) for item in items.data if getattr(item, "current_period_end", None)],
                            default=None
                        )
                if current_period_end_ts:
                    from datetime import datetime, timezone as dt_timezone
                    billing_sub.current_period_end = datetime.fromtimestamp(
                        current_period_end_ts, tz=dt_timezone.utc
                    )
            except Exception as e:
                logger.error(
                    "Failed to fetch stripe subscription details for %s during fulfillment: %s",
                    stripe_subscription_id,
                    e
                )

        billing_sub.save()
        billing_sub.active_features.set(features)

        amount_total = _get(session_obj, "amount_total")
        if amount_total:
            import decimal
            from apps.payments.models import BillingPayment, PlatformLedger
            amount_decimal = decimal.Decimal(amount_total) / decimal.Decimal(100)
            currency_code = (_get(session_obj, "currency") or "usd").lower()
            invoice_id = _get(session_obj, "invoice")
            payment_intent_id = _get(session_obj, "payment_intent")
            paid_at = timezone.now()
            features_snapshot = [
                {"id": str(f.id), "name": f.name, "code": f.code, "price": str(f.price)}
                for f in features
            ]
            if not PlatformLedger.all_objects.filter(transaction_id=session_id).exists():
                PlatformLedger.all_objects.create(
                    tenant=tenant,
                    transaction_id=session_id,
                    amount_gross=amount_decimal,
                    platform_fee=amount_decimal,
                    amount_net=decimal.Decimal("0.00"),
                    currency=currency_code,
                    type=PlatformLedger.TransactionType.SUBSCRIPTION,
                    status=PlatformLedger.StatusChoices.PAID,
                    description=f"Tenant Subscription: {billing_plan.name}"
                )
            if not BillingPayment.all_objects.filter(stripe_checkout_session_id=session_id).exists():
                BillingPayment.all_objects.create(
                    tenant=tenant,
                    subscription=billing_sub,
                    billing_plan=billing_plan,
                    plan_name=billing_plan.name,
                    features_snapshot=features_snapshot,
                    amount=amount_decimal,
                    currency=currency_code,
                    status=BillingPayment.StatusChoices.PAID,
                    billing_period_start=paid_at,
                    billing_period_end=billing_sub.current_period_end,
                    billing_month=paid_at.strftime("%Y-%m"),
                    paid_at=paid_at,
                    stripe_checkout_session_id=session_id,
                    stripe_invoice_id=invoice_id or None,
                    stripe_payment_intent_id=payment_intent_id or None,
                    description=f"Feature Plan Purchase: {billing_plan.name}",
                )

        # IMPORTANT: Cancel overlapping subscriptions or old core plan subscription to pevent double billing
        new_feature_ids = set(str(f.id) for f in features)
        old_subs = TenantBillingSubscription.all_objects.filter(
            tenant=tenant,
            status=TenantBillingSubscription.StatusChoices.ACTIVE
        ).exclude(id=billing_sub.id)

        for old_sub in old_subs:
            old_features = old_sub.active_features.all()
            old_feature_ids = set(str(f.id) for f in old_features)
            
            should_cancel = False
            # Overlapping features mean they are re-purchasing/replacing them
            if new_feature_ids and old_feature_ids and (new_feature_ids & old_feature_ids):
                should_cancel = True
            # Plan changed and the old subscription has no features
            elif old_sub.billing_plan != billing_plan and not old_feature_ids:
                should_cancel = True
            # Plan is the same, and both have no features (duplicate plan-only subscription)
            elif not new_feature_ids and not old_feature_ids and old_sub.billing_plan == billing_plan:
                should_cancel = True

            if should_cancel:
                if old_sub.stripe_subscription_id and old_sub.stripe_subscription_id != stripe_subscription_id:
                    try:
                        stripe.Subscription.delete(old_sub.stripe_subscription_id)
                        logger.info("Canceled old Stripe subscription %s for tenant %s", old_sub.stripe_subscription_id, tenant.id)
                    except Exception as e:
                        logger.error("Failed to cancel old Stripe subscription %s: %s", old_sub.stripe_subscription_id, e)
                
                old_sub.status = TenantBillingSubscription.StatusChoices.CANCELED
                old_sub.save(update_fields=["status"])

        if stripe_customer_id and not tenant.stripe_customer_id:
            tenant.stripe_customer_id = stripe_customer_id
            tenant.save(update_fields=["stripe_customer_id"])

        logger.info(
            "Subscription upgraded: tenant=%s plan=%s",
            tenant.id,
            billing_plan.slug,
        )

        if tenant.referred_by:
            try:
                from apps.core.tenants.services import TenantAdministrationService
                amount_total = _get(session_obj, "amount_total")
                amount_decimal = None
                if amount_total:
                    import decimal
                    amount_decimal = decimal.Decimal(amount_total) / decimal.Decimal(100)
                TenantAdministrationService.process_tenant_referral_reward(
                    tenant=tenant,
                    billing_subscription=billing_sub,
                    amount=amount_decimal,
                    is_trial=False
                )
            except Exception as e:
                logger.exception("Failed to process gym referral reward for tenant %s upon checkout fulfillment: %s", tenant.id, e)

        # Award affiliate points if gym was referred by an external partner
        if getattr(tenant, 'affiliate_id', None):
            try:
                from apps.core.tenants.affiliate_service import AffiliateService
                AffiliateService.award_initial_subscription_points(
                    tenant=tenant,
                    subscription=billing_sub
                )
            except Exception as e:
                logger.exception("Failed to award affiliate points for tenant %s upon checkout fulfillment: %s", tenant.id, e)

        return billing_sub

    @classmethod
    def handle_subscription_updated(cls, subscription_obj: dict) -> None:
        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            if hasattr(obj, key):
                return getattr(obj, key)
            try:
                return obj[key]
            except (KeyError, TypeError, Exception):
                pass
            return default

        stripe_sub_id = _get(subscription_obj, "id")
        raw_status = _get(subscription_obj, "status")
        current_period_end_ts = _get(subscription_obj, "current_period_end")
        if not current_period_end_ts:
            items = _get(subscription_obj, "items")
            items_data = _get(items, "data", []) if items else []
            item_ends = [
                _get(item, "current_period_end")
                for item in (items_data or [])
                if _get(item, "current_period_end")
            ]
            if item_ends:
                current_period_end_ts = max(item_ends)

        try:
            billing_sub = TenantBillingSubscription.all_objects.get(
                stripe_subscription_id=stripe_sub_id
            )
        except TenantBillingSubscription.DoesNotExist:
            logger.debug(
                "No TenantBillingSubscription for Stripe sub %s.",
                stripe_sub_id,
            )
            return

        status_map = {
            "active": TenantBillingSubscription.StatusChoices.ACTIVE,
            "past_due": TenantBillingSubscription.StatusChoices.PAST_DUE,
            "canceled": TenantBillingSubscription.StatusChoices.CANCELED,
            "incomplete": TenantBillingSubscription.StatusChoices.INCOMPLETE,
            "incomplete_expired": TenantBillingSubscription.StatusChoices.CANCELED,
            "unpaid": TenantBillingSubscription.StatusChoices.PAST_DUE,
        }
        billing_sub.status = status_map.get(raw_status, billing_sub.status)

        cancel_at_period_end = _get(subscription_obj, "cancel_at_period_end", False)
        billing_sub.cancel_at_period_end = cancel_at_period_end

        if current_period_end_ts:
            billing_sub.current_period_end = timezone.datetime.fromtimestamp(
                current_period_end_ts, tz=timezone.utc
            )
            logger.info(
                "Set current_period_end for subscription %s: %s",
                stripe_sub_id,
                billing_sub.current_period_end,
            )
        else:
            logger.warning(
                "customer.subscription.updated for %s had no current_period_end.",
                stripe_sub_id,
            )

        billing_sub.save(update_fields=["status", "current_period_end", "cancel_at_period_end"])
        try:
            from apps.core.tenants.services import TenantEntitlementService
            TenantEntitlementService.invalidate_tenant_cache(billing_sub.tenant)
        except Exception:
            pass
        logger.info("Synced subscription %s -> status=%s", stripe_sub_id, raw_status)

    @classmethod
    def handle_invoice_payment_failed(cls, invoice_obj: dict) -> None:
        """
        Immediately mark TenantBillingSubscription as past_due when a renewal invoice
        fails (no grace period) and invalidate cached tenant entitlements.
        """
        inv = invoice_obj if isinstance(invoice_obj, dict) else (
            invoice_obj.to_dict() if hasattr(invoice_obj, "to_dict") else {}
        )
        from apps.payments.stripe_package_service import StripePackageService
        stripe_sub_id = StripePackageService.extract_subscription_id_from_invoice(inv) or inv.get("subscription")
        if not stripe_sub_id:
            return
        billing_sub = TenantBillingSubscription.all_objects.select_related("tenant").filter(
            stripe_subscription_id=stripe_sub_id
        ).first()
        if not billing_sub:
            return
        if billing_sub.status != TenantBillingSubscription.StatusChoices.PAST_DUE:
            billing_sub.status = TenantBillingSubscription.StatusChoices.PAST_DUE
            billing_sub.save(update_fields=["status"])
        try:
            from apps.core.tenants.services import TenantEntitlementService
            TenantEntitlementService.invalidate_tenant_cache(billing_sub.tenant)
        except Exception:
            pass
        logger.info("Subscription %s marked as past_due after invoice.payment_failed.", stripe_sub_id)

    @classmethod
    def handle_subscription_deleted(cls, subscription_obj: dict) -> None:
        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            if hasattr(obj, key):
                return getattr(obj, key)
            try:
                return obj[key]
            except (KeyError, TypeError, Exception):
                pass
            return default

        stripe_sub_id = _get(subscription_obj, "id")
        try:
            billing_sub = TenantBillingSubscription.all_objects.select_related("tenant").get(
                stripe_subscription_id=stripe_sub_id
            )
            billing_sub.status = TenantBillingSubscription.StatusChoices.CANCELED
            billing_sub.save(update_fields=["status"])
            try:
                from apps.core.tenants.services import TenantEntitlementService
                TenantEntitlementService.invalidate_tenant_cache(billing_sub.tenant)
            except Exception:
                pass
            logger.info("Subscription %s marked as canceled.", stripe_sub_id)
        except TenantBillingSubscription.DoesNotExist:
            logger.debug(
                "No TenantBillingSubscription for deleted Stripe sub %s.", stripe_sub_id
            )

    @classmethod
    def sync_feature_to_stripe(cls, feature: BillingFeature, old_price=None, old_cycle=None, force_new_price: bool = False) -> None:
        """
        Creates or updates the product & price on Stripe, and saves IDs to DB.
        """
        # 1. Product creation / update
        if not feature.stripe_product_id or force_new_price:
            try:
                product = stripe.Product.create(
                    name=feature.name,
                    description=feature.description,
                    active=feature.is_active,
                    metadata={"code": feature.code, "type": "billing_feature"}
                )
                feature.stripe_product_id = product.id
            except Exception as e:
                logger.error(f"Failed to create Stripe product for {feature.name}: {e}")
                raise
        else:
            try:
                stripe.Product.modify(
                    feature.stripe_product_id,
                    name=feature.name,
                    description=feature.description,
                    active=feature.is_active
                )
            except Exception as e:
                logger.warning(f"Failed to modify Stripe product {feature.stripe_product_id}: {e}")
                try:
                    product = stripe.Product.create(
                        name=feature.name,
                        description=feature.description,
                        active=feature.is_active,
                        metadata={"code": feature.code, "type": "billing_feature"}
                    )
                    feature.stripe_product_id = product.id
                except Exception as create_err:
                    logger.error(f"Failed to recreate Stripe product for {feature.name}: {create_err}")
                    raise

        # 2. Price creation / update
        # Stripe prices are immutable. If price value or billing cycle changes, or if stripe_price_id is missing, create a new one.
        price_changed = old_price is not None and feature.price != old_price
        cycle_changed = old_cycle is not None and feature.billing_cycle != old_cycle
        
        should_create_price = False
        if not feature.stripe_price_id or price_changed or cycle_changed or force_new_price:
            should_create_price = True
        else:
            try:
                existing_price = stripe.Price.retrieve(feature.stripe_price_id)
                if not existing_price.active:
                    should_create_price = True
                    logger.info(f"Price {feature.stripe_price_id} is inactive on Stripe. Will create a new one.")
            except Exception as retrieve_err:
                logger.warning(f"Could not retrieve Stripe price {feature.stripe_price_id}: {retrieve_err}")
                should_create_price = True

        if should_create_price:
            try:
                # Deactivate the old price if it exists
                if feature.stripe_price_id:
                    try:
                        stripe.Price.modify(feature.stripe_price_id, active=False)
                    except Exception as old_err:
                        logger.warning(f"Could not deactivate old Stripe price {feature.stripe_price_id}: {old_err}")

                price_in_cents = int(feature.price * 100)
                interval_map = {'monthly': 'month', 'weekly': 'week'}
                stripe_interval = interval_map.get(feature.billing_cycle, 'month')
                price = stripe.Price.create(
                    product=feature.stripe_product_id,
                    unit_amount=price_in_cents,
                    currency="usd",
                    recurring={"interval": stripe_interval},
                    active=feature.is_active,
                    metadata={"code": feature.code}
                )
                feature.stripe_price_id = price.id
            except Exception as e:
                logger.error(f"Failed to create Stripe price for {feature.name}: {e}")
                raise
        else:
            if feature.stripe_price_id:
                try:
                    stripe.Price.modify(feature.stripe_price_id, active=feature.is_active)
                except Exception as e:
                    logger.warning(f"Failed to modify Stripe price active status for {feature.stripe_price_id}: {e}")

    @classmethod
    def delete_feature_from_stripe(cls, feature: BillingFeature) -> None:
        """
        Deactivates product and price on Stripe.
        """
        if feature.stripe_price_id:
            try:
                stripe.Price.modify(feature.stripe_price_id, active=False)
            except Exception as e:
                logger.warning(f"Could not deactivate Stripe price {feature.stripe_price_id}: {e}")
        if feature.stripe_product_id:
            try:
                stripe.Product.modify(feature.stripe_product_id, active=False)
            except Exception as e:
                logger.warning(f"Could not deactivate Stripe product {feature.stripe_product_id}: {e}")

    @classmethod
    def record_subscription_invoice_payment(cls, invoice_obj):
        import decimal
        from datetime import datetime, timezone as dt_timezone
        from apps.payments.models import BillingPayment

        def _get(obj, key, default=None):
            if isinstance(obj, dict):
                return obj.get(key, default)
            if hasattr(obj, key):
                return getattr(obj, key)
            try:
                return obj[key]
            except Exception:
                return default

        invoice_id = _get(invoice_obj, "id")
        stripe_sub_id = _get(invoice_obj, "subscription")
        amount_paid = _get(invoice_obj, "amount_paid") or 0
        if not stripe_sub_id or not invoice_id or amount_paid <= 0:
            return None

        billing_sub = TenantBillingSubscription.all_objects.select_related(
            "tenant", "billing_plan"
        ).filter(stripe_subscription_id=stripe_sub_id).first()
        if not billing_sub:
            return None

        existing_by_invoice = BillingPayment.all_objects.filter(stripe_invoice_id=invoice_id).first()
        if existing_by_invoice:
            return existing_by_invoice

        payment_intent_id = _get(invoice_obj, "payment_intent")
        charge_id = _get(invoice_obj, "charge")
        billing_reason = _get(invoice_obj, "billing_reason") or ""

        if billing_reason == "subscription_create":
            existing_initial = BillingPayment.all_objects.filter(
                subscription=billing_sub,
                stripe_invoice_id__isnull=True,
            ).order_by("-paid_at").first()
            if existing_initial:
                existing_initial.stripe_invoice_id = invoice_id
                if payment_intent_id and not existing_initial.stripe_payment_intent_id:
                    existing_initial.stripe_payment_intent_id = payment_intent_id
                if charge_id and not existing_initial.stripe_charge_id:
                    existing_initial.stripe_charge_id = charge_id
                existing_initial.save(update_fields=[
                    "stripe_invoice_id", "stripe_payment_intent_id", "stripe_charge_id", "updated_at"
                ])
                return existing_initial

        paid_ts = _get(invoice_obj, "created")
        paid_at = datetime.fromtimestamp(paid_ts, tz=dt_timezone.utc) if paid_ts else timezone.now()
        period_start_ts = _get(invoice_obj, "period_start")
        period_end_ts = _get(invoice_obj, "period_end")
        period_start = datetime.fromtimestamp(period_start_ts, tz=dt_timezone.utc) if period_start_ts else paid_at
        period_end = datetime.fromtimestamp(period_end_ts, tz=dt_timezone.utc) if period_end_ts else billing_sub.current_period_end
        currency_code = (_get(invoice_obj, "currency") or "usd").lower()
        amount_decimal = (decimal.Decimal(amount_paid) / decimal.Decimal(100)).quantize(decimal.Decimal("0.01"))
        features_snapshot = [
            {"id": str(f.id), "name": f.name, "code": f.code, "price": str(f.price)}
            for f in billing_sub.active_features.all()
        ]
        plan_name = billing_sub.billing_plan.name if billing_sub.billing_plan_id else "Feature Plan"

        return BillingPayment.all_objects.create(
            tenant=billing_sub.tenant,
            subscription=billing_sub,
            billing_plan=billing_sub.billing_plan,
            plan_name=plan_name,
            features_snapshot=features_snapshot,
            amount=amount_decimal,
            currency=currency_code,
            status=BillingPayment.StatusChoices.PAID,
            billing_period_start=period_start,
            billing_period_end=period_end,
            billing_month=paid_at.strftime("%Y-%m"),
            paid_at=paid_at,
            stripe_invoice_id=invoice_id,
            stripe_payment_intent_id=payment_intent_id or None,
            stripe_charge_id=charge_id or None,
            description=f"Monthly Renewal: {plan_name}",
        )


