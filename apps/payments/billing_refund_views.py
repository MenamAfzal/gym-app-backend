from collections import OrderedDict
from decimal import Decimal

from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import HasAppPermission

from apps.payments.billing_refund_service import (
    approve_billing_refund,
    get_refund_window_days,
    is_payment_within_refund_window,
    reject_billing_refund,
    submit_billing_refund_request,
    super_admin_direct_refund,
)
from apps.payments.models import BillingPayment, BillingRefundRequest
from apps.payments.payout_views import (
    IsGymOwnerOrPlatformAdmin,
    IsPlatformAdmin,
    _resolve_tenant,
)


class BillingRefundRequestSerializer(serializers.ModelSerializer):
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)
    plan_name = serializers.CharField(source='billing_payment.plan_name', read_only=True)
    payment_amount = serializers.DecimalField(
        source='billing_payment.amount',
        max_digits=10,
        decimal_places=2,
        read_only=True,
    )
    payment_paid_at = serializers.DateTimeField(source='billing_payment.paid_at', read_only=True)
    requested_by_email = serializers.CharField(source='requested_by.email', read_only=True, default=None)
    reviewed_by_email = serializers.CharField(source='reviewed_by.email', read_only=True, default=None)

    class Meta:
        model = BillingRefundRequest
        fields = [
            'id',
            'tenant',
            'tenant_name',
            'billing_payment',
            'plan_name',
            'payment_amount',
            'payment_paid_at',
            'requested_by',
            'requested_by_email',
            'requested_amount',
            'approved_amount',
            'currency',
            'reason',
            'status',
            'reviewed_by',
            'reviewed_by_email',
            'reviewed_at',
            'processed_at',
            'admin_notes',
            'rejection_reason',
            'failure_reason',
            'stripe_refund_id',
            'created_at',
        ]
        read_only_fields = fields


class BillingPaymentSerializer(serializers.ModelSerializer):
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)
    billing_plan_slug = serializers.CharField(source='billing_plan.slug', read_only=True, default=None)
    subscription_status = serializers.CharField(source='subscription.status', read_only=True, default=None)
    refundable_amount = serializers.SerializerMethodField()
    is_refund_eligible = serializers.SerializerMethodField()
    refunds = serializers.SerializerMethodField()

    class Meta:
        model = BillingPayment
        fields = [
            'id',
            'tenant',
            'tenant_name',
            'subscription',
            'subscription_status',
            'billing_plan',
            'billing_plan_slug',
            'plan_name',
            'features_snapshot',
            'amount',
            'refunded_amount',
            'refundable_amount',
            'currency',
            'status',
            'billing_period_start',
            'billing_period_end',
            'billing_month',
            'paid_at',
            'stripe_invoice_id',
            'stripe_payment_intent_id',
            'description',
            'is_refund_eligible',
            'refunds',
            'created_at',
        ]
        read_only_fields = fields

    def get_refundable_amount(self, obj):
        return str(obj.refundable_amount)

    def get_is_refund_eligible(self, obj):
        if obj.status == BillingPayment.StatusChoices.FAILED or obj.refundable_amount <= Decimal('0.00'):
            return False
        if not is_payment_within_refund_window(obj):
            return False
        refunds = self._get_refunds_for_payment(obj)
        has_open = any(
            r.status in (BillingRefundRequest.StatusChoices.PENDING, BillingRefundRequest.StatusChoices.PROCESSING)
            for r in refunds
        )
        return not has_open

    def _get_refunds_for_payment(self, obj):
        refunds_map = self.context.get('refunds_map')
        if refunds_map is not None:
            return refunds_map.get(obj.id, [])
        return list(BillingRefundRequest.all_objects.filter(billing_payment=obj).order_by('-created_at'))

    def get_refunds(self, obj):
        refunds = self._get_refunds_for_payment(obj)
        return BillingRefundRequestSerializer(refunds, many=True).data


def _serialize_payments_grouped(payments_qs):
    payments = list(payments_qs)
    payment_ids = [p.id for p in payments]
    refunds_map = {}
    if payment_ids:
        for rr in BillingRefundRequest.all_objects.select_related(
            'tenant', 'billing_payment', 'requested_by', 'reviewed_by'
        ).filter(billing_payment_id__in=payment_ids).order_by('-created_at'):
            refunds_map.setdefault(rr.billing_payment_id, []).append(rr)

    serialized = BillingPaymentSerializer(
        payments,
        many=True,
        context={'refunds_map': refunds_map},
    ).data

    monthly_map = OrderedDict()
    total_paid = Decimal('0.00')
    total_refunded = Decimal('0.00')

    for item in serialized:
        month_key = item['billing_month'] or 'unknown'
        amt = Decimal(str(item['amount']))
        ref = Decimal(str(item['refunded_amount']))
        total_paid += amt
        total_refunded += ref
        group = monthly_map.setdefault(
            month_key,
            {
                'month': month_key,
                'total_paid': Decimal('0.00'),
                'total_refunded': Decimal('0.00'),
                'payment_count': 0,
                'payments': [],
            },
        )
        group['total_paid'] += amt
        group['total_refunded'] += ref
        group['payment_count'] += 1
        group['payments'].append(item)

    monthly_groups = [
        {
            'month': g['month'],
            'total_paid': str(g['total_paid'].quantize(Decimal('0.01'))),
            'total_refunded': str(g['total_refunded'].quantize(Decimal('0.01'))),
            'payment_count': g['payment_count'],
            'payments': g['payments'],
        }
        for g in monthly_map.values()
    ]

    return {
        'refund_window_days': get_refund_window_days(),
        'summary': {
            'total_paid': str(total_paid.quantize(Decimal('0.01'))),
            'total_refunded': str(total_refunded.quantize(Decimal('0.01'))),
            'payment_count': len(serialized),
        },
        'monthly_groups': monthly_groups,
        'payments': serialized,
    }


