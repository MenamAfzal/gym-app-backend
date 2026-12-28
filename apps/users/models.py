"""
User Models
"""
from datetime import timezone
import hashlib
from django.contrib.auth.models import AbstractUser, BaseUserManager
from django.db import models
from django.utils.translation import gettext_lazy as _
from apps.core.tenants.models import Tenant
from core_models.mixins.uuid_mixin import UUIDMixin
from core_models.mixins.timestamps import TimestampMixin
from core_models.mixins.tenant_mixin import TenantMixin

class UserRole(models.TextChoices):
    """
    Role-based access control constants.
    """
    PLATFORM_ADMIN = 'platform_admin', _('Platform Admin')
    GYM_OWNER = 'gym_owner', _('Gym Owner')
    GYM_MANAGER = 'gym_manager', _('Gym Manager')
    FRONT_DESK = 'front_desk', _('Front Desk')
    TRAINER = 'trainer', _('Trainer')
    CLIENT = 'client', _('Client')
    AFFILIATE = 'affiliate', _('Affiliate')


class ClientLifecycleStatus(models.TextChoices):
    LEAD = 'lead', _('Lead')
    TRIAL = 'trial', _('Trial')
    ACTIVE = 'active', _('Active')
    AT_RISK = 'at_risk', _('At Risk')
    INACTIVE = 'inactive', _('Inactive')
    CHURNED = 'churned', _('Churned')


class UserManager(BaseUserManager):
    """Custom manager for email-based authentication."""
    
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError('The Email field must be set')
        email = self.normalize_email(email)
        # Force lower case for consistency
        email = email.lower()
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        extra_fields.setdefault('role', UserRole.PLATFORM_ADMIN)
        return self.create_user(email, password, **extra_fields)

