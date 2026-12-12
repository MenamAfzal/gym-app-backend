from rest_framework import serializers, viewsets
from rest_framework.permissions import IsAuthenticated

from apps.scheduling.models import ClassSubtype
from apps.scheduling.permissions import IsOwnerOrManager
from apps.users.models import UserRole


class ClassSubtypeSerializer(serializers.ModelSerializer):
    package_count = serializers.SerializerMethodField()
    class_count = serializers.SerializerMethodField()

    class Meta:
        model = ClassSubtype
        fields = [
            'id', 'name', 'slug', 'description', 'is_active',
            'package_count', 'class_count', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'slug', 'package_count', 'class_count', 'created_at', 'updated_at']

    def get_package_count(self, obj):
        from django.db.models import Q
        from apps.scheduling.models import PackageType
        return PackageType.all_objects.filter(
            tenant=obj.tenant,
            is_active=True,
        ).filter(
            Q(class_subtype=obj) | Q(subtype_credits__class_subtype=obj)
        ).distinct().count()

    def get_class_count(self, obj):
        return obj.class_templates.count()

    def validate_name(self, value):
        cleaned = (value or '').strip()
        if not cleaned:
            raise serializers.ValidationError("Subtype name cannot be blank.")
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None) or getattr(getattr(request, 'user', None), 'tenant', None)
        if tenant:
            qs = ClassSubtype.all_objects.filter(tenant=tenant, name__iexact=cleaned)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(f"A class subtype named '{cleaned}' already exists.")
        return cleaned


class ClassSubtypeViewSet(viewsets.ModelViewSet):
    """
    Gym Owner / Manager CRUD for Class Subtypes (e.g., Solo, Semi, Semi Private, Group).
    Clients & staff can list/retrieve active subtypes.
    """
    serializer_class = ClassSubtypeSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            return [IsAuthenticated(), IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        qs = ClassSubtype.all_objects.filter(tenant=tenant) if tenant else ClassSubtype.objects.all()

        if getattr(self.request.user, 'role', None) == UserRole.CLIENT:
            qs = qs.filter(is_active=True)
        else:
            is_active = self.request.query_params.get('is_active')
            if is_active is not None and str(is_active).strip() != '':
                val = str(is_active).strip().lower() in ('true', '1', 'yes')
                qs = qs.filter(is_active=val)

        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(name__icontains=search.strip())

        return qs.order_by('name')

    def perform_create(self, serializer):
        tenant = getattr(self.request, 'tenant', None) or getattr(self.request.user, 'tenant', None)
        serializer.save(tenant=tenant)
