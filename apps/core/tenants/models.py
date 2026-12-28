"""
Tenant and Subscription Models

This module contains all models related to multi-tenancy, subscription plans,
features, and entitlements. These models form the backbone of the multi-tenant
SaaS architecture.
"""
from django.db import models
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.core.validators import MinValueValidator
from core_models.mixins.uuid_mixin import UUIDMixin
from core_models.mixins.timestamps import TimestampMixin


class Tenant(UUIDMixin, TimestampMixin):
    """
    Represents a gym organization (tenant) in the multi-tenant system.
    Each tenant is isolated and has its own subdomain.
    """
    name = models.CharField(max_length=255, help_text="Organization name")
    subdomain = models.SlugField(
        max_length=100, 
        unique=True, 
        help_text="Unique subdomain (e.g., 'gym1' in gym1.example.com)"
    )
    logo = models.ImageField(
        upload_to='tenant_logos/',
        blank=True,
        null=True,
        help_text="Gym/Tenant logo image"
    )
    branding = models.JSONField(
        default=dict, 
        blank=True,
        help_text="Custom branding configuration (logo, colors, etc.)"
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this tenant is active"
    )
    is_available_for_scheduling = models.BooleanField(
        default=False,
        help_text="Whether scheduling is available across apps for this gym/tenant"
    )
    currency = models.CharField(
        max_length=3,
        default='usd',
        db_index=True,
        help_text="Primary operating currency for the gym"
    )
    default_language = models.CharField(
        max_length=16,
        blank=True,
        default='',
        db_index=True,
        help_text="Default ISO language code for this gym (e.g., 'en', 'es', 'ar')"
    )

    stripe_customer_id = models.CharField(
        max_length=255, 
        blank=True, 
        null=True, 
        db_index=True,
        help_text="Stripe Customer ID (cus_...)"
    )
    stripe_account_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        db_index=True,
        help_text="Stripe Connect Account ID (acct_...)"
    )

    referred_by = models.ForeignKey(
        'self', 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name='referrals',
        help_text="Which tenant referred this tenant"
    )
    affiliate = models.ForeignKey(
        'AffiliatePartner',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='referred_tenants',
        help_text="External affiliate partner who referred this gym tenant"
    )

    class Meta:
        ordering = ['name']
        verbose_name = 'Tenant'
        verbose_name_plural = 'Tenants'

    def __str__(self):
        return f"{self.name} ({self.subdomain})"

    def save(self, *args, **kwargs):
        if self.currency:
            self.currency = str(self.currency).strip().lower()
        is_new = self._state.adding
        old_currency = None
        if not is_new and self.pk:
            old_currency = Tenant.objects.filter(pk=self.pk).values_list('currency', flat=True).first()
        super().save(*args, **kwargs)
        if not is_new and old_currency and self.currency != old_currency:
            try:
                from apps.payments.models import TenantCheckoutConfig
                TenantCheckoutConfig.objects.filter(tenant=self).exclude(currency=self.currency).update(currency=self.currency)
                from apps.payments.stripe_package_service import StripePackageService
                StripePackageService.sync_all_tenant_packages_to_stripe(self, currency=self.currency)
            except Exception:
                pass


class Plan(UUIDMixin, TimestampMixin):
    """
    Subscription plan that can be assigned to tenants.
    Examples: Basic, Pro, Enterprise
    """
    name = models.CharField(max_length=100, help_text="Plan name")
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        validators=[MinValueValidator(0)],
        help_text="Monthly price"
    )
    billing_cycle = models.CharField(
        max_length=20,
        choices=[
            ('monthly', 'Monthly'),
            ('quarterly', 'Quarterly'),
            ('yearly', 'Yearly'),
        ],
        default='monthly',
        help_text="Billing frequency"
    )
    is_public = models.BooleanField(
        default=True,
        help_text="Whether this plan is publicly available"
    )

    stripe_price_id = models.CharField(
        max_length=255, 
        blank=True, 
        null=True,
        help_text="Stripe Price ID (price_...)"
    )

    class Meta:
        ordering = ['price']
        verbose_name = 'Plan'
        verbose_name_plural = 'Plans'

    def __str__(self):
        return f"{self.name} (${self.price}/{self.billing_cycle})"