class User(UUIDMixin, AbstractUser):
    """
    Custom User model supporting multi-tenancy and roles.
    Optimized for high-frequency Auth queries (minimal fields).
    """
    username = None  # Disabled
    email = models.EmailField(_('email address'), unique=True)
    
    # Tenant Link (Nullable only for Platform Admins)
    tenant = models.ForeignKey(
        Tenant, 
        on_delete=models.CASCADE, 
        related_name='users',
        null=True, 
        blank=True,
        db_index=True # Optimize lookups
    )

    role = models.CharField(
        max_length=20,
        choices=UserRole.choices,
        default=UserRole.CLIENT,
        db_index=True # Optimize permission checks
    )

    lifecycle_status = models.CharField(
        max_length=20,
        choices=ClientLifecycleStatus.choices,
        default=ClientLifecycleStatus.ACTIVE,
        db_index=True
    )
    lead_source = models.CharField(max_length=100, blank=True, default='')
    converted_at = models.DateTimeField(null=True, blank=True)
    reactivated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last timestamp when client transitioned from inactive/churned back to active"
    )
    tags = models.JSONField(default=list, blank=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = []

    objects = UserManager()

    class Meta:
        ordering = ['-date_joined']
        indexes = [
            models.Index(fields=['email', 'tenant']),
            models.Index(fields=['tenant', 'role', 'lifecycle_status'], name='user_tenant_role_status_idx'),
        ]

    def __str__(self):
        return f"{self.email} ({self.role})"

    @property
    def full_name(self):
        try:
            if hasattr(self, 'profile') and self.profile:
                name = f"{self.profile.first_name or ''} {self.profile.last_name or ''}".strip()
                if name:
                    return name
                if self.profile.nickname:
                    return self.profile.nickname
        except Exception:
            pass
        name = f"{self.first_name or ''} {self.last_name or ''}".strip()
        return name if name else self.email

    @property
    def fullname(self):
        return self.full_name

    def get_full_name(self):
        return self.full_name



class GenderChoices(models.TextChoices):
    """Gender options for user profiles."""
    MALE = 'male', _('Male')
    FEMALE = 'female', _('Female')
    OTHER = 'other', _('Other')
    PREFER_NOT_TO_SAY = 'prefer_not_to_say', _('Prefer not to say')


class UserProfile(UUIDMixin, TimestampMixin):
    """
    Extended user profile data.
    Separated from User model to keep auth sessions lightweight.
    """
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='profile'
    )
    
    # Isolation & Tracking
    primary_location = models.ForeignKey(
        'scheduling.Location',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='primary_clients',
        help_text="The main location this client belongs to. Used for data isolation."
    )
    assigned_trainer = models.ForeignKey(
        'users.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_client_profiles',
        limit_choices_to={'role__in': ['trainer', 'gym_owner', 'gym_manager']},
        help_text="Primary assigned personal trainer or coach"
    )
    
    # Basic Info
    nickname = models.CharField(max_length=50, blank=True)
    bio = models.TextField(blank=True, max_length=500)
    
    # Profile Image
    profile_image = models.ImageField(
        upload_to='profile_images/%Y/%m/',
        null=True,
        blank=True
    )
    
    # Referral Tracking
    referral_code = models.CharField(max_length=30, blank=True, null=True, db_index=True, help_text="Unique member referral code")
    referred_by = models.ForeignKey(
        'users.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='referred_member_profiles',
        help_text="Existing member who referred this client"
    )

    # PAR-Q Health Questionnaire Tracking
    parq_completed = models.BooleanField(default=False, help_text="Whether member has completed the PAR-Q health questionnaire")
    parq_completed_at = models.DateTimeField(null=True, blank=True, help_text="Timestamp when PAR-Q was completed")
    parq_notes = models.TextField(blank=True, default='', help_text="Optional PAR-Q notes or medical clearance details")

    # Staff Payroll
    hourly_rate = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Hourly pay rate for staff attendance payroll calculations"
    )

    # Personal Information
    first_name = models.CharField(max_length=100, blank=True, help_text="User's first name")
    last_name = models.CharField(max_length=100, blank=True, help_text="User's last name")
    phone_number = models.CharField(max_length=20, blank=True, help_text="Contact phone number")
    date_of_birth = models.DateField(null=True, blank=True, help_text="Date of birth")
    gender = models.CharField(
        max_length=20,
        choices=GenderChoices.choices,
        blank=True,
        help_text="Gender"
    )
    height = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="Height in cm")
    weight = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="Weight in kg")
    height_unit = models.CharField(max_length=50, blank=True, default='', help_text="Preferred height unit string (e.g. cm, ft)")
    weight_unit = models.CharField(max_length=50, blank=True, default='', help_text="Preferred weight unit string (e.g. kg, lbs)")
    date_unit = models.CharField(max_length=50, blank=True, default='', help_text="Preferred date format/unit string (e.g. DD/MM/YYYY)")
    
    # Workout level
    RX_LEVELS = [
        ('RX1', 'RX1'),
        ('RX2', 'RX2'),
        ('RX3', 'RX3'),
    ]
    level = models.CharField(
        max_length=10,
        choices=RX_LEVELS,
        default='RX1',
        help_text="The client's RX level (RX1, RX2, or RX3)"
    )
    
    # Address Information
    address = models.CharField(max_length=255, blank=True, help_text="Street address")
    city = models.CharField(max_length=100, blank=True, help_text="City")
    country = models.CharField(max_length=100, blank=True, help_text="Country")
    postal_code = models.CharField(max_length=20, blank=True, help_text="Postal/ZIP code")
    
    # Emergency Contact
    emergency_contact_name = models.CharField(
        max_length=100, 
        blank=True, 
        help_text="Emergency contact full name"
    )
    emergency_contact_phone = models.CharField(
        max_length=20, 
        blank=True, 
        help_text="Emergency contact phone number"
    )
    is_available_for_scheduling = models.BooleanField(
        default=False,
        help_text="Whether scheduling is available for this user/staff across apps"
    )
    preferred_language = models.CharField(
        max_length=16,
        blank=True,
        default='',
        db_index=True,
        help_text="User's preferred ISO language code (e.g., 'en', 'es', 'ar')"
    )

    def __str__(self):
        return f"Profile for {self.user.email}"


class OTPPurpose(models.TextChoices):
    REGISTRATION = "registration", "Registration"
    PASSWORD_RESET = "password_reset", "Password reset"
    CHECKOUT = "checkout", "Checkout"

class EmailOTP(models.Model):
    """
    Short-lived One Time Password for verification.
    """
    email = models.EmailField(db_index=True)
    otp_hash = models.CharField(max_length=128)
    purpose = models.CharField(max_length=32, choices=OTPPurpose.choices, default=OTPPurpose.REGISTRATION)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used = models.BooleanField(default=False)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=512, blank=True, default="")

    class Meta:
        indexes = [
            models.Index(fields=["email", "purpose"]),
            models.Index(fields=["expires_at"]),
        ]

    def is_expired(self):
        return timezone.now() >= self.expires_at

    @staticmethod
    def hash_code(code: str, salt: str = "") -> str:
        return hashlib.sha256(f"{salt}{code}".encode("utf-8")).hexdigest()

    def check_code(self, code: str, salt: str = "") -> bool:
        return self.otp_hash == self.hash_code(code, salt)


