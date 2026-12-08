from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.scheduling.models import Package, PackageGrantSource, PackageType
from apps.scheduling.permissions import IsGymStaffOrOwner, IsOwnerOrManager
from apps.scheduling.serializers import PackageSerializer, PackageTypeSerializer
from apps.users.models import UserRole


class MembershipPlanViewSet(viewsets.ModelViewSet):
    """
    Gym Owner / Manager CRUD for multi-entitlement Membership Plans
    (classes + appointments + events allowances, finite or unlimited).
    Clients can list & retrieve active membership plans and start Stripe Checkout.
    """
    serializer_class = PackageTypeSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'stats']:
            return [IsAuthenticated(), IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        qs = PackageType.all_objects.filter(
            tenant=tenant,
            service_type=PackageType.ServiceType.MEMBERSHIP,
        ).select_related('location', 'tenant').order_by('-is_featured', '-created_at')

        location_id = self.request.query_params.get('location') or self.request.query_params.get('location_id')
        if location_id:
            qs = qs.filter(location_id=location_id)

        if getattr(self.request.user, 'role', None) == UserRole.CLIENT:
            qs = qs.filter(is_active=True)

        return qs

    def create(self, request, *args, **kwargs):
        data = request.data.dict() if hasattr(request.data, 'dict') else dict(request.data)
        data['service_type'] = PackageType.ServiceType.MEMBERSHIP
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        instance = serializer.save(tenant=tenant, service_type=PackageType.ServiceType.MEMBERSHIP)
        return Response(self.get_serializer(instance).data, status=status.HTTP_201_CREATED)

    def perform_update(self, serializer):
        serializer.save(service_type=PackageType.ServiceType.MEMBERSHIP)

    @action(detail=True, methods=['post'], url_path='checkout')
    def checkout(self, request, pk=None):
        """
        Starts a Stripe Checkout Session for a client to purchase this Membership Plan.
        Delegates directly to StripePackageService so webhooks, renewals, freeze, cancel,
        and automatic £5 referral discounts all work identically.
        """
        user = request.user
        if user.role != UserRole.CLIENT:
            return Response({"detail": "Only clients can purchase memberships via checkout."}, status=status.HTTP_403_FORBIDDEN)

        plan = self.get_object()
        if not plan.is_active:
            return Response({"detail": "This membership plan is no longer active."}, status=status.HTTP_400_BAD_REQUEST)

        success_url = request.data.get('success_url') or 'https://fitverx.com/membership/success'
        cancel_url = request.data.get('cancel_url') or 'https://fitverx.com/membership/cancel'

        from apps.payments.stripe_package_service import StripePackageService
        try:
            session_url = StripePackageService.create_package_checkout_session(
                client=user,
                package_type=plan,
                success_url=success_url,
                cancel_url=cancel_url,
            )
            return Response({"checkout_url": session_url, "membership_id": str(plan.id)}, status=status.HTTP_200_OK)
        except Exception as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class ClientMembershipViewSet(viewsets.ModelViewSet):
    """
    Lists, retrieves, and assigns purchased/active multi-entitlement Client Memberships.
    - Clients see their own memberships and can call `GET /my-balance/` for combined remaining allowances.
    - Staff / Managers / Owners can view all gym client memberships and manually assign a membership.
    """
    serializer_class = PackageSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAuthenticated(), IsGymStaffOrOwner()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        qs = Package.all_objects.filter(
            tenant=tenant,
            package_type__service_type=PackageType.ServiceType.MEMBERSHIP,
        ).select_related('client', 'client__profile', 'package_type', 'package_type__location', 'assigned_by').order_by('-purchased_at')

        if user.role == UserRole.CLIENT:
            qs = qs.filter(client=user)
        else:
            client_id = self.request.query_params.get('client') or self.request.query_params.get('client_id')
            if client_id:
                qs = qs.filter(client_id=client_id)

        status_param = self.request.query_params.get('status')
        if status_param:
            qs = qs.filter(status__iexact=status_param.strip())

        return qs

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        pkg_type = serializer.validated_data['package_type']
        from datetime import timedelta
        expires_at = serializer.validated_data.get('expires_at') or (
            timezone.now() + timedelta(days=pkg_type.validity_days)
        )
        instance = serializer.save(
            tenant=tenant,
            expires_at=expires_at,
            assigned_by=self.request.user,
            grant_source=PackageGrantSource.MANUAL_COMPLIMENTARY if self.request.data.get('is_complimentary') else PackageGrantSource.PURCHASE,
            is_complimentary=bool(self.request.data.get('is_complimentary', False)),
        )
        try:
            from apps.rewards.referral_discount_service import ReferralDiscountService
            ReferralDiscountService.recalculate_for_referee(instance.client)
        except Exception:
            pass

    @action(detail=False, methods=['get'], url_path='my-balance')
    def my_balance(self, request):
        """
        Returns the client's combined remaining classes, appointments, and events allowances
        across all active, non-expired memberships (and optional client_id for staff).
        """
        user = request.user
        tenant = getattr(request, 'tenant', None) or getattr(user, 'tenant', None)
        target_client_id = user.id
        if user.role != UserRole.CLIENT and (request.query_params.get('client_id') or request.query_params.get('client')):
            target_client_id = request.query_params.get('client_id') or request.query_params.get('client')

        now = timezone.now()
        active_memberships = list(
            Package.all_objects.filter(
                tenant=tenant,
                client_id=target_client_id,
                status='active',
                expires_at__gt=now,
                package_type__service_type=PackageType.ServiceType.MEMBERSHIP,
            ).select_related('package_type', 'package_type__location')
        )

        unlimited_classes = any(m.package_type.unlimited_classes for m in active_memberships)
        unlimited_appointments = any(m.package_type.unlimited_appointments for m in active_memberships)
        unlimited_events = any(m.package_type.unlimited_events for m in active_memberships)

        return Response({
            'client_id': str(target_client_id),
            'active_memberships_count': len(active_memberships),
            'classes': {
                'unlimited': unlimited_classes,
                'remaining': None if unlimited_classes else sum(m.class_credits_remaining for m in active_memberships),
            },
            'appointments': {
                'unlimited': unlimited_appointments,
                'remaining': None if unlimited_appointments else sum(m.appointment_credits_remaining for m in active_memberships),
            },
            'events': {
                'unlimited': unlimited_events,
                'remaining': None if unlimited_events else sum(m.event_credits_remaining for m in active_memberships),
            },
            'memberships': PackageSerializer(active_memberships, many=True).data,
        }, status=status.HTTP_200_OK)
