"""
Reward Engine Serializers

Comprehensive, optimized serializers for Admin rule configuration and Client wallet/catalog UX.
Prevents N+1 queries through queryset-level annotations and select_related bindings.
"""
from rest_framework import serializers
from apps.rewards.models import (
    RewardProgram, RewardRule, RewardRuleVersion, Badge, RewardTier,
    RewardWallet, RewardPointLedger, UserBadge, UserStreak,
    RewardCatalogItem, RewardRedemption, RewardTransaction, CatalogItemType
)
from apps.scheduling.models import PackageType
from apps.localization.mixins import LocalizedModelSerializerMixin


class RewardProgramSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    rules_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = RewardProgram
        fields = [
            'id', 'name', 'program_type', 'description', 'status',
            'start_date', 'end_date', 'metadata', 'rules_count',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'rules_count']


class RewardRuleVersionSerializer(serializers.ModelSerializer):
    created_by_email = serializers.ReadOnlyField(source='created_by.email')

    class Meta:
        model = RewardRuleVersion
        fields = [
            'id', 'version', 'trigger_config_snapshot', 'conditions_snapshot',
            'actions_snapshot', 'change_summary', 'created_by_email', 'created_at'
        ]


class RewardRuleSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    program = serializers.PrimaryKeyRelatedField(queryset=RewardProgram.all_objects.all())
    program_name = serializers.ReadOnlyField(source='program.name')
    versions = RewardRuleVersionSerializer(many=True, read_only=True)

    class Meta:
        model = RewardRule
        fields = [
            'id', 'program', 'program_name', 'name', 'description',
            'event_type', 'status', 'version', 'trigger_config',
            'conditions', 'actions', 'max_executions_per_user',
            'max_executions_per_period', 'period_window_days',
            'priority', 'versions', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'version', 'created_at', 'updated_at', 'versions']

    def update(self, instance, validated_data):
        # Auto-increment version if configuration changes
        config_fields = ['trigger_config', 'conditions', 'actions', 'event_type']
        has_config_change = any(f in validated_data for f in config_fields)
        
        if has_config_change:
            instance.version += 1

        return super().update(instance, validated_data)


import os
from django.conf import settings
from apps.core.tenants.context import get_current_request


class BadgeSerializer(serializers.ModelSerializer):
    awarded_count = serializers.IntegerField(read_only=True, default=0)
    image = serializers.ImageField(required=False, allow_null=True)
    file = serializers.ImageField(required=False, write_only=True, allow_null=True)

    class Meta:
        model = Badge
        fields = [
            'id', 'name', 'slug', 'description', 'image', 'file', 'icon_url',
            'category', 'is_active', 'awarded_count', 'created_at'
        ]
        read_only_fields = ['id', 'created_at', 'awarded_count']

    def to_internal_value(self, data): 
        if hasattr(data, 'copy') and hasattr(data, 'get'):
            if data.get('file') and not data.get('image'):
                data = data.copy()
                data['image'] = data.get('file')
        elif isinstance(data, dict):
            if data.get('file') and not data.get('image'):
                data = dict(data)
                data['image'] = data.get('file')
        ret = super().to_internal_value(data)
        if 'file' in ret and not ret.get('image'):
            ret['image'] = ret.pop('file')
        elif 'file' in ret:
            ret.pop('file')
        return ret

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        request = self.context.get('request') or get_current_request()

        def _make_absolute(url):
            if not url:
                return None
            url_str = str(url).strip()
            if not url_str:
                return None 
            if url_str.startswith('http://') or url_str.startswith('https://'):
                return url_str
            if request and hasattr(request, 'build_absolute_uri'):
                try:
                    return request.build_absolute_uri(url_str)
                except Exception:
                    pass 
            fallback = getattr(settings, 'BACKEND_URL', None) or getattr(settings, 'FRONTEND_URL', None) or os.environ.get('BASE_URL') or os.environ.get('FRONTEND_URL')
            if fallback and url_str.startswith('/'):
                return f"{fallback.rstrip('/')}{url_str}"
            return url_str

        if instance.image:
            try:
                ret['image'] = _make_absolute(instance.image.url)
            except Exception:
                if ret.get('image'):
                    ret['image'] = _make_absolute(ret['image'])
        elif ret.get('image'):
            ret['image'] = _make_absolute(ret['image'])
 
        if instance.image:
            try:
                ret['icon_url'] = _make_absolute(instance.image.url)
            except Exception:
                if ret.get('icon_url'):
                    ret['icon_url'] = _make_absolute(ret['icon_url'])
        elif ret.get('icon_url'):
            ret['icon_url'] = _make_absolute(ret['icon_url'])

        return ret