class Feature(UUIDMixin, TimestampMixin):
    """
    Feature that can be enabled/limited for plans and tenants.
    Examples: max_members, api_access, custom_branding
    """
    key = models.CharField(
        max_length=100,
        unique=True,
        help_text="Unique feature identifier (e.g., 'max_members')"
    )
    description = models.TextField(
        blank=True,
        help_text="Human-readable description of this feature"
    )
    data_type = models.CharField(
        max_length=20,
        choices=[
            ('bool', 'Boolean'),
            ('int', 'Integer'),
            ('string', 'String'),
        ],
        default='bool',
        help_text="Data type for feature value"
    )

    class Meta:
        ordering = ['key']
        verbose_name = 'Feature'
        verbose_name_plural = 'Features'

    def __str__(self):
        return f"{self.key} ({self.data_type})"


class PlanEntitlement(UUIDMixin, TimestampMixin):
    """
    Defines which features are included in a plan and their values.
    Example: Basic plan has max_members=100
    """
    plan = models.ForeignKey(
        Plan,
        on_delete=models.CASCADE,
        related_name='entitlements',
        help_text="Plan this entitlement belongs to"
    )
    feature = models.ForeignKey(
        Feature,
        on_delete=models.CASCADE,
        related_name='plan_entitlements',
        help_text="Feature being entitled"
    )
    value = models.JSONField(
        help_text="Feature value (format depends on feature data_type)"
    )

    class Meta:
        ordering = ['plan', 'feature']
        unique_together = [['plan', 'feature']]
        verbose_name = 'Plan Entitlement'
        verbose_name_plural = 'Plan Entitlements'

    def __str__(self):
        return f"{self.plan.name} - {self.feature.key}: {self.value}"


class TenantSubscription(UUIDMixin, TimestampMixin):
    """
    Active subscription linking a tenant to a plan.
    Tracks subscription status and date range.
    """
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='subscriptions',
        help_text="Tenant with this subscription"
    )
    plan = models.ForeignKey(
        Plan,
        on_delete=models.PROTECT,
        related_name='subscriptions',
        help_text="Subscribed plan"
    )
    status = models.CharField(
        max_length=20,
        choices=[
            ('active', 'Active'),
            ('past_due', 'Past Due'),
            ('canceled', 'Canceled'),
        ],
        default='active',
        help_text="Current subscription status"
    )
    started_at = models.DateTimeField(
        help_text="When subscription started"
    )
    ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When subscription ends/renews"
    )
    trial_ends_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the free trial ends, if applicable"
    )

    stripe_subscription_id = models.CharField(
        max_length=255, 
        blank=True, 
        null=True,
        db_index=True,
        help_text="Stripe Subscription ID (sub_...)"
    )

    class Meta:
        ordering = ['-started_at']
        verbose_name = 'Tenant Subscription'
        verbose_name_plural = 'Tenant Subscriptions'

    def __str__(self):
        return f"{self.tenant.name} - {self.plan.name} ({self.status})"


class TenantEntitlementOverride(UUIDMixin, TimestampMixin):
    """
    Custom feature override for a specific tenant.
    Allows tenant-specific customization beyond their plan.
    Example: Give a tenant unlimited members even on a Basic plan.
    """
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='entitlement_overrides',
        help_text="Tenant receiving the override"
    )
    feature = models.ForeignKey(
        Feature,
        on_delete=models.CASCADE,
        related_name='tenant_overrides',
        help_text="Feature being overridden"
    )
    value = models.JSONField(
        help_text="Override value (format depends on feature data_type)"
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this override expires (null for permanent)"
    )

    class Meta:
        ordering = ['tenant', 'feature']
        unique_together = [['tenant', 'feature']]
        verbose_name = 'Tenant Entitlement Override'
        verbose_name_plural = 'Tenant Entitlement Overrides'

    def __str__(self):
        return f"{self.tenant.name} - {self.feature.key}: {self.value}"


