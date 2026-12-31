"""
User Views
"""
from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from django.core.exceptions import ValidationError
from apps.scheduling.permissions import IsOwnerOrManager, IsGymStaffOrOwner
from apps.core.permissions import IsGymOwnerOnly
from apps.core.permissions_catalog import get_permission_catalog
from apps.users.permission_service import PermissionService

from django.db import models, transaction
from django.contrib.auth.hashers import make_password
from django.utils import timezone

from apps.users.serializers import (
    AddMemberSerializer,
    ChangePasswordSerializer,
    CustomTokenObtainPairSerializer,
    CustomTokenRefreshSerializer,
    RegistrationInitSerializer,
    UserSerializer, 
    CreateUserSerializer, 
    UserProfileSerializer,
    VerifyOTPSerializer,
    ClientDetailedSchedulingSerializer,
    StaffDetailedSchedulingSerializer,
    ClientDetailedNutritionSerializer,
    ClientDetailedReflectionSerializer,
    ManagerPermissionPolicySerializer,
    StaffRegistrationRequestCreateSerializer,
    StaffRegistrationRequestDetailSerializer,
    StaffRegistrationRequestRejectSerializer,
    StaffRegistrationRequestApproveSerializer
)
from apps.users.services import AuthService, UserService
from apps.users.models import OTPPurpose, UserRole, UserProfile, StaffRegistrationRequest, StaffRequestStatus
from apps.core.permissions import TenantFeaturePermission
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework.views import APIView 
from rest_framework import parsers
from .models import User


def is_admin_or_manager(user):
    """Check if the user is Gym Owner, Gym Manager, Platform Admin, or staff/superuser."""
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or user.is_superuser:
        return True
    return getattr(user, 'role', None) in [
        UserRole.GYM_OWNER,
        UserRole.GYM_MANAGER,
        UserRole.PLATFORM_ADMIN,
    ]


def _parse_iso_date(raw_val):
    if not raw_val:
        return None
    from django.utils.dateparse import parse_date, parse_datetime
    dt = parse_datetime(str(raw_val))
    if dt:
        return dt.date()
    return parse_date(str(raw_val))


def _apply_client_filters(queryset, query_params, tenant=None):
    """
    Applies FitVorx Clients tab search filters:
    - search (name, email, nickname, phone)
    - membership_type / package_type / package_type_id
    - membership_status / status (live/active, frozen, cancelled/canceled, past_due, expired, none)
    - joined_from / joined_to (or joined_date_from / joined_date_to)
    - expiry_from / expiry_to (or expiry_date_from / expiry_date_to)
    - tag / tags (matches User.tags JSON list)
    - last_seen_from / last_seen_to (latest facility check-in, class check-in, or login)
    - lead_source
    - parq_completed
    """
    import uuid as _uuid
    from datetime import datetime, time
    from django.db.models import Q, Max, F
    from django.db.models.functions import Greatest, Coalesce
    from apps.scheduling.models import Package

    now = timezone.now()

    search_query = query_params.get('search')
    if search_query:
        queryset = queryset.filter(
            Q(email__icontains=search_query) |
            Q(first_name__icontains=search_query) |
            Q(last_name__icontains=search_query) |
            Q(profile__first_name__icontains=search_query) |
            Q(profile__last_name__icontains=search_query) |
            Q(profile__nickname__icontains=search_query) |
            Q(profile__phone_number__icontains=search_query)
        )

    lead_source = query_params.get('lead_source')
    if lead_source:
        queryset = queryset.filter(lead_source__iexact=lead_source.strip())

    parq_param = query_params.get('parq_completed')
    if parq_param is not None and str(parq_param).strip() != '':
        val = str(parq_param).strip().lower() in ('true', '1', 'yes')
        queryset = queryset.filter(profile__parq_completed=val)

    # Joined date range
    joined_from = _parse_iso_date(query_params.get('joined_from') or query_params.get('joined_date_from'))
    joined_to = _parse_iso_date(query_params.get('joined_to') or query_params.get('joined_date_to'))
    if joined_from:
        queryset = queryset.filter(date_joined__date__gte=joined_from)
    if joined_to:
        queryset = queryset.filter(date_joined__date__lte=joined_to)

    # Package-based filters (membership_type, membership_status, expiry_from/to)
    pkg_qs = Package.all_objects.filter(tenant=tenant) if tenant else Package.all_objects.all()

    membership_type = (
        query_params.get('membership_type')
        or query_params.get('package_type')
        or query_params.get('package_type_id')
    )
    if membership_type:
        mt_str = str(membership_type).strip()
        try:
            _uuid.UUID(mt_str)
            matching_client_ids = pkg_qs.filter(package_type_id=mt_str).values_list('client_id', flat=True)
        except ValueError:
            matching_client_ids = pkg_qs.filter(
                Q(package_type__name__icontains=mt_str) | Q(package_type__service_type__iexact=mt_str)
            ).values_list('client_id', flat=True)
        queryset = queryset.filter(id__in=matching_client_ids)

    membership_status = (
        query_params.get('membership_status')
        or query_params.get('status')
    )
    if membership_status:
        ms = str(membership_status).strip().lower()
        if ms in ('live', 'active'):
            ids = pkg_qs.filter(status='active', expires_at__gte=now).values_list('client_id', flat=True)
            queryset = queryset.filter(id__in=ids)
        elif ms == 'frozen':
            ids = pkg_qs.filter(status='frozen').values_list('client_id', flat=True)
            queryset = queryset.filter(id__in=ids)
        elif ms in ('cancelled', 'canceled'):
            ids = pkg_qs.filter(status='canceled').values_list('client_id', flat=True)
            queryset = queryset.filter(id__in=ids)
        elif ms == 'past_due':
            ids = pkg_qs.filter(status='past_due').values_list('client_id', flat=True)
            queryset = queryset.filter(id__in=ids)
        elif ms == 'expired':
            active_ids = pkg_qs.filter(status='active', expires_at__gte=now).values_list('client_id', flat=True)
            expired_ids = pkg_qs.filter(expires_at__lt=now).values_list('client_id', flat=True)
            queryset = queryset.filter(id__in=expired_ids).exclude(id__in=active_ids)
        elif ms == 'none':
            any_ids = pkg_qs.values_list('client_id', flat=True)
            queryset = queryset.exclude(id__in=any_ids)

    expiry_from = _parse_iso_date(query_params.get('expiry_from') or query_params.get('expiry_date_from'))
    expiry_to = _parse_iso_date(query_params.get('expiry_to') or query_params.get('expiry_date_to'))
    if expiry_from or expiry_to:
        exp_qs = pkg_qs
        if expiry_from:
            exp_qs = exp_qs.filter(expires_at__date__gte=expiry_from)
        if expiry_to:
            exp_qs = exp_qs.filter(expires_at__date__lte=expiry_to)
        queryset = queryset.filter(id__in=exp_qs.values_list('client_id', flat=True))

    # Tag filter (works identically on SQLite and PostgreSQL)
    raw_tags = query_params.get('tags') or query_params.get('tag')
    if raw_tags:
        wanted = {t.strip().lower() for t in str(raw_tags).split(',') if t.strip()}
        if wanted:
            matched_ids = [
                uid for uid, utags in queryset.values_list('id', 'tags')
                if isinstance(utags, list) and any(str(t).strip().lower() in wanted for t in utags)
            ]
            queryset = queryset.filter(id__in=matched_ids)

    # Last seen date range (facility check-in, class check-in, or last_login)
    last_seen_from = _parse_iso_date(query_params.get('last_seen_from') or query_params.get('last_seen_date_from'))
    last_seen_to = _parse_iso_date(query_params.get('last_seen_to') or query_params.get('last_seen_date_to'))
    if last_seen_from or last_seen_to:
        from apps.scheduling.models import FacilityAccessLog, Booking
        cand_rows = list(queryset.values_list('id', 'last_login'))
        cand_ids = [uid for uid, _ in cand_rows]
        fac_map = dict(
            FacilityAccessLog.all_objects.filter(client_id__in=cand_ids)
            .values('client_id').annotate(last=Max('checked_in_at')).values_list('client_id', 'last')
        )
        bkg_map = dict(
            Booking.all_objects.filter(client_id__in=cand_ids, checked_in_at__isnull=False)
            .values('client_id').annotate(last=Max('checked_in_at')).values_list('client_id', 'last')
        )
        matched_ids = []
        for uid, last_login in cand_rows:
            ts_list = [t for t in (last_login, fac_map.get(uid), bkg_map.get(uid)) if t is not None]
            if not ts_list:
                continue
            ls_date = max(ts_list).date()
            if last_seen_from and ls_date < last_seen_from:
                continue
            if last_seen_to and ls_date > last_seen_to:
                continue
            matched_ids.append(uid)
        queryset = queryset.filter(id__in=matched_ids)

    return queryset.distinct()


class UserViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing users within a tenant.
    """

    queryset = User.objects.all()
    
    serializer_class = UserSerializer
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]

    def get_queryset(self):
        # Enforce Tenant Isolation via Manager
        # Or explicitly filter if using standard objects manager
        if getattr(self.request.user, 'tenant', None):
            qs = self.request.user.tenant.users.select_related('profile').all()
        else:
            qs = User.objects.select_related('profile').all()

        role = self.request.query_params.get('role')
        if role:
            if role.lower() == 'staff':
                qs = qs.exclude(role=UserRole.CLIENT)
            else:
                qs = qs.filter(role=role)

        location_param = self.request.query_params.get('location') or self.request.query_params.get('location_id')
        if location_param:
            from django.db.models import Q
            qs = qs.filter(
                Q(staff_locations__location_id=location_param) |
                Q(profile__primary_location_id=location_param)
            ).distinct()

        if getattr(self.request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(self.request.user)
            if manager_loc_ids:
                from django.db.models import Q
                qs = qs.filter(
                    Q(staff_locations__location_id__in=manager_loc_ids) |
                    Q(profile__primary_location_id__in=manager_loc_ids)
                ).distinct()

        if getattr(self.request.user, 'role', None) == UserRole.CLIENT and self.action == 'list':
            if role and role.lower() == UserRole.TRAINER:
                qs = qs.filter(role=UserRole.TRAINER)
            else:
                qs = qs.filter(id=self.request.user.id)

        qs = _apply_client_filters(qs, self.request.query_params, tenant=getattr(self.request.user, 'tenant', None))
        return qs

    def create(self, request, *args, **kwargs):
        """
        Standard POST /api/users/ or /api/profiles/
        """
        import secrets
        input_serializer = CreateUserSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data
        role = data.get('role') or UserRole.CLIENT
        if role == UserRole.PLATFORM_ADMIN and not (request.user.is_superuser or getattr(request.user, 'role', None) == UserRole.PLATFORM_ADMIN):
            return Response(
                {"detail": "Cannot create Platform Admin from this endpoint."}, 
                status=status.HTTP_403_FORBIDDEN
            )
        password = data.get('password')
        if not password:
            if role == UserRole.CLIENT:
                password = secrets.token_urlsafe(12)
            else:
                return Response({"password": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)

        target_tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        effective_referral = data.get('referral_code') or (
            str(data['referred_by_id']) if data.get('referred_by_id') else None
        )
        try:
            new_user = UserService.create_user_with_profile(
                email=data['email'],
                password=password,
                role=role,
                tenant=target_tenant,
                location_ids=data.get('location_ids'),
                nickname=data.get('nickname'),
                bio=data.get('bio'),
                profile_image=data.get('profile_image'),
                first_name=data.get('first_name'),
                last_name=data.get('last_name'),
                phone_number=data.get('phone_number'),
                date_of_birth=data.get('date_of_birth'),
                gender=data.get('gender'),
                height=data.get('height'),
                weight=data.get('weight'),
                height_unit=data.get('height_unit', ''),
                weight_unit=data.get('weight_unit', ''),
                date_unit=data.get('date_unit', ''),
                address=data.get('address'),
                city=data.get('city'),
                country=data.get('country'),
                postal_code=data.get('postal_code'),
                emergency_contact_name=data.get('emergency_contact_name'),
                emergency_contact_phone=data.get('emergency_contact_phone'),
                referral_code=effective_referral,
            )
            self._apply_extra_member_fields(new_user, data, target_tenant, assigned_by=request.user)
            new_user = User.objects.select_related('profile', 'profile__referred_by', 'profile__referred_by__profile').get(pk=new_user.pk)

            resp_data = dict(UserSerializer(new_user).data)
            if role == UserRole.CLIENT:
                try:
                    setup_url = AuthService.send_password_setup_email(new_user, request=request)
                    resp_data['activation_email_sent'] = True
                    resp_data['password_setup_url'] = setup_url
                except Exception:
                    _, _, setup_url = AuthService.build_password_setup_link(new_user, request=request)
                    resp_data['activation_email_sent'] = False
                    resp_data['password_setup_url'] = setup_url

            return Response(resp_data, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def _apply_extra_member_fields(self, user, data, tenant, assigned_by=None):
        """Persist tags, lead_source, lifecycle_status, PAR-Q, hourly_rate, referred_by, and optional initial package."""
        user_update_fields = []
        if data.get('tags') is not None and data.get('tags') != []:
            user.tags = data['tags']
            user_update_fields.append('tags')
        if data.get('lead_source'):
            user.lead_source = data['lead_source']
            user_update_fields.append('lead_source')
        if data.get('lifecycle_status'):
            user.lifecycle_status = data['lifecycle_status']
            user_update_fields.append('lifecycle_status')
        if user_update_fields:
            user.save(update_fields=user_update_fields)

        profile = getattr(user, 'profile', None)
        if profile:
            prof_update_fields = []
            if data.get('parq_completed'):
                profile.parq_completed = True
                profile.parq_completed_at = timezone.now()
                prof_update_fields.extend(['parq_completed', 'parq_completed_at'])
            if data.get('parq_notes'):
                profile.parq_notes = data['parq_notes']
                prof_update_fields.append('parq_notes')
            if data.get('hourly_rate') is not None:
                profile.hourly_rate = data['hourly_rate']
                prof_update_fields.append('hourly_rate')
            if prof_update_fields:
                profile.save(update_fields=prof_update_fields)

        if data.get('referred_by_id'):
            try:
                from apps.rewards.referral_discount_service import ReferralDiscountService
                ReferralDiscountService.assign_referrer_to_member(
                    tenant=tenant,
                    member=user,
                    referrer_id=data['referred_by_id'],
                )
            except Exception:
                pass

        if data.get('package_type_id') and tenant:
            from apps.scheduling.models import PackageType, Package, PackageGrantSource
            from datetime import timedelta
            pkg_type = PackageType.all_objects.filter(id=data['package_type_id'], tenant=tenant).first()
            if pkg_type:
                Package.all_objects.create(
                    tenant=tenant,
                    client=user,
                    package_type=pkg_type,
                    credits_remaining=pkg_type.credit_count,
                    total_credits_allocated=pkg_type.credit_count,
                    expires_at=timezone.now() + timedelta(days=pkg_type.validity_days),
                    price=pkg_type.price,
                    status='active',
                    grant_source=PackageGrantSource.PURCHASE,
                    assigned_by=assigned_by,
                )
                try:
                    from apps.rewards.referral_discount_service import ReferralDiscountService
                    ReferralDiscountService.recalculate_for_referee(user)
                except Exception:
                    pass

    @action(detail=False, methods=['post'], url_path='add-member', permission_classes=[IsGymStaffOrOwner])
    def add_member(self, request):
        """
        Staff-facing "Add New Member" endpoint for reception / phone sign-ups.
        Password is optional (auto-generated if omitted) and role defaults to 'client'.
        """
        import secrets
        input_serializer = AddMemberSerializer(data=request.data, context={'request': request})
        input_serializer.is_valid(raise_exception=True)
        data = input_serializer.validated_data
        target_tenant = getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)
        password = data.get('password') or secrets.token_urlsafe(12)
        effective_referral = data.get('referral_code') or (
            str(data['referred_by_id']) if data.get('referred_by_id') else None
        )
        try:
            new_user = UserService.create_user_with_profile(
                email=data['email'],
                password=password,
                role=UserRole.CLIENT,
                tenant=target_tenant,
                location_ids=data.get('location_ids'),
                nickname=data.get('nickname'),
                bio=data.get('bio'),
                profile_image=data.get('profile_image'),
                first_name=data.get('first_name'),
                last_name=data.get('last_name'),
                phone_number=data.get('phone_number'),
                date_of_birth=data.get('date_of_birth'),
                gender=data.get('gender'),
                height=data.get('height'),
                weight=data.get('weight'),
                height_unit=data.get('height_unit', ''),
                weight_unit=data.get('weight_unit', ''),
                date_unit=data.get('date_unit', ''),
                address=data.get('address'),
                city=data.get('city'),
                country=data.get('country'),
                postal_code=data.get('postal_code'),
                emergency_contact_name=data.get('emergency_contact_name'),
                emergency_contact_phone=data.get('emergency_contact_phone'),
                referral_code=effective_referral,
            )
            self._apply_extra_member_fields(new_user, data, target_tenant, assigned_by=request.user)
            new_user = User.objects.select_related('profile', 'profile__referred_by', 'profile__referred_by__profile').get(pk=new_user.pk)

            resp_data = dict(UserSerializer(new_user).data)
            try:
                setup_url = AuthService.send_password_setup_email(new_user, request=request)
                resp_data['activation_email_sent'] = True
                resp_data['password_setup_url'] = setup_url
            except Exception:
                _, _, setup_url = AuthService.build_password_setup_link(new_user, request=request)
                resp_data['activation_email_sent'] = False
                resp_data['password_setup_url'] = setup_url

            return Response(resp_data, status=status.HTTP_201_CREATED)
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], permission_classes=[IsOwnerOrManager])
    def create_staff(self, request):
        """
        Endpoint to create a Trainer or Manager.
        Only accessible by existing Gym Owners/Admins.
        """
        input_serializer = CreateUserSerializer(data=request.data)
        input_serializer.is_valid(raise_exception=True)
        
        data = input_serializer.validated_data
        
        # Security Check: Ensure a gym owner can't create a Platform Admin
        if data['role'] == UserRole.PLATFORM_ADMIN:
             return Response(
                 {"detail": "Cannot create Platform Admin from this endpoint."}, 
                 status=status.HTTP_403_FORBIDDEN
             )

        try:
            # Delegate to Service - pass all profile fields and location_ids
            new_user = UserService.create_user_with_profile(
                email=data['email'],
                password=data['password'],
                role=data['role'],
                tenant=request.tenant, # Injected by TenantMiddleware
                location_ids=data.get('location_ids'),
                # Basic Profile
                nickname=data.get('nickname'),
                bio=data.get('bio'),
                profile_image=data.get('profile_image'),
                # Personal Information
                first_name=data.get('first_name'),
                last_name=data.get('last_name'),
                phone_number=data.get('phone_number'),
                date_of_birth=data.get('date_of_birth'),
                gender=data.get('gender'),
                height=data.get('height'),
                weight=data.get('weight'),
                height_unit=data.get('height_unit', ''),
                weight_unit=data.get('weight_unit', ''),
                date_unit=data.get('date_unit', ''),
                # Address Information
                address=data.get('address'),
                city=data.get('city'),
                country=data.get('country'),
                postal_code=data.get('postal_code'),
                # Emergency Contact
                emergency_contact_name=data.get('emergency_contact_name'),
                emergency_contact_phone=data.get('emergency_contact_phone'),
            )
            
            # Serialize Output
            output_serializer = UserSerializer(new_user)
            return Response(output_serializer.data, status=status.HTTP_201_CREATED)
            
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get', 'post', 'put', 'patch'])
    def me(self, request):
        """
        GET: Retrieve current profile.
        POST / PUT / PATCH: Update current user profile (supports flat or nested profile fields).
        """
        user = request.user
        
        if request.method in ('POST', 'PUT', 'PATCH'):
            serializer = self.get_serializer(user, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            serializer.save()
            return Response(serializer.data)

        serializer = self.get_serializer(user)
        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        """
        Standard DELETE /api/profiles/{id}/
        Restricted to Owners/Managers via permission_classes.
        """
        user_to_delete = self.get_object()
        
        try:
            UserService.delete_user(user_to_delete)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ValidationError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], url_path='permissions/catalog')
    def permissions_catalog(self, request):
        return Response(get_permission_catalog(), status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='managers/my-permissions')
    def my_permissions(self, request):
        result = PermissionService.get_user_permissions(request.user)
        return Response(result, status=status.HTTP_200_OK)

    def get_permissions(self):
        if self.action == 'manager_permissions':
            return [IsGymOwnerOnly()]
        if self.action == 'create':
            return [permissions.IsAuthenticated(), CanCreateUserProfile()]
        if self.action in ('retrieve', 'update', 'partial_update', 'destroy'):
            return [permissions.IsAuthenticated(), CanAccessOrModifyUserProfile()]
        return super().get_permissions()

    @action(detail=True, methods=['get', 'put', 'patch'], url_path='manager-permissions', permission_classes=[IsGymOwnerOnly])
    def manager_permissions(self, request, pk=None):
        if request.user.role not in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN] and not (request.user.is_superuser or request.user.is_staff):
            return Response({'detail': 'Only gym owners can manage permissions.'}, status=status.HTTP_403_FORBIDDEN)

        target_user = self.get_object()
        if getattr(target_user, 'role', None) != UserRole.GYM_MANAGER:
            return Response({'detail': 'Permissions can only be configured for users with the gym_manager role.'}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(request.user, 'role', None) == UserRole.GYM_OWNER and target_user.tenant_id != request.user.tenant_id:
            return Response({'detail': 'Not found.'}, status=status.HTTP_404_NOT_FOUND)

        tenant = getattr(request, 'tenant', None) or target_user.tenant
        if request.method == 'GET':
            policy = PermissionService.get_or_create_policy(target_user, tenant)
            serializer = ManagerPermissionPolicySerializer(policy)
            return Response(serializer.data, status=status.HTTP_200_OK)

        if not isinstance(request.data, dict):
            return Response(
                {'detail': 'Invalid payload. Expected a JSON object with "has_full_access" and "permissions".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        has_full_access = request.data.get('has_full_access', False)
        perms_data = request.data.get('permissions', {})
        if not isinstance(has_full_access, bool):
            return Response(
                {'has_full_access': ['Must be a boolean value.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(perms_data, dict):
            return Response(
                {'permissions': ['Must be a JSON object mapping app names to resource action lists.']},
                status=status.HTTP_400_BAD_REQUEST,
            )
        policy = PermissionService.update_policy(target_user, tenant, perms_data, has_full_access)
        serializer = ManagerPermissionPolicySerializer(policy)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='clients-detailed-scheduling', permission_classes=[IsGymStaffOrOwner])
    def clients_detailed_scheduling(self, request):
        """
        GET: Paginated list of clients with complete scheduling, packages, check-in history.
        """
        # Filter for clients under the owner's active tenant
        queryset = self.request.user.tenant.users.filter(role=UserRole.CLIENT).select_related('profile')

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
            if manager_loc_ids is not None:
                queryset = queryset.filter(profile__primary_location_id__in=manager_loc_ids).distinct()
        
        # Filter by specific ID if provided in query params
        user_id = request.query_params.get('id')
        if user_id:
            queryset = queryset.filter(id=user_id)

        tenant = self.request.user.tenant
        queryset = _apply_client_filters(queryset, request.query_params, tenant=tenant)

        from apps.scheduling.models import ClassSession, Appointment
        ClassSession.auto_complete_past_sessions()
        Appointment.auto_complete_past_appointments()

        # Optimize queries by prefetching related data for the paginated page.
        # Pagination must happen first, so we only fetch related data for the active page!
        paginator = ClientDetailedSchedulingPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        
        if page is not None:
            user_ids = [u.id for u in page]
            
            from apps.scheduling.models import Booking, Package, FacilityAccessLog, Waitlist
            
            # Fetch all matching packages
            packages = Package.all_objects.filter(tenant=tenant, client_id__in=user_ids).select_related('package_type')
            packages_map = {}
            for p in packages:
                packages_map.setdefault(p.client_id, []).append(p)
                
            # Fetch all bookings
            bookings = Booking.all_objects.filter(tenant=tenant, client_id__in=user_ids).select_related(
                'session', 'session__template', 'session__template__location', 'session__room', 'session__staff', 'session__staff__profile'
            )
            bookings_map = {}
            for b in bookings:
                bookings_map.setdefault(b.client_id, []).append(b)
                
            # Fetch all appointments
            appointments = Appointment.all_objects.filter(tenant=tenant, client_id__in=user_ids).select_related(
                'provider', 'provider__profile', 'location', 'room'
            )
            appointments_map = {}
            for a in appointments:
                appointments_map.setdefault(a.client_id, []).append(a)
                
            # Fetch all logs
            logs = FacilityAccessLog.all_objects.filter(tenant=tenant, client_id__in=user_ids).select_related('location')
            logs_map = {}
            for log in logs:
                logs_map.setdefault(log.client_id, []).append(log)
                
            # Fetch waitlists
            waitlists = Waitlist.all_objects.filter(tenant=tenant, client_id__in=user_ids).select_related('session', 'session__template')
            waitlists_map = {}
            for w in waitlists:
                waitlists_map.setdefault(w.client_id, []).append(w)
                
            # Attach lists to the user objects in memory for serializers to pick up
            for u in page:
                u.prefetched_bookings = bookings_map.get(u.id, [])
                u.prefetched_packages = packages_map.get(u.id, [])
                u.prefetched_appointments = appointments_map.get(u.id, [])
                u.prefetched_logs = logs_map.get(u.id, [])
                u.prefetched_waitlists = waitlists_map.get(u.id, [])
                
            serializer = ClientDetailedSchedulingSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)
            
        serializer = ClientDetailedSchedulingSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='staff', permission_classes=[permissions.IsAuthenticated])
    def staff_list(self, request):
        """
        Alias for staff-detailed-scheduling: List all staff for the tenant.
        Can be consumed by clients, staff, and gym admins, with optional location filter.
        """
        return self.staff_detailed_scheduling(request)

    @action(detail=False, methods=['get'], url_path='staff-detailed-scheduling', permission_classes=[permissions.IsAuthenticated])
    def staff_detailed_scheduling(self, request):
        """
        GET: Paginated list of staff members with complete scheduling, locations, availabilities.
        Can be consumed by clients, staff, and gym admins, with optional location and role filters.
        """
        # Filter for staff under the user's active tenant (role != client)
        if getattr(self.request.user, 'tenant', None):
            queryset = self.request.user.tenant.users.exclude(role=UserRole.CLIENT).select_related('profile')
        else:
            queryset = User.objects.exclude(role=UserRole.CLIENT).select_related('profile')

        # If requested by a Client, only show active staff by default
        if getattr(request.user, 'role', None) == UserRole.CLIENT:
            queryset = queryset.filter(is_active=True)
        elif request.query_params.get('is_active') is not None:
            is_active_val = str(request.query_params.get('is_active')).lower() in ['true', '1']
            queryset = queryset.filter(is_active=is_active_val)

        # Filter by specific ID if provided in query params
        user_id = request.query_params.get('id')
        if user_id:
            queryset = queryset.filter(id=user_id)
 
        location_param = (
            request.query_params.get('location')
            or request.query_params.get('location_id')
            or request.query_params.get('locationId')
        )
        if location_param:
            from django.db.models import Q
            queryset = queryset.filter(
                Q(staff_locations__location_id=location_param) |
                Q(profile__primary_location_id=location_param)
            ).distinct()

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
            if manager_loc_ids is not None:
                from django.db.models import Q
                queryset = queryset.filter(
                    Q(staff_locations__location_id__in=manager_loc_ids) |
                    Q(profile__primary_location_id__in=manager_loc_ids)
                ).distinct()
 
        role_param = request.query_params.get('role')
        if role_param:
            queryset = queryset.filter(role=role_param)

        # Support search
        search_query = request.query_params.get('search')
        if search_query:
            from django.db.models import Q
            queryset = queryset.filter(
                Q(email__icontains=search_query) |
                Q(first_name__icontains=search_query) |
                Q(last_name__icontains=search_query) |
                Q(profile__nickname__icontains=search_query) |
                Q(profile__phone_number__icontains=search_query)
            )

        # Optimize queries by prefetching related data for the paginated page.
        paginator = StaffDetailedSchedulingPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        
        if page is not None:
            user_ids = [u.id for u in page]
            
            from apps.scheduling.models import StaffLocation, StaffAvailability, ClassSession, Appointment, StaffClientAssignment, SubstituteRequest
            ClassSession.auto_complete_past_sessions()
            Appointment.auto_complete_past_appointments()
            
            # Fetch all staff location mappings
            staff_locs = StaffLocation.objects.filter(staff_id__in=user_ids).select_related('location')
            staff_locs_map = {}
            for sl in staff_locs:
                staff_locs_map.setdefault(sl.staff_id, []).append(sl)
                
            avails_qs = StaffAvailability.objects.filter(staff_id__in=user_ids).select_related('location')
            if location_param:
                from django.db.models import Q
                avails_qs = avails_qs.filter(Q(location_id=location_param) | Q(location__isnull=True))
            avails_map = {}
            for a in avails_qs:
                avails_map.setdefault(a.staff_id, []).append(a)
                
            # Fetch class sessions
            sessions = ClassSession.objects.filter(staff_id__in=user_ids).select_related('template', 'template__location', 'room')
            sessions_map = {}
            for s in sessions:
                sessions_map.setdefault(s.staff_id, []).append(s)
                
            # Fetch appointments
            appts = Appointment.objects.filter(provider_id__in=user_ids).select_related('client', 'client__profile', 'location', 'room')
            appts_map = {}
            for a in appts:
                appts_map.setdefault(a.provider_id, []).append(a)
                
            # Fetch client assignments (sync any legacy UserProfile.assigned_trainer links if missing)
            for prof in UserProfile.objects.filter(assigned_trainer_id__in=user_ids).select_related('user', 'assigned_trainer'):
                StaffClientAssignment.all_objects.get_or_create(
                    staff=prof.assigned_trainer,
                    client=prof.user,
                    defaults={'tenant': prof.user.tenant or prof.assigned_trainer.tenant},
                )
            clients = StaffClientAssignment.all_objects.filter(staff_id__in=user_ids).select_related('client', 'client__profile')
            clients_map = {}
            for c in clients:
                clients_map.setdefault(c.staff_id, []).append(c)
                
            # Fetch raised subs
            raised_subs = SubstituteRequest.objects.filter(requested_by_staff_id__in=user_ids).select_related('session', 'session__template', 'accepted_by_staff')
            raised_subs_map = {}
            for sr in raised_subs:
                raised_subs_map.setdefault(sr.requested_by_staff_id, []).append(sr)
                
            # Fetch accepted subs
            accepted_subs = SubstituteRequest.objects.filter(accepted_by_staff_id__in=user_ids).select_related('session', 'session__template', 'requested_by_staff')
            accepted_subs_map = {}
            for sr in accepted_subs:
                accepted_subs_map.setdefault(sr.accepted_by_staff_id, []).append(sr)
                
            # Attach lists in memory
            for u in page:
                u.prefetched_staff_locations = staff_locs_map.get(u.id, [])
                u.prefetched_availabilities = avails_map.get(u.id, [])
                u.prefetched_sessions = sessions_map.get(u.id, [])
                u.prefetched_provider_appointments = appts_map.get(u.id, [])
                u.prefetched_assigned_clients = clients_map.get(u.id, [])
                u.prefetched_raised_subs = raised_subs_map.get(u.id, [])
                u.prefetched_accepted_subs = accepted_subs_map.get(u.id, [])
                
            serializer = StaffDetailedSchedulingSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)
            
        serializer = StaffDetailedSchedulingSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='detailed-scheduling', permission_classes=[permissions.IsAuthenticated])
    def detailed_scheduling(self, request, pk=None):
        """
        GET: Complete detailed scheduling summary for a single client or staff member by ID.
        Clients can view their own profile and any staff member's profile.
        """
        user = self.get_object()
        
        # Optimize queries by prefetching relationships for this single user
        from apps.scheduling.models import Booking, Appointment, Package, FacilityAccessLog, Waitlist, StaffLocation, StaffAvailability, StaffClientAssignment, SubstituteRequest, ClassSession
        ClassSession.auto_complete_past_sessions()
        Appointment.auto_complete_past_appointments()
        
        if user.role == UserRole.CLIENT:
            if request.user.role == UserRole.CLIENT and request.user.id != user.id:
                return Response(
                    {"detail": "You do not have permission to view other clients' details."},
                    status=status.HTTP_403_FORBIDDEN
                )
            user.prefetched_bookings = list(Booking.objects.filter(client=user).select_related(
                'session', 'session__template', 'session__template__location', 'session__room', 'session__staff', 'session__staff__profile'
            ))
            user.prefetched_packages = list(Package.objects.filter(client=user).select_related('package_type'))
            user.prefetched_appointments = list(Appointment.objects.filter(client=user).select_related(
                'provider', 'provider__profile', 'location', 'room'
            ))
            user.prefetched_logs = list(FacilityAccessLog.objects.filter(client=user).select_related('location'))
            user.prefetched_waitlists = list(Waitlist.objects.filter(client=user).select_related('session', 'session__template'))
            
            serializer = ClientDetailedSchedulingSerializer(user)
        else:
            location_param = (
                request.query_params.get('location')
                or request.query_params.get('location_id')
                or request.query_params.get('locationId')
            )
            avails_qs = StaffAvailability.objects.filter(staff=user).select_related('location')
            if location_param:
                from django.db.models import Q
                avails_qs = avails_qs.filter(Q(location_id=location_param) | Q(location__isnull=True))
            user.prefetched_staff_locations = list(StaffLocation.objects.filter(staff=user).select_related('location'))
            user.prefetched_availabilities = list(avails_qs)
            user.prefetched_sessions = list(ClassSession.objects.filter(staff=user).select_related('template', 'template__location', 'room'))
            user.prefetched_provider_appointments = list(Appointment.objects.filter(provider=user).select_related('client', 'client__profile', 'location', 'room'))
            for prof in UserProfile.objects.filter(assigned_trainer=user).select_related('user'):
                StaffClientAssignment.all_objects.get_or_create(
                    staff=user,
                    client=prof.user,
                    defaults={'tenant': prof.user.tenant or user.tenant},
                )
            user.prefetched_assigned_clients = list(StaffClientAssignment.all_objects.filter(staff=user).select_related('client', 'client__profile'))
            user.prefetched_raised_subs = list(SubstituteRequest.objects.filter(requested_by_staff=user).select_related('session', 'session__template', 'accepted_by_staff'))
            user.prefetched_accepted_subs = list(SubstituteRequest.objects.filter(accepted_by_staff=user).select_related('session', 'session__template', 'requested_by_staff'))
            
            serializer = StaffDetailedSchedulingSerializer(user)
            
        return Response(serializer.data)

    @action(detail=False, methods=['post'], url_path='deactivate', url_name='self-deactivate', permission_classes=[permissions.IsAuthenticated])
    def self_deactivate(self, request):
        """
        POST: Self-deactivation for Client and Staff tokens (no target ID needed).
        Gym Admin / Gym Manager can deactivate self, or pass 'user_id' / 'id' in request body to deactivate another user.
        Clients and Staff cannot target other users or activate/reactivate themselves.
        """
        target_id = request.data.get('user_id') or request.data.get('id')
        is_admin_mgr = is_admin_or_manager(request.user)

        if target_id and str(target_id) != str(request.user.id):
            if not is_admin_mgr:
                return Response(
                    {"detail": "You do not have permission to deactivate or manage another user's account."},
                    status=status.HTTP_403_FORBIDDEN
                )
            from django.shortcuts import get_object_or_404
            target_user = get_object_or_404(self.get_queryset(), id=target_id)
        else:
            target_user = request.user

        # Non-admin users cannot activate/reactivate
        if not target_user.is_active:
            if not is_admin_mgr:
                return Response(
                    {"detail": "Clients and staff cannot activate or reactivate accounts. Please contact a gym administrator."},
                    status=status.HTTP_403_FORBIDDEN
                )
            # Admin toggle reactivation
            UserService.activate_user(target_user)
            return Response({
                "detail": "User activated successfully.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)

        cancelled_count = UserService.deactivate_user(target_user)
        return Response({
            "detail": "User deactivated successfully.",
            "is_active": False,
            "cancelled_bookings_count": cancelled_count
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='activate', url_name='activate-list', permission_classes=[permissions.IsAuthenticated])
    def activate_user_list(self, request):
        """
        POST /api/v1/users/profiles/activate/
        Activate a user by ID in request body (Gym Admin / Gym Manager only).
        """
        if not is_admin_or_manager(request.user):
            return Response(
                {"detail": "Clients and staff cannot activate or reactivate accounts. Please contact a gym administrator."},
                status=status.HTTP_403_FORBIDDEN
            )

        target_id = request.data.get('user_id') or request.data.get('id')
        if not target_id:
            return Response(
                {"detail": "Target user ID is required to activate an account."},
                status=status.HTTP_400_BAD_REQUEST
            )

        from django.shortcuts import get_object_or_404
        target_user = get_object_or_404(self.get_queryset(), id=target_id)

        if not target_user.is_active:
            UserService.activate_user(target_user)
            return Response({
                "detail": "User activated successfully.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)
        else:
            return Response({
                "detail": "User is already active.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='deactivate', url_name='deactivate', permission_classes=[permissions.IsAuthenticated])
    def deactivate(self, request, pk=None):
        """
        POST: Deactivate account with target ID in URL.
        - Client and Staff can only target themselves ('me' or their own ID).
        - Gym Admin / Gym Manager can target any user within their tenant (and toggle reactivate).
        """
        is_admin_mgr = is_admin_or_manager(request.user)
        is_self = (str(pk).lower() == 'me' or str(pk) == str(request.user.id))

        if not is_self and not is_admin_mgr:
            return Response(
                {"detail": "You do not have permission to deactivate or manage another user's account."},
                status=status.HTTP_403_FORBIDDEN
            )

        if is_self:
            target_user = request.user
        else:
            target_user = self.get_object()

        # Non-admin users cannot activate/reactivate
        if not target_user.is_active:
            if not is_admin_mgr:
                return Response(
                    {"detail": "Clients and staff cannot activate or reactivate accounts. Please contact a gym administrator."},
                    status=status.HTTP_403_FORBIDDEN
                )
            # Admin toggle reactivation
            UserService.activate_user(target_user)
            return Response({
                "detail": "User activated successfully.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)

        cancelled_count = UserService.deactivate_user(target_user)
        return Response({
            "detail": "User deactivated successfully.",
            "is_active": False,
            "cancelled_bookings_count": cancelled_count
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='activate', url_name='activate', permission_classes=[permissions.IsAuthenticated])
    def activate(self, request, pk=None):
        """
        POST: Explicitly activate a user account.
        - Restricted to Gym Admin / Gym Manager only.
        - Clients and Staff are forbidden from activating/reactivating accounts.
        """
        if not is_admin_or_manager(request.user):
            return Response(
                {"detail": "Clients and staff cannot activate or reactivate accounts. Please contact a gym administrator."},
                status=status.HTTP_403_FORBIDDEN
            )

        if str(pk).lower() == 'me' or str(pk) == str(request.user.id):
            target_user = request.user
        else:
            target_user = self.get_object()

        if not target_user.is_active:
            UserService.activate_user(target_user)
            return Response({
                "detail": "User activated successfully.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)
        else:
            return Response({
                "detail": "User is already active.",
                "is_active": True,
                "cancelled_bookings_count": 0
            }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='clients-detailed-nutrition', permission_classes=[IsGymStaffOrOwner])
    def clients_detailed_nutrition(self, request):
        """
        GET: Paginated list of clients with complete detailed nutrition profiles.
        """
        queryset = self.request.user.tenant.users.filter(role=UserRole.CLIENT).select_related('profile')

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
            if manager_loc_ids is not None:
                queryset = queryset.filter(profile__primary_location_id__in=manager_loc_ids).distinct()
        
        user_id = request.query_params.get('id')
        if user_id:
            queryset = queryset.filter(id=user_id)
            
        search_query = request.query_params.get('search')
        if search_query:
            from django.db.models import Q
            queryset = queryset.filter(
                Q(email__icontains=search_query) |
                Q(first_name__icontains=search_query) |
                Q(last_name__icontains=search_query) |
                Q(profile__nickname__icontains=search_query)
            )

        paginator = ClientDetailedNutritionPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        
        if page is not None:
            user_ids = [u.id for u in page]
            
            from apps.nutritionX.models import NutritionGoal, DailyNutritionProgress, MealLogs, WaterIntake, DrinkNutrients, CustomBeverage, FoodEntry
            
            # Fetch and map related models
            goals = NutritionGoal.objects.filter(user_id__in=user_ids)
            goals_map = {}
            for g in goals:
                goals_map.setdefault(g.user_id, []).append(g)
                
            progress = DailyNutritionProgress.objects.filter(user_id__in=user_ids)
            progress_map = {}
            for p in progress:
                progress_map.setdefault(p.user_id, []).append(p)
                
            meals = MealLogs.objects.filter(user_id__in=user_ids)
            # Fetch foods for these meals to optimize
            meal_ids = [m.id for m in meals]
            foods = FoodEntry.objects.filter(food_id__in=meal_ids)
            foods_map = {}
            for f in foods:
                foods_map.setdefault(f.food_id, []).append(f)
                
            for m in meals:
                m.prefetched_foods = foods_map.get(m.id, [])
                
            meals_map = {}
            for m in meals:
                meals_map.setdefault(m.user_id, []).append(m)
                
            waters = WaterIntake.objects.filter(user_id__in=user_ids)
            waters_map = {}
            for w in waters:
                waters_map.setdefault(w.user_id, []).append(w)
                
            drinks = DrinkNutrients.objects.filter(user_id__in=user_ids)
            drinks_map = {}
            for d in drinks:
                drinks_map.setdefault(d.user_id, []).append(d)
                
            beverages = CustomBeverage.objects.filter(user_id__in=user_ids)
            beverages_map = {}
            for b in beverages:
                beverages_map.setdefault(b.user_id, []).append(b)
                
            for u in page:
                u.prefetched_goals = goals_map.get(u.id, [])
                u.prefetched_progress = progress_map.get(u.id, [])
                u.prefetched_meals = meals_map.get(u.id, [])
                u.prefetched_waters = waters_map.get(u.id, [])
                u.prefetched_drinks = drinks_map.get(u.id, [])
                u.prefetched_beverages = beverages_map.get(u.id, [])
                
            serializer = ClientDetailedNutritionSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)
            
        serializer = ClientDetailedNutritionSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='detailed-nutrition', permission_classes=[IsGymStaffOrOwner])
    def detailed_nutrition(self, request, pk=None):
        """
        GET: Complete detailed nutrition profile for a single user by ID.
        """
        user = self.get_object()
        
        from apps.nutritionX.models import NutritionGoal, DailyNutritionProgress, MealLogs, WaterIntake, DrinkNutrients, CustomBeverage, FoodEntry
        
        user.prefetched_goals = list(NutritionGoal.objects.filter(user=user))
        user.prefetched_progress = list(DailyNutritionProgress.objects.filter(user=user))
        
        meals = list(MealLogs.objects.filter(user=user))
        meal_ids = [m.id for m in meals]
        foods = FoodEntry.objects.filter(food_id__in=meal_ids)
        foods_map = {}
        for f in foods:
            foods_map.setdefault(f.food_id, []).append(f)
        for m in meals:
            m.prefetched_foods = foods_map.get(m.id, [])
            
        user.prefetched_meals = meals
        user.prefetched_waters = list(WaterIntake.objects.filter(user=user))
        user.prefetched_drinks = list(DrinkNutrients.objects.filter(user=user))
        user.prefetched_beverages = list(CustomBeverage.objects.filter(user=user))
        
        serializer = ClientDetailedNutritionSerializer(user)
        return Response(serializer.data)

    @action(detail=False, methods=['get'], url_path='clients-detailed-reflection', permission_classes=[IsGymStaffOrOwner])
    def clients_detailed_reflection(self, request):
        """
        GET: Paginated list of clients with complete detailed reflection/journal logs.
        """
        queryset = self.request.user.tenant.users.filter(role=UserRole.CLIENT).select_related('profile')

        if getattr(request.user, 'role', None) == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            manager_loc_ids = PermissionService.get_manager_location_ids(request.user)
            if manager_loc_ids is not None:
                queryset = queryset.filter(profile__primary_location_id__in=manager_loc_ids).distinct()
        
        user_id = request.query_params.get('id')
        if user_id:
            queryset = queryset.filter(id=user_id)
            
        search_query = request.query_params.get('search')
        if search_query:
            from django.db.models import Q
            queryset = queryset.filter(
                Q(email__icontains=search_query) |
                Q(first_name__icontains=search_query) |
                Q(last_name__icontains=search_query) |
                Q(profile__nickname__icontains=search_query)
            )

        paginator = ClientDetailedReflectionPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        
        if page is not None:
            user_ids = [u.id for u in page]
            
            from apps.reflection_logger.models import DailyReflection, MenstrualCycle, CycleDailyLog, MorningFocusSelection, EveningFocusReflection
            
            # Fetch reflections
            reflections = DailyReflection.objects.filter(user_id__in=user_ids).select_related('morning', 'evening')
            
            # Prefetch morning selections
            morning_ids = [r.morning.id for r in reflections if hasattr(r, 'morning') and r.morning]
            selections = MorningFocusSelection.objects.filter(morning_entry_id__in=morning_ids).select_related('focus')
            selections_map = {}
            for s in selections:
                selections_map.setdefault(s.morning_entry_id, []).append(s)
                
            # Prefetch evening reflections
            evening_ids = [r.evening.id for r in reflections if hasattr(r, 'evening') and r.evening]
            eve_refs = EveningFocusReflection.objects.filter(evening_entry_id__in=evening_ids).select_related('focus')
            eve_refs_map = {}
            for f in eve_refs:
                eve_refs_map.setdefault(f.evening_entry_id, []).append(f)
                
            for r in reflections:
                if hasattr(r, 'morning') and r.morning:
                    r.morning.prefetched_selections = selections_map.get(r.morning.id, [])
                if hasattr(r, 'evening') and r.evening:
                    r.evening.prefetched_reflections = eve_refs_map.get(r.evening.id, [])
                    
            reflections_map = {}
            for r in reflections:
                reflections_map.setdefault(r.user_id, []).append(r)
                
            cycles = MenstrualCycle.objects.filter(user_id__in=user_ids)
            cycles_map = {}
            for c in cycles:
                cycles_map.setdefault(c.user_id, []).append(c)
                
            cycle_logs = CycleDailyLog.objects.filter(user_id__in=user_ids)
            # Prefetch symptoms tags
            cycle_log_ids = [l.id for l in cycle_logs]
            
            # Django ManyToMany prefetches
            symptoms_through = CycleDailyLog.symptoms.through.objects.filter(cycledailylog_id__in=cycle_log_ids).select_related('symptomtag')
            symptoms_map = {}
            for st in symptoms_through:
                symptoms_map.setdefault(st.cycledailylog_id, []).append(st.symptomtag)
                
            for l in cycle_logs:
                l.prefetched_symptoms = symptoms_map.get(l.id, [])
                
            cycle_logs_map = {}
            for l in cycle_logs:
                cycle_logs_map.setdefault(l.user_id, []).append(l)
                
            for u in page:
                u.prefetched_reflections = reflections_map.get(u.id, [])
                u.prefetched_cycles = cycles_map.get(u.id, [])
                u.prefetched_cycle_logs = cycle_logs_map.get(u.id, [])
                
            serializer = ClientDetailedReflectionSerializer(page, many=True)
            return paginator.get_paginated_response(serializer.data)
            
        serializer = ClientDetailedReflectionSerializer(queryset, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=['get'], url_path='detailed-reflection', permission_classes=[IsGymStaffOrOwner])
    def detailed_reflection(self, request, pk=None):
        """
        GET: Complete detailed reflection profile for a single user by ID.
        """
        user = self.get_object()
        
        from apps.reflection_logger.models import DailyReflection, MenstrualCycle, CycleDailyLog, MorningFocusSelection, EveningFocusReflection
        
        reflections = list(DailyReflection.objects.filter(user=user).select_related('morning', 'evening'))
        morning_ids = [r.morning.id for r in reflections if hasattr(r, 'morning') and r.morning]
        selections = MorningFocusSelection.objects.filter(morning_entry_id__in=morning_ids).select_related('focus')
        selections_map = {}
        for s in selections:
            selections_map.setdefault(s.morning_entry_id, []).append(s)
            
        evening_ids = [r.evening.id for r in reflections if hasattr(r, 'evening') and r.evening]
        eve_refs = EveningFocusReflection.objects.filter(evening_entry_id__in=evening_ids).select_related('focus')
        eve_refs_map = {}
        for f in eve_refs:
            eve_refs_map.setdefault(f.evening_entry_id, []).append(f)
            
        for r in reflections:
            if hasattr(r, 'morning') and r.morning:
                r.morning.prefetched_selections = selections_map.get(r.morning.id, [])
            if hasattr(r, 'evening') and r.evening:
                r.evening.prefetched_reflections = eve_refs_map.get(r.evening.id, [])
                
        user.prefetched_reflections = reflections
        user.prefetched_cycles = list(MenstrualCycle.objects.filter(user=user))
        
        cycle_logs = list(CycleDailyLog.objects.filter(user=user))
        cycle_log_ids = [l.id for l in cycle_logs]
        symptoms_through = CycleDailyLog.symptoms.through.objects.filter(cycledailylog_id__in=cycle_log_ids).select_related('symptomtag')
        symptoms_map = {}
        for st in symptoms_through:
            symptoms_map.setdefault(st.cycledailylog_id, []).append(st.symptomtag)
        for l in cycle_logs:
            l.prefetched_symptoms = symptoms_map.get(l.id, [])
            
        user.prefetched_cycle_logs = cycle_logs
        
        serializer = ClientDetailedReflectionSerializer(user)
        return Response(serializer.data)

class ClientDetailedSchedulingPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100

class StaffDetailedSchedulingPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100

class ClientDetailedNutritionPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100

class ClientDetailedReflectionPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100

class CustomTokenObtainPairView(TokenObtainPairView):
    """
    Login View: Returns JWT Access/Refresh tokens + User Profile Data.
    """
    serializer_class = CustomTokenObtainPairSerializer


class CustomTokenRefreshView(TokenRefreshView):
    """
    Refresh View: Returns new access token only if the user is currently active.
    """
    serializer_class = CustomTokenRefreshSerializer


class UserRegistrationView(APIView):
    permission_classes = [permissions.AllowAny]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    serializer_class = CreateUserSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        if data['role'] == UserRole.PLATFORM_ADMIN:
            return Response(
                {"detail": "Platform Admins cannot register publicly."}, 
                status=status.HTTP_403_FORBIDDEN
            )

        # 1. Resolve Tenant
        target_tenant = None
        
        # Priority A: Explicit ID (Mobile Apps / Central Frontend)
        if 'tenant_id' in data:
            from apps.core.tenants.models import Tenant
            try:
                target_tenant = Tenant.objects.get(id=data['tenant_id'])
            except Tenant.DoesNotExist:
                return Response(
                    {"detail": "Invalid tenant_id provided."},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        # Priority B: Subdomain (Web Tenant)
        elif hasattr(request, 'tenant') and request.tenant:
            target_tenant = request.tenant

        # Validation: Regular users must belong to a tenant
        if not target_tenant and data['role'] != UserRole.GYM_OWNER:
             return Response(
                 {"detail": "Registration requires a valid Tenant Context (via subdomain or tenant_id)."}, 
                 status=status.HTTP_400_BAD_REQUEST
             )

        try:
            user = UserService.create_user_with_profile(
                email=data['email'],
                password=data['password'],
                role=data['role'],
                tenant=target_tenant,
                location_ids=data.get('location_ids'),
                # Basic Profile
                nickname=data.get('nickname'),
                bio=data.get('bio'),
                profile_image=data.get('profile_image'),
                # Personal Information
                first_name=data.get('first_name'),
                last_name=data.get('last_name'),
                phone_number=data.get('phone_number'),
                date_of_birth=data.get('date_of_birth'),
                gender=data.get('gender'),
                height=data.get('height'),
                weight=data.get('weight'),
                height_unit=data.get('height_unit', ''),
                weight_unit=data.get('weight_unit', ''),
                date_unit=data.get('date_unit', ''),
                # Address Information
                address=data.get('address'),
                city=data.get('city'),
                country=data.get('country'),
                postal_code=data.get('postal_code'),
                # Emergency Contact
                emergency_contact_name=data.get('emergency_contact_name'),
                emergency_contact_phone=data.get('emergency_contact_phone'),
            )
            
            return Response(
                UserSerializer(user).data, 
                status=status.HTTP_201_CREATED
            )
            
        except Exception as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

class RegistrationInitView(APIView):
    """
    Step 1: Init Registration.
    Accepts: Multipart/Form-Data (Email, Password, Tenant, Image).
    Action: Saves to Pending -> Sends OTP.
    """
    permission_classes = [permissions.AllowAny]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser] # Required for Image and JSON payloads
    serializer_class = RegistrationInitSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        
        # 1. Create Pending Record (Handles Image Save)
        AuthService.create_pending_registration(
            validated_data=serializer.validated_data,
            files=request.FILES
        )

        # 2. Generate & Send OTP
        email = serializer.validated_data['email']
        platform_name = (
            serializer.validated_data.get('platform_name')
            or request.data.get('platform_name')
            or request.headers.get('X-Platform-Name')
        )
        code = AuthService.create_email_otp(email, OTPPurpose.REGISTRATION)
        AuthService.send_email_otp(email, code, OTPPurpose.REGISTRATION, platform_name=platform_name)

        return Response(
            {"detail": "OTP sent to email. Verify to complete registration."},
            status=status.HTTP_200_OK
        )


class VerifyOTPAndRegisterView(APIView):
    """
    Step 2: Finalize Registration.
    Accepts: JSON (Email, Code).
    Action: Verifies OTP -> Creates User -> Returns Token/User.
    """
    permission_classes = [permissions.AllowAny]
    serializer_class = VerifyOTPSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        data = serializer.validated_data
        
        # 1. Verify
        AuthService.verify_email_otp(
            email=data['email'], 
            code=data['code'], 
            purpose=OTPPurpose.REGISTRATION
        )
        
        # 2. Finalize (Move Pending -> Real User)
        user = AuthService.finalize_registration(email=data['email'])

        return Response(
            {
                "detail": "Registration successful.",
                "user": UserSerializer(user).data
            },
            status=status.HTTP_201_CREATED
        )

class ChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        
        AuthService.change_password(
            user=request.user, 
            new_password=serializer.validated_data['new_password']
        )
        
        return Response({"detail": "Password updated successfully."}, status=status.HTTP_200_OK)

from apps.users.serializers import ForgotPasswordInitSerializer, ForgotPasswordVerifySerializer

class ForgotPasswordInitView(APIView):
    """
    Initializes the forgot password flow by generating and emailing an OTP.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ForgotPasswordInitSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        email = serializer.validated_data['email']
        
        # Generate OTP
        code = AuthService.create_email_otp(email=email, purpose=OTPPurpose.PASSWORD_RESET)
        
        # Send OTP
        platform_name = (
            serializer.validated_data.get('platform_name')
            or request.data.get('platform_name')
            or request.headers.get('X-Platform-Name')
        )
        AuthService.send_email_otp(
            email=email,
            code=code,
            purpose=OTPPurpose.PASSWORD_RESET,
            platform_name=platform_name
        )
        
        return Response({"detail": "Password reset code sent to your email."}, status=status.HTTP_200_OK)

