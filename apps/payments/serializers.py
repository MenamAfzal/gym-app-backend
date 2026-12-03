from rest_framework import serializers
from .models import PlatformLedger, TenantPayout, TenantSubscription, FeatureToggle

class PlatformLedgerSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlatformLedger
        fields = [
            'id', 'tenant', 'transaction_id', 'amount_gross', 
            'platform_fee', 'amount_net', 'currency', 'type', 
            'description', 'status', 'payout', 'created_at'
        ]
        read_only_fields = ['id', 'created_at']

class TenantPayoutSerializer(serializers.ModelSerializer):
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)
    requested_by_email = serializers.CharField(source='requested_by.email', read_only=True, default=None)
    reviewed_by_email = serializers.CharField(source='reviewed_by.email', read_only=True, default=None)
    ledger_entries_count = serializers.SerializerMethodField()

    class Meta:
        model = TenantPayout
        fields = [
            'id',
            'tenant',
            'tenant_name',
            'amount',
            'currency',
            'status',
            'stripe_payout_id',
            'requested_by',
            'requested_by_email',
            'reviewed_by',
            'reviewed_by_email',
            'reviewed_at',
            'paid_at',
            'notes',
            'rejection_reason',
            'failure_reason',
            'ledger_entries_count',
            'created_at',
        ]
        read_only_fields = fields

    def get_ledger_entries_count(self, obj):
        return PlatformLedger.all_objects.filter(payout=obj).count()

class TenantSubscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = TenantSubscription
        fields = ['id', 'tenant', 'plan_name', 'stripe_subscription_id', 'status', 'current_period_end', 'created_at']
        read_only_fields = ['id', 'created_at']

class FeatureToggleSerializer(serializers.ModelSerializer):
    class Meta:
        model = FeatureToggle
        fields = ['id', 'tenant', 'feature_name', 'is_enabled', 'stripe_price_id', 'created_at']
        read_only_fields = ['id', 'created_at']
