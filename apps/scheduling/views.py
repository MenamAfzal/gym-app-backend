from django.shortcuts import get_object_or_404
from django.db import transaction, models
from django.db.models import Q, Count, F
from django.utils import timezone
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import viewsets, status, permissions, serializers, filters, parsers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.pagination import PageNumberPagination
from django_filters.rest_framework import DjangoFilterBackend
import logging
from datetime import datetime, timedelta, time, timezone as datetime_timezone
from apps.core.tenants.context import get_current_tenant, set_current_tenant

from .models import (
    Location, Room, SpotType, RoomLayout, Spot, StaffLocation, StaffAvailability, ClassTemplate,
    RecurrenceRule, ClassSession, ZoomClass, Booking, Appointment, Waitlist,
    SubstituteRequest, PackageType, Package, Payment, CancellationPolicy,
    StaffClientAssignment, Event, EventSession, EventEnrollment,
    TenantBookingSettings, FreeCreditGrant, FreeCreditGrantSubtypeBalance
)
from .serializers import (
    LocationSerializer, RoomSerializer, SpotTypeSerializer, RoomLayoutSerializer,
    RoomLayoutCreateSerializer, BookingChangeSpotSerializer, StaffLocationSerializer,
    StaffAvailabilitySerializer, ClassTemplateSerializer, RecurrenceRuleSerializer,
    ClassSessionSerializer, ZoomClassSerializer, BookingCreateSerializer, BookingReadSerializer,
    BookingEditSerializer, AppointmentSerializer, WaitlistSerializer,
    SubstituteRequestSerializer, PackageTypeSerializer, PackageSerializer,
    PaymentSerializer, CancellationPolicySerializer,
    StaffAssignClientSerializer,
    EventListSerializer, EventDetailSerializer, EventCreateUpdateSerializer,
    EventSessionSerializer, EventEnrollmentSerializer, EventEnrollRequestSerializer, EventRosterSerializer,
    TenantBookingSettingsSerializer, FreeCreditGrantSerializer, FreeCreditGrantCreateSerializer
)
from .location_entitlement import PausedLocationGuardMixin, assert_location_active
from .services import (
    create_layout, update_layout, change_booking_spot, SpotUnavailableError,
    check_staff_availability_conflict, deduct_free_credit_grant, refund_free_credit_grant,
)
from .event_services import (
    enroll_client, cancel_enrollment, check_in_attendee, cancel_event,
    EventPaymentRequiredError, EventCapacityError, EventRegistrationError
)
from .permissions import (
    IsAuthenticated, IsOwnerOrManager, IsGymStaffOrOwner, IsFrontDeskOrAdmin,
    IsInstructor, IsClient, IsAssignedClient
)
from apps.users.models import User, UserRole
from apps.users.permission_service import PermissionService

logger = logging.getLogger(__name__)


def _is_admin_or_staff_actor(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False):
        return True
    return getattr(user, 'role', None) in [
        UserRole.GYM_OWNER,
        UserRole.GYM_MANAGER,
        UserRole.FRONT_DESK,
        UserRole.TRAINER,
        UserRole.PLATFORM_ADMIN,
    ]


def _parse_refund_credits_choice(request):
    """
    Parses optional admin refund choice (`refund_credits`, `refund_credit`, `refund`)
    from request body or query parameters.
    Returns True, False, or None if not provided.
    """
    raw = None
    data = getattr(request, 'data', None)
    if isinstance(data, dict):
        for key in ('refund_credits', 'refund_credit', 'refund'):
            if key in data and data[key] is not None and data[key] != '':
                raw = data[key]
                break
    if raw is None:
        qp = getattr(request, 'query_params', None)
        if qp is not None:
            for key in ('refund_credits', 'refund_credit', 'refund'):
                if key in qp and qp.get(key) not in (None, ''):
                    raw = qp.get(key)
                    break
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    s = str(raw).strip().lower()
    if s in ('true', '1', 'yes', 'y'):
        return True
    if s in ('false', '0', 'no', 'n'):
        return False
    return None

_STAFF_FILTER_KEYS = (
    'staff', 'staff_id', 'staff_ids', 'staff[]', 'staff_id[]', 'staff_ids[]',
    'trainer', 'trainer_id', 'trainer_ids', 'trainer[]', 'trainer_id[]', 'trainer_ids[]',
    'provider', 'provider_id', 'provider_ids', 'provider[]', 'provider_id[]', 'provider_ids[]',
    'instructor', 'instructor_id', 'instructor_ids', 'instructor[]', 'instructor_id[]', 'instructor_ids[]',
)


def _extract_uuid_list(params, keys=_STAFF_FILTER_KEYS):
    import uuid as uuid_cls
    raw_values = []
    for key in keys:
        if hasattr(params, 'getlist'):
            vals = params.getlist(key)
            if vals:
                raw_values.extend(vals)
        elif key in params and params[key] is not None:
            raw_values.append(params[key])

    valid_ids = []
    seen = set()
    for val in raw_values:
        for part in str(val).replace('[', '').replace(']', '').replace('"', '').replace("'", '').split(','):
            token = part.strip()
            if not token or token in seen:
                continue
            try:
                uuid_cls.UUID(token)
                seen.add(token)
                valid_ids.append(token)
            except (ValueError, AttributeError):
                continue
    return valid_ids


def _apply_date_range_filter(qs, params, field_name='start_at'):
    single_date = params.get('date')
    if single_date:
        d = parse_date(str(single_date)) or str(single_date)[:10]
        return qs.filter(**{f'{field_name}__date': d})

    date_from = params.get('date_from') or params.get('start_date')
    date_to = params.get('date_to') or params.get('end_date')

    if date_from:
        df_str = str(date_from).strip()
        if len(df_str) == 10 and parse_date(df_str):
            qs = qs.filter(**{f'{field_name}__date__gte': parse_date(df_str)})
        else:
            qs = qs.filter(**{f'{field_name}__gte': parse_datetime(df_str) or df_str})

    if date_to:
        dt_str = str(date_to).strip()
        if len(dt_str) == 10 and parse_date(dt_str):
            qs = qs.filter(**{f'{field_name}__date__lte': parse_date(dt_str)})
        else:
            qs = qs.filter(**{f'{field_name}__lte': parse_datetime(dt_str) or dt_str})

    return qs


class StandardResultsSetPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 1000

    def paginate_queryset(self, queryset, request, view=None):
        params = getattr(request, 'query_params', getattr(request, 'GET', {}))
        pagination_param = params.get('pagination', '').lower()
        if pagination_param in ['false', '0', 'no']:
            return None
        return super().paginate_queryset(queryset, request, view)

    def get_page_size(self, request):
        if self.page_size_query_param:
            params = getattr(request, 'query_params', getattr(request, 'GET', {}))
            val = params.get(self.page_size_query_param)
            if val and str(val).lower() == 'all':
                return self.max_page_size
        return super().get_page_size(request)


class LocationViewSet(viewsets.ModelViewSet):
    queryset = Location.all_objects.all()
    serializer_class = LocationSerializer
    permission_app = 'scheduling'
    permission_resource = 'locations'
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'set_primary']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        from .location_entitlement import get_active_location_ids
        qs = Location.objects.all()
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        is_platform_admin = getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN

        if getattr(user, 'role', None) in [UserRole.TRAINER, UserRole.FRONT_DESK]:
            qs = qs.filter(location_staff__staff=user).distinct()
        elif getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if self.action == 'list':
                manager_loc_ids = PermissionService.get_manager_location_ids(user)
            else:
                manager_loc_ids = PermissionService.get_manager_location_ids(user, include_paused=True)
            if manager_loc_ids is not None:
                qs = qs.filter(id__in=manager_loc_ids)

        if self.action == 'list' and not is_platform_admin:
            include_paused = str(self.request.query_params.get('include_paused', '')).strip().lower() in ('true', '1', 'yes')
            if not include_paused:
                active_ids = get_active_location_ids(tenant)
                if active_ids is not None:
                    qs = qs.filter(id__in=active_ids)
        return qs

    def _is_owner_promoting_to_primary(self):
        user = getattr(self.request, 'user', None)
        if not user or not (
            getattr(user, 'is_superuser', False)
            or getattr(user, 'role', None) in (UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN)
        ):
            return False
        if self.action == 'set_primary':
            return True
        if self.action in ('update', 'partial_update'):
            data = getattr(self.request, 'data', None)
            if isinstance(data, dict):
                raw = data.get('is_primary')
                return raw is True or str(raw).strip().lower() in ('true', '1')
        return False

    def get_object(self):
        obj = super().get_object()
        if self.action in ('retrieve', 'update', 'partial_update', 'destroy', 'set_primary'):
            if not self._is_owner_promoting_to_primary():
                from .location_entitlement import assert_location_active
                tenant = getattr(self.request, 'tenant', None) or getattr(obj, 'tenant', None)
                assert_location_active(obj, user=self.request.user, tenant=tenant)
        return obj

    @transaction.atomic
    def perform_create(self, serializer):
        from rest_framework.exceptions import PermissionDenied
        from .location_entitlement import is_multi_location_restricted
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        is_platform_admin = getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN
        existing_count = Location.all_objects.filter(tenant=tenant).count() if tenant else 0
        if not is_platform_admin and existing_count >= 1 and is_multi_location_restricted(tenant):
            raise PermissionDenied(
                "Your current plan only supports 1 location. Please purchase or renew the Multi-Location feature in Billing to add additional locations."
            )
        wants_primary = existing_count == 0 or bool(serializer.validated_data.get('is_primary', False))
        if wants_primary and tenant:
            Location.all_objects.filter(tenant=tenant, is_primary=True).update(is_primary=False)
        location = serializer.save(tenant=tenant, is_primary=wants_primary)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            StaffLocation.objects.get_or_create(staff=user, location=location, tenant=tenant)

    @transaction.atomic
    def perform_update(self, serializer):
        instance = serializer.instance
        tenant = instance.tenant or getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        if serializer.validated_data.get('is_primary') is True and tenant:
            Location.all_objects.filter(tenant=tenant).exclude(id=instance.id).update(is_primary=False)
            serializer.save(is_primary=True)
        else:
            serializer.save()

    @transaction.atomic
    def perform_destroy(self, instance):
        tenant = instance.tenant
        was_primary = instance.is_primary
        loc_id = instance.id
        instance.delete()
        if was_primary and tenant:
            next_primary = Location.all_objects.filter(tenant=tenant).exclude(id=loc_id).order_by('created_at', 'id').first()
            if next_primary:
                next_primary.is_primary = True
                next_primary.save(update_fields=['is_primary', 'updated_at'])

    @action(detail=True, methods=['post'], url_path='set-primary', permission_classes=[IsOwnerOrManager])
    @transaction.atomic
    def set_primary(self, request, pk=None):
        location = self.get_object()
        tenant = location.tenant or getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        if tenant:
            Location.all_objects.filter(tenant=tenant).exclude(id=location.id).update(is_primary=False)
        location.is_primary = True
        location.save(update_fields=['is_primary', 'updated_at'])
        return Response(
            {
                "detail": "Primary location updated successfully.",
                "location": LocationSerializer(location, context={'request': request}).data,
            },
            status=status.HTTP_200_OK,
        )


class RoomViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = Room.all_objects.all()
    serializer_class = RoomSerializer
    permission_classes = [IsAuthenticated]
    location_filter_field = 'location_id'

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'restore']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        include_deleted = self.request.query_params.get('include_deleted') == '1'
        if include_deleted:
            qs = Room.objects.select_related('location').all()
        else:
            qs = Room.objects.alive().select_related('location')

        user = self.request.user
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(location_id__in=manager_loc_ids)
        elif getattr(user, 'role', None) in [UserRole.TRAINER, UserRole.FRONT_DESK]:
            qs = qs.filter(location__location_staff__staff=user).distinct()
            
        location_id = self.kwargs.get('location_pk') or self.request.query_params.get('location')
        if location_id:
            qs = qs.filter(location_id=location_id)
        return qs

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None) or self.request.user.tenant
        location_pk = self.kwargs.get('location_pk')
        loc = serializer.validated_data.get('location')
        target_loc_id = loc.id if loc else location_pk
        user = self.request.user
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.is_manager_assigned_to_location(user, target_loc_id):
                raise serializers.ValidationError({"location": "You are not assigned to this location."})
        if location_pk and not serializer.validated_data.get('location'):
            serializer.save(tenant=tenant, location_id=location_pk)
        elif serializer.validated_data.get('location'):
            serializer.save(tenant=tenant)
        else:
            raise serializers.ValidationError({"location": "Location is required."})

    @action(detail=True, methods=['post'], permission_classes=[IsOwnerOrManager])
    def restore(self, request, pk=None):
        room = Room.all_objects.get(id=pk)
        room.restore()
        return Response(RoomSerializer(room).data)