class ForgotPasswordVerifyView(APIView):
    """
    Verifies the OTP and updates the user's password.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ForgotPasswordVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        data = serializer.validated_data
        email = data['email']
        
        # 1. Verify OTP
        AuthService.verify_email_otp(
            email=email, 
            code=data['code'], 
            purpose=OTPPurpose.PASSWORD_RESET
        )
        
        # 2. Update Password
        from django.contrib.auth import get_user_model
        User = get_user_model()
        user = User.objects.get(email=email)
        
        AuthService.change_password(
            user=user, 
            new_password=data['new_password']
        )
        
        return Response({"detail": "Password has been successfully reset."}, status=status.HTTP_200_OK)


class StaffRegistrationRequestCreateView(APIView):
    permission_classes = [permissions.AllowAny]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    serializer_class = StaffRegistrationRequestCreateSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        tenant = data['resolved_tenant']
        password_hash = make_password(data['password'])
        profile_image = request.FILES.get('profile_image') or data.get('profile_image')
        staff_request = StaffRegistrationRequest.objects.create(
            tenant=tenant,
            email=data['email'],
            password_hash=password_hash,
            role=data['role'],
            first_name=data.get('first_name', ''),
            last_name=data.get('last_name', ''),
            nickname=data.get('nickname', ''),
            bio=data.get('bio', ''),
            profile_image=profile_image,
            phone_number=data.get('phone_number', ''),
            date_of_birth=data.get('date_of_birth'),
            gender=data.get('gender', ''),
            height=data.get('height'),
            weight=data.get('weight'),
            height_unit=data.get('height_unit', ''),
            weight_unit=data.get('weight_unit', ''),
            date_unit=data.get('date_unit', ''),
            address=data.get('address', ''),
            city=data.get('city', ''),
            country=data.get('country', ''),
            postal_code=data.get('postal_code', ''),
            emergency_contact_name=data.get('emergency_contact_name', ''),
            emergency_contact_phone=data.get('emergency_contact_phone', ''),
            specialization=data.get('specialization', ''),
            experience_years=data.get('experience_years'),
            certifications=data.get('certifications', ''),
            notes=data.get('notes', ''),
        )
        return Response(
            {
                "detail": "Staff registration request submitted successfully. Awaiting admin approval.",
                "request": StaffRegistrationRequestDetailSerializer(staff_request).data
            },
            status=status.HTTP_201_CREATED
        )


class StaffRegistrationStatusView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        email = request.query_params.get('email')
        request_id = request.query_params.get('request_id') or request.query_params.get('id')
        if not email and not request_id:
            return Response(
                {"detail": "Please provide an email or request_id to check status."},
                status=status.HTTP_400_BAD_REQUEST
            )
        qs = StaffRegistrationRequest.all_objects.select_related('tenant', 'reviewed_by', 'created_user')
        if request_id:
            qs = qs.filter(id=request_id)
        elif email:
            qs = qs.filter(email=email.lower().strip())
        record = qs.first()
        if not record:
            return Response(
                {"detail": "No staff registration request found matching the provided criteria."},
                status=status.HTTP_404_NOT_FOUND
            )
        return Response(StaffRegistrationRequestDetailSerializer(record).data, status=status.HTTP_200_OK)


class CanCreateUserProfile(permissions.BasePermission):
    """
    Enforces ManagerPermissionPolicy for `gym_manager` users on POST /api/v1/users/profiles/
    before serializer validation runs.
    """
    def has_permission(self, request, view):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False
        if user.is_superuser or user.is_staff or getattr(user, 'role', None) != UserRole.GYM_MANAGER:
            return True
        raw_role = ''
        if isinstance(request.data, dict):
            raw_role = str(request.data.get('role') or '').strip().lower()
        if raw_role == UserRole.CLIENT:
            return PermissionService.has_permission(user, 'staff_users', 'clients', 'create')
        if raw_role:
            return PermissionService.has_permission(user, 'staff_users', 'staff', 'create')
        return (
            PermissionService.has_permission(user, 'staff_users', 'clients', 'create')
            or PermissionService.has_permission(user, 'staff_users', 'staff', 'create')
        )


class CanAccessOrModifyUserProfile(permissions.BasePermission):
    """
    Enforces strict object-level ownership and RBAC on UserViewSet detail actions
    (retrieve, update, partial_update, destroy) to prevent cross-user IDOR.
    """
    message = 'You do not have permission to access or modify this user profile.'

    def has_object_permission(self, request, view, obj):
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated:
            return False

        # Platform Super Admins have full access
        if user.is_superuser or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN:
            return True

        # Enforce strict tenant boundary
        if getattr(user, 'tenant_id', None) != getattr(obj, 'tenant_id', None):
            return False

        actor_role = getattr(user, 'role', None)
        target_role = getattr(obj, 'role', None)
        action = getattr(view, 'action', None)
        is_self = (obj.id == user.id)

        if action == 'retrieve':
            if is_self:
                return True
            return actor_role in (
                UserRole.GYM_OWNER,
                UserRole.GYM_MANAGER,
                UserRole.TRAINER,
                UserRole.FRONT_DESK,
            )

        if action in ('update', 'partial_update'):
            if is_self:
                return True
            if actor_role == UserRole.GYM_OWNER:
                return target_role != UserRole.PLATFORM_ADMIN
            if actor_role == UserRole.GYM_MANAGER:
                if target_role in (UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN):
                    return False
                resource = 'clients' if target_role == UserRole.CLIENT else 'staff'
                return PermissionService.has_permission(user, 'staff_users', resource, 'edit')
            return False

        if action == 'destroy':
            if is_self or target_role == UserRole.PLATFORM_ADMIN:
                return False
            if actor_role == UserRole.GYM_OWNER:
                return True
            if actor_role == UserRole.GYM_MANAGER:
                if target_role == UserRole.GYM_OWNER:
                    return False
                resource = 'clients' if target_role == UserRole.CLIENT else 'staff'
                return PermissionService.has_permission(user, 'staff_users', resource, 'delete')
            return False

        return False


class StaffRegistrationRequestViewSet(viewsets.ModelViewSet):
    permission_classes = [IsOwnerOrManager]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser, parsers.JSONParser]
    serializer_class = StaffRegistrationRequestDetailSerializer
    http_method_names = ['get', 'post', 'delete', 'head', 'options']
    permission_app = 'staff_users'
    permission_resource = 'staff_requests'

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser or user.role == UserRole.PLATFORM_ADMIN:
            qs = StaffRegistrationRequest.all_objects.select_related('tenant', 'reviewed_by', 'created_user').all()
        else:
            qs = StaffRegistrationRequest.all_objects.filter(tenant=user.tenant).select_related('tenant', 'reviewed_by', 'created_user').all()
        status_param = self.request.query_params.get('status')
        if status_param and status_param != 'all':
            qs = qs.filter(status=status_param)
        role_param = self.request.query_params.get('role')
        if role_param:
            qs = qs.filter(role=role_param)
        search = self.request.query_params.get('search')
        if search:
            qs = qs.filter(
                models.Q(email__icontains=search) |
                models.Q(first_name__icontains=search) |
                models.Q(last_name__icontains=search)
            )
        return qs

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        request_obj = self.get_object()
        if request_obj.status == StaffRequestStatus.APPROVED:
            return Response({"detail": "This request has already been approved."}, status=status.HTTP_400_BAD_REQUEST)
        if User.objects.filter(email=request_obj.email).exists():
            return Response({"detail": "A user with this email already exists."}, status=status.HTTP_400_BAD_REQUEST)
        role = request.data.get('role') or request_obj.role
        raw_locs = []
        if request.data.get('location_ids'):
            raw_locs.extend(request.data['location_ids'])
        if request.data.get('location_id'):
            raw_locs.append(request.data['location_id'])
        if request.data.get('locations'):
            for item in request.data['locations']:
                if isinstance(item, dict) and 'id' in item:
                    raw_locs.append(item['id'])
                else:
                    raw_locs.append(item)
        clean_loc_ids = list(dict.fromkeys([str(l).strip() for l in raw_locs if l]))

        tenant_has_locs = True
        if request_obj.tenant:
            from apps.scheduling.models import Location
            from apps.core.tenants.context import bypass_tenant_isolation
            with bypass_tenant_isolation():
                tenant_has_locs = Location.all_objects.filter(tenant=request_obj.tenant).exists()

        if role == UserRole.GYM_MANAGER and not clean_loc_ids and tenant_has_locs:
            return Response(
                {"detail": "At least one location must be assigned when approving a Gym Manager.", "location_ids": ["This field is required for Gym Managers."]},
                status=status.HTTP_400_BAD_REQUEST
            )

        loc_objs = []
        if clean_loc_ids:
            from apps.scheduling.models import Location
            loc_objs = list(Location.objects.filter(id__in=clean_loc_ids, tenant=request_obj.tenant))
            if role == UserRole.GYM_MANAGER and not loc_objs:
                return Response(
                    {"detail": "At least one valid location belonging to this studio must be assigned to the Manager."},
                    status=status.HTTP_400_BAD_REQUEST
                )

        with transaction.atomic():
            user = User.objects.create(
                email=request_obj.email,
                password=request_obj.password_hash,
                role=role,
                tenant=request_obj.tenant,
                is_active=True,
            )
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.first_name = request_obj.first_name
            profile.last_name = request_obj.last_name
            profile.nickname = request_obj.nickname
            profile.bio = request_obj.bio
            profile.phone_number = request_obj.phone_number
            profile.date_of_birth = request_obj.date_of_birth
            profile.gender = request_obj.gender
            profile.height = request_obj.height
            profile.weight = request_obj.weight
            profile.height_unit = request_obj.height_unit
            profile.weight_unit = request_obj.weight_unit
            profile.date_unit = request_obj.date_unit
            profile.address = request_obj.address
            profile.city = request_obj.city
            profile.country = request_obj.country
            profile.postal_code = request_obj.postal_code
            profile.emergency_contact_name = request_obj.emergency_contact_name
            profile.emergency_contact_phone = request_obj.emergency_contact_phone
            if loc_objs:
                profile.primary_location = loc_objs[0]
            if request_obj.profile_image:
                profile.profile_image.save(request_obj.profile_image.name, request_obj.profile_image, save=False)
            profile.save()

            if loc_objs:
                from apps.scheduling.models import StaffLocation
                for loc in loc_objs:
                    StaffLocation.objects.get_or_create(staff=user, location=loc, tenant=request_obj.tenant)

            if role == UserRole.GYM_MANAGER:
                PermissionService.get_or_create_policy(manager=user, tenant=request_obj.tenant)
            request_obj.status = StaffRequestStatus.APPROVED
            request_obj.role = role
            request_obj.reviewed_by = request.user
            request_obj.reviewed_at = timezone.now()
            request_obj.created_user = user
            request_obj.save()
        return Response(
            {
                "detail": "Staff account approved successfully.",
                "user": UserSerializer(user).data,
                "request": StaffRegistrationRequestDetailSerializer(request_obj).data
            },
            status=status.HTTP_200_OK
        )

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        request_obj = self.get_object()
        if request_obj.status == StaffRequestStatus.APPROVED:
            return Response({"detail": "Cannot reject an already approved request."}, status=status.HTTP_400_BAD_REQUEST)
        reject_serializer = StaffRegistrationRequestRejectSerializer(data=request.data)
        reject_serializer.is_valid(raise_exception=True)
        reason = reject_serializer.validated_data.get('rejection_reason', '') or request.data.get('rejection_reason', '')
        request_obj.status = StaffRequestStatus.REJECTED
        request_obj.rejection_reason = reason
        request_obj.reviewed_by = request.user
        request_obj.reviewed_at = timezone.now()
        request_obj.save()
        return Response(
            {
                "detail": "Staff account request rejected.",
                "request": StaffRegistrationRequestDetailSerializer(request_obj).data
            },
            status=status.HTTP_200_OK
        )