class ReferralReward(UUIDMixin, TimestampMixin):
    """
    Tracks commission rewards earned by a tenant for referring another tenant.
    """
    referrer = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='earned_referral_rewards',
        help_text="The tenant who referred and earned the reward"
    )
    referred_tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='referred_by_rewards',
        help_text="The tenant who was referred"
    )
    subscription = models.ForeignKey(
        'TenantSubscription',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='referral_rewards',
        help_text="The core subscription that triggered this reward"
    )
    billing_subscription = models.ForeignKey(
        'payments.TenantBillingSubscription',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='referral_rewards',
        help_text="The feature billing subscription that triggered this reward"
    )
    reward_amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text="The reward amount earned (e.g. commission)"
    )
    status = models.CharField(
        max_length=20,
        choices=[
            ('pending', 'Pending'),
            ('paid', 'Paid'),
            ('void', 'Void'),
        ],
        default='pending',
        help_text="Status of the reward payout"
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Referral Reward'
        verbose_name_plural = 'Referral Rewards'
        unique_together = [('referrer', 'referred_tenant')]

    def __str__(self):
        return f"Reward for {self.referrer.name} referring {self.referred_tenant.name}: ${self.reward_amount}"


class AffiliatePartner(UUIDMixin, TimestampMixin):
    """
    Represents an external partner/affiliate who refers gym tenants to the platform.
    External affiliates are non-gym users earning recurring points for referring gym owners.
    """
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='affiliate_partner',
        help_text="The external user account for this affiliate"
    )
    code = models.CharField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Unique referral code/slug (e.g. 'alexfit', 'AFF-89AB12CD')"
    )
    company_name = models.CharField(
        max_length=150,
        blank=True,
        default="",
        help_text="Company or brand name"
    )
    website_or_social = models.URLField(
        blank=True,
        default="",
        help_text="Website, blog, or primary social link"
    )
    points_balance = models.PositiveIntegerField(
        default=0,
        help_text="Current available reward points"
    )
    lifetime_points_earned = models.PositiveIntegerField(
        default=0,
        help_text="Total historical points earned"
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this affiliate is active"
    )
    metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Flexible metadata (e.g. promotional channels, notes)"
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Affiliate Partner'
        verbose_name_plural = 'Affiliate Partners'

    def __str__(self):
        return f"{self.user.email} ({self.code}) - {self.points_balance} pts"


class AffiliatePointsTransaction(UUIDMixin, TimestampMixin):
    """
    Immutable audit ledger of points awarded to or deducted from an affiliate.
    """
    class TransactionType(models.TextChoices):
        INITIAL_SUBSCRIPTION = 'initial_subscription', _('Initial Subscription')
        SUBSCRIPTION_RENEWAL = 'subscription_renewal', _('Subscription Renewal')
        MANUAL_ADJUSTMENT = 'manual_adjustment', _('Manual Adjustment')

    affiliate = models.ForeignKey(
        AffiliatePartner,
        on_delete=models.CASCADE,
        related_name='point_transactions',
        help_text="Affiliate who owns this transaction"
    )
    tenant = models.ForeignKey(
        'Tenant',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='affiliate_point_transactions',
        help_text="The gym tenant that triggered this points event"
    )
    subscription = models.ForeignKey(
        'TenantSubscription',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='affiliate_point_transactions',
        help_text="The tenant subscription linked to this points event"
    )
    points = models.IntegerField(
        help_text="Points awarded (positive) or deducted (negative)"
    )
    transaction_type = models.CharField(
        max_length=30,
        choices=TransactionType.choices,
        default=TransactionType.INITIAL_SUBSCRIPTION,
        db_index=True
    )
    description = models.CharField(
        max_length=255,
        help_text="Human-readable ledger description"
    )
    metadata = models.JSONField(
        default=dict,
        blank=True
    )

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Affiliate Points Transaction'
        verbose_name_plural = 'Affiliate Points Transactions'

    def __str__(self):
        sign = "+" if self.points >= 0 else ""
        return f"{self.affiliate.code}: {sign}{self.points} pts ({self.transaction_type})"


