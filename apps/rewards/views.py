"""
Reward Engine Views & ViewSets

Separates Business Admin configuration/fulfillment endpoints from Client-facing
wallet and redemption interactions.
Highly optimized with query annotations and eager joins to eliminate N+1 queries.
Provides uniform pagination, filtering, search, and sorting across all tabs.
"""
from collections import OrderedDict
from rest_framework import viewsets, status, mixins, parsers, filters
from rest_framework.views import APIView
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework import permissions
from rest_framework.pagination import PageNumberPagination
from django.db.models import Sum, Count, Q, Max
from django.core.exceptions import ValidationError as DjangoValidationError
from django.conf import settings
import urllib.parse

from apps.rewards.models import (
    RewardProgram, RewardRule, Badge, RewardTier,
    RewardWallet, RewardPointLedger, UserBadge, UserStreak,
    RewardCatalogItem, RewardRedemption, RewardTransaction,
    RewardRuleVersion, ProcessedRewardEvent, RedemptionStatus
)
from apps.rewards.serializers import (
    RewardProgramSerializer, RewardRuleSerializer, BadgeSerializer,
    RewardTierSerializer, RewardCatalogItemSerializer, RewardPointLedgerSerializer,
    UserBadgeSerializer, UserStreakSerializer, RewardWalletSerializer,
    RewardRedemptionSerializer, RedemptionCreateSerializer, PointsAdjustmentSerializer,
    RewardTransactionSerializer, RewardRuleVersionSerializer
)
from apps.rewards.permissions import (
    IsRewardAdminOrManager, IsRewardStaffOrAdmin, IsRewardClient
)
from apps.rewards.services import (
    RewardWalletService, RewardRedemptionService
)
from apps.users.models import User, UserRole
from apps.core.tenants.context import get_current_tenant


class RewardPagination(PageNumberPagination):
    """
    Standard pagination class for all Reward Engine tabs & listings.
    Default page size: 20 records.
    Supports ?page=N, ?page_size=M, and ?pagination=false bypass.
    """
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 1000

    def paginate_queryset(self, queryset, request, view=None):
        if request.query_params.get('pagination', '').lower() in ['false', '0', 'no']:
            return None
        return super().paginate_queryset(queryset, request, view)

    def get_paginated_response(self, data):
        return Response(OrderedDict([
            ('count', self.page.paginator.count),
            ('total_pages', self.page.paginator.num_pages),
            ('current_page', self.page.number),
            ('page_size', self.get_page_size(self.request)),
            ('next', self.get_next_link()),
            ('previous', self.get_previous_link()),
            ('results', data),
        ]))


def get_request_tenant(request):
    """
    Robust tenant resolver that checks:
    1. request.tenant (set by middleware)
    2. Header: X-Tenant-Id / X-Tenant-ID
    3. request.data: tenant or tenant_id
    4. request.user.tenant
    5. active contextvars get_current_tenant()
    6. Platform admin fallback to first active tenant
    """
    tenant = getattr(request, 'tenant', None)
    if not tenant:
        header_tenant_id = (
            request.headers.get('X-Tenant-Id')
            or request.headers.get('X-Tenant-ID')
            or request.META.get('HTTP_X_TENANT_ID')
        )
        if not header_tenant_id and hasattr(request, 'data') and hasattr(request.data, 'get'):
            header_tenant_id = request.data.get('tenant') or request.data.get('tenant_id')

        if header_tenant_id:
            try:
                from apps.core.tenants.models import Tenant
                tenant = Tenant.objects.filter(id=header_tenant_id).first()
            except Exception:
                pass

    if not tenant and getattr(request, 'user', None) and getattr(request.user, 'tenant', None):
        tenant = request.user.tenant

    if not tenant:
        tenant = get_current_tenant()

    if not tenant and getattr(request, 'user', None) and getattr(request.user, 'role', '') == UserRole.PLATFORM_ADMIN:
        from apps.core.tenants.models import Tenant
        tenant = Tenant.objects.filter(is_active=True).first()

    return tenant


# ==============================================================================
# BUSINESS / ADMIN VIEWSETS
# ==============================================================================

class AdminRewardProgramViewSet(viewsets.ModelViewSet):
    """
    CRUD management for tenant reward programs.
    Annotates rules_count to eliminate N+1 queries.
    """
    serializer_class = RewardProgramSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'program_type']
    ordering_fields = ['name', 'status', 'program_type', 'created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardProgram.all_objects.filter(tenant=tenant).annotate(rules_count=Count('rules'))
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def perform_create(self, serializer):
        tenant = get_request_tenant(self.request)
        serializer.save(tenant=tenant)

    @action(detail=True, methods=['post'], url_path='toggle-status')
    def toggle_status(self, request, pk=None):
        program = self.get_object()
        new_status = request.data.get('status')
        if new_status not in ['draft', 'active', 'paused', 'archived']:
            return Response({'error': 'Invalid status choice.'}, status=status.HTTP_400_BAD_REQUEST)

        program.status = new_status
        program.save(update_fields=['status'])
        return Response({'id': str(program.id), 'status': program.status})


class AdminRewardRuleViewSet(viewsets.ModelViewSet):
    """
    CRUD management for dynamic reward rules.
    Eagerly loads program and version snapshots.
    """
    serializer_class = RewardRuleSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'event_type', 'program__name']
    ordering_fields = ['name', 'status', 'event_type', 'priority', 'created_at', 'updated_at']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardRule.all_objects.filter(tenant=tenant).select_related('program').prefetch_related('versions', 'versions__created_by')
        event_type = self.request.query_params.get('event_type')
        status_param = self.request.query_params.get('status')
        program_id = self.request.query_params.get('program_id')

        if event_type:
            qs = qs.filter(event_type=event_type)
        if status_param:
            qs = qs.filter(status=status_param)
        if program_id:
            qs = qs.filter(program_id=program_id)

        return qs

    def perform_create(self, serializer):
        tenant = get_request_tenant(self.request)
        serializer.save(tenant=tenant, created_by=self.request.user)

    @action(detail=True, methods=['post'], url_path='toggle-status')
    def toggle_status(self, request, pk=None):
        rule = self.get_object()
        new_status = request.data.get('status')
        if new_status not in ['draft', 'active', 'paused', 'archived']:
            return Response({'error': 'Invalid status choice.'}, status=status.HTTP_400_BAD_REQUEST)

        rule.status = new_status
        rule.save(update_fields=['status'])
        return Response({'id': str(rule.id), 'status': rule.status})


class AdminRewardRuleVersionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Read-only view for historical rule versions.
    """
    serializer_class = RewardRuleVersionSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'event_type', 'change_summary']
    ordering_fields = ['version', 'created_at']
    ordering = ['-version']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardRuleVersion.all_objects.filter(rule__tenant=tenant).select_related('created_by')
        
        rule_id = self.request.query_params.get('rule_id')
        if rule_id:
            qs = qs.filter(rule_id=rule_id)
            
        return qs


class AdminBadgeViewSet(viewsets.ModelViewSet):
    """
    CRUD management for tenant achievement badges.
    Supports JSON and multipart/form-data for direct badge image uploads.
    Annotates awarded_count to eliminate N+1 queries.
    """
    serializer_class = BadgeSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'category', 'slug']
    ordering_fields = ['name', 'category', 'is_active', 'created_at']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = Badge.all_objects.filter(tenant=tenant).annotate(awarded_count=Count('awarded_users'))
        category = self.request.query_params.get('category')
        is_active = self.request.query_params.get('is_active')
        if category:
            qs = qs.filter(category=category)
        if is_active is not None and is_active != '':
            if is_active.lower() in ['true', '1']:
                qs = qs.filter(is_active=True)
            elif is_active.lower() in ['false', '0']:
                qs = qs.filter(is_active=False)
        return qs

    def perform_create(self, serializer):
        tenant = get_request_tenant(self.request)
        serializer.save(tenant=tenant)

    @action(detail=True, methods=['post'], url_path='upload-image', parser_classes=[parsers.MultiPartParser, parsers.FormParser])
    def upload_image(self, request, pk=None):
        """
        Dedicated endpoint to upload or update a badge image.
        Accepts 'image' or 'file' in multipart form data.
        """
        badge = self.get_object()
        image_file = request.FILES.get('image') or request.FILES.get('file')
        if not image_file:
            return Response(
                {'error': 'No image file provided. Please attach a file under the "image" or "file" field.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        badge.image = image_file
        badge.save(update_fields=['image'])
        try:
            badge.icon_url = request.build_absolute_uri(badge.image.url)
            badge.save(update_fields=['icon_url'])
        except Exception:
            pass

        return Response(BadgeSerializer(badge, context={'request': request}).data)


class AdminRewardTierViewSet(viewsets.ModelViewSet):
    """
    CRUD management for VIP / Loyalty tiers.
    Eagerly joins badge and program.
    """
    serializer_class = RewardTierSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'perks_description', 'program__name', 'badge__name']
    ordering_fields = ['name', 'threshold_points', 'multiplier', 'created_at']
    ordering = ['threshold_points', 'name']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardTier.all_objects.filter(tenant=tenant).select_related('badge', 'program')
        program_id = self.request.query_params.get('program_id')
        if program_id:
            qs = qs.filter(program_id=program_id)
        badge_id = self.request.query_params.get('badge_id')
        if badge_id:
            qs = qs.filter(badge_id=badge_id)
        return qs

    def perform_create(self, serializer):
        tenant = get_request_tenant(self.request)
        serializer.save(tenant=tenant)


class AdminRewardCatalogViewSet(viewsets.ModelViewSet):
    """
    CRUD management for the tenant's rewards store catalog.
    Eagerly joins package_type and supports multipart image uploads.
    """
    serializer_class = RewardCatalogItemSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    parser_classes = [parsers.JSONParser, parsers.MultiPartParser, parsers.FormParser]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'item_type', 'package_type__name']
    ordering_fields = ['name', 'points_cost', 'item_type', 'is_active', 'stock_quantity', 'created_at']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardCatalogItem.all_objects.filter(tenant=tenant).select_related('package_type')
        item_type = self.request.query_params.get('item_type')
        is_active = self.request.query_params.get('is_active')
        if item_type:
            qs = qs.filter(item_type=item_type)
        if is_active is not None and is_active != '':
            if is_active.lower() in ['true', '1']:
                qs = qs.filter(is_active=True)
            elif is_active.lower() in ['false', '0']:
                qs = qs.filter(is_active=False)
        return qs

    def perform_create(self, serializer):
        tenant = get_request_tenant(self.request)
        serializer.save(tenant=tenant)

    @action(detail=True, methods=['post'], parser_classes=[parsers.MultiPartParser, parsers.FormParser], url_path='upload-image')
    def upload_image(self, request, pk=None):
        item = self.get_object()
        image_file = request.FILES.get('image') or request.FILES.get('file')
        if not image_file:
            return Response({'error': 'No image or file provided in request.'}, status=status.HTTP_400_BAD_REQUEST)

        item.image = image_file
        item.save(update_fields=['image'])
        try:
            item.image_url = request.build_absolute_uri(item.image.url)
            item.save(update_fields=['image_url'])
        except Exception:
            pass

        return Response(RewardCatalogItemSerializer(item, context={'request': request}).data)


class AdminRewardRedemptionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Staff review and fulfillment of member point redemptions.
    Supports code verification, code fulfillment, approval, and cancellations.
    Eagerly joins user, catalog_item, and staff fulfiller.
    """
    serializer_class = RewardRedemptionSerializer
    permission_classes = [IsAuthenticated, IsRewardStaffOrAdmin]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['redemption_code', 'user__email', 'user__first_name', 'user__last_name', 'catalog_item__name']
    ordering_fields = ['created_at', 'points_spent', 'status', 'fulfilled_at']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardRedemption.all_objects.filter(tenant=tenant).select_related(
            'user', 'catalog_item', 'catalog_item__package_type', 'fulfilled_by', 'granted_package', 'granted_package__package_type'
        )
        status_param = self.request.query_params.get('status')
        code = self.request.query_params.get('code')
        user_id = self.request.query_params.get('user_id')

        if status_param:
            qs = qs.filter(status=status_param)
        if code:
            qs = qs.filter(redemption_code__iexact=code.strip())
        if user_id:
            qs = qs.filter(user_id=user_id)

        return qs

    @action(detail=False, methods=['post'], url_path='verify-code')
    def verify_code(self, request):
        """
        Validates a member's redemption code at front-desk.
        """
        tenant = get_request_tenant(request)
        code = request.data.get('code')
        if not code:
            return Response({'error': 'Field "code" is required.'}, status=status.HTTP_400_BAD_REQUEST)

        result = RewardRedemptionService.verify_code(tenant_id=tenant.id, code=code)
        if not result.get('valid') and 'error' in result:
            return Response(result, status=status.HTTP_404_NOT_FOUND)
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='fulfill-by-code')
    def fulfill_by_code(self, request):
        """
        Direct fulfillment at the front desk by scanning or entering voucher code.
        """
        tenant = get_request_tenant(request)
        code = request.data.get('code')
        notes = request.data.get('notes', '')
        if not code:
            return Response({'error': 'Field "code" is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            redemption = RewardRedemptionService.fulfill_by_code(
                tenant_id=tenant.id,
                code=code,
                staff_user=request.user,
                notes=notes
            )
            return Response(RewardRedemptionSerializer(redemption).data)
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        """
        Staff approval of a pending redemption.
        """
        tenant = get_request_tenant(request)
        notes = request.data.get('notes', '')
        try:
            redemption = RewardRedemptionService.approve_redemption(
                tenant_id=tenant.id,
                redemption_id=pk,
                staff_user=request.user,
                notes=notes
            )
            return Response(RewardRedemptionSerializer(redemption).data)
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'])
    def fulfill(self, request, pk=None):
        tenant = get_request_tenant(request)
        notes = request.data.get('notes', '')
        try:
            redemption = RewardRedemptionService.fulfill_redemption(
                tenant_id=tenant.id,
                redemption_id=pk,
                staff_user=request.user,
                notes=notes
            )
            return Response(RewardRedemptionSerializer(redemption).data)
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='cancel-and-refund')
    def cancel_and_refund(self, request, pk=None):
        tenant = get_request_tenant(request)
        reason = request.data.get('reason', 'Cancelled by staff')
        try:
            redemption = RewardRedemptionService.cancel_and_refund_redemption(
                tenant_id=tenant.id,
                redemption_id=pk,
                staff_user=request.user,
                reason=reason
            )
            return Response(RewardRedemptionSerializer(redemption).data)
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)


class AdminRewardWalletViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """
    Staff oversight of member wallets and manual point adjustments.
    """
    serializer_class = RewardWalletSerializer
    permission_classes = [IsAuthenticated, IsRewardStaffOrAdmin]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        'user__email', 'user__first_name', 'user__last_name',
        'user__profile__first_name', 'user__profile__last_name', 'user__profile__nickname',
        'current_tier__name',
    ]
    ordering_fields = ['balance', 'lifetime_earned', 'lifetime_redeemed', 'created_at', 'updated_at']
    ordering = ['-lifetime_earned']

    def get_queryset(self):
        from django.db.models import Prefetch
        tenant = get_request_tenant(self.request)
        badge_prefetch = Prefetch(
            'user__earned_badges',
            queryset=UserBadge.all_objects.filter(tenant=tenant).select_related('badge').order_by('-earned_at'),
            to_attr='tenant_earned_badges',
        )
        qs = (
            RewardWallet.all_objects
            .filter(tenant=tenant)
            .select_related('user', 'user__profile', 'current_tier')
            .prefetch_related(badge_prefetch)
        )
        current_tier_id = self.request.query_params.get('current_tier_id')
        user_id = self.request.query_params.get('user_id')
        if current_tier_id:
            qs = qs.filter(current_tier_id=current_tier_id)
        if user_id:
            qs = qs.filter(user_id=user_id)
        return qs

    def perform_update(self, serializer):
        wallet = self.get_object()
        old_balance = wallet.balance
        new_balance = serializer.validated_data.get('balance', old_balance)
        
        if old_balance != new_balance:
            amount_diff = new_balance - old_balance
            updated_wallet = RewardWalletService.adjust_points(
                tenant_id=wallet.tenant_id,
                user=wallet.user,
                amount=amount_diff,
                reason="Manual balance update via API",
                admin_user=self.request.user
            )
            serializer.instance = updated_wallet
        else:
            serializer.save()

    @action(detail=False, methods=['post'], url_path='adjust-points')
    def adjust_points(self, request):
        tenant = get_request_tenant(request)
        serializer = PointsAdjustmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user_id = serializer.validated_data['user_id']
        amount = serializer.validated_data['amount']
        reason = serializer.validated_data['reason']

        target_user = User.objects.filter(tenant=tenant, id=user_id).first()
        if not target_user:
            return Response({'error': 'Target user not found.'}, status=status.HTTP_404_NOT_FOUND)

        wallet = RewardWalletService.adjust_points(
            tenant_id=tenant.id,
            user=target_user,
            amount=amount,
            reason=reason,
            admin_user=request.user
        )

        return Response(RewardWalletSerializer(wallet, context={'request': request}).data)


class AdminRewardTransactionViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Auditable log of all rule evaluations and reward issuances.
    """
    serializer_class = RewardTransactionSerializer
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        'user__email', 'user__first_name', 'user__last_name',
        'user__profile__first_name', 'user__profile__last_name', 'user__profile__nickname',
        'rule__name', 'action_type', 'event_record__event_type',
    ]
    ordering_fields = ['created_at', 'action_type', 'result_status', 'rule_version']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardTransaction.all_objects.filter(tenant=tenant).select_related('user', 'user__profile', 'rule', 'event_record')
        result_status = self.request.query_params.get('result_status')
        event_type = self.request.query_params.get('event_type')
        action_type = self.request.query_params.get('action_type')
        user_id = self.request.query_params.get('user_id')
        rule_id = self.request.query_params.get('rule_id')

        if result_status:
            qs = qs.filter(result_status=result_status)
        if event_type:
            qs = qs.filter(event_record__event_type=event_type)
        if action_type:
            qs = qs.filter(action_type=action_type)
        if user_id:
            qs = qs.filter(user_id=user_id)
        if rule_id:
            qs = qs.filter(rule_id=rule_id)

        return qs


class AdminRewardAnalyticsView(APIView):
    """
    High-level engagement and points liability analytics using single aggregate query.
    """
    permission_classes = [IsAuthenticated, IsRewardAdminOrManager]

    def get(self, request):
        tenant = get_request_tenant(request)

        wallets_agg = RewardWallet.all_objects.filter(tenant=tenant).aggregate(
            total_active_points=Sum('balance'),
            total_lifetime_earned=Sum('lifetime_earned'),
            total_lifetime_redeemed=Sum('lifetime_redeemed'),
            member_count=Count('id')
        )

        active_rules_count = RewardRule.all_objects.filter(tenant=tenant, status='active').count()
        badges_awarded_count = UserBadge.all_objects.filter(tenant=tenant).count()
        pending_redemptions_count = RewardRedemption.all_objects.filter(tenant=tenant, status='PENDING').count()

        top_wallets = (
            RewardWallet.all_objects.filter(tenant=tenant)
            .select_related('user', 'user__profile')
            .order_by('-lifetime_earned')[:5]
        )
        top_members = []
        for w in top_wallets:
            user = w.user
            profile = getattr(user, 'profile', None) if user else None
            
            first_name = ""
            last_name = ""
            nickname = ""
            if profile:
                first_name = (profile.first_name or "").strip()
                last_name = (profile.last_name or "").strip()
                nickname = (profile.nickname or "").strip()
            if not first_name and user:
                first_name = (user.first_name or "").strip()
            if not last_name and user:
                last_name = (user.last_name or "").strip()
            
            full_name = f"{first_name} {last_name}".strip()
            member_name = full_name or nickname or (user.email.split('@')[0] if user and user.email else "")

            top_members.append({
                'user__email': user.email if user else '',
                'name': member_name,
                'user__name': member_name,
                'user__full_name': member_name,
                'balance': w.balance,
                'lifetime_earned': w.lifetime_earned,
            })

        successful_rules_qs = (
            RewardTransaction.all_objects.filter(tenant=tenant, result_status='SUCCESS')
            .values('rule__name', 'rule__program__name', 'rule__created_at')
            .annotate(
                execution_count=Count('id'),
                last_issued_at=Max('created_at'),
            )
            .order_by('-execution_count')[:5]
        )
        successful_rules = []
        for r in successful_rules_qs:
            rule_created = r.get('rule__created_at')
            last_issued = r.get('last_issued_at')
            issued_date = rule_created or last_issued
            successful_rules.append({
                'rule__name': r['rule__name'],
                'rule__program__name': r['rule__program__name'],
                'execution_count': r['execution_count'],
                'issued_date': issued_date,
                'rule__created_at': rule_created,
                'last_issued_date': last_issued,
                'last_issued_at': last_issued,
            })

        return Response({
            'total_active_points_liability': wallets_agg['total_active_points'] or 0,
            'total_points_ever_earned': wallets_agg['total_lifetime_earned'] or 0,
            'total_points_ever_redeemed': wallets_agg['total_lifetime_redeemed'] or 0,
            'members_with_wallets': wallets_agg['member_count'] or 0,
            'active_reward_rules': active_rules_count,
            'total_badges_awarded': badges_awarded_count,
            'pending_redemptions': pending_redemptions_count,
            'top_members': top_members,
            'successful_rules': successful_rules,
        })


# ==============================================================================
# CLIENT / MEMBER-FACING VIEWS
# ==============================================================================

class ClientRewardWalletView(APIView):
    """
    Retrieves the authenticated member's point balance, tier status, and next tier goal.
    """
    permission_classes = [IsAuthenticated, IsRewardClient]

    def get(self, request):
        user = request.user
        tenant = get_request_tenant(request)

        wallet = RewardWalletService.get_or_create_wallet(tenant_id=tenant.id, user=user)

        # Calculate next tier goal if available
        next_tier = RewardTier.all_objects.filter(
            tenant=tenant,
            threshold_points__gt=wallet.lifetime_earned
        ).order_by('threshold_points').first()

        next_tier_info = None
        if next_tier:
            points_needed = next_tier.threshold_points - wallet.lifetime_earned
            next_tier_info = {
                'name': next_tier.name,
                'target_points': next_tier.threshold_points,
                'points_needed': points_needed,
                'multiplier': float(next_tier.multiplier)
            }

        return Response({
            'balance': wallet.balance,
            'lifetime_earned': wallet.lifetime_earned,
            'lifetime_redeemed': wallet.lifetime_redeemed,
            'current_tier': {
                'name': wallet.current_tier.name if wallet.current_tier else "Standard Member",
                'multiplier': float(wallet.current_tier.multiplier) if wallet.current_tier else 1.0,
                'perks': wallet.current_tier.perks_description if wallet.current_tier else ""
            },
            'next_tier': next_tier_info
        })


class ClientRewardLedgerView(APIView):
    """
    Paginated audit history of points earned and spent by the client.
    """
    permission_classes = [IsAuthenticated, IsRewardClient]

    def get(self, request):
        tenant = get_request_tenant(request)
        qs = RewardPointLedger.all_objects.filter(
            tenant=tenant,
            user=request.user
        )
        tx_type = request.query_params.get('transaction_type') or request.query_params.get('entry_type')
        if tx_type:
            qs = qs.filter(transaction_type__iexact=tx_type.strip())

        search = request.query_params.get('search')
        if search:
            qs = qs.filter(Q(description__icontains=search) | Q(transaction_type__icontains=search))

        ordering = request.query_params.get('ordering', '-created_at')
        if ordering in ['created_at', '-created_at', 'amount', '-amount', 'balance_after', '-balance_after']:
            qs = qs.order_by(ordering)
        else:
            qs = qs.order_by('-created_at')

        paginator = RewardPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        if page is not None:
            serializer = RewardPointLedgerSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)

        serializer = RewardPointLedgerSerializer(qs, many=True)
        return Response(serializer.data)


class ClientBadgeView(APIView):
    """
    Returns earned and available badges for the authenticated client without N+1 queries.
    """
    permission_classes = [IsAuthenticated, IsRewardClient]

    def get(self, request):
        user = request.user
        tenant = get_request_tenant(request)

        earned_user_badges = UserBadge.all_objects.filter(
            tenant=tenant,
            user=user
        ).select_related('badge')

        earned_badge_ids = {ub.badge_id for ub in earned_user_badges}

        available_badges = Badge.all_objects.filter(
            tenant=tenant,
            is_active=True
        ).annotate(awarded_count=Count('awarded_users'))

        return Response({
            'earned_badges': UserBadgeSerializer(earned_user_badges, many=True, context={'request': request}).data,
            'all_badges': BadgeSerializer(available_badges, many=True, context={'request': request}).data,
            'total_earned': len(earned_badge_ids),
            'total_available': available_badges.count()
        })


class ClientStreakView(APIView):
    """
    Returns the client's current and longest streaks.
    """
    permission_classes = [IsAuthenticated, IsRewardClient]

    def get(self, request):
        tenant = get_request_tenant(request)
        streaks = UserStreak.all_objects.filter(
            tenant=tenant,
            user=request.user
        )
        return Response(UserStreakSerializer(streaks, many=True).data)


class ClientRewardStoreViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Client catalog of redeemable reward store items with affordability calculation.
    Eagerly loads package_type relations.
    """
    serializer_class = RewardCatalogItemSerializer
    permission_classes = [IsAuthenticated, IsRewardClient]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description']
    ordering_fields = ['points_cost', 'name', 'created_at']
    ordering = ['points_cost']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardCatalogItem.all_objects.filter(
            tenant=tenant,
            is_active=True
        ).filter(
            Q(stock_quantity__isnull=True) | Q(stock_quantity__gt=0)
        ).select_related('package_type')

        item_type = self.request.query_params.get('item_type')
        if item_type:
            qs = qs.filter(item_type=item_type)

        return qs

    def list(self, request, *args, **kwargs):
        tenant = get_request_tenant(request)
        queryset = self.filter_queryset(self.get_queryset())
        wallet = RewardWalletService.get_or_create_wallet(tenant_id=tenant.id, user=request.user)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            items_data = serializer.data
            for item in items_data:
                item['can_afford'] = wallet.balance >= item['points_cost']
                item['points_remaining_needed'] = max(0, item['points_cost'] - wallet.balance)

            response = self.get_paginated_response(items_data)
            response.data['wallet_balance'] = wallet.balance
            response.data['catalog_items'] = items_data
            return response

        serializer = self.get_serializer(queryset, many=True)
        items_data = serializer.data

        # Add client affordability indicator
        for item in items_data:
            item['can_afford'] = wallet.balance >= item['points_cost']
            item['points_remaining_needed'] = max(0, item['points_cost'] - wallet.balance)

        return Response({
            'wallet_balance': wallet.balance,
            'catalog_items': items_data,
            'results': items_data
        })


