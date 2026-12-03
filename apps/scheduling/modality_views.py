import uuid

from django.db.models import Q
from django.utils.text import slugify
from rest_framework import parsers, permissions, serializers, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.payments.checkout_service import resolve_tenant_by_identifier
from apps.scheduling.models import Modality
from apps.scheduling.permissions import IsAuthenticated, IsOwnerOrManager
from apps.users.models import UserRole

ALLOWED_PUBLIC_ORDERINGS = {'display_order', '-display_order', 'name', '-name'}
ALLOWED_ADMIN_ORDERINGS = {'display_order', '-display_order', 'name', '-name', 'created_at', '-created_at'}
PUBLIC_AVAILABILITY_STATUSES = {
    Modality.AvailabilityStatus.AVAILABLE,
    Modality.AvailabilityStatus.COMING_SOON,
}
ALL_AVAILABILITY_STATUSES = set(Modality.AvailabilityStatus.values)


def _resolve_media_url(obj, request=None):
    url = None
    if obj.image:
        try:
            url = obj.image.url
        except Exception:
            url = None
    if not url:
        url = obj.image_url or None
    if url and request and not str(url).startswith(('http://', 'https://')):
        return request.build_absolute_uri(url)
    return url


def _resolve_request_tenant(request):
    tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
    if not tenant:
        raise PermissionDenied('Tenant context is required.')
    return tenant


def _is_admin_user(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or user.is_superuser:
        return True
    return getattr(user, 'role', None) in (
        UserRole.GYM_OWNER,
        UserRole.GYM_MANAGER,
        UserRole.PLATFORM_ADMIN,
    )


class ModalityPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100

    def paginate_queryset(self, queryset, request, view=None):
        if request.query_params.get('pagination', '').lower() in ('false', '0', 'no'):
            return None
        return super().paginate_queryset(queryset, request, view)


class ModalitySerializer(serializers.ModelSerializer):
    slug = serializers.SlugField(max_length=160, required=False, allow_blank=True)
    resolved_image = serializers.SerializerMethodField()

    class Meta:
        model = Modality
        fields = [
            'id',
            'name',
            'slug',
            'description',
            'image',
            'image_url',
            'resolved_image',
            'availability_status',
            'display_order',
            'is_active',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'resolved_image', 'created_at', 'updated_at']

    def get_resolved_image(self, obj):
        return _resolve_media_url(obj, request=self.context.get('request'))

    def validate(self, attrs):
        tenant = self.context.get('tenant')
        name = attrs.get('name', getattr(self.instance, 'name', ''))
        raw_slug = attrs.get('slug')

        if raw_slug is None and self.instance is not None:
            computed_slug = self.instance.slug
        else:
            computed_slug = slugify(raw_slug or name)[:160]

        if not computed_slug:
            raise serializers.ValidationError({'slug': 'A valid slug could not be generated from the modality name.'})

        attrs['slug'] = computed_slug

        if tenant:
            qs = Modality.all_objects.filter(tenant=tenant, slug=computed_slug)
            if self.instance is not None:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError({'slug': 'A modality with this slug already exists for this gym.'})

        return attrs


class PublicModalitySerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()

    class Meta:
        model = Modality
        fields = [
            'id',
            'name',
            'slug',
            'description',
            'image',
            'availability_status',
            'display_order',
        ]
        read_only_fields = fields

    def get_image(self, obj):
        return _resolve_media_url(obj, request=self.context.get('request'))


class ModalityViewSet(viewsets.ModelViewSet):
    serializer_class = ModalitySerializer
    pagination_class = ModalityPagination
    parser_classes = [parsers.JSONParser, parsers.MultiPartParser, parsers.FormParser]

    def get_permissions(self):
        if self.action in ('create', 'update', 'partial_update', 'destroy'):
            return [IsOwnerOrManager()]
        return [IsAuthenticated()]

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        ctx['tenant'] = _resolve_request_tenant(self.request)
        return ctx

    def get_queryset(self):
        tenant = _resolve_request_tenant(self.request)
        qs = Modality.all_objects.filter(tenant=tenant)

        if not _is_admin_user(self.request.user):
            qs = qs.filter(is_active=True).exclude(availability_status=Modality.AvailabilityStatus.UNAVAILABLE)
        else:
            is_active = self.request.query_params.get('is_active')
            if is_active is not None:
                if is_active.lower() in ('true', '1', 'yes'):
                    qs = qs.filter(is_active=True)
                elif is_active.lower() in ('false', '0', 'no'):
                    qs = qs.filter(is_active=False)

        availability_status = self.request.query_params.get('availability_status')
        if availability_status:
            if availability_status not in ALL_AVAILABILITY_STATUSES:
                raise ValidationError({'availability_status': 'Invalid availability_status value.'})
            qs = qs.filter(availability_status=availability_status)

        search = (self.request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(description__icontains=search) | Q(slug__icontains=search))

        ordering = self.request.query_params.get('ordering')
        if ordering in ALLOWED_ADMIN_ORDERINGS:
            qs = qs.order_by(ordering, 'name')
        else:
            qs = qs.order_by('display_order', 'name')

        return qs

    def perform_create(self, serializer):
        tenant = _resolve_request_tenant(self.request)
        serializer.save(tenant=tenant)


class PublicModalityListView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, tenant_identifier):
        tenant = resolve_tenant_by_identifier(tenant_identifier)
        qs = Modality.all_objects.filter(
            tenant=tenant,
            is_active=True,
        ).exclude(availability_status=Modality.AvailabilityStatus.UNAVAILABLE)

        availability_status = request.query_params.get('availability_status')
        if availability_status:
            if availability_status not in ALL_AVAILABILITY_STATUSES:
                raise ValidationError({'availability_status': 'Invalid availability_status value.'})
            if availability_status not in PUBLIC_AVAILABILITY_STATUSES:
                qs = qs.none()
            else:
                qs = qs.filter(availability_status=availability_status)

        search = (request.query_params.get('search') or '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(description__icontains=search))

        ordering = request.query_params.get('ordering')
        if ordering in ALLOWED_PUBLIC_ORDERINGS:
            qs = qs.order_by(ordering, 'name')
        else:
            qs = qs.order_by('display_order', 'name')

        paginator = ModalityPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        if page is not None:
            data = PublicModalitySerializer(page, many=True, context={'request': request}).data
            response = paginator.get_paginated_response(data)
            response.data['modalities'] = data
            return response

        data = PublicModalitySerializer(qs, many=True, context={'request': request}).data
        return Response({'count': len(data), 'modalities': data, 'results': data}, status=status.HTTP_200_OK)


class PublicModalityDetailView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request, tenant_identifier, modality_identifier):
        tenant = resolve_tenant_by_identifier(tenant_identifier)
        clean_identifier = str(modality_identifier or '').strip()
        if not clean_identifier:
            raise NotFound('Modality not found.')

        base_qs = Modality.all_objects.filter(
            tenant=tenant,
            is_active=True,
        ).exclude(availability_status=Modality.AvailabilityStatus.UNAVAILABLE)

        modality = None
        try:
            parsed_uuid = uuid.UUID(clean_identifier)
            modality = base_qs.filter(id=parsed_uuid).first()
        except (ValueError, AttributeError):
            modality = base_qs.filter(slug__iexact=clean_identifier).first()

        if not modality:
            raise NotFound('Modality not found.')

        data = PublicModalitySerializer(modality, context={'request': request}).data
        return Response(data, status=status.HTTP_200_OK)
