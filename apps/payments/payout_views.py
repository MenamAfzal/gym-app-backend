from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.payments.models import PlatformLedger, TenantPayout
from apps.payments.payout_service import (
    approve_payout,
    create_express_dashboard_link,
    get_connect_account_status,
    get_tenant_payout_balance,
    reject_payout,
    request_payout,
)
from apps.core.permissions import HasAppPermission
from apps.payments.serializers import PlatformLedgerSerializer, TenantPayoutSerializer
from apps.users.models import UserRole


class IsGymOwnerOrPlatformAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return getattr(user, 'role', None) in (UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN)


class IsPlatformAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        return bool(user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN)


def _resolve_tenant(request):
    tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
    if not tenant:
        raise PermissionDenied('Tenant context is required.')
    return tenant


class StripeConnectStatusView(APIView):
    permission_app = 'payments'
    permission_resource = 'gateways'
    permission_classes = [permissions.IsAuthenticated, HasAppPermission]

    def get(self, request):
        tenant = _resolve_tenant(request)
        try:
            data = get_connect_account_status(tenant)
            return Response(data, status=status.HTTP_200_OK)
        except Exception as exc:
            return Response({'error': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)


class StripeConnectDashboardLinkView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def post(self, request):
        tenant = _resolve_tenant(request)
        data = create_express_dashboard_link(tenant)
        return Response(data, status=status.HTTP_200_OK)


class TenantPayoutBalanceView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        tenant = _resolve_tenant(request)
        balance = get_tenant_payout_balance(tenant)
        try:
            connect_status = get_connect_account_status(tenant)
        except Exception as exc:
            connect_status = {
                'is_connected': False,
                'stripe_account_id': tenant.stripe_account_id,
                'payouts_enabled': False,
                'error': str(exc),
            }
        balance['stripe_connect'] = connect_status
        return Response(balance, status=status.HTTP_200_OK)


class TenantPayoutRequestView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def post(self, request):
        tenant = _resolve_tenant(request)
        notes = request.data.get('notes', '')
        payout = request_payout(tenant, requested_by=request.user, notes=notes)
        return Response(TenantPayoutSerializer(payout).data, status=status.HTTP_201_CREATED)


class AdminPayoutReviewViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = TenantPayoutSerializer

    def get_queryset(self):
        qs = TenantPayout.all_objects.select_related('tenant', 'requested_by', 'reviewed_by').order_by('-created_at')
        status_filter = self.request.query_params.get('status')
        if status_filter:
            qs = qs.filter(status=status_filter)
        tenant_id = self.request.query_params.get('tenant_id')
        if tenant_id:
            qs = qs.filter(tenant_id=tenant_id)
        return qs

    def retrieve(self, request, *args, **kwargs):
        payout = self.get_object()
        data = self.get_serializer(payout).data
        data['ledger_entries'] = PlatformLedgerSerializer(
            PlatformLedger.all_objects.filter(payout=payout).order_by('-created_at'),
            many=True,
        ).data
        return Response(data)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve(self, request, pk=None):
        payout = approve_payout(pk, admin_user=request.user)
        http_status = (
            status.HTTP_200_OK
            if payout.status == TenantPayout.StatusChoices.PAID
            else status.HTTP_502_BAD_GATEWAY
        )
        return Response(self.get_serializer(payout).data, status=http_status)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject(self, request, pk=None):
        reason = request.data.get('rejection_reason') or request.data.get('reason') or ''
        payout = reject_payout(pk, admin_user=request.user, rejection_reason=reason)
        return Response(self.get_serializer(payout).data, status=status.HTTP_200_OK)
