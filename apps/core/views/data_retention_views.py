import os
from datetime import timedelta

from django.http import FileResponse
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.data_retention_service import (
    PROTECTED_DATA_SUMMARY,
    RETENTION_CATEGORIES,
    generate_gym_backup,
    preview_tenant_retention_deletion,
)
from apps.core.tasks import generate_single_gym_backup
from apps.core.tenants.models import (
    DataRetentionDeletionLog,
    GymDataBackup,
    Tenant,
    TenantDataRetentionPolicy,
)
from apps.users.models import UserRole


class IsGymOwnerOrPlatformAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser:
            return True
        return getattr(user, 'role', None) in (UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN)


def _resolve_tenant(request):
    user = request.user
    tenant_id = request.query_params.get('tenant_id')
    if tenant_id and (user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN):
        tenant = Tenant.objects.filter(id=tenant_id).first()
        if not tenant:
            raise ValidationError({'tenant_id': 'Tenant not found.'})
        return tenant
    tenant = getattr(request, 'tenant', None) or getattr(user, 'tenant', None)
    if not tenant:
        raise PermissionDenied('Tenant context is required.')
    return tenant


class GymDataBackupSerializer(serializers.ModelSerializer):
    download_url = serializers.SerializerMethodField()

    class Meta:
        model = GymDataBackup
        fields = [
            'id',
            'trigger_type',
            'status',
            'file_size_bytes',
            'record_counts',
            'triggered_by',
            'completed_at',
            'error_message',
            'created_at',
            'download_url',
        ]
        read_only_fields = fields

    def get_download_url(self, obj):
        if obj.status != GymDataBackup.Status.COMPLETED or not obj.file:
            return None
        return f'/api/v1/platform/backups/{obj.id}/download/'


class TenantDataRetentionPolicySerializer(serializers.ModelSerializer):
    available_categories = serializers.SerializerMethodField()
    protected_data = serializers.SerializerMethodField()

    class Meta:
        model = TenantDataRetentionPolicy
        fields = [
            'id',
            'is_enabled',
            'default_retention_days',
            'category_retention_days',
            'keep_weekly_backups_count',
            'pre_deletion_backup_enabled',
            'next_deletion_at',
            'last_deletion_at',
            'reminders_sent',
            'updated_at',
            'available_categories',
            'protected_data',
        ]
        read_only_fields = ['id', 'last_deletion_at', 'reminders_sent', 'updated_at', 'available_categories', 'protected_data']

    def get_available_categories(self, obj):
        return RETENTION_CATEGORIES

    def get_protected_data(self, obj):
        return PROTECTED_DATA_SUMMARY

    def validate_default_retention_days(self, value):
        if value < 1 or value > 3650:
            raise serializers.ValidationError('default_retention_days must be between 1 and 3650.')
        return value

    def validate_keep_weekly_backups_count(self, value):
        if value < 1 or value > 52:
            raise serializers.ValidationError('keep_weekly_backups_count must be between 1 and 52.')
        return value

    def validate_category_retention_days(self, value):
        if not isinstance(value, dict):
            raise serializers.ValidationError('category_retention_days must be an object mapping category to days.')
        invalid_keys = [k for k in value.keys() if k not in RETENTION_CATEGORIES]
        if invalid_keys:
            raise serializers.ValidationError(f'Unknown categories: {", ".join(sorted(invalid_keys))}.')
        cleaned = {}
        for k, v in value.items():
            if not isinstance(v, int) or isinstance(v, bool) or v < 1 or v > 3650:
                raise serializers.ValidationError(f'Retention days for "{k}" must be an integer between 1 and 3650.')
            cleaned[k] = v
        return cleaned

    def update(self, instance, validated_data):
        days_changed = (
            'default_retention_days' in validated_data
            and validated_data['default_retention_days'] != instance.default_retention_days
        )
        explicit_next = 'next_deletion_at' in validated_data
        instance = super().update(instance, validated_data)

        if explicit_next:
            instance.reminders_sent = {}
            instance.save(update_fields=['reminders_sent', 'updated_at'])
        elif days_changed:
            base_time = instance.last_deletion_at or timezone.now()
            instance.next_deletion_at = base_time + timedelta(days=instance.default_retention_days)
            instance.reminders_sent = {}
            instance.save(update_fields=['next_deletion_at', 'reminders_sent', 'updated_at'])

        return instance


class DataRetentionDeletionLogSerializer(serializers.ModelSerializer):
    class Meta:
        model = DataRetentionDeletionLog
        fields = [
            'id',
            'status',
            'safety_backup',
            'deleted_counts',
            'total_deleted',
            'executed_at',
            'error_message',
            'created_at',
        ]
        read_only_fields = fields


class GymDataBackupViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsGymOwnerOrPlatformAdmin]
    serializer_class = GymDataBackupSerializer

    def get_queryset(self):
        tenant = _resolve_tenant(self.request)
        return GymDataBackup.objects.filter(tenant=tenant).order_by('-created_at')

    @action(detail=False, methods=['post'], url_path='trigger')
    def trigger(self, request):
        tenant = _resolve_tenant(request)
        run_sync = bool(request.data.get('sync', False))
        if run_sync:
            backup = generate_gym_backup(
                tenant,
                trigger_type=GymDataBackup.TriggerType.MANUAL,
                triggered_by=request.user,
            )
            return Response(self.get_serializer(backup).data, status=status.HTTP_201_CREATED)

        task = generate_single_gym_backup.delay(
            str(tenant.id),
            GymDataBackup.TriggerType.MANUAL,
            str(request.user.id),
        )
        return Response(
            {
                'status': 'queued',
                'task_id': str(task.id),
                'message': 'Backup generation has been queued. You will be notified once it is ready to download.',
            },
            status=status.HTTP_202_ACCEPTED,
        )

    @action(detail=True, methods=['get'], url_path='download')
    def download(self, request, pk=None):
        backup = self.get_object()
        if backup.status != GymDataBackup.Status.COMPLETED or not backup.file:
            return Response(
                {'detail': 'Backup file is not ready for download.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        filename = os.path.basename(backup.file.name)
        return FileResponse(
            backup.file.open('rb'),
            as_attachment=True,
            filename=filename,
            content_type='application/zip',
        )


class DataRetentionPolicyView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        tenant = _resolve_tenant(request)
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)
        return Response(TenantDataRetentionPolicySerializer(policy).data)

    def patch(self, request):
        tenant = _resolve_tenant(request)
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(tenant)
        serializer = TenantDataRetentionPolicySerializer(policy, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def put(self, request):
        return self.patch(request)


class DataRetentionPreviewView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        tenant = _resolve_tenant(request)
        return Response(preview_tenant_retention_deletion(tenant))


class DataRetentionLogsView(APIView):
    permission_classes = [IsGymOwnerOrPlatformAdmin]

    def get(self, request):
        tenant = _resolve_tenant(request)
        logs = DataRetentionDeletionLog.objects.filter(tenant=tenant).order_by('-executed_at')[:50]
        return Response(DataRetentionDeletionLogSerializer(logs, many=True).data)