class RewardTierSerializer(serializers.ModelSerializer):
    program = serializers.PrimaryKeyRelatedField(queryset=RewardProgram.all_objects.all())
    program_name = serializers.ReadOnlyField(source='program.name')
    badge = serializers.PrimaryKeyRelatedField(queryset=Badge.all_objects.all(), required=False, allow_null=True)
    badge_name = serializers.ReadOnlyField(source='badge.name')
    badge_details = BadgeSerializer(source='badge', read_only=True)

    class Meta:
        model = RewardTier
        fields = [
            'id', 'program', 'program_name', 'name', 'threshold_points', 'multiplier',
            'perks_description', 'badge', 'badge_id', 'badge_name', 'badge_details',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'program_name', 'badge_name', 'badge_details']

    def to_internal_value(self, data):
        if hasattr(data, 'copy') and hasattr(data, 'get'):
            data = data.copy()
        elif isinstance(data, dict):
            data = dict(data)
 
        if 'badge_id' in data and not data.get('badge'):
            data['badge'] = data.get('badge_id')
        data.pop('badge_id', None)
 
        if 'badge' in data and data['badge'] in ('', 'null', 'None', None):
            data['badge'] = None

        if 'program' in data and data['program'] in ('', 'null', 'None', None):
            data['program'] = None

        return super().to_internal_value(data)

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        badge_uuid = str(instance.badge_id) if instance.badge_id else None
        ret['badge'] = badge_uuid
        ret['badge_id'] = badge_uuid
        ret['badge_name'] = instance.badge.name if instance.badge else None
        ret['program_name'] = instance.program.name if instance.program else None
        return ret

    def validate(self, attrs):
        request = self.context.get('request') or get_current_request()
        tenant = None
        if request:
            try:
                from apps.rewards.views import get_request_tenant
                tenant = get_request_tenant(request)
            except Exception:
                tenant = getattr(request, 'tenant', None)
        if not tenant and hasattr(self, 'instance') and self.instance:
            tenant = getattr(self.instance, 'tenant', None)

        program = attrs.get('program') or (getattr(self.instance, 'program', None) if hasattr(self, 'instance') else None)
        if not tenant and program and hasattr(program, 'tenant'):
            tenant = program.tenant

        badge = attrs.get('badge')
        if badge:
            if tenant and hasattr(badge, 'tenant_id') and badge.tenant_id != tenant.id:
                raise serializers.ValidationError({
                    'badge': "Selected badge does not exist or belong to this gym."
                })
            if program and hasattr(badge, 'tenant_id') and hasattr(program, 'tenant_id') and badge.tenant_id != program.tenant_id:
                raise serializers.ValidationError({
                    'badge': "Selected badge does not exist or belong to this gym."
                })

        if program and tenant and hasattr(program, 'tenant_id') and program.tenant_id != tenant.id:
            raise serializers.ValidationError({
                'program': "Selected program does not exist or belong to this gym."
            })

        return super().validate(attrs)


