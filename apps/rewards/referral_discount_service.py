import logging
from decimal import Decimal
import stripe
from django.conf import settings
from django.utils import timezone

from apps.core.tenants.context import bypass_tenant_isolation
from apps.rewards.models import ClientReferral, ReferralStatus, TenantReferralDiscountConfig
from apps.rewards.referral_service import ReferralService
from apps.users.models import User, UserProfile, UserRole

logger = logging.getLogger(__name__)


class ReferralDiscountService:
    """
    ClubRight / ClubWise style automatic stacked recurring referral discount engine:
    - Staff (or referral link) links a referring member to a new member's account.
    - When the referred member has an active membership, the referrer's monthly
      payment drops by £5 (or tenant-configured amount) automatically.
    - Discounts stack per active referred member (1 = £5, 2 = £10, ...).
    - When a referred member cancels / freezes / expires, their £5 is removed
      (added back to the referrer's monthly payment) automatically.
    """

    @staticmethod
    def get_or_create_config(tenant) -> TenantReferralDiscountConfig:
        with bypass_tenant_isolation():
            config, _ = TenantReferralDiscountConfig.all_objects.get_or_create(
                tenant=tenant,
                defaults={
                    'is_enabled': True,
                    'discount_amount_per_referral': Decimal('5.00'),
                    'currency': 'gbp',
                },
            )
            return config

    @classmethod
    def assign_referrer_to_member(cls, *, tenant, member: User, referrer_id=None, referral_code=None) -> dict:
        if not tenant:
            raise ValueError("Tenant is required.")

        referrer = None
        if referrer_id:
            referrer = User.objects.filter(id=referrer_id, tenant=tenant).first()
        elif referral_code:
            referrer = ReferralService.resolve_referrer_by_code(referral_code, tenant=tenant)

        if not referrer:
            raise ValueError("Referring member not found in this gym.")
        if referrer.id == member.id:
            raise ValueError("A member cannot refer themselves.")

        # Update member's profile.referred_by
        profile, _ = UserProfile.objects.get_or_create(user=member)
        previous_referrer = profile.referred_by
        profile.referred_by = referrer
        profile.save(update_fields=['referred_by'])

        # Ensure a completed ClientReferral record exists
        ref_code = ReferralService.get_or_create_referral_code(referrer)
        with bypass_tenant_isolation():
            existing = ClientReferral.all_objects.filter(
                tenant=tenant, referee=member
            ).first()
            if existing:
                existing.referrer = referrer
                existing.referral_code = ref_code
                existing.status = ReferralStatus.COMPLETED
                if not existing.completed_at:
                    existing.completed_at = timezone.now()
                existing.save(update_fields=['referrer', 'referral_code', 'status', 'completed_at'])
            else:
                ClientReferral.all_objects.create(
                    tenant=tenant,
                    referrer=referrer,
                    referee=member,
                    referee_email=member.email,
                    referral_code=ref_code,
                    status=ReferralStatus.COMPLETED,
                    completed_at=timezone.now(),
                    metadata={'source': 'staff_assigned_referrer'},
                )

        # Recalculate for both previous referrer (if changed) and new referrer
        if previous_referrer and previous_referrer.id != referrer.id:
            cls.recalculate_referrer_discount(previous_referrer)
        result = cls.recalculate_referrer_discount(referrer)
        return {
            'member_id': str(member.id),
            'referrer_id': str(referrer.id),
            'referrer_email': referrer.email,
            'discount_summary': result,
        }

    @classmethod
    def recalculate_for_referee(cls, referee: User):
        """Called whenever a member's package becomes active, frozen, canceled, or expired."""
        if not referee:
            return None
        referrer = None
        prof = getattr(referee, 'profile', None)
        if prof and prof.referred_by_id:
            referrer = prof.referred_by
        if not referrer and referee.tenant_id:
            with bypass_tenant_isolation():
                ref_row = ClientReferral.all_objects.filter(
                    tenant_id=referee.tenant_id,
                    referee=referee,
                    status=ReferralStatus.COMPLETED,
                ).select_related('referrer').first()
                if ref_row:
                    referrer = ref_row.referrer
        if not referrer:
            return None
        return cls.recalculate_referrer_discount(referrer)

    @classmethod
    def _get_referred_member_ids(cls, referrer: User) -> set:
        with bypass_tenant_isolation():
            ref_ids = set(
                ClientReferral.all_objects.filter(
                    tenant_id=referrer.tenant_id,
                    referrer=referrer,
                    status=ReferralStatus.COMPLETED,
                    referee__isnull=False,
                ).values_list('referee_id', flat=True)
            )
            prof_ids = set(
                UserProfile.objects.filter(
                    referred_by=referrer,
                    user__tenant_id=referrer.tenant_id,
                ).values_list('user_id', flat=True)
            )
        ref_ids.discard(referrer.id)
        prof_ids.discard(referrer.id)
        return ref_ids | prof_ids

    @classmethod
    def recalculate_referrer_discount(cls, referrer: User) -> dict:
        from apps.scheduling.models import Package

        tenant = referrer.tenant
        if not tenant:
            return {'active_referrals_count': 0, 'total_monthly_discount': Decimal('0.00')}

        config = cls.get_or_create_config(tenant)
        now = timezone.now()
        referred_ids = cls._get_referred_member_ids(referrer)

        with bypass_tenant_isolation():
            active_referred_ids = set(
                Package.all_objects.filter(
                    tenant=tenant,
                    client_id__in=referred_ids,
                    status='active',
                    expires_at__gte=now,
                ).values_list('client_id', flat=True)
            ) if referred_ids else set()

            active_count = len(active_referred_ids)
            if not config.is_enabled or active_count == 0:
                desired_discount = Decimal('0.00')
            else:
                desired_discount = (config.discount_amount_per_referral * Decimal(active_count)).quantize(Decimal('0.01'))
                if config.max_discount_amount is not None:
                    desired_discount = min(desired_discount, config.max_discount_amount)

            # Apply to referrer's primary active package (preferring Stripe recurring subscription)
            referrer_pkg = (
                Package.all_objects.filter(
                    tenant=tenant,
                    client=referrer,
                    status='active',
                    expires_at__gte=now,
                )
                .select_related('package_type')
                .order_by('-stripe_subscription_id', '-purchased_at')
                .first()
            )

            applied_discount = desired_discount
            stripe_coupon_id = ''
            if referrer_pkg:
                base_price = referrer_pkg.price if referrer_pkg.price is not None else referrer_pkg.package_type.price
                applied_discount = min(desired_discount, base_price)
                if referrer_pkg.stripe_subscription_id:
                    stripe_coupon_id = cls._sync_stripe_subscription_discount(
                        package=referrer_pkg,
                        amount_off=applied_discount,
                        currency=config.currency,
                        active_count=active_count,
                    )
                referrer_pkg.referral_discount_amount = applied_discount
                referrer_pkg.stripe_referral_coupon_id = stripe_coupon_id
                referrer_pkg.save(update_fields=['referral_discount_amount', 'stripe_referral_coupon_id'])

        return {
            'referrer_id': str(referrer.id),
            'is_enabled': config.is_enabled,
            'discount_per_referral': str(config.discount_amount_per_referral),
            'currency': config.currency,
            'active_referrals_count': active_count,
            'total_monthly_discount': str(applied_discount),
            'active_package_id': str(referrer_pkg.id) if referrer_pkg else None,
            'stripe_coupon_id': stripe_coupon_id,
        }

    @staticmethod
    def _sync_stripe_subscription_discount(*, package, amount_off: Decimal, currency: str, active_count: int) -> str:
        stripe_key = getattr(settings, 'STRIPE_SECRET_KEY', None)
        if not stripe_key or not package.stripe_subscription_id:
            return ''
        stripe.api_key = stripe_key
        try:
            if amount_off <= Decimal('0.00'):
                stripe.Subscription.modify(package.stripe_subscription_id, discounts=[])
                return ''
            amount_off_minor = int((amount_off * Decimal('100')).quantize(Decimal('1')))
            coupon = stripe.Coupon.create(
                amount_off=amount_off_minor,
                currency=currency.lower(),
                duration='forever',
                name=f"Referral Discount ({active_count} active)",
                metadata={
                    'tenant_id': str(package.tenant_id),
                    'package_id': str(package.id),
                    'active_referrals': str(active_count),
                },
            )
            stripe.Subscription.modify(
                package.stripe_subscription_id,
                discounts=[{'coupon': coupon['id']}],
            )
            return coupon['id']
        except Exception as exc:
            logger.warning("Failed to sync Stripe referral coupon for package %s: %s", package.id, exc)
            return package.stripe_referral_coupon_id or ''

    @classmethod
    def get_member_discount_status(cls, user: User) -> dict:
        from apps.scheduling.models import Package

        tenant = user.tenant
        config = cls.get_or_create_config(tenant)
        now = timezone.now()
        referred_ids = cls._get_referred_member_ids(user)

        with bypass_tenant_isolation():
            referred_users = list(User.objects.filter(id__in=referred_ids).select_related('profile'))
            active_pkg_clients = set(
                Package.all_objects.filter(
                    tenant=tenant,
                    client_id__in=referred_ids,
                    status='active',
                    expires_at__gte=now,
                ).values_list('client_id', flat=True)
            ) if referred_ids else set()

            referrer_pkg = (
                Package.all_objects.filter(
                    tenant=tenant,
                    client=user,
                    status='active',
                    expires_at__gte=now,
                )
                .select_related('package_type')
                .order_by('-stripe_subscription_id', '-purchased_at')
                .first()
            )

        active_count = len(active_pkg_clients)
        desired_discount = (
            (config.discount_amount_per_referral * Decimal(active_count)).quantize(Decimal('0.01'))
            if config.is_enabled and active_count > 0
            else Decimal('0.00')
        )
        if config.max_discount_amount is not None:
            desired_discount = min(desired_discount, config.max_discount_amount)

        base_price = None
        effective_price = None
        if referrer_pkg:
            base_price = referrer_pkg.price if referrer_pkg.price is not None else referrer_pkg.package_type.price
            applied = min(desired_discount, base_price)
            effective_price = max(base_price - applied, Decimal('0.00'))
        else:
            applied = desired_discount

        referred_list = []
        for ru in referred_users:
            prof = getattr(ru, 'profile', None)
            full_name = f"{getattr(prof, 'first_name', '')} {getattr(prof, 'last_name', '')}".strip() or ru.get_full_name() or ru.email
            referred_list.append({
                'id': str(ru.id),
                'email': ru.email,
                'name': full_name,
                'is_active_member': ru.id in active_pkg_clients,
                'discount_contribution': str(config.discount_amount_per_referral if (ru.id in active_pkg_clients and config.is_enabled) else Decimal('0.00')),
            })

        return {
            'member_id': str(user.id),
            'is_enabled': config.is_enabled,
            'currency': config.currency,
            'discount_per_referral': str(config.discount_amount_per_referral),
            'max_discount_amount': str(config.max_discount_amount) if config.max_discount_amount is not None else None,
            'active_referrals_count': active_count,
            'total_monthly_discount': str(applied),
            'active_package_base_price': str(base_price) if base_price is not None else None,
            'active_package_effective_price': str(effective_price) if effective_price is not None else None,
            'referred_members': referred_list,
        }
