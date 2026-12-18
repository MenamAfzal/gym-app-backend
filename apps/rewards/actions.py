"""
Reward Action Handlers & Executor Registry

Executes reward side-effects (points, badges, packages, discounts, notifications)
atomically with complete audit trails.
"""
import secrets
from typing import Dict, Any, Tuple
from django.db import transaction
from django.utils import timezone
from apps.core.tenants.context import bypass_tenant_isolation
from apps.users.models import User
from apps.rewards.models import (
    RewardWallet, RewardPointLedger, Badge, UserBadge,
    RewardTier, RewardRedemption, RewardCatalogItem, TransactionType
)


class ActionExecutionResult:
    def __init__(self, success: bool, action_type: str, result_data: Dict[str, Any], error: str = ""):
        self.success = success
        self.action_type = action_type
        self.result_data = result_data
        self.error = error


class ActionHandlerRegistry:
    """
    Registry for reward actions.
    """

    @staticmethod
    def _resolve_rule_name(rule=None, action: Dict[str, Any] = None) -> str:
        if rule and getattr(rule, 'name', None):
            return str(rule.name).strip()
        if action:
            for key in ('challenge_name', 'rule_name', 'reward_name'):
                val = action.get(key)
                if val and str(val).strip():
                    return str(val).strip()
        return ''

    @staticmethod
    def _is_generic_rule_description(text: str) -> bool:
        if not text:
            return True
        lower = str(text).strip().lower()
        return 'from a reward rule' in lower or 'from reward rule' in lower or 'via reward rule' in lower

    @classmethod
    def execute_action(
        cls,
        action: Dict[str, Any],
        user: User,
        tenant_id,
        rule=None,
        transaction_record=None
    ) -> ActionExecutionResult:
        with bypass_tenant_isolation():
            action_type = action.get('type', '').upper()

            if action_type == 'POINTS':
                return cls._handle_points(action, user, tenant_id, transaction_record, rule=rule)

            elif action_type == 'BADGE':
                return cls._handle_badge(action, user, tenant_id, rule)

            elif action_type in ['FREE_CLASS', 'PACKAGE_CREDIT']:
                return cls._handle_package_credit(action, user, tenant_id, rule=rule, transaction_record=transaction_record)

            elif action_type == 'DISCOUNT_CODE':
                return cls._handle_discount_code(action, user, tenant_id, rule=rule, transaction_record=transaction_record)

            elif action_type == 'NOTIFICATION':
                return cls._handle_notification(action, user, tenant_id, transaction_record, rule=rule)

            elif action_type == 'TIER_UPGRADE':
                return cls._handle_tier_upgrade(action, user, tenant_id, rule=rule, transaction_record=transaction_record)

            return ActionExecutionResult(
                success=False,
                action_type=action_type,
                result_data={},
                error=f"Unsupported action type: {action_type}"
            )

    @classmethod
    def _handle_points(cls, action: Dict[str, Any], user: User, tenant_id, transaction_record, rule=None) -> ActionExecutionResult:
        base_points = int(action.get('amount', 0))
        if base_points <= 0:
            return ActionExecutionResult(success=True, action_type='POINTS', result_data={'points_added': 0})
 
        wallet, _ = RewardWallet.objects.select_for_update().get_or_create(
            tenant_id=tenant_id,
            user=user,
            defaults={'balance': 0, 'lifetime_earned': 0, 'lifetime_redeemed': 0}
        ) 
        multiplier = 1.0
        if wallet.current_tier and wallet.current_tier.multiplier:
            multiplier = float(wallet.current_tier.multiplier)

        points_awarded = int(base_points * multiplier)
 
        wallet.balance += points_awarded
        wallet.lifetime_earned += points_awarded
 
        next_tier = RewardTier.objects.filter(
            tenant_id=tenant_id,
            threshold_points__lte=wallet.lifetime_earned
        ).order_by('-threshold_points').first()

        tier_upgraded = False
        if next_tier and next_tier != wallet.current_tier:
            wallet.current_tier = next_tier
            tier_upgraded = True
            if next_tier.badge:
                UserBadge.objects.get_or_create(
                    tenant_id=tenant_id,
                    user=user,
                    badge=next_tier.badge
                )

        wallet.save()

        source_name = cls._resolve_rule_name(rule, action)
        raw_desc = (action.get('description') or '').strip()
        if raw_desc and not cls._is_generic_rule_description(raw_desc):
            description = raw_desc
            notif_body = raw_desc
            if source_name and source_name.lower() not in notif_body.lower():
                sep = '' if notif_body.endswith(('.', '!', '?')) else '.'
                notif_body = f"{notif_body}{sep} ({source_name})"
        elif source_name:
            description = f"Earned {points_awarded} points for completing '{source_name}'."
            notif_body = f"Congratulations! You earned {points_awarded} points for completing '{source_name}'."
        else:
            description = f"Earned {points_awarded} points."
            notif_body = f"Congratulations! You earned {points_awarded} points!"

        RewardPointLedger.objects.create(
            tenant_id=tenant_id,
            wallet=wallet,
            user=user,
            amount=points_awarded,
            balance_after=wallet.balance,
            transaction_type=TransactionType.EARN,
            description=description,
            source_transaction=transaction_record
        ) 
        try:
            import uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import RewardEarnedEvent
            tx_id = getattr(transaction_record, 'id', None) or uuid.uuid4()
            NotificationService.handle_event(RewardEarnedEvent(
                tenant_id=tenant_id,
                recipient_id=user.id,
                entity_id=tx_id,
                context_data={
                    'title': 'Points Earned! 🎉',
                    'body': notif_body,
                    'points': points_awarded,
                    'new_balance': wallet.balance,
                    'rule_id': str(rule.id) if rule else None,
                    'rule_name': source_name,
                    'challenge_name': source_name,
                    'reward_type': 'POINTS',
                    'idempotency_key': f"points_notif:{user.id}:{tx_id}:{uuid.uuid4().hex}"
                }
            ))
        except Exception:
            pass

        return ActionExecutionResult(
            success=True,
            action_type='POINTS',
            result_data={
                'points_awarded': points_awarded,
                'base_points': base_points,
                'multiplier': multiplier,
                'new_balance': wallet.balance,
                'tier_upgraded': tier_upgraded,
                'current_tier': wallet.current_tier.name if wallet.current_tier else None
            }
        )

    @classmethod
    def _handle_badge(cls, action: Dict[str, Any], user: User, tenant_id, rule) -> ActionExecutionResult:
        badge_slug = action.get('badge_slug') or action.get('slug')
        badge_id = action.get('badge_id')

        badge = None
        if badge_id:
            badge = Badge.objects.filter(tenant_id=tenant_id, id=badge_id).first()
        elif badge_slug:
            badge = Badge.objects.filter(tenant_id=tenant_id, slug=badge_slug).first()

        if not badge:
            return ActionExecutionResult(
                success=False,
                action_type='BADGE',
                result_data={},
                error=f"Badge '{badge_slug or badge_id}' not found for tenant."
            )
 
        user_badge, created = UserBadge.objects.get_or_create(
            tenant_id=tenant_id,
            user=user,
            badge=badge,
            defaults={'source_rule': rule}
        )

        if created:
            try:
                from apps.notifications.services import NotificationService
                from apps.notifications.events import RewardEarnedEvent
                source_name = cls._resolve_rule_name(rule, action)
                badge_body = (
                    f"Congratulations! You unlocked the '{badge.name}' badge for completing '{source_name}'."
                    if source_name
                    else f"Congratulations! You unlocked the '{badge.name}' badge."
                )
                NotificationService.handle_event(RewardEarnedEvent(
                    tenant_id=tenant_id,
                    recipient_id=user.id,
                    entity_id=badge.id,
                    context_data={
                        'title': 'New Badge Unlocked! 🏆',
                        'body': badge_body,
                        'badge_id': str(badge.id),
                        'badge_name': badge.name,
                        'rule_id': str(rule.id) if rule else None,
                        'rule_name': source_name,
                        'challenge_name': source_name,
                        'reward_type': 'BADGE',
                        'idempotency_key': f"badge_notif:{user.id}:{badge.id}"
                    }
                ))
            except Exception:
                pass

        return ActionExecutionResult(
            success=True,
            action_type='BADGE',
            result_data={
                'badge_id': str(badge.id),
                'badge_name': badge.name,
                'newly_awarded': created
            }
        )

    @classmethod
    def _handle_package_credit(cls, action: Dict[str, Any], user: User, tenant_id, rule=None, transaction_record=None) -> ActionExecutionResult:
        from apps.scheduling.models import Package, PackageType, PackageGrantSource
        package_type_id = action.get('package_type_id') or action.get('package_type')
        credits = int(action.get('credits', 1))
        validity_days = int(action.get('validity_days', 30))

        package_type = None
        if package_type_id:
            package_type = PackageType.objects.filter(tenant_id=tenant_id, id=package_type_id).first()

        if not package_type: 
            package_type = PackageType.objects.filter(tenant_id=tenant_id, is_active=True).first()

        if not package_type:
            from apps.scheduling.models import Location
            loc = Location.objects.filter(tenant_id=tenant_id).first()
            if not loc:
                loc = Location.objects.create(tenant_id=tenant_id, name="Main Facility")
            package_type, _ = PackageType.objects.get_or_create(
                tenant_id=tenant_id,
                name="Reward Credit",
                defaults={
                    'location': loc,
                    'credit_count': 1,
                    'price': 0.00,
                    'validity_days': validity_days,
                    'is_active': True
                }
            )

        expires_at = timezone.now() + timezone.timedelta(days=validity_days)
        new_package = Package.objects.create(
            tenant_id=tenant_id,
            client=user,
            package_type=package_type,
            credits_remaining=credits,
            expires_at=expires_at,
            status='active',
            grant_source=PackageGrantSource.REWARD_RULE,
            is_complimentary=False,
            price=0.00
        )

        try:
            import uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import RewardEarnedEvent
            source_name = cls._resolve_rule_name(rule, action)
            credit_label = "1 free credit" if credits == 1 else f"{credits} free credits"
            if source_name:
                pkg_body = f"Congratulations! You received '{package_type.name}' ({credit_label}) for completing '{source_name}'."
            else:
                pkg_body = f"Congratulations! You received '{package_type.name}' ({credit_label})."
            NotificationService.handle_event(RewardEarnedEvent(
                tenant_id=tenant_id,
                recipient_id=user.id,
                entity_id=new_package.id,
                context_data={
                    'title': 'Free Credits / Package Unlocked! 🎁',
                    'body': pkg_body,
                    'package_id': str(new_package.id),
                    'package_name': package_type.name,
                    'credits': credits,
                    'rule_id': str(rule.id) if rule else None,
                    'rule_name': source_name,
                    'challenge_name': source_name,
                    'reward_type': action.get('type', 'PACKAGE_CREDIT').upper(),
                    'idempotency_key': f"pkg_reward_notif:{user.id}:{new_package.id}:{uuid.uuid4().hex}",
                }
            ))
        except Exception:
            pass

        return ActionExecutionResult(
            success=True,
            action_type='PACKAGE_CREDIT',
            result_data={
                'package_id': str(new_package.id),
                'credits': credits,
                'package_name': package_type.name,
                'expires_at': str(expires_at)
            }
        )

    @classmethod
    def _handle_discount_code(cls, action: Dict[str, Any], user: User, tenant_id, rule=None, transaction_record=None) -> ActionExecutionResult:
        source_name = cls._resolve_rule_name(rule, action)
        discount_name = action.get('name') or (f"{source_name} Discount" if source_name else 'Reward Discount Voucher')
        discount_code = f"RW-{secrets.token_hex(4).upper()}"
         
        catalog_item, _ = RewardCatalogItem.objects.get_or_create(
            tenant_id=tenant_id,
            name=discount_name,
            defaults={
                'item_type': 'DISCOUNT_CODE',
                'points_cost': 0,
                'description': (
                    f"Earned '{discount_name}' for completing '{source_name}'."
                    if source_name else f"Earned '{discount_name}'."
                )
            }
        )

        redemption = RewardRedemption.objects.create(
            tenant_id=tenant_id,
            user=user,
            catalog_item=catalog_item,
            points_spent=0,
            status='APPROVED',
            redemption_code=discount_code,
            notes=action.get('notes', '')
        )

        try:
            import uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import RewardEarnedEvent
            disc_body = (
                f"Congratulations! You unlocked '{discount_name}' (code: {discount_code}) for completing '{source_name}'."
                if source_name
                else f"Congratulations! You unlocked '{discount_name}' (code: {discount_code})."
            )
            NotificationService.handle_event(RewardEarnedEvent(
                tenant_id=tenant_id,
                recipient_id=user.id,
                entity_id=redemption.id,
                context_data={
                    'title': 'Discount Reward Unlocked! 🎟️',
                    'body': disc_body,
                    'discount_code': discount_code,
                    'discount_name': discount_name,
                    'rule_id': str(rule.id) if rule else None,
                    'rule_name': source_name,
                    'challenge_name': source_name,
                    'reward_type': 'DISCOUNT_CODE',
                    'idempotency_key': f"discount_notif:{user.id}:{redemption.id}:{uuid.uuid4().hex}",
                }
            ))
        except Exception:
            pass

        return ActionExecutionResult(
            success=True,
            action_type='DISCOUNT_CODE',
            result_data={
                'redemption_id': str(redemption.id),
                'discount_code': discount_code,
                'discount_name': discount_name
            }
        )

    @classmethod
    def _handle_notification(cls, action: Dict[str, Any], user: User, tenant_id, transaction_record=None, rule=None) -> ActionExecutionResult:
        import uuid
        source_name = cls._resolve_rule_name(rule, action)
        title = action.get('title', 'Reward Unlocked! 🎉')
        raw_body = (action.get('body') or '').strip()
        if raw_body and not cls._is_generic_rule_description(raw_body):
            body = raw_body
        elif source_name:
            body = f"Congratulations! You earned a reward for completing '{source_name}'."
        else:
            body = 'You earned a new reward!'
        tx_id = getattr(transaction_record, 'id', None) or uuid.uuid4()
        
        try:
            from apps.notifications.services import NotificationService
            from apps.notifications.events import RewardEarnedEvent
            
            NotificationService.handle_event(RewardEarnedEvent(
                tenant_id=tenant_id,
                recipient_id=user.id,
                entity_id=tx_id,
                context_data={
                    'title': title,
                    'body': body,
                    'rule_id': str(rule.id) if rule else None,
                    'rule_name': source_name,
                    'challenge_name': source_name,
                    'client_name': getattr(getattr(user, 'profile', None), 'first_name', user.email),
                    'idempotency_key': f"action_notif:{user.id}:{tx_id}:{uuid.uuid4().hex}"
                }
            ))
            return ActionExecutionResult(
                success=True,
                action_type='NOTIFICATION',
                result_data={'title': title, 'recipient': user.email}
            )
        except Exception as e:
            return ActionExecutionResult(
                success=False,
                action_type='NOTIFICATION',
                result_data={},
                error=f"Notification error: {str(e)}"
            )

    @classmethod
    def _handle_tier_upgrade(cls, action: Dict[str, Any], user: User, tenant_id, rule=None, transaction_record=None) -> ActionExecutionResult:
        tier_name = action.get('tier_name')
        tier = RewardTier.objects.filter(tenant_id=tenant_id, name__iexact=tier_name).first()
        if not tier:
            return ActionExecutionResult(success=False, action_type='TIER_UPGRADE', result_data={}, error=f"Tier '{tier_name}' not found.")

        wallet, _ = RewardWallet.objects.select_for_update().get_or_create(
            tenant_id=tenant_id,
            user=user,
            defaults={'balance': 0, 'lifetime_earned': 0}
        )
        wallet.current_tier = tier
        wallet.save()

        if tier.badge:
            UserBadge.objects.get_or_create(
                tenant_id=tenant_id,
                user=user,
                badge=tier.badge
            )

        try:
            import uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import RewardEarnedEvent
            source_name = cls._resolve_rule_name(rule, action)
            tier_body = (
                f"Congratulations! You reached the '{tier.name}' tier for completing '{source_name}'."
                if source_name
                else f"Congratulations! You reached the '{tier.name}' tier."
            )
            NotificationService.handle_event(RewardEarnedEvent(
                tenant_id=tenant_id,
                recipient_id=user.id,
                entity_id=tier.id,
                context_data={
                    'title': 'Tier Upgraded! ⭐',
                    'body': tier_body,
                    'tier_name': tier.name,
                    'rule_id': str(rule.id) if rule else None,
                    'rule_name': source_name,
                    'challenge_name': source_name,
                    'reward_type': 'TIER_UPGRADE',
                    'idempotency_key': f"tier_notif:{user.id}:{tier.id}:{uuid.uuid4().hex}",
                }
            ))
        except Exception:
            pass

        return ActionExecutionResult(
            success=True,
            action_type='TIER_UPGRADE',
            result_data={'tier_name': tier.name, 'multiplier': str(tier.multiplier)}
        )