class RewardCatalogItemSerializer(serializers.ModelSerializer):
    package_type_name = serializers.ReadOnlyField(source='package_type.name')
    package_type = serializers.PrimaryKeyRelatedField(
        queryset=PackageType.all_objects.all(),
        required=False,
        allow_null=True
    )

    class Meta:
        model = RewardCatalogItem
        fields = [
            'id', 'name', 'description', 'points_cost', 'item_type',
            'stock_quantity', 'is_active', 'image', 'image_url', 'package_type',
            'package_type_name', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']

    def to_internal_value(self, data):
        if hasattr(data, 'copy'):
            data = data.copy()
        else:
            data = dict(data)
        if 'file' in data and 'image' not in data:
            data['image'] = data.pop('file')
        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        target_item_type = attrs.get('item_type')
        if not target_item_type and self.instance:
            target_item_type = self.instance.item_type

        package_bearing = [
            CatalogItemType.FREE_CLASS,
            CatalogItemType.PACKAGE_CREDIT,
            getattr(CatalogItemType, 'FREE_PACKAGE', 'FREE_PACKAGE')
        ]
        if target_item_type and target_item_type not in package_bearing:
            attrs['package_type'] = None

        return attrs

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        package_bearing = [
            CatalogItemType.FREE_CLASS,
            CatalogItemType.PACKAGE_CREDIT,
            getattr(CatalogItemType, 'FREE_PACKAGE', 'FREE_PACKAGE')
        ]
        if instance.item_type not in package_bearing:
            ret['package_type'] = None
            ret['package_type_name'] = None
        return ret

    def validate_stock_quantity(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Stock quantity cannot be negative.")
        return value


class RewardPointLedgerSerializer(serializers.ModelSerializer):
    class Meta:
        model = RewardPointLedger
        fields = [
            'id', 'amount', 'balance_after', 'transaction_type',
            'description', 'created_at'
        ]
        read_only_fields = fields


class UserBadgeSerializer(serializers.ModelSerializer):
    badge = BadgeSerializer(read_only=True)

    class Meta:
        model = UserBadge
        fields = ['id', 'badge', 'earned_at']
        read_only_fields = fields


class UserStreakSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserStreak
        fields = ['id', 'activity_type', 'current_streak', 'longest_streak', 'last_activity_date']
        read_only_fields = fields


def _resolve_wallet_user_name(user):
    if not user:
        return ""
    profile = getattr(user, 'profile', None)
    if profile:
        p_first = (getattr(profile, 'first_name', '') or '').strip()
        p_last = (getattr(profile, 'last_name', '') or '').strip()
        p_full = f"{p_first} {p_last}".strip()
        if p_full:
            return p_full
        p_nick = (getattr(profile, 'nickname', '') or '').strip()
        if p_nick:
            return p_nick
    u_full = (user.get_full_name() or '').strip()
    if u_full:
        return u_full
    return user.email or ""


class RewardWalletSerializer(serializers.ModelSerializer):
    current_tier_name = serializers.ReadOnlyField(source='current_tier.name')
    current_tier_multiplier = serializers.ReadOnlyField(source='current_tier.multiplier')
    user_email = serializers.ReadOnlyField(source='user.email')
    user_name = serializers.SerializerMethodField()
    member_name = serializers.SerializerMethodField()
    badges = serializers.SerializerMethodField()
    badges_count = serializers.SerializerMethodField()

    class Meta:
        model = RewardWallet
        fields = [
            'id', 'user', 'user_email', 'user_name', 'member_name',
            'balance', 'lifetime_earned', 'lifetime_redeemed',
            'current_tier', 'current_tier_name', 'current_tier_multiplier',
            'badges', 'badges_count', 'updated_at',
        ]
        read_only_fields = [f for f in fields if f != 'balance']

    def get_user_name(self, obj):
        return _resolve_wallet_user_name(obj.user)

    def get_member_name(self, obj):
        return _resolve_wallet_user_name(obj.user)

    def _get_user_badges(self, obj):
        if not obj.user_id:
            return []
        prefetched = getattr(obj.user, 'tenant_earned_badges', None)
        if prefetched is not None:
            return prefetched
        return list(
            UserBadge.all_objects
            .filter(tenant_id=obj.tenant_id, user_id=obj.user_id)
            .select_related('badge')
            .order_by('-earned_at')
        )

    def get_badges(self, obj):
        request = self.context.get('request')
        results = []
        for ub in self._get_user_badges(obj):
            badge = ub.badge
            if not badge:
                continue
            image_url = None
            if badge.image:
                try:
                    image_url = request.build_absolute_uri(badge.image.url) if request else badge.image.url
                except Exception:
                    image_url = None
            results.append({
                'id': str(ub.id),
                'badge_id': str(badge.id),
                'name': badge.name,
                'slug': badge.slug,
                'description': badge.description,
                'category': badge.category,
                'icon_url': badge.icon_url or image_url or '',
                'image': image_url,
                'earned_at': ub.earned_at.isoformat() if ub.earned_at else None,
            })
        return results

    def get_badges_count(self, obj):
        return len(self._get_user_badges(obj))


class RewardRedemptionSerializer(serializers.ModelSerializer):
    catalog_item_name = serializers.ReadOnlyField(source='catalog_item.name')
    user_email = serializers.ReadOnlyField(source='user.email')
    user_name = serializers.SerializerMethodField()
    fulfilled_by_email = serializers.ReadOnlyField(source='fulfilled_by.email')
    granted_package_name = serializers.ReadOnlyField(source='granted_package.package_type.name')

    class Meta:
        model = RewardRedemption
        fields = [
            'id', 'user', 'user_email', 'user_name', 'catalog_item', 'catalog_item_name',
            'points_spent', 'status', 'redemption_code', 'fulfilled_by_email',
            'fulfilled_at', 'granted_package', 'granted_package_name', 'notes', 'created_at'
        ]
        read_only_fields = [
            'id', 'user', 'user_email', 'user_name', 'catalog_item_name', 'points_spent',
            'redemption_code', 'fulfilled_by_email', 'fulfilled_at', 'granted_package',
            'granted_package_name', 'created_at'
        ]

    def get_user_name(self, obj):
        if obj.user:
            return obj.user.get_full_name() or obj.user.email
        return ""


class RedemptionCreateSerializer(serializers.Serializer):
    catalog_item_id = serializers.UUIDField(required=True)
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class RedemptionCodeActionSerializer(serializers.Serializer):
    code = serializers.CharField(required=True, max_length=50, trim_whitespace=True)
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class PointsAdjustmentSerializer(serializers.Serializer):
    user_id = serializers.UUIDField(required=True)
    amount = serializers.IntegerField(required=True)
    reason = serializers.CharField(required=True, max_length=255)


class RewardTransactionSerializer(serializers.ModelSerializer):
    rule_name = serializers.ReadOnlyField(source='rule.name')
    user_email = serializers.ReadOnlyField(source='user.email')
    user_name = serializers.SerializerMethodField()
    member_name = serializers.SerializerMethodField()

    class Meta:
        model = RewardTransaction
        fields = [
            'id', 'user', 'user_email', 'user_name', 'member_name',
            'rule_name', 'rule_version', 'action_type',
            'action_payload', 'result_status', 'result_data', 'milestone_key',
            'created_at'
        ]
        read_only_fields = fields

    def get_user_name(self, obj):
        return _resolve_wallet_user_name(obj.user)

    def get_member_name(self, obj):
        return _resolve_wallet_user_name(obj.user)