class ClientRedemptionViewSet(viewsets.ModelViewSet):
    """
    Member redemption submission and personal voucher history.
    Eagerly joins catalog_item and package_type.
    """
    serializer_class = RewardRedemptionSerializer
    permission_classes = [IsAuthenticated, IsRewardClient]
    pagination_class = RewardPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['redemption_code', 'catalog_item__name']
    ordering_fields = ['created_at', 'points_spent', 'status']
    ordering = ['-created_at']

    def get_queryset(self):
        tenant = get_request_tenant(self.request)
        qs = RewardRedemption.all_objects.filter(
            tenant=tenant,
            user=self.request.user
        ).select_related('catalog_item', 'catalog_item__package_type', 'fulfilled_by')
        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        return qs

    def create(self, request, *args, **kwargs):
        tenant = get_request_tenant(request)
        serializer = RedemptionCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        catalog_item_id = serializer.validated_data['catalog_item_id']
        notes = serializer.validated_data.get('notes', '')

        try:
            redemption = RewardRedemptionService.redeem_item(
                tenant_id=tenant.id,
                user=request.user,
                catalog_item_id=catalog_item_id,
                notes=notes
            )
            return Response(
                RewardRedemptionSerializer(redemption).data,
                status=status.HTTP_201_CREATED
            )
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """
        Allows a member to cancel their own pending voucher before fulfillment.
        Refunds points, updates ledger, and restores stock.
        """
        tenant = get_request_tenant(request)
        redemption = self.get_object()
        if redemption.status != RedemptionStatus.PENDING:
            return Response(
                {'error': f'Only pending redemptions can be cancelled. Current status: {redemption.status}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        reason = request.data.get('reason', 'Cancelled by member')
        try:
            cancelled = RewardRedemptionService.cancel_and_refund_redemption(
                tenant_id=tenant.id,
                redemption_id=redemption.id,
                staff_user=request.user,
                reason=reason
            )
            return Response(RewardRedemptionSerializer(cancelled).data)
        except ValueError as ex:
            return Response({'error': str(ex)}, status=status.HTTP_400_BAD_REQUEST)


class ClientReferralView(APIView):
    """
    Client Referral Management API.
    Provides members with their referral code/link, allows sharing/inviting via email
    without creating unauthorized users, and processes referral redemptions.
    """
    permission_classes = [IsAuthenticated, IsRewardClient]

    def get(self, request):
        tenant = get_request_tenant(request)
        user = request.user
        base_url = request.build_absolute_uri('/')[:-1]

        from apps.rewards.referral_service import ReferralService
        from apps.rewards.models import ClientReferral, ReferralStatus

        code = ReferralService.get_or_create_referral_code(user)

        completed_count = ClientReferral.all_objects.filter(
            tenant=tenant,
            referrer=user,
            status=ReferralStatus.COMPLETED
        ).count()
        if completed_count == 0:
            completed_count = ProcessedRewardEvent.all_objects.filter(
                tenant=tenant,
                event_type='referral.completed',
                payload__referrer_id=str(user.id)
            ).count()

        pending_count = ClientReferral.all_objects.filter(
            tenant=tenant,
            referrer=user,
            status=ReferralStatus.PENDING
        ).count()

        platform_name = getattr(settings, 'PLATFORM_NAME', 'Fitworks')
        play_store_url = getattr(
            settings,
            'GOOGLE_PLAY_STORE_URL',
            'https://play.google.com/store/apps/details?id=com.fitworks.client'
        )
        app_store_url = getattr(settings, 'APPLE_APP_STORE_URL', '') or None

        query_referral_link = f"{base_url}/join?ref={code}"
        path_referral_link = f"{base_url}/join/{code}"

        tenant_name = tenant.name if tenant else platform_name
        share_text = f"Join me at {tenant_name} on {platform_name}! Use my referral code {code} or register here: {path_referral_link}"
        encoded_text = urllib.parse.quote(share_text)
        email_subject = urllib.parse.quote(f"Invitation to join {tenant_name} on {platform_name}")

        return Response({
            'referrer_id': str(user.id),
            'referrer_email': user.email,
            'referral_code': code,
            'referral_link': query_referral_link,
            'referral_path_link': path_referral_link,
            'share_message': share_text,
            'share_urls': {
                'whatsapp': f"https://api.whatsapp.com/send?text={encoded_text}",
                'sms': f"sms:?&body={encoded_text}",
                'email': f"mailto:?subject={email_subject}&body={encoded_text}",
            },
            'play_store_url': play_store_url,
            'app_store_url': app_store_url,
            'ios_available': bool(app_store_url),
            'total_referrals_completed': completed_count,
            'total_referrals_pending': pending_count,
            'description': "Share your referral code with friends. When they join, you both earn reward points and bonuses."
        })

    def post(self, request):
        tenant = get_request_tenant(request)
        current_user = request.user
        base_url = request.build_absolute_uri('/')[:-1]

        referee_id = request.data.get('referee_id')
        referee_email = request.data.get('referee_email')
        referral_code = request.data.get('referral_code')

        if not referee_id and not referee_email and not referral_code:
            return Response(
                {'error': 'Either referral_code, referee_email, or referee_id is required.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        from apps.rewards.referral_service import ReferralService

        # ----------------------------------------------------------------------
        # Flow 1: Client B enters Client A's referral code from their account
        # ----------------------------------------------------------------------
        if referral_code:
            referee = current_user
            referrer = ReferralService.resolve_referrer_by_code(referral_code, tenant=tenant)
            if not referrer:
                return Response({'error': 'Invalid or expired referral code.', 'detail': 'Invalid or expired referral code.'}, status=status.HTTP_400_BAD_REQUEST)

            if referrer.id == referee.id:
                return Response({'error': 'Self-referrals are not permitted.', 'detail': 'You cannot refer yourself.'}, status=status.HTTP_400_BAD_REQUEST)

            try:
                result = ReferralService.complete_referral(
                    referrer=referrer,
                    referee=referee,
                    tenant=tenant,
                    code=referral_code
                )
                return Response(result, status=status.HTTP_201_CREATED)
            except DjangoValidationError as ex:
                msg = ex.message if hasattr(ex, 'message') else str(ex)
                return Response({'error': msg, 'detail': msg}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as ex:
                return Response({'error': f"Failed processing referral: {str(ex)}", 'detail': str(ex)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # ----------------------------------------------------------------------
        # Flow 2: Client A invites a friend via referee_email
        # ----------------------------------------------------------------------
        elif referee_email:
            try:
                result = ReferralService.invite_referee_by_email(
                    referrer=current_user,
                    referee_email=referee_email,
                    tenant=tenant,
                    base_url=base_url
                )
                return Response(result, status=status.HTTP_201_CREATED)
            except DjangoValidationError as ex:
                msg = ex.message if hasattr(ex, 'message') else str(ex)
                return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as ex:
                return Response({'error': f"Failed processing referral: {str(ex)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        # ----------------------------------------------------------------------
        # Flow 3: Direct referee_id specification
        # ----------------------------------------------------------------------
        elif referee_id:
            try:
                import uuid
                referee = User.objects.filter(id=uuid.UUID(str(referee_id)), tenant=tenant).first()
            except (ValueError, TypeError):
                return Response({'error': 'Invalid referee_id format.'}, status=status.HTTP_400_BAD_REQUEST)

            if not referee:
                return Response({'error': 'Referee user could not be resolved.'}, status=status.HTTP_404_NOT_FOUND)

            if referee.id == current_user.id:
                return Response({'error': 'Self-referrals are not permitted.'}, status=status.HTTP_400_BAD_REQUEST)

            try:
                result = ReferralService.complete_referral(
                    referrer=current_user,
                    referee=referee,
                    tenant=tenant
                )
                return Response(result, status=status.HTTP_201_CREATED)
            except DjangoValidationError as ex:
                msg = ex.message if hasattr(ex, 'message') else str(ex)
                return Response({'error': msg}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as ex:
                return Response({'error': f"Failed processing referral: {str(ex)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class ReferralResolveView(APIView):
    """
    Public endpoint for mobile apps and web clients to validate a referral code/link.
    Returns gym details, referrer nickname, and deep link metadata.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        raw_code = request.query_params.get('code') or request.query_params.get('ref')
        clean_code = (raw_code or '').strip().strip('/').upper()
        if not clean_code:
            return Response({'error': 'Referral code parameter "code" or "ref" is required.'}, status=status.HTTP_400_BAD_REQUEST)

        from apps.rewards.referral_service import ReferralService
        referrer = ReferralService.resolve_referrer_by_code(clean_code)
        if not referrer:
            return Response({'valid': False, 'error': 'Invalid or expired referral code.'}, status=status.HTTP_404_NOT_FOUND)

        tenant = referrer.tenant
        referrer_name = ""
        if hasattr(referrer, 'profile') and referrer.profile:
            referrer_name = referrer.profile.nickname or f"{referrer.profile.first_name} {referrer.profile.last_name}".strip()
        if not referrer_name:
            referrer_name = referrer.email.split('@')[0]

        platform_name = getattr(settings, 'PLATFORM_NAME', 'Fitworks')
        deep_scheme = getattr(settings, 'DEEPLINK_SCHEME', 'fitworks')
        fallback_scheme = getattr(settings, 'DEEPLINK_FALLBACK_SCHEME', 'fitverx')
        play_store_package = getattr(settings, 'GOOGLE_PLAY_STORE_PACKAGE', 'com.fitworks.client')
        play_store_url = getattr(
            settings,
            'GOOGLE_PLAY_STORE_URL',
            f"https://play.google.com/store/apps/details?id={play_store_package}"
        )
        app_store_url = getattr(settings, 'APPLE_APP_STORE_URL', '') or None

        primary_deep_link = f"{deep_scheme}://referral?code={clean_code}&tenant_id={str(tenant.id) if tenant else ''}"
        fallback_deep_link = f"{fallback_scheme}://referral?code={clean_code}&tenant_id={str(tenant.id) if tenant else ''}"
        intent_url = (
            f"intent://referral?code={clean_code}&tenant_id={str(tenant.id) if tenant else ''}"
            f"#Intent;scheme={deep_scheme};package={play_store_package};S.browser_fallback_url={urllib.parse.quote(play_store_url)};end"
        )

        return Response({
            'valid': True,
            'referral_code': clean_code,
            'referrer_name': referrer_name,
            'tenant_id': str(tenant.id) if tenant else None,
            'tenant_name': tenant.name if tenant else f"{platform_name} Gym",
            'tenant_subdomain': tenant.subdomain if tenant else None,
            'deep_link': fallback_deep_link,
            'primary_deep_link': primary_deep_link,
            'intent_url': intent_url,
            'app_store_url': app_store_url,
            'play_store_url': play_store_url,
            'ios_available': bool(app_store_url)
        })


class ReferralJoinLandingView(APIView):
    """
    Handles shared referral links e.g. https://<domain>/join?ref=REF-XXXX or /join/REF-XXXX
    If accessed via browser: serves an aesthetic, responsive HTML landing page
    with Copy Referral Code, Open in App (deep-link + intent), Play Store, and iOS status.
    If accessed via API/JSON: returns referral metadata.
    """
    permission_classes = [permissions.AllowAny]

    def get(self, request, code=None):
        raw_code = code or request.query_params.get('ref') or request.query_params.get('code') or ''
        clean_code = raw_code.strip().strip('/').upper()

        from apps.rewards.referral_service import ReferralService
        referrer = ReferralService.resolve_referrer_by_code(clean_code) if clean_code else None

        platform_name = getattr(settings, 'PLATFORM_NAME', 'Fitworks')
        tenant = referrer.tenant if referrer else None
        gym_name = tenant.name if tenant else f"{platform_name} Gym"

        referrer_name = "A friend"
        if referrer:
            if hasattr(referrer, 'profile') and referrer.profile:
                referrer_name = referrer.profile.nickname or f"{referrer.profile.first_name} {referrer.profile.last_name}".strip()
            if not referrer_name:
                referrer_name = referrer.email.split('@')[0]

        deep_scheme = getattr(settings, 'DEEPLINK_SCHEME', 'fitworks')
        fallback_scheme = getattr(settings, 'DEEPLINK_FALLBACK_SCHEME', 'fitverx')
        play_store_package = getattr(settings, 'GOOGLE_PLAY_STORE_PACKAGE', 'com.fitworks.client')
        play_store_url = getattr(
            settings,
            'GOOGLE_PLAY_STORE_URL',
            f"https://play.google.com/store/apps/details?id={play_store_package}"
        )
        app_store_url = getattr(settings, 'APPLE_APP_STORE_URL', '') or None

        tenant_param = str(tenant.id) if tenant else ''
        primary_deep_link = f"{deep_scheme}://referral?code={clean_code}&tenant_id={tenant_param}"
        fallback_deep_link = f"{fallback_scheme}://referral?code={clean_code}&tenant_id={tenant_param}"
        intent_url = (
            f"intent://referral?code={clean_code}&tenant_id={tenant_param}"
            f"#Intent;scheme={deep_scheme};package={play_store_package};S.browser_fallback_url={urllib.parse.quote(play_store_url)};end"
        )

        accept_header = request.headers.get('Accept', '')
        if 'application/json' in accept_header and 'text/html' not in accept_header:
            return Response({
                'valid': bool(referrer),
                'referral_code': clean_code,
                'referrer_name': referrer_name,
                'tenant_name': gym_name,
                'tenant_id': str(tenant.id) if tenant else None,
                'deep_link': fallback_deep_link,
                'primary_deep_link': primary_deep_link,
                'intent_url': intent_url,
                'play_store_url': play_store_url,
                'app_store_url': app_store_url,
                'ios_available': bool(app_store_url)
            })

        display_code = clean_code or platform_name.upper()

        if app_store_url:
            apple_store_html = f'<a id="appStoreLink" href="{app_store_url}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-store">Apple App Store</a>'
        else:
            apple_store_html = f'<button id="appStoreBtn" class="btn btn-secondary btn-store btn-disabled" disabled aria-disabled="true" title="{platform_name} for iOS is coming soon">App Store (iOS Coming Soon)</button>'

        html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Join {gym_name} on {platform_name}</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <style>
        :root {{
            --bg-primary: #0b0f19;
            --card-bg: rgba(22, 31, 48, 0.92);
            --card-border: rgba(255, 255, 255, 0.08);
            --accent: #6366f1;
            --accent-hover: #4f46e5;
            --accent-glow: rgba(99, 102, 241, 0.35);
            --success: #10b981;
            --success-glow: rgba(16, 185, 129, 0.3);
            --text-primary: #f8fafc;
            --text-secondary: #94a3b8;
            --code-bg: rgba(15, 23, 42, 0.75);
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            font-family: 'Outfit', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
            background: radial-gradient(circle at 50% 0%, #1e1b4b 0%, var(--bg-primary) 70%);
            color: var(--text-primary);
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 24px 16px;
        }}
        .card {{
            background: var(--card-bg);
            border: 1px solid var(--card-border);
            border-radius: 28px;
            padding: 40px 28px;
            max-width: 480px;
            width: 100%;
            text-align: center;
            box-shadow: 0 25px 60px -15px rgba(0, 0, 0, 0.7), 0 0 40px -10px var(--accent-glow);
            backdrop-filter: blur(16px);
            position: relative;
            overflow: hidden;
        }}
        .badge {{
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(99, 102, 241, 0.16);
            color: #a5b4fc;
            border: 1px solid rgba(99, 102, 241, 0.3);
            padding: 6px 16px;
            border-radius: 9999px;
            font-size: 12px;
            font-weight: 700;
            margin-bottom: 20px;
            letter-spacing: 0.8px;
            text-transform: uppercase;
        }}
        h1 {{
            font-size: 26px;
            font-weight: 800;
            margin-bottom: 12px;
            line-height: 1.25;
            letter-spacing: -0.5px;
        }}
        p.subtitle {{
            color: var(--text-secondary);
            font-size: 15px;
            line-height: 1.6;
            margin-bottom: 26px;
        }}
        .code-box {{
            background: var(--code-bg);
            border: 1.5px dashed rgba(99, 102, 241, 0.55);
            border-radius: 16px;
            padding: 14px 18px;
            margin-bottom: 14px;
            display: flex;
            align-items: center;
            justify-content: space-between;
            gap: 12px;
            transition: border-color 0.2s ease;
        }}
        .code-info {{
            text-align: left;
            display: flex;
            flex-direction: column;
            gap: 2px;
            overflow: hidden;
        }}
        .code-label {{
            font-size: 10px;
            font-weight: 700;
            color: var(--text-secondary);
            letter-spacing: 1px;
            text-transform: uppercase;
        }}
        .code-val {{
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 22px;
            font-weight: 800;
            letter-spacing: 2px;
            color: #818cf8;
            user-select: all;
            word-break: break-all;
        }}
        .copy-btn {{
            background: var(--accent);
            color: white;
            border: none;
            padding: 10px 18px;
            border-radius: 10px;
            cursor: pointer;
            font-size: 14px;
            font-weight: 700;
            letter-spacing: 0.3px;
            transition: all 0.2s ease;
            white-space: nowrap;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 6px;
            box-shadow: 0 4px 12px rgba(99, 102, 241, 0.35);
        }}
        .copy-btn:hover {{
            background: var(--accent-hover);
            transform: translateY(-1px);
        }}
        .copy-btn:active {{
            transform: translateY(0);
        }}
        .copy-btn.copied {{
            background: var(--success) !important;
            box-shadow: 0 4px 12px var(--success-glow) !important;
        }}
        .toast {{
            background: rgba(16, 185, 129, 0.15);
            border: 1px solid rgba(16, 185, 129, 0.35);
            color: #6ee7b7;
            padding: 8px 14px;
            border-radius: 8px;
            font-size: 13px;
            font-weight: 600;
            margin-bottom: 20px;
            opacity: 0;
            transform: translateY(-6px);
            transition: all 0.25s ease;
            pointer-events: none;
        }}
        .toast.visible {{
            opacity: 1;
            transform: translateY(0);
        }}
        .toast.hidden {{
            display: none;
        }}
        .btn {{
            display: flex;
            align-items: center;
            justify-content: center;
            width: 100%;
            padding: 15px;
            border-radius: 14px;
            font-weight: 700;
            font-size: 16px;
            text-decoration: none;
            cursor: pointer;
            margin-bottom: 12px;
            transition: all 0.2s ease;
            border: none;
            outline: none;
            font-family: inherit;
        }}
        .btn-primary {{
            background: var(--accent);
            color: white;
            box-shadow: 0 6px 20px -2px rgba(99, 102, 241, 0.45);
        }}
        .btn-primary:hover {{
            background: var(--accent-hover);
            transform: translateY(-1px);
        }}
        .btn-secondary {{
            background: rgba(255, 255, 255, 0.05);
            color: var(--text-primary);
            border: 1px solid rgba(255, 255, 255, 0.1);
        }}
        .btn-secondary:hover:not(.btn-disabled) {{
            background: rgba(255, 255, 255, 0.1);
            transform: translateY(-1px);
        }}
        .btn-disabled {{
            opacity: 0.45;
            cursor: not-allowed;
            background: rgba(255, 255, 255, 0.03);
            border: 1px dashed rgba(255, 255, 255, 0.12);
            color: var(--text-secondary);
        }}
        .store-links {{
            display: flex;
            gap: 12px;
            margin-top: 14px;
        }}
        .store-links .btn {{
            font-size: 13px;
            padding: 12px 10px;
            margin-bottom: 0;
            flex: 1;
        }}
        .btn-play {{
            background: rgba(16, 185, 129, 0.12);
            border-color: rgba(16, 185, 129, 0.3);
            color: #a7f3d0;
        }}
        .btn-play:hover {{
            background: rgba(16, 185, 129, 0.2);
            border-color: rgba(16, 185, 129, 0.5);
            color: #ffffff;
        }}
        .instructions {{
            margin-top: 26px;
            padding-top: 20px;
            border-top: 1px solid rgba(255, 255, 255, 0.08);
            text-align: left;
            display: flex;
            flex-direction: column;
            gap: 10px;
        }}
        .step {{
            display: flex;
            align-items: center;
            gap: 10px;
            font-size: 13px;
            color: var(--text-secondary);
        }}
        .step-num {{
            width: 22px;
            height: 22px;
            border-radius: 50%;
            background: rgba(99, 102, 241, 0.2);
            color: #c7d2fe;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-size: 11px;
            font-weight: 700;
            flex-shrink: 0;
        }}
        .step strong {{
            color: var(--text-primary);
        }}
    </style>
</head>
<body>
    <div class="card">
        <div class="badge">{platform_name.upper()} REWARDS INVITATION</div>
        <h1>You're Invited to Join {gym_name}!</h1>
        <p class="subtitle">{referrer_name} invited you to join {gym_name}! Download the {platform_name} app and enter your referral code during signup to unlock exclusive reward points and bonuses.</p>
        
        <div class="code-box">
            <div class="code-info">
                <span class="code-label">YOUR REFERRAL CODE</span>
                <span class="code-val" id="refCode">{display_code}</span>
            </div>
            <button id="copyBtn" class="copy-btn" onclick="copyCode()" type="button" aria-label="Copy Referral Code">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg>
                <span id="copyBtnText">Copy Code</span>
            </button>
        </div>

        <div id="toastMessage" class="toast hidden">✓ Referral code copied to clipboard!</div>

        <button id="openAppBtn" class="btn btn-primary" onclick="openFitworksApp()" type="button">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="margin-right:8px;"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path><polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>
            Open {platform_name} App
        </button>

        <!-- Hidden anchor preserving backward compatibility with legacy test assertions -->
        <a id="legacyDeeplink" href="{fallback_deep_link}" style="display:none;" aria-hidden="true">{fallback_deep_link}</a>
        
        <div class="store-links">
            {apple_store_html}
            <a id="playStoreLink" href="{play_store_url}" target="_blank" rel="noopener noreferrer" class="btn btn-secondary btn-store btn-play">
                <svg width="18" height="18" viewBox="0 0 24 24" fill="currentColor" style="margin-right:6px;"><path d="M3.609 1.814L13.793 12 3.61 22.186a2.38 2.38 0 0 1-.61-1.636V3.45c0-.623.228-1.194.609-1.636zm11.267 11.268l2.296 2.296-11.45 6.467 9.154-8.763zm2.296-2.164l-2.296 2.296-9.154-8.763 11.45 6.467zm1.144.647l3.208 1.81c.883.498.883 1.314 0 1.812l-3.208 1.81-2.07-2.07 2.07-2.362z"/></svg>
                Google Play Store
            </a>
        </div>

        <div class="instructions">
            <div class="step">
                <span class="step-num">1</span>
                <span>Tap <strong>Copy Code</strong> above</span>
            </div>
            <div class="step">
                <span class="step-num">2</span>
                <span>Open or download <strong>{platform_name}</strong> on Google Play</span>
            </div>
            <div class="step">
                <span class="step-num">3</span>
                <span>Enter the code when signing up to claim bonuses</span>
            </div>
        </div>
    </div>

    <script>
        const refCode = "{clean_code}";
        const primaryDeepLink = "{primary_deep_link}";
        const fallbackDeepLink = "{fallback_deep_link}";
        const intentUrl = "{intent_url}";
        const playStoreUrl = "{play_store_url}";
        const isMobile = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
        const isAndroid = /Android/i.test(navigator.userAgent);

        function showToast(msg) {{
            const toast = document.getElementById('toastMessage');
            if (toast) {{
                toast.innerText = msg;
                toast.classList.remove('hidden');
                toast.classList.add('visible');
                setTimeout(() => {{
                    toast.classList.remove('visible');
                    setTimeout(() => {{ toast.classList.add('hidden'); }}, 250);
                }}, 2500);
            }}
        }}

        function copyCode() {{
            const codeEl = document.getElementById('refCode');
            const codeToCopy = (codeEl ? codeEl.innerText || codeEl.textContent : refCode || '').trim();
            const btn = document.getElementById('copyBtn');
            const btnText = document.getElementById('copyBtnText');

            function onCopySuccess() {{
                if (btnText) btnText.innerText = '✓ Copied!';
                if (btn) btn.classList.add('copied');
                showToast('✓ Referral code copied to clipboard!');
                setTimeout(() => {{
                    if (btnText) btnText.innerText = 'Copy Code';
                    if (btn) btn.classList.remove('copied');
                }}, 2200);
            }}

            if (navigator.clipboard && window.isSecureContext) {{
                navigator.clipboard.writeText(codeToCopy).then(onCopySuccess).catch(() => {{
                    fallbackCopy(codeToCopy, onCopySuccess);
                }});
            }} else {{
                fallbackCopy(codeToCopy, onCopySuccess);
            }}
        }}

        function fallbackCopy(text, callback) {{
            try {{
                const textarea = document.createElement('textarea');
                textarea.value = text;
                textarea.setAttribute('readonly', '');
                textarea.style.position = 'fixed';
                textarea.style.top = '-9999px';
                textarea.style.left = '-9999px';
                textarea.style.opacity = '0';
                document.body.appendChild(textarea);
                textarea.focus();
                textarea.select();
                const successful = document.execCommand('copy');
                document.body.removeChild(textarea);
                if (successful) {{
                    callback();
                    return;
                }}
            }} catch (err) {{}}

            const promptResult = window.prompt("Copy your referral code below:", text);
            if (promptResult !== null) {{
                callback();
            }}
        }}

        function openFitworksApp() {{
            // Courtesy copy to clipboard
            if (refCode && navigator.clipboard && window.isSecureContext) {{
                navigator.clipboard.writeText(refCode).catch(() => {{}});
            }}

            if (!isMobile) {{
                showToast("Fitworks is available on Android. Opening Google Play Store...");
                setTimeout(() => {{
                    window.open(playStoreUrl, '_blank');
                }}, 600);
                return;
            }}

            let appOpened = false;
            function markAppOpened() {{
                appOpened = true;
            }}
            document.addEventListener('visibilitychange', () => {{
                if (document.hidden) markAppOpened();
            }});
            window.addEventListener('pagehide', markAppOpened);

            if (isAndroid) {{
                window.location.href = intentUrl;
            }} else {{
                window.location.href = primaryDeepLink;
            }}

            setTimeout(() => {{
                if (!appOpened && !document.hidden) {{
                    showToast("Fitworks app not installed. Redirecting to Google Play...");
                    setTimeout(() => {{
                        window.location.href = playStoreUrl;
                    }}, 600);
                }}
            }}, 1800);
        }}
    </script>
</body>
</html>"""
        from django.http import HttpResponse
        return HttpResponse(html_content, content_type="text/html; charset=utf-8")


class ClientChallengeViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated, IsRewardClient]

    def _get_queryset(self, request):
        from django.db.models import Case, IntegerField, Prefetch, When
        from django.utils import timezone
        from apps.rewards.models import ProgramStatus, ProgramType, RuleStatus

        tenant = get_request_tenant(request)
        now = timezone.now()
        include_expired = request.query_params.get('include_expired', '').lower() in ('true', '1', 'yes')
        program_type = request.query_params.get('program_type')
        search = (request.query_params.get('search') or '').strip()

        active_rules_qs = RewardRule.all_objects.filter(
            tenant=tenant,
            status=RuleStatus.ACTIVE,
        ).order_by('-priority', '-created_at')

        qs = (
            RewardProgram.all_objects.filter(
                tenant=tenant,
                status=ProgramStatus.ACTIVE,
                rules__status=RuleStatus.ACTIVE,
            )
            .distinct()
            .prefetch_related(Prefetch('rules', queryset=active_rules_qs))
        )

        if not include_expired:
            qs = qs.filter(Q(end_date__isnull=True) | Q(end_date__gte=now))

        if program_type:
            qs = qs.filter(program_type=program_type)

        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(description__icontains=search))

        return qs.annotate(
            is_challenge_type=Case(
                When(program_type=ProgramType.CHALLENGE, then=0),
                default=1,
                output_field=IntegerField(),
            )
        ).order_by('is_challenge_type', 'end_date', '-created_at')

    def list(self, request):
        from apps.rewards.challenge_service import serialize_client_challenges

        tenant = get_request_tenant(request)
        programs = self._get_queryset(request)
        data = serialize_client_challenges(programs, request.user, tenant, request=request)
        return Response({
            'count': len(data),
            'challenges': data,
            'results': data,
        })

    def retrieve(self, request, pk=None):
        from apps.rewards.challenge_service import serialize_client_challenges

        tenant = get_request_tenant(request)
        program = self._get_queryset(request).filter(pk=pk).first()
        if not program:
            return Response({'detail': 'Challenge not found.'}, status=status.HTTP_404_NOT_FOUND)
        data = serialize_client_challenges([program], request.user, tenant, request=request)
        return Response(data[0])


