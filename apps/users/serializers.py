"""
User Serializers
"""
from rest_framework import serializers, exceptions
from apps.users.models import (
    User, UserProfile, UserRole, OTPPurpose, GenderChoices,
    ManagerPermissionPolicy, StaffRegistrationRequest, StaffRequestStatus,
    TenantCustomerAccess
)
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer, TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from apps.core.tenants.models import Tenant
from apps.users.services import UserService

def _normalize_unit_aliases(data_dict: dict) -> dict:
    """
    Maps frontend unit key aliases (weightunit, weigthunit, heightunit, dateunit, camelCase)
    to canonical snake_case fields (weight_unit, height_unit, date_unit).
    """
    alias_groups = {
        'weight_unit': ('weightunit', 'weigthunit', 'weightUnit', 'weigthUnit', 'weight_unit', 'weigth_unit'),
        'height_unit': ('heightunit', 'heightUnit', 'height_unit'),
        'date_unit': ('dateunit', 'dateUnit', 'date_unit'),
    }
    for canonical, aliases in alias_groups.items():
        if data_dict.get(canonical) is None or data_dict.get(canonical) == '':
            for alias in aliases:
                if alias in data_dict and data_dict[alias] is not None:
                    data_dict[canonical] = data_dict[alias]
                    break
    return data_dict


def _serialize_referred_by_user(user):
    """
    Returns full referring user details dict for a client, or None if not referred.
    Checks UserProfile.referred_by first, with fallback to completed ClientReferral.
    """
    if not user:
        return None
    referrer = None
    prof = getattr(user, 'profile', None)
    if prof and getattr(prof, 'referred_by_id', None):
        referrer = prof.referred_by
    if referrer is None:
        try:
            from apps.rewards.models import ClientReferral, ReferralStatus
            ref_row = (
                ClientReferral.all_objects.filter(referee=user, status=ReferralStatus.COMPLETED)
                .select_related('referrer', 'referrer__profile')
                .first()
            )
            if ref_row and ref_row.referrer:
                referrer = ref_row.referrer
        except Exception:
            referrer = None
    if not referrer:
        return None
    r_prof = getattr(referrer, 'profile', None)
    first_name = (getattr(r_prof, 'first_name', '') if r_prof else '') or referrer.first_name or ''
    last_name = (getattr(r_prof, 'last_name', '') if r_prof else '') or referrer.last_name or ''
    full_name = f"{first_name} {last_name}".strip() or referrer.email
    return {
        "id": str(referrer.id),
        "email": referrer.email,
        "first_name": first_name,
        "last_name": last_name,
        "full_name": full_name,
        "nickname": getattr(r_prof, 'nickname', '') if r_prof else '',
        "referral_code": getattr(r_prof, 'referral_code', None) if r_prof else None,
    }


ASSIGNED_TRAINER_ALIASES = (
    'assigned_trainer',
    'assigned_trainer_id',
    'assignedTrainer',
    'assignedTrainerId',
    'dedicated_coach',
    'dedicated_coach_id',
    'dedicatedCoach',
    'dedicatedCoachId',
    'coach',
    'coach_id',
    'coachId',
    'trainer',
    'trainer_id',
    'trainerId',
)


def _normalize_assigned_trainer_aliases(data_dict: dict) -> dict:
    """
    Normalizes coach/trainer assignment aliases into canonical `assigned_trainer`
    and treats empty strings as None so unassigning works cleanly.
    """
    for alias in ASSIGNED_TRAINER_ALIASES:
        if alias in data_dict:
            raw_val = data_dict[alias]
            if isinstance(raw_val, dict):
                raw_val = raw_val.get('id')
            if raw_val == '':
                raw_val = None
            if 'assigned_trainer' not in data_dict or alias == 'assigned_trainer':
                data_dict['assigned_trainer'] = raw_val
            break
    return data_dict


def _resolve_assigned_trainer(user):
    """
    Returns the assigned coach/trainer User for a client, checking
    UserProfile.assigned_trainer first and falling back to StaffClientAssignment.
    """
    if not user:
        return None
    prof = getattr(user, 'profile', None)
    if prof and getattr(prof, 'assigned_trainer_id', None):
        return prof.assigned_trainer
    try:
        from apps.scheduling.models import StaffClientAssignment
        assignment = (
            StaffClientAssignment.all_objects.filter(client=user)
            .select_related('staff', 'staff__profile')
            .order_by('-created_at')
            .first()
        )
        if assignment and assignment.staff:
            return assignment.staff
    except Exception:
        pass
    return None


def _serialize_assigned_trainer(user):
    """
    Returns full assigned coach/trainer details dict for a client, or None if unassigned.
    """
    trainer = _resolve_assigned_trainer(user)
    if not trainer:
        return None
    t_prof = getattr(trainer, 'profile', None)
    first_name = (getattr(t_prof, 'first_name', '') if t_prof else '') or trainer.first_name or ''
    last_name = (getattr(t_prof, 'last_name', '') if t_prof else '') or trainer.last_name or ''
    nickname = (getattr(t_prof, 'nickname', '') if t_prof else '') or ''
    full_name = f"{first_name} {last_name}".strip() or nickname or trainer.email
    return {
        "id": str(trainer.id),
        "email": trainer.email,
        "role": trainer.role,
        "first_name": first_name,
        "last_name": last_name,
        "full_name": full_name,
        "name": full_name,
        "nickname": nickname,
    }


class UserProfileSerializer(serializers.ModelSerializer):
    """Serializer for user profile data with all extended fields."""
    referred_by_details = serializers.SerializerMethodField()
    assigned_trainer = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(), required=False, allow_null=True
    )
    assigned_trainer_details = serializers.SerializerMethodField()
    
    class Meta:
        model = UserProfile
        fields = [
            'nickname', 'bio', 'profile_image',
            # Personal Information
            'first_name', 'last_name', 'phone_number', 'date_of_birth', 'gender',
            'height', 'weight', 'height_unit', 'weight_unit', 'date_unit', 'level',
            # Address Information
            'address', 'city', 'country', 'postal_code',
            # Emergency Contact
            'emergency_contact_name', 'emergency_contact_phone',
            'is_available_for_scheduling',
            # Dedicated Coach / Trainer
            'assigned_trainer', 'assigned_trainer_details',
            # Referral, PAR-Q & Staff Payroll
            'referral_code', 'referred_by', 'referred_by_details',
            'parq_completed', 'parq_completed_at', 'parq_notes',
            'hourly_rate',
        ]
        read_only_fields = ['id', 'created_at', 'referral_code', 'referred_by_details', 'assigned_trainer_details']

    def get_referred_by_details(self, obj):
        return _serialize_referred_by_user(getattr(obj, 'user', None))

    def get_assigned_trainer_details(self, obj):
        return _serialize_assigned_trainer(getattr(obj, 'user', None))

    def validate_assigned_trainer(self, value):
        if value is None:
            return None
        if value.role not in [UserRole.TRAINER, UserRole.GYM_OWNER, UserRole.GYM_MANAGER]:
            raise serializers.ValidationError("Assigned coach must be a trainer, gym manager, or gym owner.")
        request = self.context.get('request')
        tenant = (
            getattr(request, 'tenant', None)
            or getattr(getattr(request, 'user', None), 'tenant', None)
            or getattr(getattr(self.instance, 'user', None), 'tenant', None)
        )
        if tenant and value.tenant_id != tenant.id:
            raise serializers.ValidationError("Assigned coach must belong to the same gym.")
        return value

    def to_internal_value(self, data):
        import uuid as _uuid
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        _normalize_unit_aliases(data_copy)
        _normalize_assigned_trainer_aliases(data_copy)

        # Normalize referral aliases: referred_by, referrer_id, referring_member_id -> referred_by_id or referral_code
        for alias in ('referred_by', 'referrer_id', 'referring_member_id'):
            raw_ref = data_copy.get(alias)
            if raw_ref not in (None, ''):
                raw_str = str(raw_ref).strip()
                try:
                    _uuid.UUID(raw_str)
                    if not data_copy.get('referred_by_id'):
                        data_copy['referred_by_id'] = raw_str
                except (ValueError, TypeError):
                    if not data_copy.get('referral_code'):
                        data_copy['referral_code'] = raw_str
                break

        return super().to_internal_value(data_copy)

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        rep['weightunit'] = rep.get('weight_unit', '') or ''
        rep['weigthunit'] = rep.get('weight_unit', '') or ''
        rep['heightunit'] = rep.get('height_unit', '') or ''
        rep['dateunit'] = rep.get('date_unit', '') or ''
        if not rep.get('assigned_trainer'):
            resolved = _resolve_assigned_trainer(getattr(instance, 'user', None))
            if resolved:
                rep['assigned_trainer'] = str(resolved.id)
        return rep

class UserSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer()
    assigned_locations = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'assigned_locations',
            'date_joined', 'last_login', 'is_active',
            'lifecycle_status', 'lead_source', 'tags',
        ]
        read_only_fields = ['id', 'email', 'role', 'assigned_locations', 'date_joined', 'last_login', 'is_active']

    def get_assigned_locations(self, obj):
        if not hasattr(obj, 'staff_locations'):
            return []
        try:
            return [
                {
                    "id": str(sl.location.id),
                    "name": sl.location.name,
                    "address": getattr(sl.location, 'address', '')
                }
                for sl in obj.staff_locations.select_related('location').all()
            ]
        except Exception:
            return []

class CreateUserSerializer(serializers.Serializer):
    """
    Input serializer for creating a new user.
    All profile fields are optional for backward compatibility.
    """
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    role = serializers.ChoiceField(choices=UserRole.choices, required=False, default=UserRole.CLIENT)
    tenant_id = serializers.UUIDField(required=False)
    
    # Location Assignment (Mandatory for Gym Managers)
    location_ids = serializers.ListField(child=serializers.UUIDField(), required=False, allow_empty=True)
    location_id = serializers.UUIDField(required=False, allow_null=True)
    locations = serializers.ListField(required=False, allow_empty=True)

    # Basic Profile Fields
    nickname = serializers.CharField(required=False, allow_blank=True)
    bio = serializers.CharField(required=False, allow_blank=True)
    profile_image = serializers.ImageField(required=False, allow_null=True)
    
    # Personal Information (all optional)
    first_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    last_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    phone_number = serializers.CharField(required=False, allow_blank=True, max_length=20)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    gender = serializers.ChoiceField(choices=GenderChoices.choices, required=False, allow_blank=True)
    height = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    weight = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    height_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    weight_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    date_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    level = serializers.ChoiceField(choices=[('RX1', 'RX1'), ('RX2', 'RX2'), ('RX3', 'RX3')], required=False, default='RX1')
    
    # Address Information (all optional)
    address = serializers.CharField(required=False, allow_blank=True, max_length=255)
    city = serializers.CharField(required=False, allow_blank=True, max_length=100)
    country = serializers.CharField(required=False, allow_blank=True, max_length=100)
    postal_code = serializers.CharField(required=False, allow_blank=True, max_length=20)
    
    # Emergency Contact (all optional)
    emergency_contact_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    emergency_contact_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)
    is_available_for_scheduling = serializers.BooleanField(required=False, default=False)

    # Referral Tracking & CRM / PAR-Q / Staff Fields
    referral_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    referred_by_id = serializers.UUIDField(required=False, allow_null=True)
    tags = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    lead_source = serializers.CharField(required=False, allow_blank=True, default='')
    lifecycle_status = serializers.CharField(required=False, allow_blank=True, default='')
    parq_completed = serializers.BooleanField(required=False, default=False)
    parq_notes = serializers.CharField(required=False, allow_blank=True, default='')
    hourly_rate = serializers.DecimalField(max_digits=8, decimal_places=2, required=False, allow_null=True)
    package_type_id = serializers.UUIDField(required=False, allow_null=True)

    def to_internal_value(self, data):
        import uuid as _uuid
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        _normalize_unit_aliases(data_copy)

        # Normalize referral aliases: referred_by, referrer_id, referring_member_id -> referred_by_id or referral_code
        for alias in ('referred_by', 'referrer_id', 'referring_member_id'):
            raw_ref = data_copy.get(alias)
            if raw_ref not in (None, ''):
                raw_str = str(raw_ref).strip()
                try:
                    _uuid.UUID(raw_str)
                    if not data_copy.get('referred_by_id'):
                        data_copy['referred_by_id'] = raw_str
                except (ValueError, TypeError):
                    if not data_copy.get('referral_code'):
                        data_copy['referral_code'] = raw_str
                break

        return super().to_internal_value(data_copy)

    def validate(self, attrs):
        """
        Cross-field validation. Mandatory location assignment for Gym Manager.
        """
        role = attrs.get('role')
        raw_locs = []
        if attrs.get('location_ids'):
            raw_locs.extend(attrs['location_ids'])
        if attrs.get('location_id'):
            raw_locs.append(attrs['location_id'])
        if attrs.get('locations'):
            for item in attrs['locations']:
                if isinstance(item, dict) and 'id' in item:
                    raw_locs.append(item['id'])
                else:
                    raw_locs.append(item)

        clean_loc_ids = list(dict.fromkeys([str(l).strip() for l in raw_locs if l]))

        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None) if request else None
        tenant_has_locs = True
        if tenant:
            from apps.scheduling.models import Location
            from apps.core.tenants.context import bypass_tenant_isolation
            with bypass_tenant_isolation():
                tenant_has_locs = Location.all_objects.filter(tenant=tenant).exists()

        if role == UserRole.GYM_MANAGER and not clean_loc_ids and tenant_has_locs:
            raise serializers.ValidationError({
                "location_ids": "At least one location must be assigned when creating a Manager."
            })

        attrs['location_ids'] = clean_loc_ids
        return attrs


class AddMemberSerializer(CreateUserSerializer):
    """
    Staff-facing serializer for adding a new gym member at reception or over the phone.
    Password is optional (auto-generated if omitted) and role defaults to 'client'.
    """
    password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    role = serializers.ChoiceField(choices=UserRole.choices, required=False, default=UserRole.CLIENT)
    
class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    """
    Customizes the JWT response to include user details and enforces tenant isolation.
    """
    tenant_id = serializers.UUIDField(required=False, allow_null=True)

    default_error_messages = {
        'no_active_account': 'Invalid email or password.'
    }

    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)

        # Add custom claims to the Access Token payload
        token['role'] = user.role
        token['email'] = user.email
        if user.tenant:
            token['tenant_id'] = str(user.tenant.id)
            token['tenant_name'] = user.tenant.name
        
        return token

    def validate(self, attrs): 
        email = attrs.get(self.username_field)
        password = attrs.get('password')
        if email and password:
            candidate = User.objects.filter(email__iexact=email).first()
            if candidate and candidate.check_password(password) and not candidate.is_active:
                raise exceptions.AuthenticationFailed(
                    "This account has been deactivated. Please contact your gym administrator to reactivate your account.",
                    code="account_deactivated"
                )

        # 1. Authenticate email + password credentials
        try:
            data = super().validate(attrs)
        except exceptions.AuthenticationFailed as exc:
            if getattr(exc, 'detail', None) and getattr(exc.detail, 'code', None) == 'no_active_account':
                raise exceptions.AuthenticationFailed(
                    "Invalid email or password.",
                    code="invalid_credentials"
                )
            raise

        # 2. Extract tenant_id from serializer attrs, request data, header, or context
        request = self.context.get('request')
        tenant_id = attrs.get('tenant_id')
        if not tenant_id and request:
            raw_tenant_id = request.data.get('tenant_id') or request.headers.get('X-Tenant-Id')
            if raw_tenant_id:
                try:
                    import uuid
                    tenant_id = uuid.UUID(str(raw_tenant_id))
                except (ValueError, AttributeError):
                    raise serializers.ValidationError({"tenant_id": "Invalid Tenant ID format."})
            elif hasattr(request, 'tenant') and request.tenant:
                tenant_id = getattr(request.tenant, 'id', None)

        # 3. Determine if user is Platform Admin
        is_platform_admin = (
            self.user.role == UserRole.PLATFORM_ADMIN
            or self.user.is_superuser
            or self.user.tenant is None
        )

        # 4. Enforce tenant match
        target_tenant = None
        if tenant_id:
            try:
                target_tenant = Tenant.objects.get(id=tenant_id)
            except (Tenant.DoesNotExist, ValueError):
                raise serializers.ValidationError({
                    "tenant_id": "Invalid Tenant ID or tenant not found."
                })

            if not target_tenant.is_active:
                raise serializers.ValidationError({
                    "detail": "This gym/tenant account is inactive."
                })

            if not is_platform_admin and self.user.tenant_id != target_tenant.id:
                has_access = self.user.tenant_accesses.filter(tenant=target_tenant, is_active=True).exists()
                if not has_access:
                    raise serializers.ValidationError({
                        "detail": "User credentials do not match the specified gym/tenant."
                    })
        else:
            if not is_platform_admin:
                raise serializers.ValidationError({
                    "tenant_id": "tenant_id is required to login."
                })

        data['user'] = {
            'id': str(self.user.id),
            'email': self.user.email,
            'role': self.user.role,
            'nickname': self.user.profile.nickname if hasattr(self.user, 'profile') and self.user.profile else "",
            'is_platform_admin': is_platform_admin
        }
        
        active_tenant = target_tenant if (target_tenant and not is_platform_admin) else self.user.tenant
        if active_tenant:
            data['user']['tenant_id'] = str(active_tenant.id)
            data['user']['tenant_name'] = active_tenant.name
            data['user']['tenant_subdomain'] = active_tenant.subdomain
            data['user']['is_available_for_scheduling'] = bool(getattr(active_tenant, 'is_available_for_scheduling', False))
        else:
            data['user']['is_available_for_scheduling'] = bool(
                getattr(self.user.profile, 'is_available_for_scheduling', False)
                if hasattr(self.user, 'profile') and self.user.profile else False
            )

        if target_tenant and target_tenant.id != getattr(self.user, 'tenant_id', None):
            refresh = self.get_token(self.user)
            refresh['tenant_id'] = str(target_tenant.id)
            refresh['tenant_name'] = target_tenant.name
            data['refresh'] = str(refresh)
            data['access'] = str(refresh.access_token)
            
        return data