class GymDataBackup(UUIDMixin, TimestampMixin):
    class TriggerType(models.TextChoices):
        WEEKLY = 'weekly', 'Weekly Scheduled'
        MANUAL = 'manual', 'Manual'
        PRE_DELETION = 'pre_deletion', 'Pre-Deletion Safety'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Pending'
        PROCESSING = 'processing', 'Processing'
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='data_backups')
    trigger_type = models.CharField(max_length=20, choices=TriggerType.choices, default=TriggerType.MANUAL, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    file = models.FileField(upload_to='gym_backups/%Y/%m/', null=True, blank=True)
    file_size_bytes = models.BigIntegerField(default=0)
    record_counts = models.JSONField(default=dict, blank=True)
    triggered_by = models.ForeignKey(
        'users.User', on_delete=models.SET_NULL, null=True, blank=True, related_name='triggered_gym_backups'
    )
    completed_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'trigger_type', 'created_at'], name='core_bk_tenant_type_idx'),
        ]

    def __str__(self):
        return f"Backup {self.id} ({self.tenant.name} - {self.trigger_type} - {self.status})"


class TenantDataRetentionPolicy(UUIDMixin, TimestampMixin):
    tenant = models.OneToOneField(Tenant, on_delete=models.CASCADE, related_name='data_retention_policy')
    is_enabled = models.BooleanField(default=True)
    default_retention_days = models.PositiveIntegerField(default=90)
    category_retention_days = models.JSONField(default=dict, blank=True)
    keep_weekly_backups_count = models.PositiveIntegerField(default=4)
    pre_deletion_backup_enabled = models.BooleanField(default=True)
    next_deletion_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_deletion_at = models.DateTimeField(null=True, blank=True)
    reminders_sent = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = 'Tenant Data Retention Policy'
        verbose_name_plural = 'Tenant Data Retention Policies'

    def get_retention_days(self, category: str) -> int:
        overrides = self.category_retention_days or {}
        if category in overrides and overrides[category] is not None:
            try:
                val = int(overrides[category])
                if val > 0:
                    return val
            except (ValueError, TypeError):
                pass
        return max(1, int(self.default_retention_days or 90))

    @classmethod
    def get_or_create_for_tenant(cls, tenant):
        from datetime import timedelta
        policy, created = cls.objects.get_or_create(
            tenant=tenant,
            defaults={'next_deletion_at': timezone.now() + timedelta(days=90)},
        )
        if not policy.next_deletion_at:
            policy.next_deletion_at = timezone.now() + timedelta(days=policy.default_retention_days or 90)
            policy.save(update_fields=['next_deletion_at', 'updated_at'])
        return policy

    def __str__(self):
        return f"Retention Policy: {self.tenant.name} ({self.default_retention_days}d)"


class DataRetentionDeletionLog(UUIDMixin, TimestampMixin):
    class Status(models.TextChoices):
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'

    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE, related_name='retention_deletion_logs')
    policy = models.ForeignKey(TenantDataRetentionPolicy, on_delete=models.SET_NULL, null=True, blank=True, related_name='deletion_logs')
    safety_backup = models.ForeignKey(GymDataBackup, on_delete=models.SET_NULL, null=True, blank=True, related_name='deletion_logs')
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.COMPLETED)
    deleted_counts = models.JSONField(default=dict, blank=True)
    total_deleted = models.PositiveIntegerField(default=0)
    executed_at = models.DateTimeField(default=timezone.now)
    error_message = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-executed_at']

    def __str__(self):
        return f"DeletionLog {self.tenant.name} ({self.total_deleted} deleted)"


