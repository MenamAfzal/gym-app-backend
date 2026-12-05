from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from django.utils import timezone

from apps.scheduling.models import Location, StaffAttendanceLog
from apps.scheduling.permissions import IsGymStaffOrOwner
from apps.users.models import User, UserRole


class StaffAttendanceLogSerializer(serializers.ModelSerializer):
    staff_email = serializers.EmailField(source='staff.email', read_only=True)
    staff_name = serializers.SerializerMethodField()
    location_name = serializers.CharField(source='location.name', read_only=True, default='')
    hours_worked = serializers.DecimalField(max_digits=8, decimal_places=2, read_only=True)

    class Meta:
        model = StaffAttendanceLog
        fields = [
            'id', 'staff', 'staff_email', 'staff_name',
            'location', 'location_name',
            'checked_in_at', 'checked_out_at',
            'hourly_rate_snapshot', 'hours_worked', 'notes',
            'created_at',
        ]
        read_only_fields = ['id', 'staff_email', 'staff_name', 'location_name', 'hours_worked', 'created_at']

    def get_staff_name(self, obj):
        prof = getattr(obj.staff, 'profile', None)
        if prof and (prof.first_name or prof.last_name):
            return f"{prof.first_name} {prof.last_name}".strip()
        return obj.staff.get_full_name() or obj.staff.email


class StaffAttendanceViewSet(viewsets.ModelViewSet):
    serializer_class = StaffAttendanceLogSerializer
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        qs = StaffAttendanceLog.all_objects.filter(tenant=tenant).select_related('staff', 'staff__profile', 'location')
        staff_id = self.request.query_params.get('staff_id')
        if staff_id:
            qs = qs.filter(staff_id=staff_id)
        location_id = self.request.query_params.get('location_id')
        if location_id:
            qs = qs.filter(location_id=location_id)
        return qs

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        staff = serializer.validated_data.get('staff') or self.request.user
        rate = serializer.validated_data.get('hourly_rate_snapshot')
        if rate is None:
            prof = getattr(staff, 'profile', None)
            rate = getattr(prof, 'hourly_rate', None) if prof else None
        serializer.save(tenant=tenant, staff=staff, hourly_rate_snapshot=rate)

    @action(detail=False, methods=['post'], url_path='check-in')
    def check_in(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        staff_id = request.data.get('staff_id')
        if staff_id and request.user.role in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.PLATFORM_ADMIN]:
            staff = User.objects.filter(id=staff_id, tenant=tenant).exclude(role=UserRole.CLIENT).first()
            if not staff:
                return Response({'detail': 'Staff member not found.'}, status=status.HTTP_404_NOT_FOUND)
        else:
            staff = request.user

        open_shift = StaffAttendanceLog.all_objects.filter(
            tenant=tenant, staff=staff, checked_out_at__isnull=True
        ).first()
        if open_shift:
            return Response(
                {'detail': 'Staff member already has an active open shift.', 'shift_id': str(open_shift.id)},
                status=status.HTTP_400_BAD_REQUEST,
            )

        location = None
        loc_id = request.data.get('location_id')
        if loc_id:
            location = Location.all_objects.filter(id=loc_id, tenant=tenant).first()

        prof = getattr(staff, 'profile', None)
        hourly_rate = request.data.get('hourly_rate')
        if hourly_rate is None and prof:
            hourly_rate = prof.hourly_rate

        log = StaffAttendanceLog.all_objects.create(
            tenant=tenant,
            staff=staff,
            location=location,
            checked_in_at=timezone.now(),
            hourly_rate_snapshot=hourly_rate,
            notes=str(request.data.get('notes', '') or ''),
        )
        return Response(StaffAttendanceLogSerializer(log).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='check-out')
    def check_out(self, request):
        tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        staff_id = request.data.get('staff_id')
        if staff_id and request.user.role in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.PLATFORM_ADMIN]:
            staff = User.objects.filter(id=staff_id, tenant=tenant).exclude(role=UserRole.CLIENT).first()
            if not staff:
                return Response({'detail': 'Staff member not found.'}, status=status.HTTP_404_NOT_FOUND)
        else:
            staff = request.user

        open_shift = StaffAttendanceLog.all_objects.filter(
            tenant=tenant, staff=staff, checked_out_at__isnull=True
        ).order_by('-checked_in_at').first()
        if not open_shift:
            return Response({'detail': 'No active check-in shift found for this staff member.'}, status=status.HTTP_400_BAD_REQUEST)

        open_shift.checked_out_at = timezone.now()
        if request.data.get('notes'):
            open_shift.notes = str(request.data.get('notes'))
        open_shift.save(update_fields=['checked_out_at', 'notes'])
        return Response(StaffAttendanceLogSerializer(open_shift).data, status=status.HTTP_200_OK)