class CustomTokenRefreshSerializer(TokenRefreshSerializer):
    """
    Custom TokenRefreshSerializer that verifies the user is still active in the database.
    If the user has been deactivated, refresh attempts are rejected.
    """
    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        user_id = refresh.payload.get(api_settings.USER_ID_CLAIM)
        if user_id:
            candidate = User.objects.filter(id=user_id).first()
            if candidate and not candidate.is_active:
                raise exceptions.AuthenticationFailed(
                    "This account has been deactivated. Please contact your gym administrator.",
                    code="user_inactive"
                )
        return super().validate(attrs)


class RegistrationInitSerializer(serializers.Serializer):
    """
    Step 1 Payload: Email, Pass, Tenant info, Profile Data.
    All profile fields are optional for flexible registration flows.
    """
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    role = serializers.ChoiceField(choices=UserRole.choices, required=False, default=UserRole.CLIENT)
    
    tenant_id = serializers.UUIDField(required=False)
    platform_name = serializers.CharField(required=False, allow_blank=True, default='')
    
    # Basic Profile Data (Collected upfront)
    nickname = serializers.CharField(required=False, allow_blank=True)
    bio = serializers.CharField(required=False, allow_blank=True)
    profile_image = serializers.ImageField(required=False)
    
    # Personal Information (all optional)
    first_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    last_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    phone_number = serializers.CharField(required=False, allow_blank=True, max_length=20)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    gender = serializers.ChoiceField(choices=GenderChoices.choices, required=False, allow_blank=True)
    height = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    weight = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    height_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    weight_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    date_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    
    # Address Information (all optional)
    address = serializers.CharField(required=False, allow_blank=True, max_length=255)
    city = serializers.CharField(required=False, allow_blank=True, max_length=100)
    country = serializers.CharField(required=False, allow_blank=True, max_length=100)
    postal_code = serializers.CharField(required=False, allow_blank=True, max_length=20)
    
    # Emergency Contact (all optional)
    emergency_contact_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    emergency_contact_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)

    # Location Assignment (Mandatory for Gym Managers)
    location_ids = serializers.ListField(child=serializers.UUIDField(), required=False, allow_empty=True)
    location_id = serializers.UUIDField(required=False, allow_null=True)
    locations = serializers.ListField(required=False, allow_empty=True)

    # Referral Tracking & CRM / PAR-Q / Staff Fields
    referral_code = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    referred_by_id = serializers.UUIDField(required=False, allow_null=True)
    tags = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    lead_source = serializers.CharField(required=False, allow_blank=True, default='')
    lifecycle_status = serializers.CharField(required=False, allow_blank=True, default='')
    parq_completed = serializers.BooleanField(required=False, default=False)
    parq_notes = serializers.CharField(required=False, allow_blank=True, default='')
    hourly_rate = serializers.DecimalField(max_digits=8, decimal_places=2, required=False, allow_null=True)
    package_type_id = serializers.UUIDField(required=False, allow_null=True)

    def to_internal_value(self, data):
        import uuid as _uuid
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        _normalize_unit_aliases(data_copy)

        # Normalize referral aliases: referred_by, referrer_id, referring_member_id -> referred_by_id or referral_code
        for alias in ('referred_by', 'referrer_id', 'referring_member_id'):
            raw_ref = data_copy.get(alias)
            if raw_ref not in (None, ''):
                raw_str = str(raw_ref).strip()
                try:
                    _uuid.UUID(raw_str)
                    if not data_copy.get('referred_by_id'):
                        data_copy['referred_by_id'] = raw_str
                except (ValueError, TypeError):
                    if not data_copy.get('referral_code'):
                        data_copy['referral_code'] = raw_str
                break

        return super().to_internal_value(data_copy)

    def validate_email(self, value):
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError("User with this email already exists.")
        return value

    def validate(self, attrs):
        # Resolve Tenant logic (Priority: ID > Subdomain)
        request = self.context.get('request')
        tenant_id = attrs.get('tenant_id')
        
        target_tenant = None
        
        if tenant_id:
            try:
                target_tenant = Tenant.objects.get(id=tenant_id)
            except Tenant.DoesNotExist:
                raise serializers.ValidationError({"tenant_id": "Invalid Tenant ID."})
        elif hasattr(request, 'tenant') and request.tenant:
            target_tenant = request.tenant
        
        if not target_tenant and attrs.get('role') != UserRole.PLATFORM_ADMIN:
            raise serializers.ValidationError("Tenant context required.")
            
        attrs['tenant'] = target_tenant

        role = attrs.get('role')
        raw_locs = []
        if attrs.get('location_ids'):
            raw_locs.extend(attrs['location_ids'])
        if attrs.get('location_id'):
            raw_locs.append(attrs['location_id'])
        if attrs.get('locations'):
            for item in attrs['locations']:
                if isinstance(item, dict) and 'id' in item:
                    raw_locs.append(item['id'])
                else:
                    raw_locs.append(item)

        clean_loc_ids = list(dict.fromkeys([str(l).strip() for l in raw_locs if l]))
        if role == UserRole.GYM_MANAGER and not clean_loc_ids:
            raise serializers.ValidationError({
                "location_ids": "At least one location must be assigned when creating a Manager."
            })
        attrs['location_ids'] = clean_loc_ids
        return attrs


class VerifyOTPSerializer(serializers.Serializer):
    """
    Step 2 Payload: Email + Code
    """
    email = serializers.EmailField()
    code = serializers.CharField(max_length=6, min_length=6)