class PendingRegistration(models.Model):
    """
    Staging area for users who haven't verified OTP yet.
    Stores the Tenant reference to ensure the final user is created in the right context.
    """
    email = models.EmailField(unique=True)
    password_hash = models.CharField(max_length=128)
    role = models.CharField(max_length=20)
    
    # Tenant Context (Critical for your SaaS)
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='pending_registrations')

    # Basic Profile Fields
    nickname = models.CharField(max_length=50, blank=True)
    bio = models.TextField(max_length=500, blank=True)
    
    # Temporary Image Storage
    profile_image = models.ImageField(upload_to='pending_uploads/', null=True, blank=True)
    
    # Personal Information (mirrors UserProfile)
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    phone_number = models.CharField(max_length=20, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=20, choices=GenderChoices.choices, blank=True)
    height = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    weight = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    height_unit = models.CharField(max_length=50, blank=True, default='')
    weight_unit = models.CharField(max_length=50, blank=True, default='')
    date_unit = models.CharField(max_length=50, blank=True, default='')
    
    level = models.CharField(
        max_length=10,
        choices=[('RX1', 'RX1'), ('RX2', 'RX2'), ('RX3', 'RX3')],
        default='RX1'
    )
    
    # Address Information
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    
    # Emergency Contact
    emergency_contact_name = models.CharField(max_length=100, blank=True)
    emergency_contact_phone = models.CharField(max_length=20, blank=True)

    # Referral Tracking
    referral_code = models.CharField(max_length=50, blank=True, null=True, help_text="Referral code used during registration")

    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Pending: {self.email} for {self.tenant.subdomain}"


class ManagerPermissionPolicy(UUIDMixin, TimestampMixin, TenantMixin):
    manager = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='permission_policy',
        limit_choices_to={'role': UserRole.GYM_MANAGER}
    )
    permissions = models.JSONField(default=dict)
    has_full_access = models.BooleanField(default=False)

    class Meta:
        unique_together = ['tenant', 'manager']

    def __str__(self):
        return f"Permissions for {self.manager.email}"

    def has_permission(self, app: str, resource: str, action: str) -> bool:
        if self.has_full_access:
            return True
        app_perms = self.permissions.get(app, {})
        resource_perms = app_perms.get(resource, [])
        normalized_perms = {str(a).strip().lower() for a in resource_perms}
        return '*' in normalized_perms or str(action).strip().lower() in normalized_perms

    def has_any_app_permission(self, app: str) -> bool:
        if self.has_full_access:
            return True
        app_perms = self.permissions.get(app, {})
        return bool(app_perms)


class StaffRequestStatus(models.TextChoices):
    PENDING = 'pending', _('Pending')
    APPROVED = 'approved', _('Approved')
    REJECTED = 'rejected', _('Rejected')


class StaffRegistrationRequest(UUIDMixin, TimestampMixin, TenantMixin):
    email = models.EmailField(db_index=True)
    password_hash = models.CharField(max_length=128)
    role = models.CharField(
        max_length=20,
        choices=[
            (UserRole.TRAINER, 'Trainer'),
            (UserRole.GYM_MANAGER, 'Gym Manager'),
            (UserRole.FRONT_DESK, 'Front Desk'),
        ],
        default=UserRole.TRAINER
    )
    status = models.CharField(
        max_length=20,
        choices=StaffRequestStatus.choices,
        default=StaffRequestStatus.PENDING,
        db_index=True
    )
    first_name = models.CharField(max_length=100, blank=True)
    last_name = models.CharField(max_length=100, blank=True)
    nickname = models.CharField(max_length=50, blank=True)
    bio = models.TextField(max_length=500, blank=True)
    profile_image = models.ImageField(upload_to='staff_requests/%Y/%m/', null=True, blank=True)
    phone_number = models.CharField(max_length=20, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=20, choices=GenderChoices.choices, blank=True)
    height = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    weight = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    height_unit = models.CharField(max_length=50, blank=True, default='')
    weight_unit = models.CharField(max_length=50, blank=True, default='')
    date_unit = models.CharField(max_length=50, blank=True, default='')
    address = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, blank=True)
    postal_code = models.CharField(max_length=20, blank=True)
    emergency_contact_name = models.CharField(max_length=100, blank=True)
    emergency_contact_phone = models.CharField(max_length=20, blank=True)
    specialization = models.CharField(max_length=255, blank=True)
    experience_years = models.PositiveIntegerField(null=True, blank=True)
    certifications = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reviewed_staff_requests'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, default='')
    created_user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='staff_registration_request'
    )

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'status']),
            models.Index(fields=['email', 'tenant']),
        ]

    def __str__(self):
        return f"{self.email} ({self.role}) - {self.status}"


class TenantCustomerAccess(UUIDMixin, TimestampMixin):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='tenant_accesses'
    )
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='customer_accesses'
    )
    role = models.CharField(max_length=20, default=UserRole.CLIENT)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['user', 'tenant'], name='unique_user_tenant_access')
        ]
        indexes = [
            models.Index(fields=['user', 'tenant', 'is_active']),
        ]

    def __str__(self):
        return f"{self.user.email} -> {self.tenant.name} ({self.role})"