def _generate_onboarding_reference_id() -> str:
    import secrets
    return f"FVX-{secrets.token_hex(4).upper()}"


class ClientOnboardingSubmission(UUIDMixin, TimestampMixin):
    """
    Stores FitVerx Client Onboarding questionnaire submissions (all 9 sections / 46 questions).
    Public no-auth CRUD: gym owners receive a short `reference_id` (e.g. FVX-8A3F9B2C) and UUID `id`
    to retrieve or update their submission later, and Platform Admin can list/search by gym name.
    """

    class OnboardingStatus(models.TextChoices):
        SUBMITTED = 'submitted', 'Submitted'
        IN_REVIEW = 'in_review', 'In Review'
        IN_PROGRESS = 'in_progress', 'In Progress'
        COMPLETED = 'completed', 'Completed'

    class ContactMethod(models.TextChoices):
        WHATSAPP = 'whatsapp', 'WhatsApp'
        EMAIL = 'email', 'Email'
        PHONE_CALL = 'phone_call', 'Phone call'
        OTHER = 'other', 'Other'

    class YesNotYet(models.TextChoices):
        YES = 'yes', 'Yes'
        NOT_YET = 'not_yet', 'Not yet'

    class YesNoNotSure(models.TextChoices):
        YES = 'yes', 'Yes'
        NO = 'no', 'No'
        NOT_SURE = 'not_sure', 'Not sure'

    class SocialAccountsChoice(models.TextChoices):
        YES = 'yes', 'Yes'
        NO = 'no', 'No'
        ONLY_ONE = 'only_one', 'Only one of them'

    class ThirdPartyAccountManagement(models.TextChoices):
        SELF_MANAGED = 'self_managed', 'I will purchase and manage the accounts myself'
        FITVERX_MANAGED = 'fitverx_managed', 'I want FitVerx to purchase and configure the accounts for me'

    # Tracking & Admin
    reference_id = models.CharField(
        max_length=20,
        unique=True,
        db_index=True,
        editable=False,
        default=_generate_onboarding_reference_id,
        help_text="Short reference ID given to the gym owner (e.g. FVX-8A3F9B2C)",
    )
    status = models.CharField(
        max_length=20,
        choices=OnboardingStatus.choices,
        default=OnboardingStatus.SUBMITTED,
        db_index=True,
    )
    admin_notes = models.TextField(blank=True, default='')

    # Section 1: Client and business information (Q1 - Q10)
    full_name = models.CharField(max_length=255)
    business_owner_name = models.CharField(max_length=255, blank=True, default='')
    contact_number = models.CharField(max_length=50, blank=True, default='')
    email = models.EmailField(db_index=True)
    country = models.CharField(max_length=100, blank=True, default='')
    business_name = models.CharField(max_length=255, db_index=True, help_text="Gym, company, or brand name")
    business_type = models.CharField(max_length=255, blank=True, default='')
    expected_clients_count = models.CharField(max_length=100, blank=True, default='')
    preferred_contact_method = models.CharField(
        max_length=30, choices=ContactMethod.choices, blank=True, default=''
    )
    preferred_contact_details = models.CharField(max_length=255, blank=True, default='')

    # Section 2: Brand and app information (Q11 - Q18)
    brand_name = models.CharField(max_length=255, blank=True, default='', db_index=True)
    client_app_name = models.CharField(max_length=255, blank=True, default='')
    staff_app_name = models.CharField(max_length=255, blank=True, default='')
    has_existing_logo = models.BooleanField(null=True, blank=True)
    logo_file = models.FileField(upload_to='onboarding_logos/%Y/%m/', null=True, blank=True)
    logo_url = models.URLField(max_length=500, blank=True, default='')
    has_preferred_brand_colors = models.BooleanField(null=True, blank=True)
    primary_color = models.CharField(max_length=50, blank=True, default='')
    secondary_color = models.CharField(max_length=50, blank=True, default='')
    other_branding_preferences = models.TextField(blank=True, default='')

    # Section 3: Dedicated email account for FitVerx (Q19 - Q21)
    has_dedicated_email = models.CharField(max_length=20, choices=YesNotYet.choices, blank=True, default='')
    dedicated_email_address = models.EmailField(blank=True, default='')
    dedicated_email_ready_for_access = models.CharField(max_length=20, choices=YesNotYet.choices, blank=True, default='')

    # Section 4: Website information (Q22 - Q28)
    has_website = models.BooleanField(null=True, blank=True)
    website_url = models.URLField(max_length=500, blank=True, default='')
    has_website_source_code_access = models.CharField(max_length=20, choices=YesNoNotSure.choices, blank=True, default='')
    wants_fitverx_to_build_website = models.BooleanField(null=True, blank=True)
    desired_website_type = models.TextField(blank=True, default='')
    example_websites_or_references = models.TextField(blank=True, default='')
    desired_website_features = models.TextField(blank=True, default='')

    # Section 5: App Store and Google Play publishing (Q29 - Q31)
    has_apple_developer_account = models.BooleanField(null=True, blank=True)
    has_google_play_console_account = models.BooleanField(null=True, blank=True)
    wants_store_account_setup_help = models.BooleanField(null=True, blank=True)

    # Section 6: Expected launch date (Q32 - Q34)
    expected_launch_date = models.DateField(null=True, blank=True)
    tied_event_or_campaign = models.TextField(blank=True, default='')
    other_deadlines = models.TextField(blank=True, default='')

    # Section 7: Marketing requirements (Q35 - Q43)
    wants_marketing_services = models.BooleanField(null=True, blank=True)
    wants_team_to_manage_marketing = models.BooleanField(null=True, blank=True)
    marketing_channels = models.JSONField(default=list, blank=True)
    marketing_other_channel = models.CharField(max_length=255, blank=True, default='')
    has_fb_ig_business_accounts = models.CharField(
        max_length=30, choices=SocialAccountsChoice.choices, blank=True, default=''
    )
    has_meta_business_manager = models.CharField(
        max_length=20, choices=YesNoNotSure.choices, blank=True, default=''
    )
    has_existing_ad_account = models.BooleanField(null=True, blank=True)
    existing_ad_account_details = models.CharField(max_length=255, blank=True, default='')
    has_twilio_account = models.BooleanField(null=True, blank=True)
    has_sendgrid_account = models.BooleanField(null=True, blank=True)
    third_party_accounts_management = models.CharField(
        max_length=30, choices=ThirdPartyAccountManagement.choices, blank=True, default=''
    )

    # Section 8: Additional requirements and notes (Q44 - Q46)
    specific_features_or_integrations = models.TextField(blank=True, default='')
    existing_systems_or_software = models.TextField(blank=True, default='')
    additional_notes = models.TextField(blank=True, default='')

    # Section 9: Confirmation
    confirmation_accepted = models.BooleanField(default=False)
    confirmed_by_name = models.CharField(max_length=255, blank=True, default='')
    confirmed_business_name = models.CharField(max_length=255, blank=True, default='')
    confirmed_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['business_name'], name='onb_business_name_idx'),
            models.Index(fields=['reference_id'], name='onb_reference_id_idx'),
            models.Index(fields=['status', 'created_at'], name='onb_status_created_idx'),
        ]

    def save(self, *args, **kwargs):
        if not self.reference_id:
            for _ in range(10):
                candidate = _generate_onboarding_reference_id()
                if not ClientOnboardingSubmission.objects.filter(reference_id=candidate).exists():
                    self.reference_id = candidate
                    break
        if not self.brand_name and self.business_name:
            self.brand_name = self.business_name
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.reference_id} - {self.business_name}"