class TenantBillingPaymentsView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        tenant = _resolve_tenant(request)
        qs = BillingPayment.all_objects.select_related(
            'tenant', 'billing_plan', 'subscription'
        ).filter(tenant=tenant).order_by('-paid_at', '-created_at')

        month = request.query_params.get('month')
        if month:
            qs = qs.filter(billing_month=month.strip())
        year = request.query_params.get('year')
        if year:
            qs = qs.filter(billing_month__startswith=f'{year.strip()}-')
        status_param = request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param.strip())

        return Response(_serialize_payments_grouped(qs), status=status.HTTP_200_OK)


class CanRequestBillingRefund(IsGymOwnerOrPlatformAdmin):
    def has_permission(self, request, view):
        if super().has_permission(request, view):
            return True
        user = getattr(request, 'user', None)
        if user and user.is_authenticated and getattr(user, 'role', None) == 'gym_manager':
            from apps.users.permission_service import PermissionService
            return PermissionService.has_permission(user, 'payments', 'refunds', 'create')
        return False


class TenantBillingRefundRequestCreateView(APIView):
    permission_classes = [CanRequestBillingRefund]

    def post(self, request, payment_id):
        tenant = _resolve_tenant(request)
        reason = request.data.get('reason', '')
        requested_amount = request.data.get('requested_amount')
        refund_req = submit_billing_refund_request(
            tenant,
            payment_id,
            requested_by=request.user,
            reason=reason,
            requested_amount=requested_amount,
        )
        return Response(BillingRefundRequestSerializer(refund_req).data, status=status.HTTP_201_CREATED)


class TenantBillingRefundRequestListView(APIView):
    permission_app = 'payments'
    permission_resource = 'refunds'
    permission_classes = [permissions.IsAuthenticated, HasAppPermission]

    def get(self, request):
        tenant = _resolve_tenant(request)
        qs = BillingRefundRequest.all_objects.select_related(
            'tenant', 'billing_payment', 'requested_by', 'reviewed_by'
        ).filter(tenant=tenant).order_by('-created_at')
        status_param = request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param.strip())
        return Response(BillingRefundRequestSerializer(qs, many=True).data, status=status.HTTP_200_OK)


class AdminBillingRefundReviewViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = BillingRefundRequestSerializer

    def get_queryset(self):
        qs = BillingRefundRequest.all_objects.select_related(
            'tenant', 'billing_payment', 'requested_by', 'reviewed_by'
        ).order_by('-created_at')
        tenant_id = self.request.query_params.get('tenant_id')
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def retrieve(self, request, *args, **kwargs):
        refund_req = self.get_object()
        data = self.get_serializer(refund_req).data
        data['billing_payment_details'] = BillingPaymentSerializer(refund_req.billing_payment).data
        return Response(data)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        refund_amount = request.data.get('refund_amount')
        admin_notes = request.data.get('admin_notes', '')
        refund_req = approve_billing_refund(
            pk,
            admin_user=request.user,
            refund_amount=refund_amount,
            admin_notes=admin_notes,
        )
        http_status = (
            status.HTTP_200_OK
            if refund_req.status == BillingRefundRequest.StatusChoices.REFUNDED
            else status.HTTP_502_BAD_GATEWAY
        )
        return Response(self.get_serializer(refund_req).data, status=http_status)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        reason = request.data.get('rejection_reason') or request.data.get('reason') or ''
        refund_req = reject_billing_refund(
            pk,
            admin_user=request.user,
            rejection_reason=reason,
        )
        return Response(self.get_serializer(refund_req).data, status=status.HTTP_200_OK)


class AdminBillingPaymentListView(APIView):
    permission_classes = [IsPlatformAdmin]

    def get(self, request):
        qs = BillingPayment.all_objects.select_related(
            'tenant', 'billing_plan', 'subscription'
        ).order_by('-paid_at', '-created_at')
        tenant_id = request.query_params.get('tenant_id')
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        month = request.query_params.get('month')
        if month:
            qs = qs.filter(billing_month=month.strip())
        status_param = request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param.strip())
        return Response(_serialize_payments_grouped(qs), status=status.HTTP_200_OK)


class AdminBillingDirectRefundView(APIView):
    permission_classes = [IsPlatformAdmin]

    def post(self, request, payment_id):
        reason = request.data.get('reason', '')
        refund_amount = request.data.get('refund_amount')
        admin_notes = request.data.get('admin_notes', '')
        refund_req = super_admin_direct_refund(
            payment_id,
            admin_user=request.user,
            reason=reason,
            refund_amount=refund_amount,
            admin_notes=admin_notes,
        )
        http_status = (
            status.HTTP_200_OK
            if refund_req.status == BillingRefundRequest.StatusChoices.REFUNDED
            else status.HTTP_502_BAD_GATEWAY
        )
        return Response(BillingRefundRequestSerializer(refund_req).data, status=http_status)