class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(required=True)
    new_password = serializers.CharField(required=True, min_length=8)
    confirm_password = serializers.CharField(required=True)

    def validate(self, attrs):
        if attrs['new_password'] != attrs['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return attrs

    def validate_old_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError("Old password is incorrect.")
        return value
    

class UserSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(required=False)
    assigned_locations = serializers.SerializerMethodField()
    referred_by = serializers.SerializerMethodField()
    assigned_trainer = serializers.SerializerMethodField()
    assigned_trainer_details = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'assigned_locations',
            'assigned_trainer', 'assigned_trainer_details',
            'date_joined', 'last_login', 'is_active',
            'lifecycle_status', 'lead_source', 'tags', 'referred_by',
        ]
        read_only_fields = [
            'id', 'email', 'role', 'assigned_locations',
            'assigned_trainer', 'assigned_trainer_details',
            'date_joined', 'last_login', 'is_active', 'referred_by',
        ]

    def get_referred_by(self, obj):
        return _serialize_referred_by_user(obj)

    def get_assigned_trainer(self, obj):
        trainer = _resolve_assigned_trainer(obj)
        return str(trainer.id) if trainer else None

    def get_assigned_trainer_details(self, obj):
        return _serialize_assigned_trainer(obj)

    def get_assigned_locations(self, obj):
        if not hasattr(obj, 'staff_locations'):
            return []
        try:
            return [
                {
                    "id": str(sl.location.id),
                    "name": sl.location.name,
                    "address": getattr(sl.location, 'address', '')
                }
                for sl in obj.staff_locations.select_related('location').all()
            ]
        except Exception:
            return []

    def to_internal_value(self, data):
        """
        Allows flat top-level profile fields (e.g. weightunit, heightunit, dateunit, first_name, assigned_trainer, etc.)
        in addition to nested {"profile": {...}} payloads.
        """
        raw_dict = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        _normalize_unit_aliases(raw_dict)
        _normalize_assigned_trainer_aliases(raw_dict)

        profile_sub = dict(raw_dict.get('profile')) if isinstance(raw_dict.get('profile'), dict) else {}
        _normalize_unit_aliases(profile_sub)
        _normalize_assigned_trainer_aliases(profile_sub)

        profile_field_names = set(UserProfileSerializer.Meta.fields)
        for field_name in profile_field_names:
            if field_name in raw_dict and field_name not in profile_sub:
                profile_sub[field_name] = raw_dict[field_name]

        if profile_sub:
            raw_dict['profile'] = profile_sub

        return super().to_internal_value(raw_dict)

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        prof = rep.get('profile') or {}
        rep['weight_unit'] = prof.get('weight_unit', '') or ''
        rep['height_unit'] = prof.get('height_unit', '') or ''
        rep['date_unit'] = prof.get('date_unit', '') or ''
        rep['weightunit'] = prof.get('weight_unit', '') or ''
        rep['weigthunit'] = prof.get('weight_unit', '') or ''
        rep['heightunit'] = prof.get('height_unit', '') or ''
        rep['dateunit'] = prof.get('date_unit', '') or ''
        tenant = getattr(instance, 'tenant', None)
        if tenant is not None:
            rep['is_available_for_scheduling'] = bool(getattr(tenant, 'is_available_for_scheduling', False))
        else:
            rep['is_available_for_scheduling'] = bool(prof.get('is_available_for_scheduling', False))
        return rep

    def update(self, instance, validated_data):
        # Extract nested profile data
        profile_data = validated_data.pop('profile', {})
        if 'is_available_for_scheduling' in profile_data and getattr(instance, 'tenant', None) and getattr(instance, 'role', None) in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.PLATFORM_ADMIN]:
            tenant = instance.tenant
            sched_val = bool(profile_data['is_available_for_scheduling'])
            tenant.is_available_for_scheduling = sched_val
            tenant.save(update_fields=['is_available_for_scheduling'])
            try:
                from apps.scheduling.models import TenantBookingSettings
                TenantBookingSettings.objects.update_or_create(
                    tenant=tenant,
                    defaults={'is_available_for_scheduling': sched_val}
                )
            except Exception:
                pass
        
        # Delegate to Service Layer
        return UserService.update_user_profile(
            user=instance, 
            user_data=validated_data, 
            profile_data=profile_data
        )

class ForgotPasswordInitSerializer(serializers.Serializer):
    email = serializers.EmailField()
    platform_name = serializers.CharField(required=False, allow_blank=True, default='')

    def validate_email(self, value):
        from django.contrib.auth import get_user_model
        User = get_user_model()
        if not User.objects.filter(email=value).exists():
            raise serializers.ValidationError("No user found with this email address.")
        return value

class ForgotPasswordVerifySerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(max_length=6, min_length=6)
    new_password = serializers.CharField(required=True, min_length=8)


class ClientDetailedSchedulingSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    referred_by = serializers.SerializerMethodField()
    assigned_trainer = serializers.SerializerMethodField()
    assigned_trainer_details = serializers.SerializerMethodField()
    last_seen = serializers.SerializerMethodField()
    membership_status = serializers.SerializerMethodField()
    stats = serializers.SerializerMethodField()
    next_class_session = serializers.SerializerMethodField()
    previous_class_session = serializers.SerializerMethodField()
    next_appointment = serializers.SerializerMethodField()
    previous_appointment = serializers.SerializerMethodField()
    packages = serializers.SerializerMethodField()
    bookings = serializers.SerializerMethodField()
    appointments = serializers.SerializerMethodField()
    facility_access_logs = serializers.SerializerMethodField()
    waitlists = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'referred_by',
            'assigned_trainer', 'assigned_trainer_details',
            'date_joined', 'last_login', 'is_active',
            'lifecycle_status', 'lead_source', 'tags', 'last_seen', 'membership_status',
            'stats', 'next_class_session', 'previous_class_session',
            'next_appointment', 'previous_appointment', 'packages',
            'bookings', 'appointments', 'facility_access_logs', 'waitlists'
        ]
        read_only_fields = fields

    def get_referred_by(self, obj):
        return _serialize_referred_by_user(obj)

    def get_assigned_trainer(self, obj):
        trainer = _resolve_assigned_trainer(obj)
        return str(trainer.id) if trainer else None

    def get_assigned_trainer_details(self, obj):
        return _serialize_assigned_trainer(obj)

    def get_last_seen(self, obj):
        timestamps = []
        if obj.last_login:
            timestamps.append(obj.last_login)
        for log in getattr(obj, 'prefetched_logs', []):
            if log.checked_in_at:
                timestamps.append(log.checked_in_at)
        for b in getattr(obj, 'prefetched_bookings', []):
            if b.checked_in_at:
                timestamps.append(b.checked_in_at)
        return max(timestamps).isoformat() if timestamps else None

    def get_membership_status(self, obj):
        from django.utils import timezone
        now = timezone.now()
        pkgs = getattr(obj, 'prefetched_packages', list(obj.packages.all()))
        if not pkgs:
            return 'none'
        statuses = {p.status for p in pkgs}
        if any(p.status == 'active' and p.expires_at >= now for p in pkgs):
            return 'live'
        if 'frozen' in statuses:
            return 'frozen'
        if 'past_due' in statuses:
            return 'past_due'
        if 'canceled' in statuses:
            return 'cancelled'
        if all(p.expires_at < now for p in pkgs):
            return 'expired'
        return 'none'

    def get_stats(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_bookings = getattr(obj, 'prefetched_bookings', list(obj.bookings.all()))
        all_packages = getattr(obj, 'prefetched_packages', list(obj.packages.all()))
        all_appointments = getattr(obj, 'prefetched_appointments', list(obj.appointments.all()))
        all_logs = getattr(obj, 'prefetched_logs', list(obj.facility_access_logs.all()))
        
        total_classes_booked = sum(1 for b in all_bookings if b.status == 'booked')
        total_classes_attended = sum(1 for b in all_bookings if b.status in ['attended', 'checked_in'])
        total_classes_no_show = sum(1 for b in all_bookings if b.status == 'no_show')
        total_classes_cancelled = sum(1 for b in all_bookings if b.status == 'cancelled')
        
        total_packages_purchased = len(all_packages)
        total_active_packages = sum(1 for p in all_packages if p.credits_remaining > 0 and p.expires_at > now)
        total_active_credits_remaining = sum(p.credits_remaining for p in all_packages if p.credits_remaining > 0 and p.expires_at > now)
        
        total_appointments_booked = len(all_appointments)
        total_facility_visits = len(all_logs)
        
        return {
            "total_classes_booked": total_classes_booked,
            "total_classes_attended": total_classes_attended,
            "total_classes_no_show": total_classes_no_show,
            "total_classes_cancelled": total_classes_cancelled,
            "total_packages_purchased": total_packages_purchased,
            "total_active_packages": total_active_packages,
            "total_active_credits_remaining": total_active_credits_remaining,
            "total_appointments_booked": total_appointments_booked,
            "total_facility_visits": total_facility_visits
        }

    def get_next_class_session(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_bookings = getattr(obj, 'prefetched_bookings', list(obj.bookings.all()))
        upcoming = [b for b in all_bookings if b.status == 'booked' and b.session.start_at > now]
        if not upcoming:
            return None
        next_booking = min(upcoming, key=lambda b: b.session.start_at)
        s = next_booking.session
        return {
            "booking_id": str(next_booking.id),
            "session_id": str(s.id),
            "class_name": s.template.name,
            "start_at": s.start_at.isoformat(),
            "end_at": s.end_at.isoformat(),
            "location_name": s.template.location.name,
            "room_name": s.room.name if s.room else "",
            "staff_name": s.staff.profile.nickname if s.staff and hasattr(s.staff, 'profile') else (s.staff.email if s.staff else ""),
            "status": next_booking.status
        }

    def get_previous_class_session(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_bookings = getattr(obj, 'prefetched_bookings', list(obj.bookings.all()))
        past = [b for b in all_bookings if b.session.start_at <= now]
        if not past:
            return None
        prev_booking = max(past, key=lambda b: b.session.start_at)
        s = prev_booking.session
        return {
            "booking_id": str(prev_booking.id),
            "session_id": str(s.id),
            "class_name": s.template.name,
            "start_at": s.start_at.isoformat(),
            "end_at": s.end_at.isoformat(),
            "location_name": s.template.location.name,
            "room_name": s.room.name if s.room else "",
            "staff_name": s.staff.profile.nickname if s.staff and hasattr(s.staff, 'profile') else (s.staff.email if s.staff else ""),
            "status": prev_booking.status
        }

    def get_next_appointment(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_appointments = getattr(obj, 'prefetched_appointments', list(obj.appointments.all()))
        upcoming = [a for a in all_appointments if a.status == 'scheduled' and a.start_at > now]
        if not upcoming:
            return None
        next_appt = min(upcoming, key=lambda a: a.start_at)
        return {
            "appointment_id": str(next_appt.id),
            "provider_name": next_appt.provider.profile.nickname if next_appt.provider and hasattr(next_appt.provider, 'profile') else (next_appt.provider.email if next_appt.provider else ""),
            "start_at": next_appt.start_at.isoformat(),
            "end_at": next_appt.end_at.isoformat(),
            "location_name": next_appt.location.name,
            "room_name": next_appt.room.name if next_appt.room else "",
            "status": next_appt.status
        }

    def get_previous_appointment(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_appointments = getattr(obj, 'prefetched_appointments', list(obj.appointments.all()))
        past = [a for a in all_appointments if a.start_at <= now or a.status == 'completed']
        if not past:
            return None
        prev_appt = max(past, key=lambda a: a.start_at)
        return {
            "appointment_id": str(prev_appt.id),
            "provider_name": prev_appt.provider.profile.nickname if prev_appt.provider and hasattr(prev_appt.provider, 'profile') else (prev_appt.provider.email if prev_appt.provider else ""),
            "start_at": prev_appt.start_at.isoformat(),
            "end_at": prev_appt.end_at.isoformat(),
            "location_name": prev_appt.location.name,
            "room_name": prev_appt.room.name if prev_appt.room else "",
            "status": prev_appt.status
        }

    def get_packages(self, obj):
        all_packages = getattr(obj, 'prefetched_packages', list(obj.packages.all()))
        return [{
            "id": str(p.id),
            "package_type_id": str(p.package_type_id),
            "package_type_name": p.package_type.name,
            "service_type": getattr(p.package_type, 'service_type', ''),
            "status": p.status,
            "price": str(p.price) if p.price is not None else str(p.package_type.price),
            "referral_discount_amount": str(getattr(p, 'referral_discount_amount', 0) or 0),
            "credits_remaining": p.credits_remaining,
            "subtype_balances": [
                {
                    "class_subtype": str(sb.class_subtype_id),
                    "class_subtype_name": sb.class_subtype.name,
                    "credits_remaining": sb.credits_remaining,
                    "total_credits_allocated": sb.total_credits_allocated,
                }
                for sb in p.subtype_balances.select_related('class_subtype').all()
            ],
            "purchased_at": p.purchased_at.isoformat(),
            "expires_at": p.expires_at.isoformat(),
            "is_frozen": p.status == "frozen",
            "frozen_at": p.frozen_at.isoformat() if p.frozen_at else None,
            "freeze_end_date": p.freeze_end_date.isoformat() if p.freeze_end_date else None,
            "freeze_reason": p.freeze_reason if (p.status == "frozen" and p.freeze_reason) else None,
            "cancelled_at": p.cancelled_at.isoformat() if p.cancelled_at else None,
        } for p in all_packages]

    def get_bookings(self, obj):
        from django.utils import timezone
        now = timezone.now()
        all_bookings = getattr(obj, 'prefetched_bookings', list(obj.bookings.all()))
        all_bookings.sort(key=lambda b: b.session.start_at, reverse=True)
        return [{
            "id": str(b.id),
            "session_id": str(b.session.id),
            "class_name": b.session.template.name,
            "start_at": b.session.start_at.isoformat(),
            "end_at": b.session.end_at.isoformat(),
            "location_name": b.session.template.location.name,
            "room_name": b.session.room.name if b.session.room else "",
            "staff_name": b.session.staff.profile.nickname if b.session.staff and hasattr(b.session.staff, 'profile') else (b.session.staff.email if b.session.staff else ""),
            "status": b.status,
            "session_status": 'completed' if (b.session.status == 'scheduled' and ((b.session.end_at and b.session.end_at <= now) or (not b.session.end_at and b.session.start_at and b.session.start_at <= now))) else b.session.status,
            "join_mode": b.join_mode,
            "music_preference": b.music_preference,
            "checked_in_at": b.checked_in_at.isoformat() if b.checked_in_at else None
        } for b in all_bookings]

    def get_appointments(self, obj):
        from django.utils import timezone
        now = timezone.now()
        all_appointments = getattr(obj, 'prefetched_appointments', list(obj.appointments.all()))
        all_appointments.sort(key=lambda a: a.start_at, reverse=True)
        return [{
            "id": str(a.id),
            "provider_name": a.provider.profile.nickname if a.provider and hasattr(a.provider, 'profile') else (a.provider.email if a.provider else ""),
            "start_at": a.start_at.isoformat(),
            "end_at": a.end_at.isoformat(),
            "location_name": a.location.name,
            "room_name": a.room.name if a.room else "",
            "status": 'completed' if (a.status == 'scheduled' and ((a.end_at and a.end_at <= now) or (not a.end_at and a.start_at and a.start_at <= now))) else a.status
        } for a in all_appointments]

    def get_facility_access_logs(self, obj):
        all_logs = getattr(obj, 'prefetched_logs', list(obj.facility_access_logs.all()))
        all_logs.sort(key=lambda log: log.checked_in_at, reverse=True)
        return [{
            "id": str(log.id),
            "location_name": log.location.name,
            "checked_in_at": log.checked_in_at.isoformat(),
            "checked_out_at": log.checked_out_at.isoformat() if log.checked_out_at else None
        } for log in all_logs]

    def get_waitlists(self, obj):
        all_waitlists = getattr(obj, 'prefetched_waitlists', list(obj.waitlists.all()))
        all_waitlists.sort(key=lambda w: w.created_at, reverse=True)
        return [{
            "id": str(w.id),
            "session_id": str(w.session.id),
            "class_name": w.session.template.name,
            "start_at": w.session.start_at.isoformat(),
            "position": w.position,
            "status": w.status,
            "offered_at": w.offered_at.isoformat() if w.offered_at else None,
            "expires_at": w.expires_at.isoformat() if w.expires_at else None
        } for w in all_waitlists]


class StaffDetailedSchedulingSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    stats = serializers.SerializerMethodField()
    next_class_session = serializers.SerializerMethodField()
    previous_class_session = serializers.SerializerMethodField()
    next_appointment = serializers.SerializerMethodField()
    previous_appointment = serializers.SerializerMethodField()
    locations = serializers.SerializerMethodField()
    availabilities = serializers.SerializerMethodField()
    assigned_clients = serializers.SerializerMethodField()
    recent_classes_led = serializers.SerializerMethodField()
    recent_appointments = serializers.SerializerMethodField()
    substitute_requests_raised = serializers.SerializerMethodField()
    substitute_requests_accepted = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'date_joined', 'is_active',
            'stats', 'next_class_session', 'previous_class_session',
            'next_appointment', 'previous_appointment', 'locations',
            'availabilities', 'assigned_clients', 'recent_classes_led',
            'recent_appointments', 'substitute_requests_raised', 'substitute_requests_accepted'
        ]
        read_only_fields = fields

    def get_stats(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_sessions = getattr(obj, 'prefetched_sessions', list(obj.sessions.all()))
        all_appointments = getattr(obj, 'prefetched_provider_appointments', list(obj.provider_appointments.all()))
        all_clients = getattr(obj, 'prefetched_assigned_clients', list(obj.assigned_client_relations.all()))
        all_raised_subs = getattr(obj, 'prefetched_raised_subs', list(obj.requested_substitutes.all()))
        all_accepted_subs = getattr(obj, 'prefetched_accepted_subs', list(obj.accepted_substitutes.all()))
        
        total_upcoming_classes = sum(1 for s in all_sessions if s.status == 'scheduled' and s.start_at > now)
        total_past_classes = sum(1 for s in all_sessions if s.start_at <= now)
        
        total_minutes = sum(s.template.duration_min for s in all_sessions if s.start_at <= now and s.status in ['scheduled', 'completed'])
        total_hours_taught = float(total_minutes) / 60.0
        
        total_private_appointments = len(all_appointments)
        total_assigned_clients = len(all_clients)
        total_substitute_requests_raised = len(all_raised_subs)
        total_substitute_requests_accepted = len(all_accepted_subs)
        
        return {
            "total_upcoming_classes": total_upcoming_classes,
            "total_past_classes": total_past_classes,
            "total_hours_taught": round(total_hours_taught, 2),
            "total_private_appointments": total_private_appointments,
            "total_assigned_clients": total_assigned_clients,
            "total_substitute_requests_raised": total_substitute_requests_raised,
            "total_substitute_requests_accepted": total_substitute_requests_accepted
        }

    def get_next_class_session(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_sessions = getattr(obj, 'prefetched_sessions', list(obj.sessions.all()))
        upcoming = [s for s in all_sessions if s.status == 'scheduled' and s.start_at > now]
        if not upcoming:
            return None
        next_session = min(upcoming, key=lambda s: s.start_at)
        return {
            "session_id": str(next_session.id),
            "class_name": next_session.template.name,
            "start_at": next_session.start_at.isoformat(),
            "end_at": next_session.end_at.isoformat(),
            "location_name": next_session.template.location.name,
            "room_name": next_session.room.name if next_session.room else "",
            "status": next_session.status
        }

    def get_previous_class_session(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_sessions = getattr(obj, 'prefetched_sessions', list(obj.sessions.all()))
        past = [s for s in all_sessions if s.start_at <= now or s.status == 'completed']
        if not past:
            return None
        prev_session = max(past, key=lambda s: s.start_at)
        s_status = 'completed' if (prev_session.status == 'scheduled' and ((prev_session.end_at and prev_session.end_at <= now) or (not prev_session.end_at and prev_session.start_at and prev_session.start_at <= now))) else prev_session.status
        return {
            "session_id": str(prev_session.id),
            "class_name": prev_session.template.name,
            "start_at": prev_session.start_at.isoformat(),
            "end_at": prev_session.end_at.isoformat(),
            "location_name": prev_session.template.location.name,
            "room_name": prev_session.room.name if prev_session.room else "",
            "status": s_status
        }

    def get_next_appointment(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_appointments = getattr(obj, 'prefetched_provider_appointments', list(obj.provider_appointments.all()))
        upcoming = [a for a in all_appointments if a.status == 'scheduled' and a.start_at > now]
        if not upcoming:
            return None
        next_appt = min(upcoming, key=lambda a: a.start_at)
        return {
            "appointment_id": str(next_appt.id),
            "client_email": next_appt.client.email,
            "client_name": next_appt.client.profile.nickname if hasattr(next_appt.client, 'profile') and next_appt.client.profile.nickname else next_appt.client.email,
            "start_at": next_appt.start_at.isoformat(),
            "end_at": next_appt.end_at.isoformat(),
            "location_name": next_appt.location.name,
            "room_name": next_appt.room.name if next_appt.room else "",
            "status": next_appt.status
        }

    def get_previous_appointment(self, obj):
        from django.utils import timezone
        now = timezone.now()
        
        all_appointments = getattr(obj, 'prefetched_provider_appointments', list(obj.provider_appointments.all()))
        past = [a for a in all_appointments if a.start_at <= now or a.status == 'completed']
        if not past:
            return None
        prev_appt = max(past, key=lambda a: a.start_at)
        a_status = 'completed' if (prev_appt.status == 'scheduled' and ((prev_appt.end_at and prev_appt.end_at <= now) or (not prev_appt.end_at and prev_appt.start_at and prev_appt.start_at <= now))) else prev_appt.status
        return {
            "appointment_id": str(prev_appt.id),
            "client_email": prev_appt.client.email,
            "client_name": prev_appt.client.profile.nickname if hasattr(prev_appt.client, 'profile') and prev_appt.client.profile.nickname else prev_appt.client.email,
            "start_at": prev_appt.start_at.isoformat(),
            "end_at": prev_appt.end_at.isoformat(),
            "location_name": prev_appt.location.name,
            "room_name": prev_appt.room.name if prev_appt.room else "",
            "status": a_status
        }

    def get_locations(self, obj):
        all_staff_locations = getattr(obj, 'prefetched_staff_locations', list(obj.staff_locations.all()))
        return [{
            "id": str(sl.location.id),
            "name": sl.location.name,
            "address": sl.location.address
        } for sl in all_staff_locations]

    def get_availabilities(self, obj):
        all_availabilities = getattr(obj, 'prefetched_availabilities', list(obj.availabilities.all()))
        return [{
            "id": str(a.id),
            "location": str(a.location_id) if getattr(a, 'location_id', None) else None,
            "location_name": a.location.name if getattr(a, 'location', None) else None,
            "weekday_or_date": a.weekday_or_date,
            "start_time": a.start_time.isoformat() if hasattr(a.start_time, 'isoformat') else str(a.start_time),
            "end_time": a.end_time.isoformat() if hasattr(a.end_time, 'isoformat') else str(a.end_time),
            "is_blackout": a.is_blackout
        } for a in all_availabilities]

    def get_assigned_clients(self, obj):
        all_clients = getattr(obj, 'prefetched_assigned_clients', list(obj.assigned_client_relations.all()))
        return [{
            "assignment_id": str(ac.id),
            "client_id": str(ac.client.id),
            "client_email": ac.client.email,
            "client_name": ac.client.profile.nickname if hasattr(ac.client, 'profile') and ac.client.profile.nickname else ac.client.email
        } for ac in all_clients]

    def get_recent_classes_led(self, obj):
        from django.utils import timezone
        now = timezone.now()
        all_sessions = getattr(obj, 'prefetched_sessions', list(obj.sessions.all()))
        all_sessions.sort(key=lambda s: s.start_at, reverse=True)
        return [{
            "session_id": str(s.id),
            "class_name": s.template.name,
            "start_at": s.start_at.isoformat(),
            "end_at": s.end_at.isoformat(),
            "location_name": s.template.location.name,
            "room_name": s.room.name if s.room else "",
            "status": 'completed' if (s.status == 'scheduled' and ((s.end_at and s.end_at <= now) or (not s.end_at and s.start_at and s.start_at <= now))) else s.status,
            "capacity": s.capacity
        } for s in all_sessions[:20]]

    def get_recent_appointments(self, obj):
        from django.utils import timezone
        now = timezone.now()
        all_appointments = getattr(obj, 'prefetched_provider_appointments', list(obj.provider_appointments.all()))
        all_appointments.sort(key=lambda a: a.start_at, reverse=True)
        return [{
            "id": str(a.id),
            "client_email": a.client.email,
            "client_name": a.client.profile.nickname if hasattr(a.client, 'profile') and a.client.profile.nickname else a.client.email,
            "start_at": a.start_at.isoformat(),
            "end_at": a.end_at.isoformat(),
            "location_name": a.location.name,
            "room_name": a.room.name if a.room else "",
            "status": 'completed' if (a.status == 'scheduled' and ((a.end_at and a.end_at <= now) or (not a.end_at and a.start_at and a.start_at <= now))) else a.status
        } for a in all_appointments[:20]]

    def get_substitute_requests_raised(self, obj):
        all_raised_subs = getattr(obj, 'prefetched_raised_subs', list(obj.requested_substitutes.all()))
        all_raised_subs.sort(key=lambda sr: sr.created_at, reverse=True)
        return [{
            "id": str(sr.id),
            "session_id": str(sr.session.id),
            "class_name": sr.session.template.name,
            "start_at": sr.session.start_at.isoformat(),
            "status": sr.status,
            "accepted_by_staff_email": sr.accepted_by_staff.email if sr.accepted_by_staff else None
        } for sr in all_raised_subs]

    def get_substitute_requests_accepted(self, obj):
        all_accepted_subs = getattr(obj, 'prefetched_accepted_subs', list(obj.accepted_substitutes.all()))
        all_accepted_subs.sort(key=lambda sr: sr.created_at, reverse=True)
        return [{
            "id": str(sr.id),
            "session_id": str(sr.session.id),
            "class_name": sr.session.template.name,
            "start_at": sr.session.start_at.isoformat(),
            "status": sr.status,
            "requested_by_staff_email": sr.requested_by_staff.email
        } for sr in all_accepted_subs]


class ClientDetailedNutritionSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    stats = serializers.SerializerMethodField()
    meal_logs = serializers.SerializerMethodField()
    water_intakes = serializers.SerializerMethodField()
    drink_nutrients = serializers.SerializerMethodField()
    custom_beverages = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'date_joined', 'is_active',
            'stats', 'meal_logs', 'water_intakes', 'drink_nutrients', 'custom_beverages'
        ]
        read_only_fields = fields

    def get_stats(self, obj):
        # Fetch nutrition goals & daily progress
        goals = getattr(obj, 'prefetched_goals', list(obj.nutrition_goals.all()))
        progress = getattr(obj, 'prefetched_progress', list(obj.daily_progress.all()))
        
        active_goal = next((g for g in goals if g.is_active), None)
        if not active_goal:
            try:
                from apps.nutritionX.default_goals import ensure_default_nutritionx_goal
                active_goal = ensure_default_nutritionx_goal(obj)
            except Exception:
                active_goal = None
        active_goal_data = {
            "water_intake_goal_ml": active_goal.water_intake_goal_ml if active_goal else None,
            "calories_goal_kcal": active_goal.calories_goal_kcal if active_goal else None,
            "protein_goal_g": active_goal.protein_goal_g if active_goal else None,
            "carbs_goal_g": active_goal.carbs_goal_g if active_goal else None,
            "fat_goal_g": active_goal.fat_goal_g if active_goal else None,
        }
        
        # Calculate daily averages
        total_days = len(progress)
        if total_days > 0:
            avg_water = sum(p.water_consumed_ml for p in progress) / total_days
            avg_calories = sum(p.calories_consumed_kcal for p in progress) / total_days
            avg_protein = sum(p.protein_consumed_g for p in progress) / total_days
            avg_carbs = sum(p.carbs_consumed_g for p in progress) / total_days
            avg_fat = sum(p.fat_consumed_g for p in progress) / total_days
        else:
            avg_water = avg_calories = avg_protein = avg_carbs = avg_fat = 0.0

        return {
            "active_goal": active_goal_data,
            "averages": {
                "average_daily_water_intake_ml": round(avg_water, 2),
                "average_daily_calories_kcal": round(avg_calories, 2),
                "average_daily_protein_g": round(avg_protein, 2),
                "average_daily_carbs_g": round(avg_carbs, 2),
                "average_daily_fat_g": round(avg_fat, 2),
            },
            "total_days_logged": total_days
        }

    def get_meal_logs(self, obj):
        meals = getattr(obj, 'prefetched_meals', list(obj.meal_logs.all()))
        meals.sort(key=lambda m: m.date, reverse=True)
        return [{
            "id": str(m.id),
            "meal_type": m.meal_type,
            "date": m.date.isoformat(),
            "foods": [{
                "id": str(f.id),
                "food_name": f.food_name,
                "serving_qty": f.serving_qty,
                "serving_unit": f.serving_unit,
                "serving_weight_grams": f.serving_weight_grams,
                "calories": f.calories,
                "protein": f.protein,
                "carbs": f.carbs,
                "fat": f.fat,
                "sodium": f.sodium,
                "sugars": f.sugars,
                "dietary_fiber": f.dietary_fiber,
                "image": f.image
            } for f in getattr(m, 'prefetched_foods', list(m.foods.all()))]
        } for m in meals]

    def get_water_intakes(self, obj):
        waters = getattr(obj, 'prefetched_waters', list(obj.water_intakes.all()))
        waters.sort(key=lambda w: w.date, reverse=True)
        return [{
            "id": str(w.id),
            "date": w.date.isoformat(),
            "amount_ml": w.amount_ml
        } for w in waters]

    def get_drink_nutrients(self, obj):
        drinks = getattr(obj, 'prefetched_drinks', list(obj.nutrients.all()))
        drinks.sort(key=lambda d: d.date, reverse=True)
        return [{
            "id": str(d.id),
            "name": d.name,
            "drink_take_ml": d.drink_take_ml,
            "calories": d.calories,
            "date": d.date.isoformat()
        } for d in drinks]

    def get_custom_beverages(self, obj):
        bevs = getattr(obj, 'prefetched_beverages', list(obj.custom_beverages.all()))
        return [{
            "id": str(b.id),
            "name": b.name,
            "type": b.type,
            "image": b.image
        } for b in bevs]


class ClientDetailedReflectionSerializer(serializers.ModelSerializer):
    profile = UserProfileSerializer(read_only=True)
    stats = serializers.SerializerMethodField()
    daily_reflections = serializers.SerializerMethodField()
    cycle_logs = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'role', 'profile', 'date_joined', 'is_active',
            'stats', 'daily_reflections', 'cycle_logs'
        ]
        read_only_fields = fields

    def get_stats(self, obj):
        reflections = getattr(obj, 'prefetched_reflections', list(obj.reflections.all()))
        cycles = getattr(obj, 'prefetched_cycles', list(obj.cycles.all()))
        
        # Calculate mood/sleep/stress stats
        sleep_scores = []
        stress_levels = []
        moods = []
        
        for r in reflections:
            if hasattr(r, 'morning') and r.morning and r.morning.sleep_quality is not None:
                sleep_scores.append(r.morning.sleep_quality)
            if hasattr(r, 'morning') and r.morning and r.morning.mood:
                moods.append(r.morning.mood)
            if hasattr(r, 'evening') and r.evening and r.evening.stress_level is not None:
                stress_levels.append(r.evening.stress_level)
                
        avg_sleep = sum(sleep_scores) / len(sleep_scores) if sleep_scores else 0.0
        avg_stress = sum(stress_levels) / len(stress_levels) if stress_levels else 0.0
        
        from collections import Counter
        most_common_mood = Counter(moods).most_common(1)[0][0] if moods else None
        
        active_cycle = cycles[0] if cycles else None
        active_cycle_data = {
            "last_period_start_date": active_cycle.last_period_start_date.isoformat() if active_cycle else None,
            "cycle_length_days": active_cycle.cycle_length_days if active_cycle else None,
            "period_duration_days": active_cycle.period_duration_days if active_cycle else None
        }
        
        return {
            "average_sleep_quality": round(avg_sleep, 2),
            "average_stress_level": round(avg_stress, 2),
            "most_common_mood": most_common_mood,
            "active_menstrual_cycle": active_cycle_data,
            "total_reflections_logged": len(reflections)
        }

    def get_daily_reflections(self, obj):
        reflections = getattr(obj, 'prefetched_reflections', list(obj.reflections.all()))
        reflections.sort(key=lambda r: r.date, reverse=True)
        
        result = []
        for r in reflections:
            # Morning Log
            morning_data = None
            if hasattr(r, 'morning') and r.morning:
                morning_data = {
                    "mood": r.morning.mood,
                    "sleep_quality": r.morning.sleep_quality,
                    "affirmation": r.morning.affirmation,
                    "gratitude": [r.morning.gratitude_1, r.morning.gratitude_2, r.morning.gratitude_3],
                    "focus_selections": [{
                        "focus_name": s.focus.name,
                        "action_plan": s.action_plan
                    } for s in getattr(r.morning, 'prefetched_selections', list(r.morning.focus_selections.all()))]
                }
                
            # Evening Log
            evening_data = None
            if hasattr(r, 'evening') and r.evening:
                evening_data = {
                    "stress_level": r.evening.stress_level,
                    "mood_after": r.evening.mood_after,
                    "highlights": [r.evening.highlight_1, r.evening.highlight_2, r.evening.highlight_3],
                    "lesson": r.evening.lesson,
                    "focus_reflections": [{
                        "focus_name": f.focus.name,
                        "effort": f.effort,
                        "improvement": f.improvement
                    } for f in getattr(r.evening, 'prefetched_reflections', list(r.evening.focus_reflections.all()))]
                }
                
            result.append({
                "id": str(r.id),
                "date": r.date.isoformat(),
                "morning": morning_data,
                "evening": evening_data
            })
        return result

    def get_cycle_logs(self, obj):
        logs = getattr(obj, 'prefetched_cycle_logs', list(obj.cycle_logs.all()))
        logs.sort(key=lambda l: l.date, reverse=True)
        return [{
            "id": str(l.id),
            "date": l.date.isoformat(),
            "notes": l.notes,
            "flow_intensity": l.flow_intensity,
            "symptoms": [s.name for s in getattr(l, 'prefetched_symptoms', list(l.symptoms.all()))]
        } for l in logs]


class ManagerPermissionPolicySerializer(serializers.ModelSerializer):
    manager_email = serializers.EmailField(source='manager.email', read_only=True)

    class Meta:
        model = ManagerPermissionPolicy
        fields = ['id', 'manager', 'manager_email', 'has_full_access', 'permissions', 'created_at', 'updated_at']
        read_only_fields = ['id', 'manager_email', 'created_at', 'updated_at']

    def validate_permissions(self, value):
        from apps.core.permissions_catalog import sanitize_permissions
        return sanitize_permissions(value)


class StaffRegistrationRequestCreateSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True, min_length=8)
    role = serializers.ChoiceField(
        choices=[
            (UserRole.TRAINER, 'Trainer'),
            (UserRole.GYM_MANAGER, 'Gym Manager'),
            (UserRole.FRONT_DESK, 'Front Desk'),
        ],
        default=UserRole.TRAINER
    )
    tenant_id = serializers.UUIDField(required=False)
    first_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    last_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    nickname = serializers.CharField(required=False, allow_blank=True, max_length=50)
    bio = serializers.CharField(required=False, allow_blank=True, max_length=500)
    profile_image = serializers.ImageField(required=False, allow_null=True)
    phone_number = serializers.CharField(required=False, allow_blank=True, max_length=20)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    gender = serializers.ChoiceField(choices=GenderChoices.choices, required=False, allow_blank=True)
    height = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    weight = serializers.DecimalField(max_digits=5, decimal_places=2, required=False, allow_null=True)
    height_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    weight_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    date_unit = serializers.CharField(required=False, allow_blank=True, max_length=50, default='')
    address = serializers.CharField(required=False, allow_blank=True, max_length=255)
    city = serializers.CharField(required=False, allow_blank=True, max_length=100)
    country = serializers.CharField(required=False, allow_blank=True, max_length=100)
    postal_code = serializers.CharField(required=False, allow_blank=True, max_length=20)
    emergency_contact_name = serializers.CharField(required=False, allow_blank=True, max_length=100)
    emergency_contact_phone = serializers.CharField(required=False, allow_blank=True, max_length=20)
    specialization = serializers.CharField(required=False, allow_blank=True, max_length=255)
    experience_years = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    certifications = serializers.CharField(required=False, allow_blank=True)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate_email(self, value):
        normalized = value.lower().strip()
        if User.objects.filter(email=normalized).exists():
            raise serializers.ValidationError("A user with this email already exists.")
        return normalized

    def validate(self, attrs):
        request = self.context.get('request')
        tenant = None
        if 'tenant_id' in attrs:
            try:
                tenant = Tenant.objects.get(id=attrs['tenant_id'])
            except Tenant.DoesNotExist:
                raise serializers.ValidationError({'tenant_id': 'Invalid tenant_id.'})
        elif request:
            if hasattr(request, 'tenant') and request.tenant:
                tenant = request.tenant
            else:
                header_id = request.headers.get('X-Tenant-Id') or request.headers.get('X-Tenant-ID')
                if header_id:
                    try:
                        tenant = Tenant.objects.get(id=header_id)
                    except Exception:
                        pass
        if not tenant:
            raise serializers.ValidationError({'tenant': 'Valid tenant context is required.'})
        attrs['resolved_tenant'] = tenant

        email = attrs.get('email')
        if StaffRegistrationRequest.all_objects.filter(email=email, tenant=tenant, status=StaffRequestStatus.PENDING).exists():
            raise serializers.ValidationError({'email': 'A pending registration request already exists for this email.'})
        return attrs


class StaffRegistrationRequestDetailSerializer(serializers.ModelSerializer):
    tenant_id = serializers.UUIDField(source='tenant.id', read_only=True)
    tenant_name = serializers.CharField(source='tenant.name', read_only=True)
    reviewed_by_email = serializers.EmailField(source='reviewed_by.email', read_only=True)
    created_user_id = serializers.UUIDField(source='created_user.id', read_only=True)

    class Meta:
        model = StaffRegistrationRequest
        fields = [
            'id', 'tenant_id', 'tenant_name', 'email', 'role', 'status',
            'first_name', 'last_name', 'nickname', 'bio', 'profile_image',
            'phone_number', 'date_of_birth', 'gender', 'height', 'weight',
            'height_unit', 'weight_unit', 'date_unit',
            'address', 'city', 'country', 'postal_code',
            'emergency_contact_name', 'emergency_contact_phone',
            'specialization', 'experience_years', 'certifications', 'notes',
            'reviewed_by', 'reviewed_by_email', 'reviewed_at', 'rejection_reason',
            'created_user_id', 'created_at', 'updated_at'
        ]
        read_only_fields = fields


class StaffRegistrationRequestRejectSerializer(serializers.Serializer):
    rejection_reason = serializers.CharField(required=False, allow_blank=True, default='')


class StaffRegistrationRequestApproveSerializer(serializers.Serializer):
    role = serializers.ChoiceField(
        choices=[
            (UserRole.TRAINER, 'Trainer'),
            (UserRole.GYM_MANAGER, 'Gym Manager'),
            (UserRole.FRONT_DESK, 'Front Desk'),
        ],
        required=False
    )
    location_ids = serializers.ListField(child=serializers.UUIDField(), required=False, allow_empty=True)
    location_id = serializers.UUIDField(required=False, allow_null=True)
    locations = serializers.ListField(required=False, allow_empty=True)

    def validate(self, attrs):
        role = attrs.get('role')
        raw_locs = []
        if attrs.get('location_ids'):
            raw_locs.extend(attrs['location_ids'])
        if attrs.get('location_id'):
            raw_locs.append(attrs['location_id'])
        if attrs.get('locations'):
            for item in attrs['locations']:
                if isinstance(item, dict) and 'id' in item:
                    raw_locs.append(item['id'])
                else:
                    raw_locs.append(item)

        clean_loc_ids = list(dict.fromkeys([str(l).strip() for l in raw_locs if l]))
        request = self.context.get('request')
        tenant = getattr(request, 'tenant', None) if request else None
        tenant_has_locs = True
        if tenant:
            from apps.scheduling.models import Location
            from apps.core.tenants.context import bypass_tenant_isolation
            with bypass_tenant_isolation():
                tenant_has_locs = Location.all_objects.filter(tenant=tenant).exists()

        if role == UserRole.GYM_MANAGER and not clean_loc_ids and tenant_has_locs:
            raise serializers.ValidationError({
                "location_ids": "At least one location must be assigned when approving a Gym Manager."
            })
        attrs['location_ids'] = clean_loc_ids
        return attrs