class SpotTypeViewSet(viewsets.ModelViewSet):
    queryset = SpotType.all_objects.all()
    serializer_class = SpotTypeSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        tenant = (
            getattr(self.request, 'tenant', None)
            or getattr(self.request.user, 'tenant', None)
            or get_current_tenant()
        )
        if tenant:
            qs = SpotType.all_objects.filter(tenant=tenant)
        elif self.request.user.is_superuser or getattr(self.request.user, 'role', None) == UserRole.PLATFORM_ADMIN:
            qs = SpotType.all_objects.all()
        else:
            qs = SpotType.objects.all()

        qs = qs.select_related('location').prefetch_related('spots')

        user = self.request.user
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(location_id__in=manager_loc_ids)
        elif getattr(user, 'role', None) in [UserRole.TRAINER, UserRole.FRONT_DESK]:
            qs = qs.filter(location__location_staff__staff=user).distinct()

        location_id = self.kwargs.get('location_pk') or self.request.query_params.get('location')
        if location_id:
            qs = qs.filter(location_id=location_id)
        return qs.order_by('name')

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            header_tenant_id = (
                request.headers.get('X-Tenant-Id')
                or request.headers.get('X-Tenant-ID')
                or request.META.get('HTTP_X_TENANT_ID')
            )
            if header_tenant_id:
                try:
                    from apps.core.tenants.models import Tenant
                    tenant = Tenant.objects.filter(id=header_tenant_id).first()
                except Exception:
                    pass
        if not tenant and getattr(request.user, 'is_authenticated', False) and getattr(request.user, 'tenant', None):
            tenant = request.user.tenant
        if not tenant:
            tenant = get_current_tenant()
        if tenant:
            request.tenant = tenant
            set_current_tenant(tenant)

    def perform_create(self, serializer):
        tenant = (
            getattr(self.request, 'tenant', None)
            or getattr(self.request.user, 'tenant', None)
            or get_current_tenant()
        )
        location_pk = self.kwargs.get('location_pk')
        loc = serializer.validated_data.get('location')
        target_loc_id = loc.id if loc else location_pk
        user = self.request.user
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.is_manager_assigned_to_location(user, target_loc_id):
                raise serializers.ValidationError({"location": "You are not assigned to this location."})
        if location_pk and not serializer.validated_data.get('location'):
            serializer.save(tenant=tenant, location_id=location_pk)
        elif serializer.validated_data.get('location'):
            serializer.save(tenant=tenant)
        else:
            raise serializers.ValidationError({"location": "Location is required."})

    def perform_update(self, serializer):
        tenant = (
            getattr(self.request, 'tenant', None)
            or getattr(self.request.user, 'tenant', None)
            or get_current_tenant()
        )
        serializer.save(tenant=tenant)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        from .models import Spot
        spots_count = Spot.all_objects.filter(spot_type=instance).count()
        if spots_count > 0:
            return Response(
                {
                    "detail": f"Cannot delete spot type '{instance.name}' because it is currently used by {spots_count} spot(s) in room layouts. Please remove or reassign those spots first.",
                    "code": "spot_type_in_use",
                    "spots_count": spots_count
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        try:
            instance.delete()
        except models.ProtectedError:
            spots_count = Spot.all_objects.filter(spot_type=instance).count()
            return Response(
                {
                    "detail": f"Cannot delete spot type '{instance.name}' because it is in use by existing layouts.",
                    "code": "spot_type_in_use",
                    "spots_count": spots_count
                },
                status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {"detail": f"Spot type '{instance.name}' deleted successfully."},
            status=status.HTTP_200_OK
        )


class RoomLayoutViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'restore']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.action == 'create':
            return RoomLayoutCreateSerializer
        return RoomLayoutSerializer

    def get_queryset(self):
        include_deleted = self.request.query_params.get('include_deleted') == '1'
        if include_deleted:
            qs = RoomLayout.objects.select_related('room', 'room__location')
        else:
            qs = RoomLayout.objects.alive().select_related('room', 'room__location')

        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(room__location_id__in=manager_loc_ids)

        qs = qs.prefetch_related('spots__spot_type')
        room_id = self.kwargs.get('room_pk') or self.request.query_params.get('room')
        if room_id:
            qs = qs.filter(room_id=room_id)
        return qs

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        tenant = getattr(request, 'tenant', None) or request.user.tenant
        data = serializer.validated_data.copy()

        if 'room_pk' in self.kwargs and not data.get('room'):
            data['room'] = Room.objects.get(id=self.kwargs['room_pk'])
        elif not data.get('room'):
            raise serializers.ValidationError({"room": "Room is required."})

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.is_manager_assigned_to_location(request.user, data['room'].location_id):
                raise serializers.ValidationError({"room": "You are not assigned to this location."})

        try:
            layout = create_layout(
                tenant=tenant,
                room=data['room'],
                name=data['name'],
                grid_rows=data['grid_rows'],
                grid_cols=data['grid_cols'],
                spots_data=data.get('spots', [])
            )
        except DjangoValidationError as e:
            detail = e.message_dict if hasattr(e, 'message_dict') else (e.messages if hasattr(e, 'messages') else str(e))
            raise ValidationError(detail)

        layout = self.get_queryset().get(id=layout.id)
        read_serializer = RoomLayoutSerializer(layout)
        return Response(read_serializer.data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        name = request.data.get('name', instance.name if not partial else None)
        grid_rows = request.data.get('grid_rows', instance.grid_rows if not partial else None)
        grid_cols = request.data.get('grid_cols', instance.grid_cols if not partial else None)
        spots_data = request.data.get('spots', None)

        try:
            update_layout(
                layout=instance,
                name=name,
                grid_rows=grid_rows,
                grid_cols=grid_cols,
                spots_data=spots_data
            )
        except DjangoValidationError as e:
            detail = e.message_dict if hasattr(e, 'message_dict') else (e.messages if hasattr(e, 'messages') else str(e))
            raise ValidationError(detail)

        layout = self.get_queryset().get(id=instance.id)
        read_serializer = RoomLayoutSerializer(layout)
        return Response(read_serializer.data)

    @action(detail=True, methods=['post'], permission_classes=[IsOwnerOrManager])
    def restore(self, request, pk=None):
        layout = RoomLayout.all_objects.get(id=pk)
        layout.restore()
        return Response(RoomLayoutSerializer(layout).data)

    @action(detail=True, methods=['get'])
    def classes(self, request, pk=None):
        layout = self.get_object()
        sessions = ClassSession.objects.filter(
            layout=layout,
            start_at__gte=timezone.now()
        ).select_related('template', 'room', 'staff')
        return Response(ClassSessionSerializer(sessions, many=True, context={'request': request}).data)


class StaffLocationViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = StaffLocation.all_objects.all()
    serializer_class = StaffLocationSerializer
    location_filter_field = 'location_id'

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [permissions.IsAuthenticated()]
        return [IsOwnerOrManager()]

    def get_queryset(self):
        qs = StaffLocation.objects.select_related('staff', 'staff__profile', 'location')
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(location_id__in=manager_loc_ids)

        location_id = (
            self.request.query_params.get('location')
            or self.request.query_params.get('location_id')
            or self.request.query_params.get('locationId')
        )
        if location_id:
            qs = qs.filter(location_id=location_id)
        staff_id = self.request.query_params.get('staff') or self.request.query_params.get('staff_id')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        return qs

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        if getattr(instance.staff, 'role', None) == UserRole.GYM_MANAGER:
            remaining = StaffLocation.objects.filter(staff=instance.staff).exclude(pk=instance.pk).count()
            if remaining == 0:
                return Response(
                    {"detail": "Cannot remove the last assigned location from a Gym Manager. Every Manager must have at least one assigned location."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        return super().destroy(request, *args, **kwargs)


class StaffAvailabilityViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = StaffAvailability.all_objects.all()
    serializer_class = StaffAvailabilitySerializer
    permission_app = 'scheduling'
    permission_resource = 'staff_availability'
    permission_classes = [IsAuthenticated]
    location_filter_field = 'location_id'

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        if getattr(user, 'role', None) in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN] or getattr(user, 'is_staff', False):
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        if tenant:
            qs = StaffAvailability.all_objects.filter(tenant=tenant).select_related('staff', 'staff__profile', 'location')
        else:
            qs = StaffAvailability.objects.select_related('staff', 'staff__profile', 'location')
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(
                    Q(staff=user) |
                    Q(location_id__in=manager_loc_ids) |
                    Q(staff__staff_locations__location_id__in=manager_loc_ids) |
                    Q(staff__profile__primary_location_id__in=manager_loc_ids)
                ).distinct()

        staff_id = self.request.query_params.get('staff') or self.request.query_params.get('staff_id')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        location_id = (
            self.request.query_params.get('location')
            or self.request.query_params.get('location_id')
            or self.request.query_params.get('locationId')
        )
        if location_id:
            qs = qs.filter(location_id=location_id)

        is_blackout_param = self.request.query_params.get('is_blackout')
        if is_blackout_param is not None and str(is_blackout_param).strip() != '':
            val_lower = str(is_blackout_param).strip().lower()
            if val_lower in ('true', '1', 'yes'):
                qs = qs.filter(is_blackout=True)
            elif val_lower in ('false', '0', 'no'):
                qs = qs.filter(is_blackout=False)

        weekday_param = self.request.query_params.get('weekday') or self.request.query_params.get('weekday_or_date')
        if weekday_param:
            qs = qs.filter(weekday_or_date__iexact=str(weekday_param).strip())

        date_param = self.request.query_params.get('date')
        if date_param:
            parsed_d = parse_date(str(date_param).strip())
            if parsed_d:
                from .services import get_candidate_intervals_for_target_date, _interval_overlaps
                from datetime import time as time_cls
                day_start = timezone.make_aware(datetime.combine(parsed_d, time_cls(0, 0, 0)), datetime_timezone.utc)
                day_end = timezone.make_aware(datetime.combine(parsed_d + timedelta(days=1), time_cls(0, 0, 0)), datetime_timezone.utc)
                matching_ids = []
                for item in qs:
                    intervals = get_candidate_intervals_for_target_date(
                        item.weekday_or_date, item.start_time, item.end_time, parsed_d
                    )
                    if any(_interval_overlaps(day_start, day_end, s_dt, e_dt) for s_dt, e_dt in intervals):
                        matching_ids.append(item.id)
                qs = qs.filter(id__in=matching_ids)
            else:
                qs = qs.filter(weekday_or_date__iexact=str(date_param).strip())

        return qs

    def perform_create(self, serializer):
        from rest_framework.exceptions import PermissionDenied
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        target_staff = serializer.validated_data.get('staff') or user
        if getattr(user, 'role', None) == UserRole.TRAINER and target_staff.id != user.id:
            raise PermissionDenied("You can only manage your own availability.")
        location = serializer.validated_data.get('location')
        check_staff_availability_conflict(
            staff=target_staff,
            weekday_or_date=serializer.validated_data.get('weekday_or_date', ''),
            start_time=serializer.validated_data.get('start_time'),
            end_time=serializer.validated_data.get('end_time'),
            is_blackout=serializer.validated_data.get('is_blackout', False),
            location=location,
            action='create',
        )
        if getattr(user, 'role', None) == UserRole.TRAINER and not serializer.validated_data.get('staff'):
            instance = serializer.save(tenant=tenant, staff=user)
        else:
            instance = serializer.save(tenant=tenant)

        from .tasks import notify_staff_availability_activity
        notify_staff_availability_activity(
            tenant=tenant or getattr(instance, 'tenant', None),
            staff=instance.staff,
            weekday_or_date=instance.weekday_or_date,
            start_time=instance.start_time,
            end_time=instance.end_time,
            is_blackout=instance.is_blackout,
            action='created',
            location=instance.location,
            actor=user,
            entity_id=instance.id,
        )

    def perform_update(self, serializer):
        from rest_framework.exceptions import PermissionDenied
        instance = serializer.instance
        user = self.request.user
        target_staff = serializer.validated_data.get('staff') or instance.staff
        if getattr(user, 'role', None) == UserRole.TRAINER and (instance.staff_id != user.id or target_staff.id != user.id):
            raise PermissionDenied("You can only manage your own availability.")
        weekday_or_date = serializer.validated_data.get('weekday_or_date', instance.weekday_or_date)
        start_time = serializer.validated_data.get('start_time', instance.start_time)
        end_time = serializer.validated_data.get('end_time', instance.end_time)
        is_blackout = serializer.validated_data.get('is_blackout', instance.is_blackout)
        location = serializer.validated_data.get('location', instance.location)

        check_staff_availability_conflict(
            staff=target_staff,
            weekday_or_date=weekday_or_date,
            start_time=start_time,
            end_time=end_time,
            is_blackout=is_blackout,
            location=location,
            action='update',
            current_instance=instance,
        )
        updated = serializer.save()

        from .tasks import notify_staff_availability_activity
        notify_staff_availability_activity(
            tenant=getattr(self.request, 'tenant', None) or getattr(updated, 'tenant', None) or getattr(updated.staff, 'tenant', None),
            staff=updated.staff,
            weekday_or_date=updated.weekday_or_date,
            start_time=updated.start_time,
            end_time=updated.end_time,
            is_blackout=updated.is_blackout,
            action='updated',
            location=updated.location,
            actor=self.request.user,
            entity_id=updated.id,
        )

    def destroy(self, request, *args, **kwargs):
        from rest_framework.exceptions import PermissionDenied
        instance = self.get_object()
        if getattr(request.user, 'role', None) == UserRole.TRAINER and instance.staff_id != request.user.id:
            raise PermissionDenied("You can only manage your own availability.")
        check_staff_availability_conflict(
            staff=instance.staff,
            weekday_or_date=instance.weekday_or_date,
            start_time=instance.start_time,
            end_time=instance.end_time,
            is_blackout=instance.is_blackout,
            location=instance.location,
            action='delete',
            current_instance=instance,
        )
        staff_obj = instance.staff
        tenant_obj = getattr(request, 'tenant', None) or getattr(instance, 'tenant', None) or getattr(staff_obj, 'tenant', None)
        weekday_val = instance.weekday_or_date
        start_val = instance.start_time
        end_val = instance.end_time
        blackout_val = instance.is_blackout
        loc_obj = instance.location
        avail_id = instance.id

        response = super().destroy(request, *args, **kwargs)

        from .tasks import notify_staff_availability_activity
        notify_staff_availability_activity(
            tenant=tenant_obj,
            staff=staff_obj,
            weekday_or_date=weekday_val,
            start_time=start_val,
            end_time=end_val,
            is_blackout=blackout_val,
            action='deleted',
            location=loc_obj,
            actor=request.user,
            entity_id=avail_id,
        )
        return response


class ClassTemplateViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = ClassTemplate.all_objects.all()
    serializer_class = ClassTemplateSerializer
    permission_classes = [IsOwnerOrManager]
    location_filter_field = 'location_id'

    def get_queryset(self):
        qs = ClassTemplate.objects.select_related('location', 'class_subtype')
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(location_id__in=manager_loc_ids)
        class_subtype = self.request.query_params.get('class_subtype') or self.request.query_params.get('subtype')
        if class_subtype:
            qs = qs.filter(class_subtype_id=class_subtype)
        return qs

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        user = self.request.user
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            loc = serializer.validated_data.get('location')
            if loc and not PermissionService.is_manager_assigned_to_location(user, loc.id):
                raise serializers.ValidationError({"location": "You are not assigned to this location."})
        serializer.save(tenant=tenant)


class RecurrenceRuleViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = RecurrenceRule.all_objects.all()
    serializer_class = RecurrenceRuleSerializer
    permission_app = 'scheduling'
    permission_resource = 'sessions'
    permission_classes = [IsOwnerOrManager]
    location_filter_field = 'template__location_id'

    def get_queryset(self):
        qs = RecurrenceRule.objects.select_related('template', 'room', 'staff', 'staff__profile')
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(template__location_id__in=manager_loc_ids)
        return qs

    @transaction.atomic
    def perform_create(self, serializer):
        user = self.request.user
        tpl = serializer.validated_data.get('template')
        if tpl and getattr(tpl, 'location_id', None):
            assert_location_active(tpl.location_id, user=user, tenant=getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None))
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'scheduling', 'sessions', 'create'):
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied("You do not have permission to create sessions.")
            if tpl and not PermissionService.is_manager_assigned_to_location(user, tpl.location_id):
                raise serializers.ValidationError({"template": "You are not assigned to this location."})
        rule = serializer.save()
        
        # Expand RecurrenceRule into ClassSession rows
        start_date = rule.start_date
        end_date = rule.end_date
        days_of_week = [d.lower() for d in rule.days_of_week]
        
        now = timezone.now()
        current_date = start_date
        sessions_to_create = []

        while current_date <= end_date:
            weekday_name = current_date.strftime('%A').lower()
            if weekday_name in days_of_week:
                naive_start = datetime.combine(current_date, rule.start_time)
                start_at = timezone.make_aware(naive_start, datetime_timezone.utc)
                end_at = start_at + timedelta(minutes=rule.template.duration_min)
                initial_status = 'completed' if end_at <= now else 'scheduled'

                # Check conflict
                # Room Conflict check
                if rule.room:
                    room_conflict = ClassSession.objects.filter(
                        room=rule.room,
                        start_at__lt=end_at,
                        end_at__gt=start_at,
                    ).exclude(status='cancelled').exists()
                    if room_conflict:
                        raise ValidationError(f"Room conflict detected for {rule.room} on {current_date} at {rule.start_time}")

                # Staff Conflict check (sessions, appointments, blackouts, and cooldown buffer)
                if rule.staff:
                    from .services import check_staff_schedule_and_cooldown_conflict
                    conflict = check_staff_schedule_and_cooldown_conflict(
                        staff=rule.staff,
                        start_at=start_at,
                        end_at=end_at,
                        tenant=rule.tenant,
                        location=rule.template.location if rule.template else None,
                        check_blackout=True,
                    )
                    if conflict:
                        raise ValidationError(
                            f"Staff conflict detected for {rule.staff.email} on {current_date} at {rule.start_time}: {conflict['detail']}"
                        )

                sessions_to_create.append(
                    ClassSession(
                        tenant=rule.tenant,
                        template=rule.template,
                        recurrence_rule=rule,
                        room=rule.room,
                        staff=rule.staff,
                        start_at=start_at,
                        end_at=end_at,
                        capacity=rule.template.default_capacity,
                        status=initial_status
                    )
                )

            current_date += timedelta(days=1)

        ClassSession.objects.bulk_create(sessions_to_create)


class ClassSessionViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = ClassSession.all_objects.all()
    serializer_class = ClassSessionSerializer
    permission_app = 'scheduling'
    permission_resource = 'sessions'
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    location_filter_field = 'template__location_id'

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        if self.action in ['create', 'update', 'partial_update', 'destroy', 'cancel', 'set_credits', 'bulk_set_credits']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def list(self, request, *args, **kwargs):
        ClassSession.auto_complete_past_sessions()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        ClassSession.auto_complete_past_sessions()
        return super().retrieve(request, *args, **kwargs)

    def get_queryset(self):
        ClassSession.auto_complete_past_sessions()

        qs = ClassSession.objects.select_related(
            'template', 'template__location', 'template__class_subtype', 'room', 'staff', 'staff__profile', 'zoom_class'
        ).prefetch_related(
            'bookings', 'bookings__client', 'bookings__client__profile', 'waitlists'
        )
        user = self.request.user
        
        # Staff location segregation
        if getattr(user, 'role', None) in [UserRole.TRAINER, UserRole.FRONT_DESK]:
            qs = qs.filter(template__location__location_staff__staff=user).distinct()
        elif getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(template__location_id__in=manager_loc_ids).distinct()
            
        params = self.request.query_params

        location = params.get('location') or params.get('locationId') or params.get('location_id')
        if location:
            qs = qs.filter(template__location_id=location)

        class_subtype = params.get('class_subtype') or params.get('subtype')
        if class_subtype:
            qs = qs.filter(template__class_subtype_id=class_subtype)

        qs = _apply_date_range_filter(qs, params, field_name='start_at')

        status_param = params.get('status')
        if status_param and status_param.lower() != 'all':
            if status_param.lower() in ['active', 'upcoming', 'scheduled']:
                qs = qs.filter(status='scheduled')
            elif status_param.lower() in ['past', 'completed', 'finished']:
                qs = qs.filter(status='completed')
            else:
                qs = qs.filter(status__iexact=status_param)

        staff_ids = _extract_uuid_list(params)
        if staff_ids:
            qs = qs.filter(staff_id__in=staff_ids)

        template_id = params.get('template') or params.get('template_id') or params.get('class_id') or params.get('class_template')
        if template_id:
            qs = qs.filter(template_id=template_id)

        room_id = params.get('room') or params.get('room_id')
        if room_id:
            qs = qs.filter(room_id=room_id)

        return qs

    def perform_create(self, serializer):
        user = self.request.user
        template = serializer.validated_data.get('template')
        if template and getattr(template, 'location_id', None):
            assert_location_active(template.location_id, user=user, tenant=getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None))
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if template and not PermissionService.is_manager_assigned_to_location(user, template.location_id):
                raise serializers.ValidationError({"template": "You are not assigned to this location."})
        serializer.save(tenant=getattr(self.request, 'tenant', None) or user.tenant)

    def update(self, request, *args, **kwargs):
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            is_cancel = request.data.get('is_cancel')
            status_val = request.data.get('status')
            is_cancelling = (
                is_cancel is True or
                str(is_cancel).lower() in ['true', '1'] or
                str(status_val).lower() in ['cancelled', 'canceled']
            )
            if is_cancelling:
                from apps.users.permission_service import PermissionService
                has_cancel_perm = (
                    PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'cancel_session')
                    or PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'delete')
                )
                if not has_cancel_perm:
                    return Response(
                        {"detail": "You do not have permission to cancel sessions."},
                        status=status.HTTP_403_FORBIDDEN
                    )
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            is_cancel = request.data.get('is_cancel')
            status_val = request.data.get('status')
            is_cancelling = (
                is_cancel is True or
                str(is_cancel).lower() in ['true', '1'] or
                str(status_val).lower() in ['cancelled', 'canceled']
            )
            if is_cancelling:
                from apps.users.permission_service import PermissionService
                has_cancel_perm = (
                    PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'cancel_session')
                    or PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'delete')
                )
                if not has_cancel_perm:
                    return Response(
                        {"detail": "You do not have permission to cancel sessions."},
                        status=status.HTTP_403_FORBIDDEN
                    )
        return super().partial_update(request, *args, **kwargs)

    @transaction.atomic
    def perform_update(self, serializer):
        old_status = serializer.instance.status
        old_start_at = serializer.instance.start_at
        old_end_at = serializer.instance.end_at
        old_staff = serializer.instance.staff

        session = serializer.save()

        if session.status == 'cancelled' and old_status != 'cancelled':
            from .tasks import cancel_session_bookings_and_refund, process_credit_refund_job
            cancel_session_bookings_and_refund(session)
            try:
                process_credit_refund_job.delay(str(session.id))
            except Exception:
                pass
        elif session.status != 'cancelled':
            time_changed = (old_start_at != session.start_at or old_end_at != session.end_at)
            trainer_changed = (old_staff != session.staff)
            if time_changed or trainer_changed:
                from .tasks import notify_session_rescheduled
                notify_session_rescheduled(
                    session,
                    old_start_at=old_start_at,
                    old_staff=old_staff,
                    time_changed=time_changed,
                    trainer_changed=trainer_changed,
                )

    @action(detail=True, methods=['post'], permission_classes=[IsOwnerOrManager])
    @transaction.atomic
    def cancel(self, request, pk=None):
        """
        Custom action to cancel an entire session, cancel all active bookings, and refund 1 credit to each client.
        """
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            has_cancel_perm = (
                PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'cancel_session')
                or PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'delete')
            )
            if not has_cancel_perm:
                return Response(
                    {"detail": "You do not have permission to cancel sessions."},
                    status=status.HTTP_403_FORBIDDEN
                )

        session = self.get_object()
        if session.status == 'cancelled':
            return Response({"detail": "Session is already cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        refund_choice = _parse_refund_credits_choice(request)
        should_refund = True if refund_choice is None else refund_choice

        session.status = 'cancelled'
        session.save()

        from .tasks import cancel_session_bookings_and_refund, process_credit_refund_job
        bookings_cancelled, bookings_refunded = cancel_session_bookings_and_refund(
            session, refund_credits=should_refund
        )
        if should_refund:
            try:
                process_credit_refund_job.delay(str(session.id))
            except Exception:
                pass

        detail_msg = (
            "Session cancelled successfully and active booking credits refunded."
            if should_refund
            else "Session cancelled successfully without refunding booking credits."
        )
        return Response({
            "status": "cancelled",
            "refunded": should_refund,
            "bookings_cancelled": bookings_cancelled,
            "bookings_refunded": bookings_refunded,
            "detail": detail_msg,
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        """
        Cancel a session. Optionally triggers credit-refund for all active bookings (defaults to True).
        """
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            has_delete_perm = (
                PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'delete')
                or PermissionService.has_permission(request.user, 'scheduling', 'sessions', 'cancel_session')
            )
            if not has_delete_perm:
                return Response(
                    {"detail": "You do not have permission to delete or cancel sessions."},
                    status=status.HTTP_403_FORBIDDEN
                )

        session = self.get_object()
        refund_choice = _parse_refund_credits_choice(request)
        should_refund = True if refund_choice is None else refund_choice

        session.status = 'cancelled'
        session.save()

        from .tasks import cancel_session_bookings_and_refund, process_credit_refund_job
        bookings_cancelled, bookings_refunded = cancel_session_bookings_and_refund(
            session, refund_credits=should_refund
        )
        if should_refund:
            try:
                process_credit_refund_job.delay(str(session.id))
            except Exception:
                pass

        detail_msg = (
            "Session cancelled successfully and active booking credits refunded."
            if should_refund
            else "Session cancelled successfully without refunding booking credits."
        )
        return Response({
            "status": "cancelled",
            "refunded": should_refund,
            "bookings_cancelled": bookings_cancelled,
            "bookings_refunded": bookings_refunded,
            "detail": detail_msg,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['patch', 'post'], url_path='set-credits', permission_classes=[IsOwnerOrManager])
    def set_credits(self, request, pk=None):
        session = self.get_object()
        session.refresh_status(save=True)
        now = timezone.now()

        if session.status == 'cancelled':
            return Response(
                {'detail': 'Cannot update credits for a cancelled class session.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if session.status != 'scheduled' or session.start_at <= now:
            return Response(
                {'detail': 'Credit overrides can only be applied to future scheduled class sessions.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if 'credit_cost' not in request.data:
            return Response(
                {'credit_cost': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_val = request.data.get('credit_cost')
        if raw_val is None or raw_val == '':
            session.credit_cost = None
        else:
            try:
                credit_val = int(raw_val)
            except (TypeError, ValueError):
                return Response(
                    {'credit_cost': ['Must be a positive integer (>= 1).']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if credit_val < 1:
                return Response(
                    {'credit_cost': ['Must be a positive integer (>= 1).']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            session.credit_cost = credit_val

        session.save(update_fields=['credit_cost', 'updated_at'])
        return Response(ClassSessionSerializer(session, context={'request': request}).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-set-credits', permission_classes=[IsOwnerOrManager])
    def bulk_set_credits(self, request):
        date_str = request.data.get('date')
        target_date = parse_date(str(date_str)) if date_str else None
        if not target_date:
            return Response(
                {'date': ['A valid date in YYYY-MM-DD format is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if 'credit_cost' not in request.data:
            return Response(
                {'credit_cost': ['This field is required.']},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_val = request.data.get('credit_cost')
        if raw_val is None or raw_val == '':
            credit_val = None
        else:
            try:
                credit_val = int(raw_val)
            except (TypeError, ValueError):
                return Response(
                    {'credit_cost': ['Must be a positive integer (>= 1).']},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if credit_val < 1:
                return Response(
                    {'credit_cost': ['Must be a positive integer (>= 1).']},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        now = timezone.now()
        if target_date < now.date():
            return Response(
                {'detail': 'Cannot update credits for classes on a past date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        qs = self.get_queryset().filter(
            start_at__date=target_date,
            start_at__gt=now,
            status='scheduled',
        )

        template_id = request.data.get('template')
        if template_id:
            qs = qs.filter(template_id=template_id)

        location_id = request.data.get('location')
        if location_id:
            qs = qs.filter(template__location_id=location_id)

        session_ids = list(qs.values_list('id', flat=True))
        if not session_ids:
            return Response(
                {'detail': 'No future scheduled (non-cancelled) class sessions found for the specified date.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        ClassSession.all_objects.filter(id__in=session_ids).update(credit_cost=credit_val, updated_at=now)
        return Response(
            {
                'date': str(target_date),
                'credit_cost': credit_val,
                'updated_count': len(session_ids),
                'session_ids': [str(sid) for sid in session_ids],
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['get'], url_path='spot-map')
    def spot_map(self, request, pk=None):
        """
        Glofox Member API:
        Returns complete real-time 2D layout matrix and computed spot states.
        State is server-computed: available | booked | blocked | mine | non_bookable.
        Optimized with 2 queries total (zero N+1) and O(1) in-memory lookups.
        """
        session = self.get_object()
        if not session.layout:
            return Response(
                {"error": "no_layout", "detail": "This class does not have an assigned room layout."},
                status=status.HTTP_404_NOT_FOUND
            )

        layout = session.layout
        # Single query 1: preload spots with their spot types
        spots = list(
            layout.spots.select_related('spot_type').order_by('row', 'col', 'number')
        )

        # Single query 2: preload only spot_id and client_id of active bookings for this session
        active_bookings = {
            str(spot_id): str(client_id)
            for spot_id, client_id in session.bookings.filter(status='booked', spot__isnull=False)
            .values_list('spot_id', 'client_id')
        }

        blocked_ids = {str(bid) for bid in (session.blocked_spots or [])}
        user_id_str = str(request.user.id) if request.user and request.user.is_authenticated else None

        my_spot_id = None
        spot_list = []
        for s in spots:
            spot_id_str = str(s.id)
            if not s.spot_type.is_bookable:
                state = 'non_bookable'
            elif s.is_blocked or spot_id_str in blocked_ids:
                state = 'blocked'
            elif spot_id_str in active_bookings:
                if user_id_str and active_bookings[spot_id_str] == user_id_str:
                    state = 'mine'
                    my_spot_id = spot_id_str
                else:
                    state = 'booked'
            else:
                state = 'available'

            spot_list.append({
                'id': str(s.id),
                'row': s.row,
                'col': s.col,
                'number': s.number,
                'label': s.label,
                'spot_type': str(s.spot_type.id),
                'spot_type_name': s.spot_type.name,
                'spot_type_prefix': s.spot_type.prefix,
                'color': s.spot_type.color,
                'is_bookable': s.spot_type.is_bookable,
                'state': state
            })

        return Response({
            'layout': {
                'id': str(layout.id),
                'name': layout.name,
                'grid_rows': layout.grid_rows,
                'grid_cols': layout.grid_cols,
                'capacity': layout.capacity,
                'version': session.layout_version or layout.version
            },
            'spots': spot_list,
            'my_spot': my_spot_id
        })

    @action(detail=True, methods=['post'], url_path='spots/block', permission_classes=[IsOwnerOrManager])
    def block_spot(self, request, pk=None):
        """
        Glofox Staff API:
        Blocks a specific spot for this class occurrence only (stored in session.blocked_spots).
        """
        session = self.get_object()
        spot_id = request.data.get('spot_id')
        if not spot_id:
            return Response({"detail": "spot_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        if not session.layout:
            return Response({"detail": "Session does not have a room layout."}, status=status.HTTP_400_BAD_REQUEST)

        if not session.layout.spots.filter(id=spot_id).exists():
            return Response({"detail": "Spot does not belong to this session's layout."}, status=status.HTTP_400_BAD_REQUEST)

        current_blocked = list(session.blocked_spots or [])
        if str(spot_id) not in [str(b) for b in current_blocked]:
            current_blocked.append(str(spot_id))
            session.blocked_spots = current_blocked
            session.save(update_fields=['blocked_spots'])

        return Response({
            "detail": "Spot blocked successfully for this occurrence.",
            "blocked_spots": session.blocked_spots
        })

    @action(detail=True, methods=['post'], url_path='spots/unblock', permission_classes=[IsOwnerOrManager])
    def unblock_spot(self, request, pk=None):
        """
        Glofox Staff API:
        Unblocks a previously blocked spot for this class occurrence.
        """
        session = self.get_object()
        spot_id = request.data.get('spot_id')
        if not spot_id:
            return Response({"detail": "spot_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        current_blocked = [str(b) for b in (session.blocked_spots or [])]
        if str(spot_id) in current_blocked:
            current_blocked.remove(str(spot_id))
            session.blocked_spots = current_blocked
            session.save(update_fields=['blocked_spots'])

        return Response({
            "detail": "Spot unblocked successfully.",
            "blocked_spots": session.blocked_spots
        })

    @action(detail=True, methods=['get'], url_path='eligible-substitutes', permission_classes=[IsOwnerOrManager])
    def eligible_substitutes(self, request, pk=None):
        session = self.get_object()
        from .services import get_eligible_substitutes_for_session
        staff_list = get_eligible_substitutes_for_session(session, request=request)
        return Response({
            "session_id": str(session.id),
            "class_name": session.template.name if session.template else "",
            "start_at": session.start_at,
            "end_at": session.end_at,
            "location_id": str(session.template.location_id) if session.template else None,
            "location_name": session.template.location.name if session.template and session.template.location else "",
            "current_staff_id": str(session.staff_id) if session.staff_id else None,
            "eligible_count": sum(1 for s in staff_list if s["is_eligible"]),
            "unavailable_count": sum(1 for s in staff_list if s["is_unavailable"]),
            "staff": staff_list,
        })


class BookingViewSet(viewsets.ModelViewSet):
    queryset = Booking.all_objects.all()
    permission_app = 'scheduling'
    permission_resource = 'bookings'
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = [
        'client__email', 'client__first_name', 'client__last_name',
        'client__profile__first_name', 'client__profile__last_name', 'client__profile__nickname',
        'session__template__name', 'session__room__name', 'session__template__location__name',
        'session__staff__email', 'session__staff__first_name', 'session__staff__last_name',
        'session__staff__profile__first_name', 'session__staff__profile__last_name', 'session__staff__profile__nickname'
    ]
    ordering_fields = ['created_at', 'status', 'session__start_at', 'client__email']
    ordering = ['-created_at']

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from apps.core.tenants.context import set_current_tenant, get_current_tenant
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            header_tenant_id = (
                request.headers.get('X-Tenant-Id')
                or request.headers.get('X-Tenant-ID')
                or request.META.get('HTTP_X_TENANT_ID')
            )
            if header_tenant_id:
                try:
                    from apps.core.tenants.models import Tenant
                    tenant = Tenant.objects.filter(id=header_tenant_id).first()
                except Exception:
                    pass
        if not tenant and getattr(request.user, 'is_authenticated', False) and getattr(request.user, 'tenant', None):
            tenant = request.user.tenant
        if not tenant:
            tenant = get_current_tenant()
        if tenant:
            request.tenant = tenant
            set_current_tenant(tenant)

    def get_serializer_class(self):
        if self.action == 'create':
            return BookingCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return BookingEditSerializer
        return BookingReadSerializer

    def list(self, request, *args, **kwargs):
        ClassSession.auto_complete_past_sessions()
        Appointment.auto_complete_past_appointments()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        ClassSession.auto_complete_past_sessions()
        Appointment.auto_complete_past_appointments()
        return super().retrieve(request, *args, **kwargs)

    def get_queryset(self):
        ClassSession.auto_complete_past_sessions()
        Appointment.auto_complete_past_appointments()
        user = self.request.user

        # 1. Resolve active tenant for strict isolation and consistent cross-device synchronization
        tenant = getattr(self.request, 'tenant', None)
        if not tenant:
            header_tenant_id = (
                self.request.headers.get('X-Tenant-Id')
                or self.request.headers.get('X-Tenant-ID')
                or self.request.META.get('HTTP_X_TENANT_ID')
            )
            if header_tenant_id:
                try:
                    from apps.core.tenants.models import Tenant
                    tenant = Tenant.objects.filter(id=header_tenant_id).first()
                except Exception:
                    pass
        if not tenant and getattr(user, 'tenant', None):
            tenant = user.tenant
        if not tenant:
            from apps.core.tenants.context import get_current_tenant
            tenant = get_current_tenant()

        # 2. Build tenant-isolated base query
        # Ensures bookings created from Client App or Portal are always matched via booking.tenant OR session.tenant
        if tenant:
            base_qs = Booking.all_objects.filter(Q(tenant=tenant) | Q(session__tenant=tenant))
        elif user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN:
            base_qs = Booking.all_objects.all()
        else:
            base_qs = Booking.objects.all()

        qs = base_qs.select_related(
            'session', 'session__template', 'session__template__location',
            'session__room', 'session__staff', 'session__staff__profile',
            'client', 'client__profile', 'credit_source'
        )

        # 3. Role-based scoping
        if user.role == UserRole.CLIENT:
            qs = qs.filter(client=user)
        elif user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(session__template__location_id__in=manager_loc_ids).distinct()
        elif user.role == UserRole.FRONT_DESK:
            from apps.scheduling.models import StaffLocation
            assigned_locations = StaffLocation.all_objects.filter(staff=user).values_list('location_id', flat=True)
            if assigned_locations.exists():
                qs = qs.filter(session__template__location_id__in=assigned_locations).distinct()
        elif user.role == UserRole.TRAINER:
            from apps.scheduling.models import StaffLocation
            assigned_locations = StaffLocation.all_objects.filter(staff=user).values_list('location_id', flat=True)
            trainer_filter = Q(session__staff=user)
            if assigned_locations.exists():
                trainer_filter |= Q(session__template__location_id__in=assigned_locations)
            qs = qs.filter(trainer_filter).distinct()

        # 4. Search & Filter Options
        params = self.request.query_params

        # Client / User filter
        client_param = params.get('client') or params.get('client_id') or params.get('user') or params.get('user_id')
        if client_param:
            try:
                import uuid
                uuid.UUID(str(client_param))
                qs = qs.filter(client_id=client_param)
            except (ValueError, AttributeError):
                qs = qs.filter(
                    Q(client__email__icontains=client_param) |
                    Q(client__profile__first_name__icontains=client_param) |
                    Q(client__profile__last_name__icontains=client_param) |
                    Q(client__first_name__icontains=client_param) |
                    Q(client__last_name__icontains=client_param)
                )

        client_email = params.get('client_email') or params.get('email')
        if client_email:
            qs = qs.filter(client__email__icontains=client_email)

        # Session filter
        session_param = params.get('session') or params.get('session_id')
        if session_param:
            try:
                import uuid
                uuid.UUID(str(session_param))
                qs = qs.filter(session_id=session_param)
            except (ValueError, AttributeError):
                qs = qs.filter(session__template__name__icontains=session_param)

        session_name = params.get('session_name') or params.get('class_name')
        if session_name:
            qs = qs.filter(session__template__name__icontains=session_name)

        # Staff / Trainer filter
        staff_param = params.get('staff') or params.get('staff_id') or params.get('trainer') or params.get('trainer_id')
        if staff_param:
            try:
                import uuid
                uuid.UUID(str(staff_param))
                qs = qs.filter(session__staff_id=staff_param)
            except (ValueError, AttributeError):
                qs = qs.filter(
                    Q(session__staff__email__icontains=staff_param) |
                    Q(session__staff__profile__first_name__icontains=staff_param) |
                    Q(session__staff__profile__last_name__icontains=staff_param) |
                    Q(session__staff__first_name__icontains=staff_param) |
                    Q(session__staff__last_name__icontains=staff_param)
                )

        staff_name = params.get('staff_name') or params.get('trainer_name')
        if staff_name:
            qs = qs.filter(
                Q(session__staff__profile__first_name__icontains=staff_name) |
                Q(session__staff__profile__last_name__icontains=staff_name) |
                Q(session__staff__first_name__icontains=staff_name) |
                Q(session__staff__last_name__icontains=staff_name) |
                Q(session__staff__email__icontains=staff_name)
            )

        # Status filter
        status_param = params.get('status')
        if status_param and status_param.lower() != 'all':
            qs = qs.filter(status__iexact=status_param)

        # Location filter
        location_param = params.get('location') or params.get('location_id')
        if location_param:
            qs = qs.filter(session__template__location_id=location_param)

        # Date filters
        date_param = params.get('date')
        if date_param:
            from django.utils.dateparse import parse_date
            parsed = parse_date(date_param) or date_param[:10]
            qs = qs.filter(session__start_at__date=parsed)

        date_from = params.get('date_from') or params.get('start_date')
        if date_from:
            qs = qs.filter(session__start_at__gte=date_from)

        date_to = params.get('date_to') or params.get('end_date')
        if date_to:
            qs = qs.filter(session__start_at__lte=date_to)

        # 5. Latest-first sorting default across all pages
        ordering = self.request.query_params.get('ordering')
        if not ordering:
            qs = qs.order_by('-created_at')

        return qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        """
        Concurrently secure a booking.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        session_id = serializer.validated_data['session'].id

        # Determine target booking client
        from apps.users.models import UserRole
        is_staff = request.user.is_staff or request.user.role != UserRole.CLIENT
        
        target_client = request.user
        if is_staff:
            if serializer.validated_data.get('client'):
                target_client = serializer.validated_data['client']
            else:
                return Response({"detail": "client field is required when booking as staff."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Client cannot book for someone else
            if serializer.validated_data.get('client') and serializer.validated_data['client'] != request.user:
                return Response({"detail": "You cannot make bookings on behalf of other clients."}, status=status.HTTP_403_FORBIDDEN)

        # Row lock session using all_objects to prevent isolation gaps
        session = ClassSession.all_objects.select_for_update().get(id=session_id)

        if session.status != 'scheduled':
            return Response({"detail": "Session is not scheduled."}, status=status.HTTP_400_BAD_REQUEST)

        # Set tenant context to session.tenant for consistent scoping
        if session.tenant:
            from apps.core.tenants.context import set_current_tenant
            set_current_tenant(session.tenant)
            request.tenant = session.tenant

        # Check existing booking
        existing_booking = Booking.all_objects.filter(client=target_client, session=session).first()
        if existing_booking and existing_booking.status in ['booked', 'checked_in', 'attended']:
            return Response({"detail": "Already booked this session."}, status=status.HTTP_400_BAD_REQUEST)

        # Check schedule conflict: client cannot book overlapping sessions or appointments
        client_session_conflict = Booking.all_objects.filter(
            client=target_client,
            session__start_at__lt=session.end_at,
            session__end_at__gt=session.start_at,
            status__in=['booked', 'checked_in', 'attended']
        ).exclude(session=session).exists()

        client_appt_conflict = Appointment.all_objects.filter(
            client=target_client,
            start_at__lt=session.end_at,
            end_at__gt=session.start_at,
            status__in=['scheduled', 'checked_in', 'attended']
        ).exists()

        if client_session_conflict or client_appt_conflict:
            return Response(
                {"detail": "Schedule conflict detected: you already have an active booking or appointment during this time slot."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Capacity Check
        current_bookings = session.bookings.filter(status__in=['booked', 'checked_in', 'attended']).count()
        if current_bookings >= session.capacity:
            return Response({"detail": "Session is full. Join waitlist instead."}, status=status.HTTP_400_BAD_REQUEST)

        # Spot Concurrency Check (if spot is selected)
        spot = serializer.validated_data.get('spot')
        if spot:
            # Row lock the specific spot to cleanly catch race conditions
            spot = Spot.all_objects.select_for_update().get(id=spot.id)
            is_spot_taken = session.bookings.filter(
                spot=spot,
                status='booked'
            ).exists()
            if is_spot_taken:
                return Response(
                    {"error": "spot_unavailable", "detail": "That spot was just taken. Please choose another spot."},
                    status=status.HTTP_409_CONFLICT
                )

        booking_tenant = (
            session.tenant
            or getattr(request, 'tenant', None)
            or getattr(target_client, 'tenant', None)
            or get_current_tenant()
        )
        tenant_settings = TenantBookingSettings.get_or_create_for_tenant(booking_tenant)
        required_credits = session.get_effective_credit_cost(tenant_settings)

        session_subtype = getattr(session.template, 'class_subtype', None)
        free_grant = deduct_free_credit_grant(
            client=target_client,
            category='sessions',
            required_credits=required_credits,
            location=session.template.location,
            class_subtype=session_subtype,
        )
        package = None
        if not free_grant:
            from .services import find_entitled_package
            now = timezone.now()
            package = find_entitled_package(
                client=target_client,
                category='classes',
                required_credits=required_credits,
                location=session.template.location,
                class_subtype=session_subtype,
                lock=True,
            )

            if not package:
                has_other_location_class_pkg = find_entitled_package(
                    client=target_client,
                    category='classes',
                    required_credits=required_credits,
                    location=None,
                    class_subtype=session_subtype,
                    lock=False,
                ) is not None
                if has_other_location_class_pkg:
                    return Response(
                        {"detail": "Your purchased package or membership is not valid for this location."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                has_other_subtype_pkg = Package.all_objects.filter(
                    client=target_client,
                    status='active',
                    credits_remaining__gte=required_credits,
                    expires_at__gt=now,
                    package_type__location=session.template.location,
                ).filter(
                    Q(package_type__class_subtype__isnull=False)
                    | Q(subtype_balances__isnull=False)
                ).exists()
                if has_other_subtype_pkg:
                    subtype_label = f"the '{session_subtype.name}' class subtype" if session_subtype else "this class subtype"
                    return Response(
                        {"detail": f"Your purchased class package has no remaining credits for {subtype_label}."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                has_other_subtype_free_grant = FreeCreditGrant.all_objects.filter(
                    client=target_client,
                    is_active=True,
                    credits_remaining__gte=required_credits,
                    expires_at__gt=now,
                ).filter(
                    Q(location=session.template.location) | Q(location__isnull=True)
                ).filter(
                    Q(class_subtype__isnull=False) | Q(subtype_balances__isnull=False)
                ).exists()
                if has_other_subtype_free_grant:
                    subtype_label = f"the '{session_subtype.name}' class subtype" if session_subtype else "this class subtype"
                    return Response(
                        {"detail": f"Your free session credits have no remaining balance for {subtype_label}."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                has_other_service_pkg = Package.all_objects.filter(
                    client=target_client,
                    status='active',
                    credits_remaining__gte=required_credits,
                    expires_at__gt=now,
                ).exists()
                if has_other_service_pkg:
                    return Response(
                        {"detail": "Your purchased package or membership has no remaining class credits. Please purchase a classes package or membership."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                return Response(
                    {"detail": f"Insufficient credits or no active classes package/membership found. Booking a session requires {required_credits} credit(s)."},
                    status=status.HTTP_402_PAYMENT_REQUIRED
                )

            package.deduct_entitlement('classes', required_credits, class_subtype=session_subtype)

        is_guest = serializer.validated_data.get('is_guest', False)

        client_pref = getattr(target_client, 'booking_preferences', None)
        default_join_mode = getattr(client_pref, 'join_mode', 'physical') if client_pref else 'physical'
        default_music = getattr(client_pref, 'music_preference', '') if client_pref else ''

        final_join_mode = serializer.validated_data.get('join_mode') or default_join_mode
        final_music_preference = serializer.validated_data.get('music_preference') or default_music

        if existing_booking:
            existing_booking.status = 'booked'
            existing_booking.is_late_cancel = False
            existing_booking.cancelled_at = None
            existing_booking.cancellation_reason = ''
            existing_booking.credit_source = package
            existing_booking.free_credit_grant = free_grant
            existing_booking.credits_used = required_credits
            existing_booking.spot = spot
            existing_booking.is_guest = is_guest
            existing_booking.join_mode = final_join_mode
            existing_booking.music_preference = final_music_preference
            if not existing_booking.tenant_id and booking_tenant:
                existing_booking.tenant = booking_tenant
            existing_booking.save()
            booking = existing_booking
        else:
            booking = Booking.all_objects.create(
                tenant=booking_tenant,
                client=target_client,
                session=session,
                spot=spot,
                is_guest=is_guest,
                credit_source=package,
                free_credit_grant=free_grant,
                credits_used=required_credits,
                status='booked',
                join_mode=final_join_mode,
                music_preference=final_music_preference
            )

        try:
            from apps.workout.models import WorkoutAssignment, Workout
            target_date = session.start_at.date() if getattr(session, 'start_at', None) else None
            template_name = session.template.name if getattr(session, 'template', None) else ""
            if target_date:
                pending_assignments = WorkoutAssignment.objects.filter(
                    user=target_client,
                    session__isnull=True
                ).filter(
                    Q(date=target_date) |
                    Q(workout__start_date=target_date) |
                    Q(workout__session_type__iexact=template_name)
                )
                for pa in pending_assignments:
                    pa.session = session
                    pa.save(update_fields=['session'])
                    if pa.workout and not pa.workout.session_id:
                        pa.workout.session = session
                        pa.workout.save(update_fields=['session'])

                direct_workouts = Workout.objects.filter(
                    assigned_user=target_client,
                    session__isnull=True
                ).filter(
                    Q(start_date=target_date) |
                    Q(session_type__iexact=template_name)
                )
                for dw in direct_workouts:
                    dw.session = session
                    dw.save(update_fields=['session'])
        except Exception:
            pass

        # Create confirmation notification
        import uuid as _uuid
        from apps.notifications.services import NotificationService
        from apps.notifications.events import BookingConfirmedEvent
        tenant_id = getattr(booking_tenant, 'id', None) or getattr(getattr(request, 'tenant', None), 'id', None)
        gym_name = getattr(booking_tenant, 'name', '') or getattr(getattr(request, 'tenant', None), 'name', 'Your Gym')
        if tenant_id:
            try:
                class_name = session.template.name if session.template else 'Class'
                NotificationService.handle_event(BookingConfirmedEvent(
                    tenant_id=tenant_id,
                    recipient_id=target_client.id,
                    entity_id=booking.id,
                    context_data={
                        'title': 'Booking Confirmed',
                        'body': f"Your booking for '{class_name}' on {session.start_at.strftime('%a, %b %d at %I:%M %p') if session.start_at else ''} has been confirmed.",
                        'client_name': target_client.profile.first_name if hasattr(target_client, 'profile') else target_client.email,
                        'class_name': class_name,
                        'class_time': str(session.start_at),
                        'gym_name': gym_name,
                        'booking_id': str(booking.id),
                        'session_id': str(session.id),
                        'idempotency_key': f"booking_confirmed:{target_client.id}:{booking.id}:{_uuid.uuid4().hex}",
                    }
                ))
            except Exception:
                pass

        from .tasks import notify_session_booking_activity
        notify_session_booking_activity(booking, action='booked', actor=request.user)

        # Emit Rewards Event
        try:
            from apps.rewards.events import RewardEvent
            from apps.rewards.services import RewardEngineService
            template = getattr(session, 'template', None)
            RewardEngineService.handle_event(RewardEvent.create_booking_created(
                tenant_id=booking.tenant_id,
                user_id=booking.client_id,
                booking_id=booking.id,
                class_name=template.name if template else "",
                category=template.category if template else ""
            ))
        except Exception:
            pass

        if booking.status == 'booked' and not booking.spot_id:
            from apps.scheduling.tasks import auto_assign_guest_bookings
            transaction.on_commit(lambda: auto_assign_guest_bookings.delay(str(session.id)))

        Waitlist.all_objects.filter(
            client=target_client,
            session=session,
            status__in=['waiting', 'offered'],
        ).update(status='converted')

        return Response(BookingReadSerializer(booking).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        """
        Clients calling cancellation.
        """
        booking = self.get_object()
        if booking.status == 'cancelled':
            return Response({"detail": "Booking is already cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        session = booking.session
        now = timezone.now()

        booking_tenant = (
            booking.tenant
            or session.tenant
            or getattr(request, 'tenant', None)
            or get_current_tenant()
        )
        tenant_settings = TenantBookingSettings.get_or_create_for_tenant(booking_tenant)

        policy = CancellationPolicy.objects.filter(template=session.template).first()
        cutoff_hours = policy.cutoff_hours if policy else (tenant_settings.session_late_cancellation_hours if tenant_settings else 12)
        cutoff_time = session.start_at - timedelta(hours=cutoff_hours)

        is_early_cancel = now <= cutoff_time
        is_staff_actor = _is_admin_or_staff_actor(request.user)
        refund_choice = _parse_refund_credits_choice(request) if is_staff_actor else None
        should_refund = refund_choice if refund_choice is not None else is_early_cancel

        cancellation_reason = ''
        if hasattr(request, 'data') and isinstance(request.data, dict):
            cancellation_reason = request.data.get('cancellation_reason') or request.data.get('reason') or ''

        booking.status = 'cancelled'
        booking.is_late_cancel = (not should_refund) if is_staff_actor and refund_choice is not None else (not is_early_cancel)
        booking.cancelled_at = now
        booking.cancellation_reason = cancellation_reason
        booking.save()

        credits_refunded = 0
        if should_refund:
            credits_to_refund = booking.credits_used or 1
            if booking.free_credit_grant_id:
                refund_free_credit_grant(
                    booking.free_credit_grant_id,
                    credits_to_refund,
                    class_subtype=getattr(booking.session.template, 'class_subtype', None),
                )
                credits_refunded = credits_to_refund
            elif booking.credit_source:
                pkg = Package.all_objects.select_for_update().select_related('package_type').filter(id=booking.credit_source.id).first()
                if pkg:
                    pkg.refund_entitlement(
                        'classes',
                        credits_to_refund,
                        class_subtype=getattr(booking.session.template, 'class_subtype', None),
                    )
                    credits_refunded = credits_to_refund

        from .tasks import process_waitlist_promotion_job, notify_session_booking_activity
        process_waitlist_promotion_job.delay(str(session.id))
        notify_session_booking_activity(booking, action='cancelled', actor=request.user)

        try:
            import uuid as _uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import BookingCancelledEvent
            client_name = booking.client.profile.first_name if hasattr(booking.client, 'profile') and booking.client.profile else booking.client.email
            t_id = booking.tenant_id or (booking_tenant.id if hasattr(booking_tenant, 'id') else booking_tenant)
            if t_id:
                class_name = session.template.name if session.template else 'Class'
                time_label = session.start_at.strftime('%a, %b %d at %I:%M %p') if getattr(session, 'start_at', None) else ''
                cleaned_reason = str(cancellation_reason or '').strip()
                was_refunded = bool(should_refund and credits_refunded > 0)

                body_parts = [
                    f"Your booking for '{class_name}' on {time_label} has been cancelled."
                    if time_label else f"Your booking for '{class_name}' has been cancelled."
                ]
                if cleaned_reason:
                    reason_text = cleaned_reason if cleaned_reason.endswith(('.', '!', '?')) else f"{cleaned_reason}."
                    body_parts.append(f"Reason: {reason_text}")
                if was_refunded:
                    body_parts.append("Your credits have been refunded.")

                NotificationService.handle_event(BookingCancelledEvent(
                    tenant_id=t_id,
                    recipient_id=booking.client_id,
                    entity_id=booking.id,
                    context_data={
                        'title': 'Booking Cancelled',
                        'body': ' '.join(body_parts),
                        'client_name': client_name,
                        'class_name': class_name,
                        'class_time': str(session.start_at),
                        'booking_id': str(booking.id),
                        'session_id': str(session.id),
                        'cancellation_reason': cleaned_reason,
                        'refunded': was_refunded,
                        'credits_refunded': credits_refunded,
                        'idempotency_key': f"booking_cancelled:{booking.client_id}:{booking.id}:{_uuid.uuid4().hex}",
                    }
                ))
        except Exception:
            pass

        # Emit Rewards Event
        try:
            from apps.rewards.events import RewardEvent
            from apps.rewards.services import RewardEngineService
            RewardEngineService.handle_event(RewardEvent.create_booking_cancelled(
                tenant_id=booking.tenant_id,
                user_id=booking.client_id,
                booking_id=booking.id,
                is_late_cancel=not is_early_cancel
            ))
        except Exception:
            pass

        # Trigger retention recalculation hook
        try:
            from apps.retention.tasks import recalculate_single_client_metrics
            t_id = booking.tenant_id or (booking_tenant.id if hasattr(booking_tenant, 'id') else booking_tenant)
            recalculate_single_client_metrics.delay(str(t_id), str(booking.client_id))
        except Exception:
            pass

        return Response({
            "status": "cancelled",
            "refunded": should_refund,
            "credits_refunded": credits_refunded,
            "detail": (
                "Booking cancelled and credits refunded."
                if should_refund and credits_refunded > 0
                else "Booking cancelled."
            ),
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """
        POST alias to cancel a booking (supports `refund_credits`: true/false for staff/admins).
        """
        return self.destroy(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='check-in', permission_classes=[IsAuthenticated])
    def check_in(self, request, pk=None):
        booking = self.get_object()
        user = request.user
        
        # Verify if user is staff OR the owner of the booking
        is_staff = user.role in [UserRole.PLATFORM_ADMIN, UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.TRAINER]
        if not is_staff and booking.client != user:
            return Response({"detail": "You do not have permission to check in for this booking."}, status=status.HTTP_403_FORBIDDEN)

        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'scheduling', 'bookings', 'check_in'):
                return Response({"detail": "You do not have permission to check in bookings."}, status=status.HTTP_403_FORBIDDEN)

        booking.checked_in_at = timezone.now()
        booking.status = 'checked_in'
        booking.save()

        # Emit Rewards Event
        try:
            from apps.rewards.events import RewardEvent
            from apps.rewards.services import RewardEngineService
            
            template = getattr(booking.session, 'template', None)
            RewardEngineService.handle_event(RewardEvent.create_booking_attended(
                tenant_id=booking.tenant_id,
                user_id=booking.client_id,
                booking_id=booking.id,
                session_id=booking.session_id,
                class_name=template.name if template else "",
                category=template.category if template else "",
                intensity=template.intensity if template else "",
                occurred_at=booking.checked_in_at
            ))
        except Exception as e:
            # Reward failures must never break core check-in flow
            pass

        # Trigger retention recalculation and attribution hooks
        try:
            from apps.retention.tasks import recalculate_single_client_metrics, attribute_conversion_task
            recalculate_single_client_metrics.delay(str(booking.tenant_id), str(booking.client_id))
            attribute_conversion_task.delay(str(booking.tenant_id), str(booking.client_id), 'booking_checkin', str(booking.id))
        except Exception:
            pass

        # Automatically trigger First Session experience email if this is the client's first session
        try:
            from apps.scheduling.tasks import trigger_first_session_feedback_email
            trigger_first_session_feedback_email(booking)
        except Exception:
            pass

        return Response({"detail": "Checked in successfully."})

    @action(detail=True, methods=['post'], url_path='check_in', permission_classes=[IsAuthenticated])
    def check_in_underscore(self, request, pk=None):
        return self.check_in(request, pk)

    @action(detail=True, methods=['post'], url_path='check-out', permission_classes=[IsAuthenticated])
    def check_out(self, request, pk=None):
        booking = self.get_object()
        user = request.user
        
        # Verify if user is staff OR the owner of the booking
        is_staff = user.role in [UserRole.PLATFORM_ADMIN, UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.TRAINER]
        if not is_staff and booking.client != user:
            return Response({"detail": "You do not have permission to check out for this booking."}, status=status.HTTP_403_FORBIDDEN)

        booking.checked_out_at = timezone.now()
        booking.save()
        return Response({"detail": "Checked out successfully."})

    @action(detail=True, methods=['post'], url_path='check_out', permission_classes=[IsAuthenticated])
    def check_out_underscore(self, request, pk=None):
        return self.check_out(request, pk)

    @action(detail=True, methods=['post'], url_path='no-show', permission_classes=[IsAuthenticated])
    def mark_no_show(self, request, pk=None):
        booking = self.get_object()
        user = request.user
        is_staff = user.role in [UserRole.PLATFORM_ADMIN, UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.TRAINER]
        if not is_staff and not user.is_superuser:
            return Response({"detail": "Only staff can mark bookings as no-show."}, status=status.HTTP_403_FORBIDDEN)

        now = timezone.now()
        booking.status = 'no_show'
        booking.no_show_at = now
        booking.save(update_fields=['status', 'no_show_at'])

        try:
            from apps.retention.tasks import recalculate_single_client_metrics
            recalculate_single_client_metrics.delay(str(booking.tenant_id), str(booking.client_id))
        except Exception:
            pass

        # Automatically trigger Missed Session follow-up email
        try:
            from apps.scheduling.tasks import trigger_missed_session_email
            trigger_missed_session_email(booking)
        except Exception:
            pass

        return Response({"status": "no_show", "detail": "Booking marked as no-show."})

    @action(detail=True, methods=['post'], url_path='no_show', permission_classes=[IsAuthenticated])
    def mark_no_show_underscore(self, request, pk=None):
        return self.mark_no_show(request, pk)

    @action(detail=True, methods=['patch'], url_path='spot', permission_classes=[IsAuthenticated])
    def change_spot(self, request, pk=None):
        """
        Glofox Member API:
        Change reserved spot before class start.
        Enforces atomic validation, spot existence, and availability.
        """
        booking = self.get_object()
        if request.user.role == UserRole.CLIENT and booking.client != request.user:
            return Response({"detail": "You do not have permission to change spot for another client's booking."}, status=status.HTTP_403_FORBIDDEN)

        serializer = BookingChangeSpotSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_spot_id = serializer.validated_data['spot_id']

        try:
            updated_booking = change_booking_spot(booking=booking, new_spot_id=new_spot_id)
        except SpotUnavailableError as e:
            return Response({"error": "spot_unavailable", "detail": str(e)}, status=status.HTTP_409_CONFLICT)
        except (ValidationError, DjangoValidationError) as e:
            detail = e.message_dict if hasattr(e, 'message_dict') else (e.messages if hasattr(e, 'messages') else str(e))
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)

        return Response(BookingReadSerializer(updated_booking, context={'request': request}).data)


class WaitlistViewSet(viewsets.ModelViewSet):
    queryset = Waitlist.all_objects.all()
    serializer_class = WaitlistSerializer
    permission_app = 'scheduling'
    permission_resource = 'waitlist'
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if self.action == 'promote':
            return [IsOwnerOrManager()]
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        qs = Waitlist.objects.select_related(
            'client', 'client__profile', 'session', 'session__template',
            'session__template__location', 'session__staff', 'session__staff__profile'
        )
        if user.role == UserRole.CLIENT:
            qs = qs.filter(client=user)
        elif user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(session__template__location_id__in=manager_loc_ids).distinct()

        params = self.request.query_params
        client_id = params.get('client') or params.get('client_id')
        if client_id:
            qs = qs.filter(client_id=client_id)
        session_id = params.get('session') or params.get('session_id')
        if session_id:
            qs = qs.filter(session_id=session_id)
        status_param = params.get('status')
        if status_param and status_param.lower() != 'all':
            qs = qs.filter(status__iexact=status_param)
        location_id = params.get('location') or params.get('location_id') or params.get('locationId')
        if location_id:
            qs = qs.filter(session__template__location_id=location_id)
        return qs

    def _reindex_waitlist(self, session):
        remaining = list(
            Waitlist.all_objects.select_for_update()
            .filter(session=session, status='waiting')
            .order_by('position', 'created_at')
        )
        for idx, item in enumerate(remaining, start=1):
            if item.position != idx:
                item.position = idx
                item.save(update_fields=['position'])

    def _convert_waitlist_to_booking(self, *, waitlist, request, override_capacity=False, bypass_credits=False):
        session = ClassSession.all_objects.select_for_update().get(id=waitlist.session_id)
        if session.status != 'scheduled':
            return Response({"detail": "Session is not scheduled."}, status=status.HTTP_400_BAD_REQUEST)

        target_client = waitlist.client
        existing_booking = Booking.all_objects.filter(client=target_client, session=session).first()
        if existing_booking and existing_booking.status in ['booked', 'checked_in', 'attended']:
            waitlist.status = 'converted'
            waitlist.save(update_fields=['status'])
            return Response({"detail": "Client is already booked for this session."}, status=status.HTTP_400_BAD_REQUEST)

        client_session_conflict = Booking.all_objects.filter(
            client=target_client,
            session__start_at__lt=session.end_at,
            session__end_at__gt=session.start_at,
            status__in=['booked', 'checked_in', 'attended'],
        ).exclude(session=session).exists()
        client_appt_conflict = Appointment.all_objects.filter(
            client=target_client,
            start_at__lt=session.end_at,
            end_at__gt=session.start_at,
            status__in=['scheduled', 'checked_in', 'attended'],
        ).exists()
        if client_session_conflict or client_appt_conflict:
            return Response(
                {"detail": "Schedule conflict detected: client already has an active booking or appointment during this time slot."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        current_bookings = session.bookings.filter(status__in=['booked', 'checked_in', 'attended']).count()
        if current_bookings >= session.capacity:
            if override_capacity:
                session.capacity = current_bookings + 1
                session.save(update_fields=['capacity'])
            else:
                return Response(
                    {"detail": "Session is currently at maximum capacity. Pass override_capacity=true to expand capacity and add this client."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        booking_tenant = session.tenant or waitlist.tenant or getattr(request, 'tenant', None) or get_current_tenant()
        tenant_settings = TenantBookingSettings.get_or_create_for_tenant(booking_tenant)
        required_credits = 0 if bypass_credits else session.get_effective_credit_cost(tenant_settings)

        package = None
        free_grant = None
        if required_credits > 0:
            session_subtype = getattr(session.template, 'class_subtype', None)
            free_grant = deduct_free_credit_grant(
                client=target_client,
                category='sessions',
                required_credits=required_credits,
                location=session.template.location,
                class_subtype=session_subtype,
            )
            if not free_grant:
                from .services import find_entitled_package
                package = find_entitled_package(
                    client=target_client,
                    category='classes',
                    required_credits=required_credits,
                    location=session.template.location,
                    class_subtype=getattr(session.template, 'class_subtype', None),
                    lock=True,
                )
                if not package:
                    return Response(
                        {"detail": f"Insufficient credits or no active classes package/membership found. Requires {required_credits} credit(s)."},
                        status=status.HTTP_402_PAYMENT_REQUIRED,
                    )
                package.deduct_entitlement(
                    'classes',
                    required_credits,
                    class_subtype=getattr(session.template, 'class_subtype', None),
                )

        if existing_booking:
            existing_booking.status = 'booked'
            existing_booking.credit_source = package
            existing_booking.free_credit_grant = free_grant
            existing_booking.credits_used = required_credits
            existing_booking.cancelled_at = None
            existing_booking.cancellation_reason = ''
            existing_booking.save()
            booking = existing_booking
        else:
            booking = Booking.all_objects.create(
                tenant=booking_tenant,
                client=target_client,
                session=session,
                credit_source=package,
                free_credit_grant=free_grant,
                credits_used=required_credits,
                status='booked',
            )

        waitlist.status = 'converted'
        waitlist.save(update_fields=['status'])
        self._reindex_waitlist(session)

        try:
            import uuid as _uuid
            from apps.notifications.services import NotificationService
            from apps.notifications.events import BookingConfirmedEvent
            NotificationService.handle_event(BookingConfirmedEvent(
                tenant_id=booking_tenant.id,
                recipient_id=target_client.id,
                entity_id=booking.id,
                context_data={
                    'client_name': target_client.profile.first_name if hasattr(target_client, 'profile') and target_client.profile else target_client.email,
                    'class_name': session.template.name,
                    'class_time': str(session.start_at),
                    'gym_name': getattr(booking_tenant, 'name', ''),
                    'idempotency_key': f"booking_confirmed:{target_client.id}:{booking.id}:{_uuid.uuid4().hex}",
                },
            ))
        except Exception:
            pass

        from .tasks import notify_session_booking_activity
        notify_session_booking_activity(booking, action='booked', actor=request.user)

        return Response(
            {
                "detail": "Waitlist client added to session successfully.",
                "waitlist": WaitlistSerializer(waitlist, context={'request': request}).data,
                "booking": BookingReadSerializer(booking, context={'request': request}).data,
            },
            status=status.HTTP_201_CREATED,
        )

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        session_id = request.data.get('session') or request.data.get('session_id')
        session = get_object_or_404(ClassSession.all_objects.select_for_update(), id=session_id)

        if session.status != 'scheduled':
            return Response({"detail": "Cannot join waitlist for a session that is not scheduled."}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.is_manager_assigned_to_location(request.user, session.template.location_id):
                return Response({"detail": "You are not assigned to this location."}, status=status.HTTP_403_FORBIDDEN)

        is_staff = request.user.is_staff or request.user.role != UserRole.CLIENT
        target_client = request.user
        if is_staff:
            client_id = request.data.get('client') or request.data.get('client_id')
            if client_id:
                target_client = get_object_or_404(User, id=client_id)
            else:
                return Response({"detail": "client field is required when adding to waitlist as staff."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            if request.data.get('client') and str(request.data.get('client')) != str(request.user.id):
                return Response({"detail": "You cannot add other clients to the waitlist."}, status=status.HTTP_403_FORBIDDEN)

        if Booking.all_objects.filter(client=target_client, session=session, status__in=['booked', 'checked_in', 'attended']).exists():
            return Response({"detail": "Already booked in this session."}, status=status.HTTP_400_BAD_REQUEST)

        current_bookings = session.bookings.filter(status__in=['booked', 'checked_in', 'attended']).count()
        if current_bookings < session.capacity:
            return Response(
                {"detail": "Session still has available spots. Please book directly instead of joining the waitlist."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if Waitlist.all_objects.filter(client=target_client, session=session, status__in=['waiting', 'offered']).exists():
            return Response({"detail": "Already on waitlist."}, status=status.HTTP_400_BAD_REQUEST)

        max_pos = Waitlist.all_objects.filter(session=session, status='waiting').aggregate(models.Max('position'))['position__max']
        next_pos = (max_pos or 0) + 1
        wl_tenant = session.tenant or getattr(request, 'tenant', None) or getattr(target_client, 'tenant', None)

        waitlist = Waitlist.objects.create(
            tenant=wl_tenant,
            client=target_client,
            session=session,
            position=next_pos,
            status='waiting',
        )

        from .tasks import notify_waitlist_request_activity
        notify_waitlist_request_activity(waitlist)

        return Response(WaitlistSerializer(waitlist, context={'request': request}).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        waitlist = self.get_object()
        session = waitlist.session
        was_offered = waitlist.status == 'offered'
        waitlist.delete()
        self._reindex_waitlist(session)
        if was_offered:
            from .tasks import process_waitlist_promotion_job
            transaction.on_commit(lambda sid=str(session.id): process_waitlist_promotion_job.delay(sid))
        return Response({"detail": "Removed from waitlist successfully."}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='leave')
    def leave(self, request, pk=None):
        return self.destroy(request, pk=pk)

    @action(detail=True, methods=['post'], url_path='promote', permission_classes=[IsOwnerOrManager])
    @transaction.atomic
    def promote(self, request, pk=None):
        waitlist = get_object_or_404(Waitlist.all_objects.select_for_update(), id=pk)
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.is_manager_assigned_to_location(request.user, waitlist.session.template.location_id):
                return Response({"detail": "You are not assigned to this location."}, status=status.HTTP_403_FORBIDDEN)
        if waitlist.status not in ('waiting', 'offered'):
            return Response({"detail": f"Cannot promote waitlist entry with status '{waitlist.status}'."}, status=status.HTTP_400_BAD_REQUEST)
        override_capacity = str(request.data.get('override_capacity', False)).lower() in ('true', '1', 'yes')
        bypass_credits = str(request.data.get('bypass_credits', False)).lower() in ('true', '1', 'yes')
        return self._convert_waitlist_to_booking(
            waitlist=waitlist,
            request=request,
            override_capacity=override_capacity,
            bypass_credits=bypass_credits,
        )

    @action(detail=True, methods=['post'], url_path='accept')
    @transaction.atomic
    def accept(self, request, pk=None):
        waitlist = self.get_object()
        if request.user.role == UserRole.CLIENT and waitlist.client_id != request.user.id:
            return Response({"detail": "You can only accept your own waitlist offer."}, status=status.HTTP_403_FORBIDDEN)
        if waitlist.status != 'offered':
            return Response({"detail": "This waitlist entry does not have an active offer to accept."}, status=status.HTTP_400_BAD_REQUEST)
        if waitlist.expires_at and waitlist.expires_at <= timezone.now():
            waitlist.status = 'expired'
            waitlist.save(update_fields=['status'])
            return Response({"detail": "This waitlist offer has expired."}, status=status.HTTP_400_BAD_REQUEST)
        return self._convert_waitlist_to_booking(
            waitlist=waitlist,
            request=request,
            override_capacity=False,
            bypass_credits=False,
        )


class AppointmentViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = Appointment.all_objects.all()
    serializer_class = AppointmentSerializer
    permission_app = 'scheduling'
    permission_resource = 'appointments'
    permission_classes = [IsAuthenticated]
    location_filter_field = 'location_id'

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def list(self, request, *args, **kwargs):
        Appointment.auto_complete_past_appointments()
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        Appointment.auto_complete_past_appointments()
        return super().retrieve(request, *args, **kwargs)

    def get_queryset(self):
        Appointment.auto_complete_past_appointments()

        user = self.request.user
        qs = Appointment.objects.select_related('provider', 'provider__profile', 'client', 'client__profile', 'location', 'room')
        manager_loc_ids = PermissionService.get_manager_location_ids(user)
        if manager_loc_ids is not None:
            qs = qs.filter(location_id__in=manager_loc_ids)
        elif user.role == UserRole.CLIENT:
            qs = qs.filter(client=user)
        elif user.role in [UserRole.GYM_MANAGER, UserRole.FRONT_DESK]:
            qs = qs.filter(location__location_staff__staff=user).distinct()
        elif user.role == UserRole.TRAINER:
            qs = qs.filter(Q(provider=user) | Q(location__location_staff__staff=user)).distinct()
        
        params = self.request.query_params
        location = params.get('location') or params.get('locationId') or params.get('location_id')
        if location:
            qs = qs.filter(location_id=location)

        qs = _apply_date_range_filter(qs, params, field_name='start_at')

        status_param = params.get('status')
        if status_param and status_param.lower() != 'all':
            if status_param.lower() in ['active', 'upcoming', 'scheduled']:
                qs = qs.filter(status='scheduled')
            elif status_param.lower() in ['past', 'completed', 'finished']:
                qs = qs.filter(status='completed')
            else:
                qs = qs.filter(status__iexact=status_param)

        staff_ids = _extract_uuid_list(params)
        if staff_ids:
            qs = qs.filter(provider_id__in=staff_ids)

        client_id = params.get('client') or params.get('client_id')
        if client_id:
            qs = qs.filter(client_id=client_id)

        room_id = params.get('room') or params.get('room_id')
        if room_id:
            qs = qs.filter(room_id=room_id)

        return qs

    @action(detail=False, methods=['get'], url_path='availability')
    def provider_availability(self, request):
        provider_id = request.query_params.get('provider')
        if not provider_id:
            return Response({"detail": "provider query param required."}, status=400)
        
        provider = get_object_or_404(User, id=provider_id, role__in=['trainer', 'gym_owner', 'gym_manager'])
        location_id = (
            request.query_params.get('location')
            or request.query_params.get('location_id')
            or request.query_params.get('locationId')
        )

        raw_duration = (
            request.query_params.get('duration_min')
            or request.query_params.get('slot_minutes')
            or request.query_params.get('slot_duration_minutes')
            or request.query_params.get('slot_duration')
            or request.query_params.get('duration')
        )
        override_slot_minutes = None
        if raw_duration is not None and str(raw_duration).strip() != '':
            try:
                parsed_dur = int(raw_duration)
                if parsed_dur > 0:
                    override_slot_minutes = parsed_dur
            except (ValueError, TypeError):
                override_slot_minutes = None

        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None) or getattr(provider, 'tenant', None)

        # Calculate availability for the next 7 days
        today = timezone.now().date()
        slots = []

        if tenant:
            availabilities_qs = StaffAvailability.all_objects.filter(tenant=tenant, staff=provider, is_blackout=False).select_related('location')
            blackouts_qs = StaffAvailability.all_objects.filter(tenant=tenant, staff=provider, is_blackout=True)
        else:
            availabilities_qs = StaffAvailability.objects.filter(staff=provider, is_blackout=False).select_related('location')
            blackouts_qs = StaffAvailability.objects.filter(staff=provider, is_blackout=True)
        if location_id:
            availabilities_qs = availabilities_qs.filter(Q(location_id=location_id) | Q(location__isnull=True))
            blackouts_qs = blackouts_qs.filter(Q(location_id=location_id) | Q(location__isnull=True))

        all_blackouts = list(blackouts_qs)
        from .services import (
            build_utc_interval_for_start_date,
            get_candidate_intervals_for_target_date,
            get_tenant_staff_cooldown_delta,
        )
        cooldown_delta, _ = get_tenant_staff_cooldown_delta(
            tenant=tenant,
            staff=provider,
        )

        for i in range(7):
            current_date = today + timedelta(days=i)
            weekday_name = current_date.strftime('%A').lower()

            # Find matching availabilities starting on current_date
            day_avails = [
                a for a in availabilities_qs
                if a.weekday_or_date.strip().lower() in (weekday_name, str(current_date))
            ]

            if not day_avails:
                continue

            # Build all blackout UTC intervals that could overlap slots starting on current_date
            # (or extending into current_date + 1 day for cross-midnight availability windows)
            active_blackout_intervals = []
            for b in all_blackouts:
                active_blackout_intervals.extend(
                    get_candidate_intervals_for_target_date(b.weekday_or_date, b.start_time, b.end_time, current_date)
                )
                active_blackout_intervals.extend(
                    get_candidate_intervals_for_target_date(b.weekday_or_date, b.start_time, b.end_time, current_date + timedelta(days=1))
                )

            for avail in day_avails:
                slot_window_start, slot_window_end = build_utc_interval_for_start_date(
                    current_date, avail.start_time, avail.end_time
                )
                window_delta = slot_window_end - slot_window_start
                if window_delta.total_seconds() <= 0:
                    continue

                effective_slot_minutes = override_slot_minutes or getattr(avail, 'slot_duration_minutes', None) or 60
                step_delta = timedelta(minutes=effective_slot_minutes)
                if window_delta < step_delta:
                    step_delta = window_delta

                slot_start = slot_window_start
                while slot_start + step_delta <= slot_window_end:
                    slot_end = slot_start + step_delta

                    # Check partial or full overlap with blackout intervals
                    overlap_blackout = any(
                        slot_start < b_end and slot_end > b_start
                        for b_start, b_end in active_blackout_intervals
                    )

                    if not overlap_blackout:
                        # Check conflict with existing appointments or class sessions (including cooldown buffer)
                        buffered_start = slot_start - cooldown_delta
                        buffered_end = slot_end + cooldown_delta

                        appt_mgr = Appointment.all_objects.filter(tenant=tenant) if tenant else Appointment.objects
                        sess_mgr = ClassSession.all_objects.filter(tenant=tenant) if tenant else ClassSession.objects

                        overlap_appt = appt_mgr.filter(
                            provider=provider,
                            start_at__lt=buffered_end,
                            end_at__gt=buffered_start,
                        ).exclude(status='cancelled').exists()

                        overlap_session = sess_mgr.filter(
                            staff=provider,
                            start_at__lt=buffered_end,
                            end_at__gt=buffered_start,
                        ).exclude(status='cancelled').exists()

                        if not overlap_appt and not overlap_session:
                            dur_min = int(step_delta.total_seconds() // 60)
                            slots.append({
                                "start_at": slot_start,
                                "end_at": slot_end,
                                "duration_min": dur_min,
                                "slot_duration_minutes": dur_min,
                                "location": str(avail.location_id) if avail.location_id else None,
                                "location_name": avail.location.name if avail.location_id else None,
                            })

                    slot_start += step_delta

        return Response({"availability": slots})

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        """
        Book a 1-on-1 Appointment.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        provider = data['provider']
        start_at = data['start_at']
        end_at = data['end_at']

        # Determine target appointment client
        from apps.users.models import UserRole
        is_staff = request.user.is_staff or request.user.role != UserRole.CLIENT

        target_client = request.user
        if is_staff:
            if data.get('client'):
                target_client = data['client']
            else:
                return Response({"detail": "client field is required when booking appointments as staff."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            if data.get('client') and data['client'] != request.user:
                return Response({"detail": "You cannot book appointments on behalf of other clients."}, status=status.HTTP_403_FORBIDDEN)

        # Conflict check (blackout, direct overlap, and staff cooldown buffer)
        from .services import check_staff_schedule_and_cooldown_conflict
        provider_conflict = check_staff_schedule_and_cooldown_conflict(
            staff=provider,
            start_at=start_at,
            end_at=end_at,
            tenant=getattr(request, 'tenant', None) or getattr(provider, 'tenant', None),
            location=data.get('location'),
            check_blackout=True,
        )
        if provider_conflict:
            return Response(
                {
                    "detail": provider_conflict["detail"],
                    "provider": provider_conflict["detail"],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check client conflict
        client_appt_conflict = Appointment.objects.filter(
            client=target_client,
            start_at__lt=end_at,
            end_at__gt=start_at,
            status__in=['scheduled', 'checked_in', 'attended']
        ).exists()

        client_session_conflict = Booking.objects.filter(
            client=target_client,
            session__start_at__lt=end_at,
            session__end_at__gt=start_at,
            status__in=['booked', 'checked_in', 'attended']
        ).exists()

        if client_appt_conflict or client_session_conflict:
            return Response(
                {"detail": "Schedule conflict detected: you already have an active booking or appointment during this time slot."},
                status=status.HTTP_400_BAD_REQUEST
            )

        location = data['location']
        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None and location.id not in manager_loc_ids:
            return Response(
                {"detail": "You do not have permission to book appointments for this location."},
                status=status.HTTP_403_FORBIDDEN
            )
        room = data.get('room')
        if room and room.location_id != location.id:
            return Response({"detail": "Selected room does not belong to the selected location."}, status=status.HTTP_400_BAD_REQUEST)

        appt_tenant = (
            getattr(request, 'tenant', None)
            or getattr(target_client, 'tenant', None)
            or getattr(provider, 'tenant', None)
            or getattr(location, 'tenant', None)
            or get_current_tenant()
        )
        tenant_settings = TenantBookingSettings.get_or_create_for_tenant(appt_tenant)
        required_credits = tenant_settings.appointment_booking_credits if tenant_settings else 1

        free_grant = deduct_free_credit_grant(
            client=target_client,
            category='appointments',
            required_credits=required_credits,
            location=location,
        )
        package = None
        if not free_grant:
            from .services import find_entitled_package
            now = timezone.now()
            package = find_entitled_package(
                client=target_client,
                category='appointments',
                required_credits=required_credits,
                location=location,
                lock=True,
            )

            if not package:
                has_other_location_appt_pkg = find_entitled_package(
                    client=target_client,
                    category='appointments',
                    required_credits=required_credits,
                    location=None,
                    lock=False,
                ) is not None
                if has_other_location_appt_pkg:
                    return Response(
                        {"detail": "Your purchased package or membership is not valid for this location."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                has_other_service_pkg = Package.all_objects.filter(
                    client=target_client,
                    status='active',
                    credits_remaining__gte=required_credits,
                    expires_at__gt=now,
                ).exists()
                if has_other_service_pkg:
                    return Response(
                        {"detail": "Your purchased package or membership has no remaining appointment credits. Please purchase an appointments package or membership."},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                return Response(
                    {"detail": f"Insufficient credits or no active appointments package/membership found. Booking an appointment requires {required_credits} credit(s)."},
                    status=status.HTTP_402_PAYMENT_REQUIRED
                )

            package.deduct_entitlement('appointments', required_credits)

        appointment = Appointment.objects.create(
            tenant=appt_tenant,
            client=target_client,
            provider=provider,
            location=location,
            room=room,
            start_at=start_at,
            end_at=end_at,
            credit_source=package,
            free_credit_grant=free_grant,
            credits_used=required_credits,
            status='scheduled'
        )

        from .tasks import notify_appointment_booking_activity
        notify_appointment_booking_activity(appointment, action='booked')

        return Response(AppointmentSerializer(appointment).data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        appointment = self.get_object()
        if appointment.status == 'cancelled':
            return Response({"detail": "Appointment is already cancelled."}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        appt_tenant = (
            appointment.tenant
            or getattr(request, 'tenant', None)
            or get_current_tenant()
        )
        tenant_settings = TenantBookingSettings.get_or_create_for_tenant(appt_tenant)
        cutoff_hours = tenant_settings.appointment_late_cancellation_hours if tenant_settings else 12
        cutoff_time = appointment.start_at - timedelta(hours=cutoff_hours)
        is_early_cancel = now <= cutoff_time
        is_staff_actor = _is_admin_or_staff_actor(request.user)
        refund_choice = _parse_refund_credits_choice(request) if is_staff_actor else None
        should_refund = refund_choice if refund_choice is not None else is_early_cancel

        appointment.status = 'cancelled'
        appointment.save()

        credits_refunded = 0
        if should_refund:
            credits_to_refund = appointment.credits_used or 1
            if appointment.free_credit_grant_id:
                refund_free_credit_grant(appointment.free_credit_grant_id, credits_to_refund)
                credits_refunded = credits_to_refund
            elif appointment.credit_source:
                pkg = Package.all_objects.select_for_update().select_related('package_type').filter(id=appointment.credit_source.id).first()
                if pkg:
                    pkg.refund_entitlement('appointments', credits_to_refund)
                    credits_refunded = credits_to_refund

        from .tasks import notify_appointment_cancelled
        notify_appointment_cancelled(appointment, is_early_cancel=should_refund)

        return Response({
            "status": "cancelled",
            "refunded": should_refund,
            "credits_refunded": credits_refunded,
            "detail": (
                "Appointment cancelled and credits refunded."
                if should_refund and credits_refunded > 0
                else "Appointment cancelled."
            ),
        }, status=status.HTTP_200_OK)

    @transaction.atomic
    def perform_update(self, serializer):
        old_status = serializer.instance.status
        old_start_at = serializer.instance.start_at
        old_end_at = serializer.instance.end_at
        old_provider = serializer.instance.provider

        new_status = serializer.validated_data.get('status', old_status)
        new_start_at = serializer.validated_data.get('start_at', old_start_at)
        new_end_at = serializer.validated_data.get('end_at', old_end_at)
        new_provider = serializer.validated_data.get('provider', old_provider)
        new_location = serializer.validated_data.get('location', serializer.instance.location)

        if new_status != 'cancelled' and (
            new_start_at != old_start_at
            or new_end_at != old_end_at
            or new_provider != old_provider
        ):
            from .services import check_staff_schedule_and_cooldown_conflict
            conflict = check_staff_schedule_and_cooldown_conflict(
                staff=new_provider,
                start_at=new_start_at,
                end_at=new_end_at,
                tenant=serializer.instance.tenant,
                location=new_location,
                exclude_appointment_id=serializer.instance.id,
                check_blackout=True,
            )
            if conflict:
                raise serializers.ValidationError({"detail": conflict["detail"]})

        appointment = serializer.save()

        if appointment.status == 'cancelled' and old_status != 'cancelled':
            from .tasks import notify_appointment_cancelled
            notify_appointment_cancelled(appointment, is_early_cancel=True)
        elif appointment.status != 'cancelled':
            time_changed = (old_start_at != appointment.start_at or old_end_at != appointment.end_at)
            trainer_changed = (old_provider != appointment.provider)
            if time_changed or trainer_changed:
                from .tasks import notify_appointment_rescheduled
                notify_appointment_rescheduled(
                    appointment,
                    old_start_at=old_start_at,
                    old_provider=old_provider,
                    time_changed=time_changed,
                    trainer_changed=trainer_changed,
                )

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        return self.destroy(request, pk=pk)


class SubstituteRequestViewSet(viewsets.ModelViewSet):
    queryset = SubstituteRequest.all_objects.all()
    serializer_class = SubstituteRequestSerializer
    permission_app = 'scheduling'
    permission_resource = 'substitutes'
    permission_classes = [IsGymStaffOrOwner]

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsGymStaffOrOwner()]

    def get_queryset(self):
        qs = SubstituteRequest.objects.select_related(
            'session', 'session__template', 'session__template__location',
            'session__room', 'session__staff', 'session__staff__profile',
            'requested_by_staff', 'requested_by_staff__profile',
            'accepted_by_staff', 'accepted_by_staff__profile'
        )
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        if manager_loc_ids is not None:
            qs = qs.filter(session__template__location_id__in=manager_loc_ids)
        return qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        session_id = request.data.get('session')
        session = get_object_or_404(ClassSession, id=session_id)

        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None and session.template.location_id not in manager_loc_ids:
            return Response(
                {"detail": "You do not have permission to request substitutes for this location."},
                status=status.HTTP_403_FORBIDDEN
            )

        # Determine if user is owner/manager
        from apps.users.models import UserRole
        is_admin = request.user.role in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER] or request.user.is_staff

        # Only session leader can open substitution request (unless they are admin)
        if not is_admin and session.staff != request.user:
            return Response({"detail": "You can only request substitution for classes you lead."}, status=status.HTTP_403_FORBIDDEN)

        sub_req = SubstituteRequest.objects.create(
            tenant=request.tenant,
            session=session,
            requested_by_staff=session.staff,
            status='open'
        )

        from .tasks import process_substitute_broadcast_job, notify_substitute_activity
        notify_substitute_activity(sub_req, action='requested', actor=request.user)
        process_substitute_broadcast_job.delay(str(sub_req.id))

        return Response(SubstituteRequestSerializer(sub_req).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], permission_classes=[IsGymStaffOrOwner])
    @transaction.atomic
    def accept(self, request, pk=None):
        from apps.users.models import UserRole
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(request.user, 'scheduling', 'substitutes', 'edit'):
                return Response({"detail": "You do not have permission to offer or accept substitutes."}, status=status.HTTP_403_FORBIDDEN)

        sub_req = SubstituteRequest.objects.select_for_update().get(id=pk)

        if sub_req.status != 'open':
            return Response({"detail": "Request has already been filled or expired."}, status=status.HTTP_400_BAD_REQUEST)

        # Determine target trainer who covers
        is_admin = request.user.role in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER] or request.user.is_staff

        target_trainer = request.user
        if is_admin:
            if request.data.get('trainer'):
                trainer_id = request.data.get('trainer')
                target_trainer = get_object_or_404(User, id=trainer_id)
            else:
                return Response({"detail": "trainer field is required when filling substitution as admin."}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Normal trainer can only accept for themselves
            if request.data.get('trainer') and str(request.data.get('trainer')) != str(request.user.id):
                return Response({"detail": "You cannot accept substitution requests on behalf of other trainers."}, status=status.HTTP_403_FORBIDDEN)

        # Check staff conflict for target_trainer (sessions, appointments, blackouts, and cooldown buffer)
        session = sub_req.session
        from .services import check_staff_schedule_and_cooldown_conflict
        conflict = check_staff_schedule_and_cooldown_conflict(
            staff=target_trainer,
            start_at=session.start_at,
            end_at=session.end_at,
            tenant=session.tenant,
            location=session.template.location if session.template else None,
            exclude_session_id=session.id,
            check_blackout=True,
        )
        if conflict:
            return Response(
                {"detail": conflict["detail"]},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Update substitute request
        sub_req.status = 'filled'
        sub_req.accepted_by_staff = target_trainer
        sub_req.save()

        old_staff = session.staff
        session.staff = target_trainer
        session.save()

        from .tasks import notify_session_rescheduled, notify_substitute_activity
        notify_substitute_activity(sub_req, action='assigned', actor=request.user)
        notify_session_rescheduled(
            session,
            old_staff=old_staff,
            trainer_changed=True,
            time_changed=False,
        )

        return Response({"status": "filled", "accepted_by": target_trainer.email})


class PackageTypeViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = PackageType.all_objects.all()
    serializer_class = PackageTypeSerializer
    permission_classes = [IsOwnerOrManager]
    location_filter_field = 'location_id'

    def get_permissions(self):
        if self.action in ['list', 'retrieve']:
            return [IsAuthenticated()]
        return [IsOwnerOrManager()]

    def get_queryset(self):
        qs = PackageType.objects.prefetch_related('subtype_credits__class_subtype')
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        if manager_loc_ids is not None:
            qs = qs.filter(location_id__in=manager_loc_ids)
        location_id = self.request.query_params.get('location')
        if location_id:
            qs = qs.filter(location_id=location_id)
        service_type = self.request.query_params.get('service_type')
        if service_type:
            qs = qs.filter(service_type=service_type)
        class_subtype = self.request.query_params.get('class_subtype') or self.request.query_params.get('subtype')
        if class_subtype:
            qs = qs.filter(
                Q(class_subtype_id=class_subtype)
                | Q(subtype_credits__class_subtype_id=class_subtype)
            ).distinct()
        return qs

    @transaction.atomic
    def perform_create(self, serializer):
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        location = serializer.validated_data.get('location')
        if manager_loc_ids is not None and location and location.id not in manager_loc_ids:
            raise PermissionDenied("You cannot create package types for an unassigned location.")
        serializer.save(tenant=self.request.tenant)

    @transaction.atomic
    def perform_update(self, serializer):
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        location = serializer.validated_data.get('location')
        if manager_loc_ids is not None and location and location.id not in manager_loc_ids:
            raise PermissionDenied("You cannot update package types to an unassigned location.")
        serializer.save()

    @action(detail=False, methods=['get'], url_path='stats', permission_classes=[IsOwnerOrManager])
    def stats(self, request):
        from django.db.models import Sum
        from apps.scheduling.models import Package, PackageType

        active_packages = Package.objects.filter(status='active')
        package_types = PackageType.objects.all()

        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None:
            active_packages = active_packages.filter(package_type__location_id__in=manager_loc_ids)
            package_types = package_types.filter(location_id__in=manager_loc_ids)

        total_subscribers = active_packages.values('client').distinct().count()

        from django.db.models.functions import Coalesce
        import decimal
        monthly_revenue = active_packages.aggregate(
            val=Sum(Coalesce('price', 'package_type__price'))
        )['val'] or decimal.Decimal('0.00')

        packages_stats = []
        from django.db.models import Count
        package_types = package_types.annotate(
            active_subscribers=Count('purchased_packages', filter=Q(purchased_packages__status='active'))
        )
        for pt in package_types:
            packages_stats.append({
                "package_type_id": str(pt.id),
                "package_name": pt.name,
                "price": str(pt.price),
                "subscriber_count": pt.active_subscribers
            })

        return Response({
            "total_subscribers": total_subscribers,
            "monthly_revenue": f"{monthly_revenue:.2f}",
            "subscribers_per_package": packages_stats
        }, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        from apps.payments.stripe_package_service import StripePackageService
         
        StripePackageService.archive_package_on_stripe(instance)

        if instance.purchased_packages.exists():
            instance.is_active = False
            instance.save(update_fields=['is_active'])
            return Response(status=status.HTTP_204_NO_CONTENT)
        else:
            return super().destroy(request, *args, **kwargs)


class PackageViewSet(viewsets.ModelViewSet):
    queryset = Package.all_objects.all()
    serializer_class = PackageSerializer
    permission_classes = [IsOwnerOrManager]

    @transaction.atomic
    def perform_create(self, serializer):
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        package_type = serializer.validated_data.get('package_type')
        if manager_loc_ids is not None and package_type and package_type.location_id and package_type.location_id not in manager_loc_ids:
            raise PermissionDenied("You cannot assign packages for an unassigned location.")
        serializer.save(tenant=self.request.tenant)

    def get_permissions(self):
        if self.action == 'my_active_packages':
            return [IsAuthenticated()]
        return super().get_permissions()

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        base_qs = Package.all_objects.filter(tenant=tenant) if tenant else Package.objects.all()
        qs = base_qs.select_related(
            'package_type', 'package_type__location', 'package_type__class_subtype', 'client', 'client__profile', 'assigned_by'
        ).prefetch_related('subtype_balances__class_subtype')
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        if manager_loc_ids is not None:
            qs = qs.filter(package_type__location_id__in=manager_loc_ids)
        client_id = self.request.query_params.get('client')
        if client_id:
            qs = qs.filter(client_id=client_id)
        service_type = self.request.query_params.get('service_type')
        if service_type:
            qs = qs.filter(package_type__service_type=service_type)
        class_subtype = self.request.query_params.get('class_subtype') or self.request.query_params.get('subtype')
        if class_subtype:
            qs = qs.filter(
                Q(package_type__class_subtype_id=class_subtype)
                | Q(subtype_balances__class_subtype_id=class_subtype)
            ).distinct()
        return qs

    @action(detail=False, methods=['get'], url_path='my-active-packages')
    def my_active_packages(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        base_qs = Package.all_objects.filter(tenant=tenant) if tenant else Package.objects.all()
        packages = base_qs.filter(
            client=request.user,
            expires_at__gt=timezone.now(),
        ).exclude(status='canceled').filter(
            Q(credits_remaining__gt=0)
            | Q(status='frozen')
            | Q(package_type__unlimited_classes=True)
            | Q(package_type__unlimited_appointments=True)
            | Q(package_type__unlimited_events=True)
        ).select_related('package_type', 'package_type__location', 'package_type__class_subtype', 'client', 'client__profile', 'assigned_by')
        service_type = request.query_params.get('service_type')
        if service_type:
            packages = packages.filter(package_type__service_type=service_type)
        return Response(PackageSerializer(packages, many=True).data)


class ReportsView(APIView):
    permission_classes = [IsFrontDeskOrAdmin]

    def get(self, request):
        report_type = request.query_params.get('type')
        location_id = request.query_params.get('location')
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')

        if not report_type:
            return Response({"detail": "type query param is required (fill-rate, no-show, staff-utilization, pricing)."}, status=400)

        # Default dates
        if not start_date:
            start_date = timezone.now().date() - timedelta(days=30)
        else:
            start_date = parse_date(start_date)

        if not end_date:
            end_date = timezone.now().date()
        else:
            end_date = parse_date(end_date)

        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None:
            if location_id and location_id not in [str(lid) for lid in manager_loc_ids]:
                return Response({"detail": "You do not have access to this location."}, status=403)

        if report_type == 'fill-rate':
            # Count bookings on completed/scheduled sessions
            sessions = ClassSession.objects.filter(
                start_at__date__gte=start_date,
                start_at__date__lte=end_date
            )
            if location_id:
                sessions = sessions.filter(template__location_id=location_id)
            elif manager_loc_ids is not None:
                sessions = sessions.filter(template__location_id__in=manager_loc_ids)

            data = []
            for s in sessions:
                booked_count = s.bookings.filter(status='booked').count()
                data.append({
                    "session_id": s.id,
                    "title": s.template.name,
                    "date": s.start_at.date(),
                    "capacity": s.capacity,
                    "booked": booked_count,
                    "fill_rate": round((booked_count / s.capacity) * 100, 2) if s.capacity > 0 else 0.0
                })
            return Response(data)

        elif report_type == 'no-show':
            bookings = Booking.objects.filter(
                session__start_at__date__gte=start_date,
                session__start_at__date__lte=end_date
            )
            if location_id:
                bookings = bookings.filter(session__template__location_id=location_id)
            elif manager_loc_ids is not None:
                bookings = bookings.filter(session__template__location_id__in=manager_loc_ids)

            total = bookings.count()
            no_shows = bookings.filter(status='no_show').count()
            no_show_rate = round((no_shows / total) * 100, 2) if total > 0 else 0.0

            return Response({
                "total_bookings": total,
                "total_no_shows": no_shows,
                "no_show_rate_percent": no_show_rate
            })

        elif report_type == 'staff-utilization':
            # Available hours vs Booked hours
            instructors = User.objects.filter(role__in=['trainer', 'gym_owner', 'gym_manager'])
            if location_id:
                instructors = instructors.filter(staff_locations__location_id=location_id)
            elif manager_loc_ids is not None:
                instructors = instructors.filter(staff_locations__location_id__in=manager_loc_ids).distinct()

            data = []
            for inst in instructors:
                # Find available hours from StaffAvailability
                avails = StaffAvailability.objects.filter(staff=inst, is_blackout=False)
                if location_id:
                    avails = avails.filter(Q(location_id=location_id) | Q(location__isnull=True))
                # Sum available hours, supporting cross-midnight windows where end_time < start_time
                total_avail_hours = 0
                from .services import build_utc_interval_for_start_date
                ref_date = timezone.now().date()
                for a in avails:
                    s_dt, e_dt = build_utc_interval_for_start_date(ref_date, a.start_time, a.end_time)
                    total_avail_hours += (e_dt - s_dt).total_seconds() / 3600.0

                # Booked hours from class sessions
                sessions = ClassSession.objects.filter(
                    staff=inst,
                    start_at__date__gte=start_date,
                    start_at__date__lte=end_date,
                    status='scheduled'
                )
                if manager_loc_ids is not None:
                    sessions = sessions.filter(template__location_id__in=manager_loc_ids)
                booked_hours = sum([s.template.duration_min for s in sessions]) / 60.0

                data.append({
                    "instructor_id": inst.id,
                    "email": inst.email,
                    "weekly_available_hours": total_avail_hours,
                    "booked_session_hours": booked_hours,
                    "utilization_rate_percent": round((booked_hours / (total_avail_hours * 4)) * 100, 2) if total_avail_hours > 0 else 0.0
                })
            return Response(data)

        elif report_type == 'pricing' or report_type == 'packages':
            from django.db.models import Sum
            from apps.scheduling.models import Package, PackageType

            active_packages = Package.objects.filter(status='active')
            package_types = PackageType.objects.all()
            if location_id:
                active_packages = active_packages.filter(package_type__location_id=location_id)
                package_types = package_types.filter(location_id=location_id)
            elif manager_loc_ids is not None:
                active_packages = active_packages.filter(package_type__location_id__in=manager_loc_ids)
                package_types = package_types.filter(location_id__in=manager_loc_ids)

            total_subscribers = active_packages.values('client').distinct().count()

            from django.db.models.functions import Coalesce
            import decimal
            monthly_revenue = active_packages.aggregate(
                val=Sum(Coalesce('price', 'package_type__price'))
            )['val'] or decimal.Decimal('0.00')

            packages_stats = []
            for pt in package_types:
                count = pt.purchased_packages.filter(status='active').count()
                packages_stats.append({
                    "package_type_id": str(pt.id),
                    "package_name": pt.name,
                    "price": str(pt.price),
                    "subscriber_count": count
                })

            return Response({
                "total_subscribers": total_subscribers,
                "monthly_revenue": f"{monthly_revenue:.2f}",
                "subscribers_per_package": packages_stats
            }, status=status.HTTP_200_OK)

        return Response({"detail": "Invalid report type."}, status=400)


class StaffAssignmentViewSet(viewsets.ModelViewSet):
    queryset = StaffClientAssignment.all_objects.all()
    serializer_class = StaffAssignClientSerializer
    permission_app = 'scheduling'
    permission_resource = 'staff_assignments'
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]
    
    def get_queryset(self):
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        queryset = StaffClientAssignment.all_objects.select_related('staff__profile', 'client__profile')
        if tenant:
            queryset = queryset.filter(tenant=tenant)

        client_id = self.request.query_params.get('client') or self.request.query_params.get('client_id')
        if client_id:
            queryset = queryset.filter(client_id=client_id)
        staff_id = self.request.query_params.get('staff') or self.request.query_params.get('staff_id')
        if staff_id:
            queryset = queryset.filter(staff_id=staff_id)

        manager_loc_ids = PermissionService.get_manager_location_ids(user)
        if manager_loc_ids is not None:
            return queryset.filter(
                Q(staff__staff_locations__location_id__in=manager_loc_ids) |
                Q(client__profile__primary_location_id__in=manager_loc_ids)
            ).distinct()
        if user.role == UserRole.TRAINER:
            return queryset.filter(staff=user)
        elif user.role in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.PLATFORM_ADMIN] or user.is_superuser:
            return queryset
        elif user.role == UserRole.CLIENT:
            return queryset.filter(client=user)
        return queryset.none()

    def perform_destroy(self, instance):
        from apps.users.models import UserProfile
        client = instance.client
        staff_id = instance.staff_id
        instance.delete()
        profile = UserProfile.objects.filter(user=client).first()
        if profile and profile.assigned_trainer_id == staff_id:
            remaining = StaffClientAssignment.all_objects.filter(client=client).order_by('-created_at').first()
            profile.assigned_trainer = remaining.staff if remaining else None
            profile.save(update_fields=['assigned_trainer'])
    
    @action(detail=False, methods=['post'], url_path='bulk-assign')
    def bulk_assign(self, request):
        from apps.users.models import UserProfile
        staff_id = request.data.get('staff')
        client_ids = request.data.get('clients', [])
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)

        staff = get_object_or_404(
            User,
            id=staff_id,
            role__in=[UserRole.TRAINER, UserRole.GYM_OWNER, UserRole.GYM_MANAGER],
            tenant=tenant,
        )
        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None:
            if not StaffLocation.objects.filter(staff=staff, location_id__in=manager_loc_ids).exists():
                return Response(
                    {"detail": "You do not have permission to assign this staff member."},
                    status=status.HTTP_403_FORBIDDEN
                )

        valid_clients = list(User.objects.filter(
            id__in=client_ids, 
            role='client', 
            tenant=tenant
        ).values_list('id', flat=True))

        invalid_ids = set(str(cid) for cid in client_ids) - set(str(cid) for cid in valid_clients)
        if invalid_ids:
            return Response(
                {"detail": f"Invalid client IDs: {list(invalid_ids)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        assignments = [
            StaffClientAssignment(
                staff=staff, 
                client_id=c_id, 
                tenant=tenant
            ) for c_id in valid_clients
        ]
        
        StaffClientAssignment.all_objects.bulk_create(assignments, ignore_conflicts=True)
        for c_id in valid_clients:
            profile, _ = UserProfile.objects.get_or_create(user_id=c_id)
            profile.assigned_trainer = staff
            profile.save(update_fields=['assigned_trainer'])
        
        return Response({
            "detail": f"Successfully processed {len(valid_clients)} assignments."
        }, status=status.HTTP_200_OK)


class ViewAllClientsAPIView(APIView):
    """
    Legacy endpoint support for frontend fetching all active clients.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        status_filter = request.query_params.get('status', 'Active')
        
        qs = User.objects.filter(role='client').select_related('profile')
        if request.user.tenant:
            qs = qs.filter(tenant=request.user.tenant)
        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
        if manager_loc_ids is not None:
            qs = qs.filter(profile__primary_location_id__in=manager_loc_ids)

        if status_filter.lower() == 'active':
            qs = qs.filter(is_active=True)
            
        # Basic serialization to match typical legacy client list shape
        data = []
        for user in qs:
            data.append({
                "id": user.id,
                "email": user.email,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "status": "Active" if user.is_active else "Inactive",
                "phone_number": getattr(user.profile, "phone_number", "") if hasattr(user, "profile") else ""
            })
            
        return Response(data, status=status.HTTP_200_OK)

class FacilityAccessViewSet(viewsets.ModelViewSet):
    from .models import FacilityAccessLog
    from .serializers import FacilityAccessLogSerializer
    queryset = FacilityAccessLog.all_objects.all()
    serializer_class = FacilityAccessLogSerializer
    permission_classes = [IsFrontDeskOrAdmin]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        qs = self.queryset.select_related('client', 'client__profile', 'location')
        user = self.request.user
        manager_loc_ids = PermissionService.get_manager_location_ids(user)
        if manager_loc_ids is not None:
            qs = qs.filter(location_id__in=manager_loc_ids)
        elif getattr(user, 'role', None) in [UserRole.GYM_MANAGER, UserRole.FRONT_DESK]:
            qs = qs.filter(location__location_staff__staff=user).distinct()
        return qs

    def perform_create(self, serializer):
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        location = serializer.validated_data.get('location')
        if manager_loc_ids is not None and location and location.id not in manager_loc_ids:
            raise PermissionDenied("You do not have permission to log facility access for this location.")
        access_log = serializer.save()
        try:
            from apps.rewards.events import RewardEvent
            from apps.rewards.services import RewardEngineService
            RewardEngineService.handle_event(RewardEvent.create_facility_access(
                tenant_id=access_log.tenant_id,
                user_id=access_log.client_id,
                location_id=access_log.location_id,
                access_point=getattr(access_log, 'access_point', 'main_turnstile')
            ))
        except Exception:
            pass

    @action(detail=True, methods=['post'])
    def check_out(self, request, pk=None):
        access_log = self.get_object()
        if access_log.checked_out_at:
            return Response({"detail": "Already checked out."}, status=status.HTTP_400_BAD_REQUEST)
        access_log.checked_out_at = timezone.now()
        access_log.save()
        return Response({"detail": "Checked out successfully."})


class UpdateBookingAttributesAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        booking_id = request.data.get('booking_id') or request.data.get('booking')
        if not booking_id:
            return Response({"error": "booking_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            booking = Booking.objects.get(id=booking_id)
        except (Booking.DoesNotExist, ValueError):
            return Response({"error": "Booking not found."}, status=status.HTTP_404_NOT_FOUND)

        from apps.users.models import UserRole
        if request.user.role == UserRole.CLIENT and booking.client != request.user:
            return Response({"error": "You do not have permission to modify this booking."}, status=status.HTTP_403_FORBIDDEN)

        # Edit join_mode / attendance type
        if 'join_mode' in request.data:
            booking.join_mode = request.data['join_mode']
        elif 'attendance_type' in request.data:
            booking.join_mode = request.data['attendance_type']

        # Edit music preference
        if 'music_preference' in request.data:
            booking.music_preference = request.data['music_preference']

        booking.save()

        from .serializers import BookingReadSerializer
        return Response(BookingReadSerializer(booking, context={'request': request}).data, status=status.HTTP_200_OK)


class ClientBookingPreferenceView(APIView):
    """
    CRUD API for Client's Booking Preferences:
    - Join Mode / Remote Session ('physical', 'remote', etc.)
    - Virtual Coach ('virtual', 'in_person', etc.)
    - Music Preference ('Chill Hop', 'Upbeat EDM', 'Rock', etc.)

    Identifies client via request.user from auth token.
    Returns default values ('physical', '', '') if client has no preferences yet.
    Settings persist across login/logout.
    """
    permission_classes = [IsAuthenticated]

    DEFAULT_PREFERENCES = {
        'join_mode': 'physical',
        'remote_session': 'physical',
        'virtual_coach': '',
        'music_preference': '',
    }

    def get(self, request):
        from .models import ClientBookingPreference
        from .serializers import ClientBookingPreferenceSerializer

        preference = ClientBookingPreference.all_objects.filter(client=request.user).first()
        if not preference:
            data = {
                'id': None,
                'client': str(request.user.id),
                'client_email': request.user.email,
                **self.DEFAULT_PREFERENCES
            }
            return Response(data, status=status.HTTP_200_OK)

        serializer = ClientBookingPreferenceSerializer(preference)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        return self._save_preferences(request, partial=True, is_create=True)

    def put(self, request):
        return self._save_preferences(request, partial=False, is_create=False)

    def patch(self, request):
        return self._save_preferences(request, partial=True, is_create=False)

    def delete(self, request):
        from .models import ClientBookingPreference
        preference = ClientBookingPreference.all_objects.filter(client=request.user).first()
        if preference:
            preference.delete()
        return Response({'detail': 'Booking preferences reset to defaults.'}, status=status.HTTP_204_NO_CONTENT)

    def _save_preferences(self, request, partial=True, is_create=False):
        from .models import ClientBookingPreference
        from .serializers import ClientBookingPreferenceSerializer

        preference = ClientBookingPreference.all_objects.filter(client=request.user).first()
        created = False
        if not preference:
            tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
            preference = ClientBookingPreference(
                client=request.user,
                tenant=tenant,
                join_mode='physical',
                virtual_coach='',
                music_preference=''
            )
            created = True

        serializer = ClientBookingPreferenceSerializer(preference, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        status_code = status.HTTP_201_CREATED if (created and is_create) else status.HTTP_200_OK
        return Response(serializer.data, status=status_code)


class TenantBookingSettingsView(APIView):
    permission_classes = [IsAuthenticated]

    def _get_tenant(self, request):
        target_tenant_id = None
        if hasattr(request, 'data') and isinstance(request.data, dict):
            target_tenant_id = request.data.get('tenant')
        if not target_tenant_id:
            target_tenant_id = request.query_params.get('tenant')
        if target_tenant_id and (request.user.is_staff or request.user.is_superuser or request.user.role == UserRole.PLATFORM_ADMIN):
            from apps.core.tenants.models import Tenant
            found_tenant = Tenant.objects.filter(id=target_tenant_id).first()
            if found_tenant:
                return found_tenant
        return (
            getattr(request, 'tenant', None)
            or getattr(request.user, 'tenant', None)
            or get_current_tenant()
        )

    def _check_admin_permission(self, request):
        user = request.user
        if user.is_staff or user.is_superuser:
            return True
        if user.role in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN]:
            return True
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if PermissionService.has_permission(user, 'scheduling', 'booking_settings', 'edit'):
                return True
        return False

    def get(self, request):
        tenant = self._get_tenant(request)
        settings_obj = TenantBookingSettings.get_or_create_for_tenant(tenant)
        serializer = TenantBookingSettingsSerializer(settings_obj)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request):
        return self._update_settings(request, partial=False)

    def patch(self, request):
        return self._update_settings(request, partial=True)

    def post(self, request):
        return self._update_settings(request, partial=True)

    def _update_settings(self, request, partial=True):
        if not self._check_admin_permission(request):
            return Response(
                {"detail": "You do not have permission to configure booking settings."},
                status=status.HTTP_403_FORBIDDEN
            )
        tenant = self._get_tenant(request)
        if not tenant:
            return Response(
                {"detail": "Tenant context is required to update booking settings."},
                status=status.HTTP_400_BAD_REQUEST
            )
        settings_obj = TenantBookingSettings.get_or_create_for_tenant(tenant)
        serializer = TenantBookingSettingsSerializer(settings_obj, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)


# ==============================================================================
# MINDBODY-STYLE EVENTS & WORKSHOPS VIEWSETS
# ==============================================================================

class EventViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    """
    Mindbody-style Events, Workshops, Seminars, and Series.
    Supports free events and paid events requiring client pass credits.
    """
    queryset = Event.all_objects.all()
    location_filter_field = 'location_id'
    permission_app = 'scheduling'
    permission_resource = 'events'
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    pagination_class = StandardResultsSetPagination
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['title', 'description', 'category']
    ordering_fields = ['start_at', 'created_at', 'title', 'capacity']
    ordering = ['start_at']

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from apps.core.tenants.context import set_current_tenant, get_current_tenant
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            header_tenant_id = (
                request.headers.get('X-Tenant-Id')
                or request.headers.get('X-Tenant-ID')
                or request.META.get('HTTP_X_TENANT_ID')
            )
            if header_tenant_id:
                try:
                    from apps.core.tenants.models import Tenant
                    tenant = Tenant.objects.filter(id=header_tenant_id).first()
                except Exception:
                    pass
        if not tenant and getattr(request.user, 'is_authenticated', False) and getattr(request.user, 'tenant', None):
            tenant = request.user.tenant
        if not tenant:
            tenant = get_current_tenant()
        if tenant:
            request.tenant = tenant
            set_current_tenant(tenant)

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        if self.action in [
            'create', 'update', 'partial_update', 'destroy', 'cancel_event',
            'event_session_eligible_substitutes', 'substitute_event_session',
        ]:
            return [IsOwnerOrManager()]
        elif self.action in ['roster', 'check_in']:
            return [IsGymStaffOrOwner()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.action in ['create', 'update', 'partial_update']:
            return EventCreateUpdateSerializer
        elif self.action == 'retrieve':
            return EventDetailSerializer
        elif self.action == 'roster':
            return EventRosterSerializer
        elif self.action == 'enroll':
            return EventEnrollRequestSerializer
        return EventListSerializer

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        if tenant:
            qs = Event.all_objects.filter(tenant=tenant)
        else:
            qs = Event.all_objects.all()

        user = getattr(self.request, 'user', None)
        prefetch_list = [
            'assistant_instructors',
            'assistant_instructors__profile',
            'sessions',
            'sessions__room',
            'sessions__instructor',
            'sessions__instructor__profile'
        ]
        if user and getattr(user, 'is_authenticated', False):
            from django.db.models import Prefetch
            prefetch_list.append(
                Prefetch(
                    'enrollments',
                    queryset=EventEnrollment.all_objects.filter(client=user),
                    to_attr='my_enrollments_list'
                )
            )
        else:
            prefetch_list.append('enrollments')

        qs = qs.select_related(
            'location', 'room', 'primary_instructor', 'primary_instructor__profile'
        ).prefetch_related(*prefetch_list)

        # Location filter
        params = self.request.query_params
        manager_loc_ids = PermissionService.get_manager_location_ids(user)
        if manager_loc_ids is not None:
            qs = qs.filter(location_id__in=manager_loc_ids)

        location = params.get('location') or params.get('location_id')
        if location:
            qs = qs.filter(location_id=location)

        # Category filter (workshop, clinic, seminar, etc.)
        category = params.get('category')
        if category:
            qs = qs.filter(category=category)

        # Event type (single or series)
        event_type = params.get('event_type')
        if event_type:
            qs = qs.filter(event_type=event_type)

        # Free / Paid filter
        is_free = params.get('is_free')
        if is_free is not None:
            if is_free.lower() in ['true', '1']:
                qs = qs.filter(is_free=True)
            elif is_free.lower() in ['false', '0']:
                qs = qs.filter(is_free=False)

        # Status filter (default: non-cancelled for regular clients unless requested)
        status_param = params.get('status')
        if status_param:
            qs = qs.filter(status=status_param)
        elif getattr(self.request.user, 'role', None) == UserRole.CLIENT:
            qs = qs.exclude(status='cancelled')

        qs = _apply_date_range_filter(qs, params, field_name='start_at')

        staff_ids = _extract_uuid_list(params)
        if staff_ids:
            qs = qs.filter(
                Q(primary_instructor_id__in=staff_ids) |
                Q(assistant_instructors__id__in=staff_ids) |
                Q(sessions__instructor_id__in=staff_ids)
            ).distinct()

        return qs

    def perform_create(self, serializer):
        manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
        location = serializer.validated_data.get('location')
        if manager_loc_ids and location and location.id not in manager_loc_ids:
            raise PermissionDenied("You do not have permission to create events for this location.")
        serializer.save()

    @action(detail=True, methods=['post'], url_path='enroll')
    def enroll(self, request, pk=None):
        """
        Enroll a client in the event/workshop.
        - Free event: enlists client without pass requirement.
        - Paid event: deducts credits_required from client's active Package.
        - Waitlist: placed on waitlist if full (credits not deducted until promoted).
        """
        event = self.get_object()
        serializer = EventEnrollRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        target_client = request.user
        target_client_id = data.get('client_id')
        is_complimentary = data.get('is_complimentary', False)

        # If staff is enrolling on behalf of a client
        if target_client_id:
            user_role = getattr(request.user, 'role', None)
            if user_role == UserRole.GYM_MANAGER:
                from apps.users.permission_service import PermissionService
                if not PermissionService.has_permission(request.user, 'scheduling', 'events', 'roster'):
                    return Response(
                        {"detail": "You do not have permission to add clients to the roster."},
                        status=status.HTTP_403_FORBIDDEN
                    )
            elif user_role not in [UserRole.GYM_OWNER, UserRole.TRAINER, UserRole.FRONT_DESK]:
                return Response(
                    {"detail": "Only gym staff can enroll another client."},
                    status=status.HTTP_403_FORBIDDEN
                )
            target_client = get_object_or_404(User, id=target_client_id)

        # Complimentary check: only staff can grant complimentary entry
        if is_complimentary:
            user_role = getattr(request.user, 'role', None)
            if user_role not in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.TRAINER, UserRole.FRONT_DESK]:
                is_complimentary = False

        tenant = getattr(request, 'tenant', None) or event.tenant

        try:
            enrollment, action_taken = enroll_client(
                tenant=tenant,
                event_id=event.id,
                client=target_client,
                is_complimentary=is_complimentary,
                notes=data.get('notes', '')
            )
        except EventPaymentRequiredError as e:
            return Response(
                {
                    "detail": str(e),
                    "error": "payment_required",
                    "credits_required": event.credits_required,
                    "is_free": event.is_free,
                },
                status=status.HTTP_402_PAYMENT_REQUIRED
            )
        except EventCapacityError as e:
            return Response(
                {
                    "error": "capacity_full",
                    "detail": str(e),
                    "enrolled_count": event.enrolled_count,
                    "capacity": event.capacity,
                },
                status=status.HTTP_409_CONFLICT
            )
        except (DjangoValidationError, ValidationError) as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

        response_data = EventEnrollmentSerializer(enrollment, context={'request': request}).data
        status_code = status.HTTP_201_CREATED if action_taken == 'registered' else status.HTTP_200_OK
        return Response(
            {
                "message": f"Successfully {action_taken} for {event.title}.",
                "action": action_taken,
                "enrollment": response_data
            },
            status=status_code
        )

    @action(detail=True, methods=['get'], url_path='roster')
    def roster(self, request, pk=None):
        """
        Retrieve attendee roster for staff / instructors / gym managers.
        """

        event = self.get_object()
        enrollments = EventEnrollment.all_objects.filter(event=event).select_related('client', 'client__profile').prefetch_related('attended_sessions')
        serializer = EventRosterSerializer(enrollments, many=True, context={'request': request})
        return Response({
            "event_id": str(event.id),
            "title": event.title,
            "capacity": event.capacity,
            "enrolled_count": event.enrolled_count,
            "waitlist_count": event.waitlist_count,
            "spots_remaining": event.spots_remaining,
            "roster": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='cancel_event')
    def cancel_event(self, request, pk=None):
        """
        Host / Admin cancellation of entire event with automatic client credit refunds.
        """
        event = self.get_object()
        reason = request.data.get('reason', '')
        cancelled_event = cancel_event(event_id=event.id, reason=reason)
        return Response({
            "message": f"Event '{cancelled_event.title}' has been cancelled. All attendee credits have been refunded.",
            "event": EventDetailSerializer(cancelled_event, context={'request': request}).data
        })

    @action(detail=True, methods=['post'], url_path='check_in')
    def check_in(self, request, pk=None):
        """
        Staff / Instructor check-in for an attendee.
        Accepts enrollment_id or client_id, and optional session_id.
        """
        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(request.user, 'scheduling', 'events', 'check_in'):
                return Response(
                    {"detail": "You do not have permission to check in clients."},
                    status=status.HTTP_403_FORBIDDEN
                )

        event = self.get_object()
        enrollment_id = request.data.get('enrollment_id')
        client_id = request.data.get('client_id')
        session_id = request.data.get('session_id')

        if not enrollment_id and not client_id:
            return Response(
                {"detail": "Please provide either 'enrollment_id' or 'client_id'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not enrollment_id and client_id:
            enr = EventEnrollment.all_objects.filter(event=event, client_id=client_id).first()
            if not enr:
                return Response(
                    {"detail": "No enrollment found for this client on this event."},
                    status=status.HTTP_404_NOT_FOUND
                )
            enrollment_id = enr.id

        try:
            updated_enrollment = check_in_attendee(
                enrollment_id=enrollment_id,
                event_session_id=session_id
            )
        except (DjangoValidationError, ValidationError) as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "message": f"Successfully checked in {updated_enrollment.client.email}.",
            "enrollment": EventEnrollmentSerializer(updated_enrollment, context={'request': request}).data
        })

    @action(detail=False, methods=['get'], url_path='upcoming')
    def upcoming(self, request):
        """
        Convenience endpoint returning upcoming published events.
        """
        now = timezone.now()
        qs = self.get_queryset().filter(status='published', start_at__gte=now).order_by('start_at')
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='my_enrollments')
    def my_enrollments(self, request):
        """
        Retrieve all event enrollments for the currently logged-in user.
        """
        enrollments = EventEnrollment.all_objects.filter(
            client=request.user
        ).select_related('event', 'event__location', 'credit_source', 'credit_source__package_type').order_by('-event__start_at')

        page = self.paginate_queryset(enrollments)
        if page is not None:
            serializer = EventEnrollmentSerializer(page, many=True, context={'request': request})
            return self.get_paginated_response(serializer.data)

        serializer = EventEnrollmentSerializer(enrollments, many=True, context={'request': request})
        return Response(serializer.data)

    @action(
        detail=True,
        methods=['get'],
        url_path=r'sessions/(?P<session_id>[^/.]+)/eligible-substitutes',
        permission_classes=[IsOwnerOrManager],
    )
    def event_session_eligible_substitutes(self, request, pk=None, session_id=None):
        event = self.get_object()
        event_session = get_object_or_404(EventSession.all_objects.select_related('event', 'event__location', 'instructor'), id=session_id, event=event)
        from .services import get_eligible_substitutes_for_event_session
        staff_list = get_eligible_substitutes_for_event_session(event_session, request=request)
        return Response({
            "event_id": str(event.id),
            "event_session_id": str(event_session.id),
            "title": event_session.title or event.title,
            "start_at": event_session.start_at,
            "end_at": event_session.end_at,
            "location_id": str(event.location_id) if event.location_id else None,
            "location_name": event.location.name if event.location else "",
            "current_instructor_id": str(event_session.instructor_id) if event_session.instructor_id else None,
            "eligible_count": sum(1 for s in staff_list if s["is_eligible"]),
            "unavailable_count": sum(1 for s in staff_list if s["is_unavailable"]),
            "staff": staff_list,
        })

    @action(
        detail=True,
        methods=['post', 'patch'],
        url_path=r'sessions/(?P<session_id>[^/.]+)/substitute',
        permission_classes=[IsOwnerOrManager],
    )
    @transaction.atomic
    def substitute_event_session(self, request, pk=None, session_id=None):
        event = self.get_object()
        event_session = get_object_or_404(
            EventSession.all_objects.select_for_update(of=('self',)).select_related('event', 'event__location', 'instructor'),
            id=session_id,
            event=event,
        )
        if event.status == 'cancelled' or event_session.status == 'cancelled':
            return Response({"detail": "Cannot substitute instructor for a cancelled event session."}, status=status.HTTP_400_BAD_REQUEST)

        staff_id = (
            request.data.get('instructor')
            or request.data.get('instructor_id')
            or request.data.get('staff')
            or request.data.get('staff_id')
            or request.data.get('trainer')
        )
        if not staff_id:
            return Response({"detail": "instructor (or staff) is required."}, status=status.HTTP_400_BAD_REQUEST)

        replacement = get_object_or_404(
            User,
            id=staff_id,
            tenant=event.tenant,
            role__in=[UserRole.TRAINER, UserRole.GYM_MANAGER, UserRole.GYM_OWNER],
            is_active=True,
        )

        from .services import check_staff_schedule_and_cooldown_conflict
        conflict = check_staff_schedule_and_cooldown_conflict(
            staff=replacement,
            start_at=event_session.start_at,
            end_at=event_session.end_at,
            tenant=event.tenant,
            location=event.location,
            exclude_event_session_id=event_session.id,
            check_blackout=True,
        )
        if conflict:
            return Response({"detail": conflict["detail"], "instructor": conflict["detail"]}, status=status.HTTP_400_BAD_REQUEST)

        old_instructor = event_session.instructor
        event_session.instructor = replacement
        event_session.save(update_fields=['instructor', 'updated_at'])

        if event.event_type == 'single' and event.sessions.count() == 1:
            event.primary_instructor = replacement
            event.save(update_fields=['primary_instructor', 'updated_at'])

        from .tasks import notify_event_session_substitute
        notify_event_session_substitute(event_session, old_instructor=old_instructor, new_instructor=replacement)

        return Response(
            {
                "detail": "Event session instructor replaced successfully.",
                "session": EventSessionSerializer(event_session, context={'request': request}).data,
            },
            status=status.HTTP_200_OK,
        )


class EventEnrollmentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Manage and inspect individual Event Enrollments.
    Allows clients to view and cancel their enrollments with automatic pass refunds.
    """
    queryset = EventEnrollment.all_objects.all()
    serializer_class = EventEnrollmentSerializer
    permission_app = 'scheduling'
    permission_resource = 'events'
    pagination_class = StandardResultsSetPagination
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        user = getattr(self.request, 'user', None)
        if getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from apps.core.tenants.context import set_current_tenant, get_current_tenant
        tenant = getattr(request, 'tenant', None)
        if not tenant:
            header_tenant_id = (
                request.headers.get('X-Tenant-Id')
                or request.headers.get('X-Tenant-ID')
                or request.META.get('HTTP_X_TENANT_ID')
            )
            if header_tenant_id:
                try:
                    from apps.core.tenants.models import Tenant
                    tenant = Tenant.objects.filter(id=header_tenant_id).first()
                except Exception:
                    pass
        if not tenant and getattr(request.user, 'is_authenticated', False) and getattr(request.user, 'tenant', None):
            tenant = request.user.tenant
        if not tenant:
            tenant = get_current_tenant()
        if tenant:
            request.tenant = tenant
            set_current_tenant(tenant)

    def get_queryset(self):
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        if tenant:
            qs = EventEnrollment.all_objects.filter(tenant=tenant)
        else:
            qs = EventEnrollment.all_objects.all()

        qs = qs.select_related(
            'event',
            'event__location',
            'event__room',
            'event__primary_instructor',
            'event__primary_instructor__profile',
            'client',
            'client__profile',
            'credit_source',
            'credit_source__package_type'
        )
        manager_loc_ids = PermissionService.get_manager_location_ids(user)
        if manager_loc_ids is not None:
            qs = qs.filter(event__location_id__in=manager_loc_ids)

        if getattr(user, 'role', None) in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.TRAINER, UserRole.FRONT_DESK]:
            # Staff can filter by event_id or client_id
            event_id = self.request.query_params.get('event') or self.request.query_params.get('event_id')
            if event_id:
                qs = qs.filter(event_id=event_id)
            client_id = self.request.query_params.get('client') or self.request.query_params.get('client_id')
            if client_id:
                qs = qs.filter(client_id=client_id)
            return qs
        # Clients only see their own enrollments
        return qs.filter(client=user)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """
        Cancel an enrollment.
        If cancelled before cancellation_cutoff_hours, automatically refunds pass credits.
        Promotes next waitlisted attendee if available.
        """
        enrollment = self.get_object()
        user = request.user
        is_staff = getattr(user, 'role', None) in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.TRAINER, UserRole.FRONT_DESK]

        if not is_staff and enrollment.client != user:
            return Response(
                {"detail": "You do not have permission to cancel this enrollment."},
                status=status.HTTP_403_FORBIDDEN
            )

        reason = request.data.get('reason', '')
        try:
            cancelled = cancel_enrollment(enrollment_id=enrollment.id, user=user, reason=reason)
        except (DjangoValidationError, ValidationError) as e:
            msg = e.messages[0] if hasattr(e, 'messages') else str(e)
            return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "message": "Enrollment successfully cancelled.",
            "enrollment": EventEnrollmentSerializer(cancelled, context={'request': request}).data
        })


class FreeCreditGrantViewSet(PausedLocationGuardMixin, viewsets.ModelViewSet):
    queryset = FreeCreditGrant.all_objects.all()
    serializer_class = FreeCreditGrantSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = StandardResultsSetPagination
    location_filter_field = 'location_id'

    def get_permissions(self):
        if self.action in ['create', 'grant', 'update', 'partial_update', 'destroy']:
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        qs = FreeCreditGrant.all_objects.select_related(
            'client', 'client__profile', 'location', 'granted_by', 'class_subtype'
        ).prefetch_related('subtype_balances__class_subtype')
        if tenant:
            qs = qs.filter(tenant=tenant)

        if getattr(user, 'role', None) == UserRole.CLIENT:
            qs = qs.filter(client=user)
        elif getattr(user, 'role', None) == UserRole.GYM_MANAGER:
            manager_loc_ids = PermissionService.get_manager_location_ids(user)
            if manager_loc_ids is not None:
                qs = qs.filter(Q(location_id__in=manager_loc_ids) | Q(location__isnull=True))

        params = self.request.query_params
        client_id = params.get('client') or params.get('client_id')
        if client_id and getattr(user, 'role', None) != UserRole.CLIENT:
            qs = qs.filter(client_id=client_id)
        location_id = params.get('location') or params.get('location_id') or params.get('locationId')
        if location_id:
            qs = qs.filter(Q(location_id=location_id) | Q(location__isnull=True))
        active_only = str(params.get('active_only', '')).strip().lower()
        if active_only in ('true', '1', 'yes'):
            qs = qs.filter(is_active=True, credits_remaining__gt=0, expires_at__gt=timezone.now())
        category = params.get('category')
        if category:
            cat_key = str(category).strip().lower()
            matching_ids = [g.id for g in qs if g.supports_category(cat_key)]
            qs = qs.filter(id__in=matching_ids)
        class_subtype = params.get('class_subtype') or params.get('subtype')
        if class_subtype:
            matching_ids = [
                g.id for g in qs
                if g.supports_session_subtype(class_subtype, required_credits=1)
            ]
            qs = qs.filter(id__in=matching_ids)
        return qs

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = FreeCreditGrantCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        client = validated['client']
        default_location = validated.get('location')
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None) or getattr(client, 'tenant', None)
        manager_loc_ids = PermissionService.get_manager_location_ids(request.user)

        created_grant_ids = []
        for item in validated['grants']:
            loc = item.get('location') or default_location
            if manager_loc_ids is not None and loc and loc.id not in manager_loc_ids:
                return Response(
                    {"detail": "You do not have permission to grant free credits for this location."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            grant = FreeCreditGrant.all_objects.create(
                tenant=tenant,
                client=client,
                location=loc,
                granted_by=request.user,
                class_subtype=item.get('class_subtype'),
                categories=item['categories'],
                credits_granted=item['credits'],
                credits_remaining=item['credits'],
                validity_days=item['validity_days'],
                expires_at=item['expires_at'],
                limitations=item.get('limitations', ''),
                is_active=True,
            )
            subtype_credits = item.get('subtype_credits') or []
            if subtype_credits:
                FreeCreditGrantSubtypeBalance.objects.bulk_create([
                    FreeCreditGrantSubtypeBalance(
                        grant=grant,
                        class_subtype=sc['class_subtype'],
                        credits_granted=sc['credits'],
                        credits_remaining=sc['credits'],
                    )
                    for sc in subtype_credits
                ])
            created_grant_ids.append(grant.id)

        grants_by_id = {
            g.id: g
            for g in FreeCreditGrant.all_objects.filter(id__in=created_grant_ids)
            .select_related('client', 'client__profile', 'location', 'granted_by', 'class_subtype')
            .prefetch_related('subtype_balances__class_subtype')
        }
        created_grants = [grants_by_id[gid] for gid in created_grant_ids if gid in grants_by_id]

        from .tasks import notify_free_credits_granted
        notify_free_credits_granted(created_grants, client=client, tenant=tenant, granted_by=request.user)

        serialized = FreeCreditGrantSerializer(created_grants, many=True, context={'request': request}).data
        return Response(
            {
                "detail": f"Granted {len(created_grants)} free credit grant(s) to {client.email}.",
                "grants": serialized,
            },
            status=status.HTTP_201_CREATED,
        )

    @action(detail=False, methods=['post'], url_path='grant', permission_classes=[IsOwnerOrManager])
    def grant(self, request):
        return self.create(request)

    @action(detail=False, methods=['get'], url_path='my', permission_classes=[IsAuthenticated])
    def my_grants(self, request):
        now = timezone.now()
        qs = FreeCreditGrant.all_objects.filter(
            client=request.user,
            is_active=True,
            credits_remaining__gt=0,
            expires_at__gt=now,
        ).select_related('location', 'granted_by', 'class_subtype').prefetch_related(
            'subtype_balances__class_subtype'
        ).order_by('expires_at')
        location_id = request.query_params.get('location') or request.query_params.get('location_id')
        if location_id:
            qs = qs.filter(Q(location_id=location_id) | Q(location__isnull=True))

        class_subtype = request.query_params.get('class_subtype') or request.query_params.get('subtype')
        grants = list(qs)
        if class_subtype:
            grants = [
                g for g in grants
                if g.supports_session_subtype(class_subtype, required_credits=1)
            ]

        balances = {'sessions': 0, 'appointments': 0, 'events': 0}
        session_all_subtypes_credits = 0
        subtype_totals = {}

        for g in grants:
            for c in (g.categories or []):
                if c not in balances:
                    continue
                if c == 'sessions':
                    sub_bals = list(g.subtype_balances.all())
                    if sub_bals:
                        for sb in sub_bals:
                            if class_subtype and str(sb.class_subtype_id) != str(class_subtype):
                                continue
                            if sb.credits_remaining <= 0:
                                continue
                            balances['sessions'] += sb.credits_remaining
                            key = str(sb.class_subtype_id)
                            if key not in subtype_totals:
                                subtype_totals[key] = {
                                    'class_subtype': key,
                                    'class_subtype_name': sb.class_subtype.name if sb.class_subtype else None,
                                    'credits_remaining': 0,
                                }
                            subtype_totals[key]['credits_remaining'] += sb.credits_remaining
                    elif g.class_subtype_id is not None:
                        if not class_subtype or str(g.class_subtype_id) == str(class_subtype):
                            balances['sessions'] += g.credits_remaining
                            key = str(g.class_subtype_id)
                            if key not in subtype_totals:
                                subtype_totals[key] = {
                                    'class_subtype': key,
                                    'class_subtype_name': g.class_subtype.name if g.class_subtype else None,
                                    'credits_remaining': 0,
                                }
                            subtype_totals[key]['credits_remaining'] += g.credits_remaining
                    else:
                        balances['sessions'] += g.credits_remaining
                        session_all_subtypes_credits += g.credits_remaining
                else:
                    balances[c] += g.credits_remaining

        session_subtype_balances = sorted(
            subtype_totals.values(),
            key=lambda x: (x.get('class_subtype_name') or '').lower(),
        )

        return Response({
            "balances": balances,
            "session_all_subtypes_credits": session_all_subtypes_credits,
            "session_subtype_balances": session_subtype_balances,
            "grants": FreeCreditGrantSerializer(grants, many=True, context={'request': request}).data,
        })

    def destroy(self, request, *args, **kwargs):
        grant = self.get_object()
        grant.is_active = False
        grant.save(update_fields=['is_active', 'updated_at'])
        return Response({"detail": "Free credit grant deactivated."}, status=status.HTTP_200_OK)


class ZoomClassViewSet(viewsets.ModelViewSet):
    """
    CRUD for session meeting / Zoom links.
    Supports both full Zoom records (zoom_meeting_id, passcode, link) and link-only records.
    """
    queryset = ZoomClass.all_objects.all()
    serializer_class = ZoomClassSerializer
    permission_app = 'scheduling'
    permission_resource = 'sessions'
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsGymStaffOrOwner()]
        return [IsAuthenticated()]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        qs = ZoomClass.all_objects.select_related('session')
        if tenant:
            qs = qs.filter(tenant=tenant)
        session_id = self.request.query_params.get('session') or self.request.query_params.get('session_id')
        if session_id:
            qs = qs.filter(session_id=session_id)
        return qs



