import uuid
from django.conf import settings
from django.db import models
from django.utils import timezone
from django.core.validators import MinValueValidator, MaxValueValidator
from core_models.base_models import BaseModel, TenantAwareModel


DEFAULT_HEALTH_COMMITMENT_TITLE = "Health Commitment Statement"
DEFAULT_HEALTH_COMMITMENT_BODY = (
    "Your health is your responsibility. The management and staff of this organisation are dedicated "
    "to helping you take every opportunity to enjoy the facilities that we offer. With this in mind, "
    "we have carefully considered what we can reasonably expect of each other. This statement is for "
    "guidance only. It is not a legally binding agreement between you and us and does not create any "
    "obligations which you or we must adhere to.\n\n"
    "Our Commitment to You:\n"
    "1. We will respect your personal decisions, and allow you to make your own decisions about what "
    "exercise you can carry out. However, we ask you not to exercise beyond what you consider to be "
    "your own abilities.\n"
    "2. We will make every reasonable effort to make sure that our equipment and facilities are in a "
    "safe condition for you to use and enjoy.\n"
    "3. We will take all reasonable steps to make sure that our staff are qualified to the fitness "
    "industry standards.\n"
    "4. If you tell us that you have a disability which puts you at a substantial disadvantage in "
    "accessing our equipment and facilities, we will consider what adjustments, if any, are reasonable "
    "for us to make.\n\n"
    "Your Commitment To Us:\n"
    "1. You should not exercise beyond your own abilities. If you know or are concerned that you have "
    "a medical condition which might interfere with you exercising safely, before you use our equipment "
    "and facilities you should get advice from a relevant medical professional and follow that advice.\n"
    "2. You should make yourself aware of any rules and instructions, including warning notices. "
    "Exercise carries its own risks. You should not carry out any activities which you have been told "
    "are not suitable for you.\n"
    "3. You should let us know immediately if you feel ill when using our equipment or facilities. "
    "Our staff members are not qualified doctors, but there will be a person available who has had "
    "first aid training.\n"
    "4. If you have a disability, you must follow any reasonable instructions to allow you to exercise "
    "safely."
)
DEFAULT_HEALTH_COMMITMENT_CHECKBOX_LABEL = (
    "I have read and understood the Health Commitment Statement. By ticking this box, I confirm this "
    "acts as my electronic signature."
)

DEFAULT_WELCOME_EMAIL_SUBJECT = "Welcome to {tenant_name} — your purchase is confirmed"
DEFAULT_WELCOME_HEADLINE = "Welcome to {tenant_name}!"
DEFAULT_WELCOME_INTRO_TEXT = (
    "Thank you for joining us and purchasing {package_name}. "
    "We've received your payment, and we're delighted to welcome you to our growing community."
)
DEFAULT_WELCOME_AGREEMENT_NOTE = (
    "Please keep a copy for your records. It contains the terms that apply to your purchase, "
    "including any minimum commitment and payment arrangements."
)
DEFAULT_WELCOME_BODY_TEXT = (
    "We'll be in touch with details of our timetable and how to book your sessions.\n\n"
    "In the meantime, if you have any questions about your purchase or getting started, "
    "simply reply to this email and we'll be happy to help.\n\n"
    "We can't wait to welcome you!"
)
DEFAULT_WELCOME_CLOSING_TEXT = "The {tenant_name} Team"

SUPPORTED_STRIPE_CURRENCIES = [
    {'code': 'usd', 'name': 'US Dollar', 'symbol': '$', 'decimal_places': 2},
    {'code': 'eur', 'name': 'Euro', 'symbol': '€', 'decimal_places': 2},
    {'code': 'gbp', 'name': 'British Pound', 'symbol': '£', 'decimal_places': 2},
    {'code': 'cad', 'name': 'Canadian Dollar', 'symbol': 'CA$', 'decimal_places': 2},
    {'code': 'aud', 'name': 'Australian Dollar', 'symbol': 'A$', 'decimal_places': 2},
    {'code': 'nzd', 'name': 'New Zealand Dollar', 'symbol': 'NZ$', 'decimal_places': 2},
    {'code': 'chf', 'name': 'Swiss Franc', 'symbol': 'CHF ', 'decimal_places': 2},
    {'code': 'aed', 'name': 'UAE Dirham', 'symbol': 'AED ', 'decimal_places': 2},
    {'code': 'sar', 'name': 'Saudi Riyal', 'symbol': 'SAR ', 'decimal_places': 2},
    {'code': 'sgd', 'name': 'Singapore Dollar', 'symbol': 'S$', 'decimal_places': 2},
    {'code': 'hkd', 'name': 'Hong Kong Dollar', 'symbol': 'HK$', 'decimal_places': 2},
    {'code': 'sek', 'name': 'Swedish Krona', 'symbol': 'kr ', 'decimal_places': 2},
    {'code': 'nok', 'name': 'Norwegian Krone', 'symbol': 'kr ', 'decimal_places': 2},
    {'code': 'dkk', 'name': 'Danish Krone', 'symbol': 'kr ', 'decimal_places': 2},
    {'code': 'pln', 'name': 'Polish Zloty', 'symbol': 'zł ', 'decimal_places': 2},
    {'code': 'zar', 'name': 'South African Rand', 'symbol': 'R ', 'decimal_places': 2},
    {'code': 'inr', 'name': 'Indian Rupee', 'symbol': '₹', 'decimal_places': 2},
    {'code': 'brl', 'name': 'Brazilian Real', 'symbol': 'R$', 'decimal_places': 2},
    {'code': 'mxn', 'name': 'Mexican Peso', 'symbol': 'MX$', 'decimal_places': 2},
    {'code': 'jpy', 'name': 'Japanese Yen', 'symbol': '¥', 'decimal_places': 0},
]


class PlatformSettings(BaseModel):
    platform_fee_percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=10.00,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        help_text="Default platform cut percentage (e.g., 10.00 for 10%)",
    )
    billing_refund_window_days = models.PositiveIntegerField(
        default=14,
        validators=[MinValueValidator(1)],
        help_text="Maximum number of days after a feature plan payment during which a gym admin may request a refund",
    )

    class Meta:
        verbose_name_plural = "Platform Settings"

    def __str__(self):
        return f"Platform Settings ({self.platform_fee_percentage}%)"

    @classmethod
    def get_settings(cls):
        settings = cls.objects.first()
        if not settings:
            settings = cls.objects.create()
        return settings


class BillingFeature(BaseModel):
    name = models.CharField(
        max_length=150,
        help_text="Human-readable feature name shown to gym owners",
    )
    code = models.SlugField(
        max_length=100,
        unique=True,
        help_text="Internal feature identifier (e.g. 'advanced_analytics')",
    )
    description = models.TextField(
        blank=True,
        help_text="Short description shown on the billing/upgrade page",
    )
    stripe_product_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Stripe Product ID for this feature",
    )
    stripe_price_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        help_text="Stripe Price ID (price_...) for this feature's recurring charge",
    )
    price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0.00,
        help_text="Recurring price of the feature subscription",
    )
    billing_cycle = models.CharField(
        max_length=20,
        choices=[('weekly', 'Weekly'), ('monthly', 'Monthly')],
        default='monthly',
        help_text="Billing frequency for this feature",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Inactive features are hidden from the checkout UI",
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "Billing Feature"
        verbose_name_plural = "Billing Features"

    def __str__(self):
        return f"{self.name} ({self.code})"


class BillingPlan(BaseModel):
    class PlanSlug(models.TextChoices):
        FREE = "free", "Free"
        BASIC = "basic", "Basic"
        PREMIUM = "premium", "Premium"
        CUSTOM = "custom", "Custom"

    name = models.CharField(max_length=100, help_text="Display name")
    slug = models.CharField(
        max_length=20,
        choices=PlanSlug.choices,
        unique=True,
        help_text="Internal plan identifier",
    )
    allowed_feature_count = models.IntegerField(
        null=True,
        blank=True,
        help_text=(
            "Required feature count for this plan: "
            "0 = none, 3 = exactly 3, None = all, -1 = any (custom)"
        ),
    )
    is_public = models.BooleanField(
        default=True,
        help_text="Whether gym owners can self-select this plan",
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "Billing Plan"
        verbose_name_plural = "Billing Plans"

    def __str__(self):
        return f"{self.name} (slug={self.slug})"


class TenantBillingSubscription(TenantAwareModel):
    class StatusChoices(models.TextChoices):
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        CANCELED = "canceled", "Canceled"
        INCOMPLETE = "incomplete", "Incomplete"

    billing_plan = models.ForeignKey(
        BillingPlan,
        on_delete=models.PROTECT,
        related_name="tenant_subscriptions",
        help_text="The plan tier this subscription belongs to",
    )
    active_features = models.ManyToManyField(
        BillingFeature,
        blank=True,
        related_name="subscriptions",
        help_text="The specific premium features unlocked for this tenant",
    )
    stripe_subscription_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        unique=True,
        db_index=True,
        help_text="Stripe Subscription ID (sub_...) created after payment",
    )
    stripe_checkout_session_id = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        db_index=True,
        help_text="Stripe Checkout Session ID (cs_...) used to initiate payment",
    )
    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.INCOMPLETE,
        help_text="Current billing status",
    )
    current_period_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the current billing period ends (populated by webhook)",
    )
    cancel_at_period_end = models.BooleanField(
        default=False,
        help_text="Whether the Gym Admin has requested plan cancellation at the end of the billing period",
    )
    platform_features = models.JSONField(
        default=dict,
        blank=True
    )

    @property
    def is_entitled(self) -> bool:
        """
        Evaluates whether this subscription currently entitles the tenant to its features.
        The subscription is entitled if its status is ACTIVE and the current billing cycle
        has not expired. If cancel_at_period_end is True, access remains active until current_period_end.
        """
        if self.status != self.StatusChoices.ACTIVE:
            return False
        if self.current_period_end:
            cpe = self.current_period_end
            if timezone.is_naive(cpe):
                cpe = timezone.make_aware(cpe, timezone.utc)
            if cpe < timezone.now():
                return False
        return True

    class Meta:
        verbose_name = "Tenant Billing Subscription"
        verbose_name_plural = "Tenant Billing Subscriptions"

    def __str__(self):
        plan_name = self.billing_plan.name if self.billing_plan_id else "No Plan"
        return f"{self.tenant} – {plan_name} ({self.status})"


class TenantSubscription(TenantAwareModel):
    class PlanChoices(models.TextChoices):
        PLAN_A = "plan_a", "Plan A (Basic)"
        PLAN_B = "plan_b", "Plan B (Pro)"
        PLAN_C = "plan_c", "Plan C (Enterprise)"

    class StatusChoices(models.TextChoices):
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        CANCELED = "canceled", "Canceled"
        INCOMPLETE = "incomplete", "Incomplete"

    plan_name = models.CharField(
        max_length=20, choices=PlanChoices.choices, default=PlanChoices.PLAN_A
    )
    stripe_subscription_id = models.CharField(
        max_length=100, blank=True, null=True, unique=True
    )
    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.INCOMPLETE,
    )
    current_period_end = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Tenant Subscription (Legacy)"
        verbose_name_plural = "Tenant Subscriptions (Legacy)"

    def __str__(self):
        return f"{self.tenant} - {self.plan_name} ({self.status})"


class FeatureToggle(TenantAwareModel):
    feature_name = models.CharField(max_length=100)
    is_enabled = models.BooleanField(default=True)
    stripe_price_id = models.CharField(max_length=100, blank=True, null=True)

    class Meta:
        unique_together = ("tenant", "feature_name")
        verbose_name = "Feature Toggle (Legacy)"
        verbose_name_plural = "Feature Toggles (Legacy)"

    def __str__(self):
        return f"{self.tenant} - {self.feature_name} (Enabled: {self.is_enabled})"


class PlatformLedger(TenantAwareModel):
    class TransactionType(models.TextChoices):
        CHARGE = "charge", "Charge"
        REFUND = "refund", "Refund"
        SUBSCRIPTION = "sub", "Tenant Subscription"

    class StatusChoices(models.TextChoices):
        PENDING = "pending", "Pending Payout"
        PAID = "paid", "Paid Out"
        FAILED = "failed", "Payout Failed"

    transaction_id = models.CharField(
        max_length=100, unique=True, help_text="Stripe Charge ID or UUID"
    )
    amount_gross = models.DecimalField(
        max_digits=10, decimal_places=2, help_text="Total amount charged to client"
    )
    platform_fee = models.DecimalField(
        max_digits=10, decimal_places=2, help_text="Platform's cut"
    )
    amount_net = models.DecimalField(
        max_digits=10, decimal_places=2, help_text="Amount owed to tenant"
    )
    currency = models.CharField(max_length=3, default="usd")
    type = models.CharField(
        max_length=10,
        choices=TransactionType.choices,
        default=TransactionType.CHARGE,
    )
    description = models.TextField(blank=True)
    status = models.CharField(
        max_length=20, choices=StatusChoices.choices, default=StatusChoices.PENDING
    )
    payout = models.ForeignKey(
        "TenantPayout",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ledger_entries",
    )

    def __str__(self):
        return f"{self.type.capitalize()} - {self.amount_gross} {self.currency} ({self.status})"


class TenantPayout(TenantAwareModel):
    class StatusChoices(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        PAID = "paid", "Paid"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"

    amount = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        help_text="Total amount transferred to tenant",
    )
    currency = models.CharField(max_length=3, default="usd")
    status = models.CharField(
        max_length=20, choices=StatusChoices.choices, default=StatusChoices.PENDING
    )
    stripe_payout_id = models.CharField(
        max_length=100, blank=True, null=True, unique=True
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_payouts",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_payouts",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True, default="")
    failure_reason = models.TextField(blank=True, default="")

    def __str__(self):
        return f"Payout - {self.amount} {self.currency} ({self.status})"


class TenantCheckoutConfig(BaseModel):
    tenant = models.OneToOneField(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        related_name='checkout_config'
    )
    is_enabled = models.BooleanField(default=False)
    allowed_origins = models.JSONField(default=list, blank=True)
    enabled_package_ids = models.JSONField(default=list, blank=True)
    theme_primary_color = models.CharField(max_length=20, default='#000000')
    widget_layout = models.CharField(max_length=20, default='grid')
    widget_button_text = models.CharField(max_length=50, default='Select Plan')
    show_location_filter = models.BooleanField(default=True)
    require_phone_number = models.BooleanField(default=False)
    terms_url = models.URLField(null=True, blank=True)
    success_redirect_url = models.URLField(null=True, blank=True)
    cancel_redirect_url = models.URLField(null=True, blank=True)
    meta_pixel_id = models.CharField(max_length=64, null=True, blank=True)
    meta_capi_access_token = models.TextField(null=True, blank=True)
    meta_test_event_code = models.CharField(max_length=64, null=True, blank=True)
    require_health_commitment = models.BooleanField(default=True)
    health_commitment_title = models.CharField(max_length=200, default=DEFAULT_HEALTH_COMMITMENT_TITLE)
    health_commitment_body = models.TextField(default=DEFAULT_HEALTH_COMMITMENT_BODY)
    health_commitment_checkbox_label = models.CharField(
        max_length=500,
        default=DEFAULT_HEALTH_COMMITMENT_CHECKBOX_LABEL
    )
    health_commitment_version = models.PositiveIntegerField(default=1)
    welcome_email_subject = models.CharField(
        max_length=255,
        default=DEFAULT_WELCOME_EMAIL_SUBJECT
    )
    welcome_headline = models.CharField(
        max_length=255,
        default=DEFAULT_WELCOME_HEADLINE
    )
    welcome_intro_text = models.TextField(default=DEFAULT_WELCOME_INTRO_TEXT)
    welcome_additional_benefits = models.CharField(max_length=500, blank=True, default="")
    welcome_agreement_note = models.TextField(default=DEFAULT_WELCOME_AGREEMENT_NOTE)
    welcome_body_text = models.TextField(default=DEFAULT_WELCOME_BODY_TEXT)
    welcome_closing_text = models.CharField(
        max_length=255,
        default=DEFAULT_WELCOME_CLOSING_TEXT
    )
    welcome_tagline = models.CharField(max_length=255, blank=True, default="")
    welcome_reply_to_email = models.EmailField(blank=True, default="")
    currency = models.CharField(max_length=3, default='usd', blank=True)

    def save(self, *args, **kwargs):
        is_new = self._state.adding
        old_currency = None
        if not is_new and self.pk:
            old_currency = TenantCheckoutConfig.objects.filter(pk=self.pk).values_list('currency', flat=True).first()

        if self.currency:
            self.currency = str(self.currency).strip().lower()
            if self.tenant_id:
                from apps.core.tenants.models import Tenant
                Tenant.objects.filter(pk=self.tenant_id).exclude(currency=self.currency).update(currency=self.currency)
                if self.tenant:
                    self.tenant.currency = self.currency
        elif self.tenant and self.tenant.currency:
            self.currency = self.tenant.currency.strip().lower()

        if not is_new and old_currency and self.currency != old_currency and self.tenant:
            try:
                from apps.payments.stripe_package_service import StripePackageService
                StripePackageService.sync_all_tenant_packages_to_stripe(self.tenant, currency=self.currency)
            except Exception:
                pass

        if self.pk:
            previous = TenantCheckoutConfig.objects.filter(pk=self.pk).values(
                'health_commitment_title',
                'health_commitment_body',
                'health_commitment_checkbox_label',
                'health_commitment_version',
            ).first()
            if previous and (
                previous['health_commitment_title'] != self.health_commitment_title
                or previous['health_commitment_body'] != self.health_commitment_body
                or previous['health_commitment_checkbox_label'] != self.health_commitment_checkbox_label
            ):
                self.health_commitment_version = (previous['health_commitment_version'] or 1) + 1
        super().save(*args, **kwargs)

    def __str__(self):
        return f"CheckoutConfig - {self.tenant.name} (enabled={self.is_enabled})"


class CheckoutVerificationChallenge(BaseModel):
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        related_name='checkout_challenges'
    )
    package_type = models.ForeignKey(
        'scheduling.PackageType',
        on_delete=models.CASCADE,
        related_name='checkout_challenges'
    )
    email = models.EmailField(db_index=True)
    otp_hash = models.CharField(max_length=64)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)
    is_verified = models.BooleanField(default=False)
    session_created = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=['tenant', 'package_type', 'email']),
            models.Index(fields=['expires_at', 'is_verified']),
        ]

    def __str__(self):
        return f"Challenge {self.id} ({self.email})"


class ExternalCheckoutSession(TenantAwareModel):
    class StatusChoices(models.TextChoices):
        PENDING_VERIFICATION = 'PENDING_VERIFICATION', 'Pending Verification'
        READY_FOR_PAYMENT = 'READY_FOR_PAYMENT', 'Ready For Payment'
        PAYMENT_PENDING = 'PAYMENT_PENDING', 'Payment Pending'
        COMPLETED = 'COMPLETED', 'Completed'
        PAYMENT_FAILED = 'PAYMENT_FAILED', 'Payment Failed'
        EXPIRED = 'EXPIRED', 'Expired'
        CANCELLED = 'CANCELLED', 'Cancelled'
        PRICE_MISMATCH = 'PRICE_MISMATCH', 'Price Mismatch'

    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    challenge = models.ForeignKey(
        CheckoutVerificationChallenge,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='checkout_sessions'
    )
    package_type = models.ForeignKey(
        'scheduling.PackageType',
        on_delete=models.PROTECT,
        related_name='external_checkout_sessions'
    )
    email = models.EmailField(db_index=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    phone_number = models.CharField(max_length=25, blank=True)
    is_verified = models.BooleanField(default=False)
    otp_hash = models.CharField(max_length=64, blank=True, null=True)
    otp_attempts = models.PositiveSmallIntegerField(default=0)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_last_sent_at = models.DateTimeField(null=True, blank=True)
    price_snapshot = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default='usd')
    billing_cycle_snapshot = models.CharField(max_length=20)
    credit_count_snapshot = models.PositiveIntegerField()
    validity_days_snapshot = models.PositiveIntegerField()
    status = models.CharField(
        max_length=25,
        choices=StatusChoices.choices,
        default=StatusChoices.PENDING_VERIFICATION
    )
    stripe_checkout_session_id = models.CharField(
        max_length=255,
        unique=True,
        null=True,
        blank=True
    )
    stripe_subscription_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        db_index=True
    )
    customer_user = models.ForeignKey(
        'users.User',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='checkout_sessions'
    )
    created_package = models.OneToOneField(
        'scheduling.Package',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='checkout_session'
    )
    payment_record = models.OneToOneField(
        'scheduling.Payment',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='checkout_session'
    )
    is_new_customer = models.BooleanField(default=False)
    initiate_event_id = models.UUIDField(default=uuid.uuid4)
    purchase_event_id = models.UUIDField(default=uuid.uuid4)
    fbp = models.CharField(max_length=255, null=True, blank=True)
    fbc = models.CharField(max_length=255, null=True, blank=True)
    client_ip_address = models.GenericIPAddressField(null=True, blank=True)
    client_user_agent = models.TextField(null=True, blank=True)
    source_url = models.URLField(max_length=500, null=True, blank=True)
    tracking_purged_at = models.DateTimeField(null=True, blank=True)
    health_commitment_accepted = models.BooleanField(default=False)
    health_commitment_accepted_at = models.DateTimeField(null=True, blank=True)
    health_commitment_version_snapshot = models.PositiveIntegerField(null=True, blank=True)
    health_commitment_title_snapshot = models.CharField(max_length=200, blank=True)
    health_commitment_body_snapshot = models.TextField(blank=True)
    health_commitment_checkbox_label_snapshot = models.CharField(max_length=500, blank=True)
    health_commitment_signer_name = models.CharField(max_length=255, blank=True)
    health_commitment_ip_address = models.GenericIPAddressField(null=True, blank=True)
    health_commitment_user_agent = models.TextField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['tenant', 'status', 'expires_at']),
            models.Index(fields=['tenant', 'email', 'status']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(price_snapshot__gt=0),
                name='checkout_session_positive_price'
            )
        ]

    def __str__(self):
        return f"CheckoutSession {self.id} ({self.email} - {self.status})"

    @property
    def payment_status(self):
        if self.status == self.StatusChoices.COMPLETED:
            return 'successful'
        if self.status == self.StatusChoices.PAYMENT_PENDING:
            return 'processing'
        if self.status in [self.StatusChoices.PENDING_VERIFICATION, self.StatusChoices.READY_FOR_PAYMENT]:
            return 'pending'
        if self.status in [self.StatusChoices.PAYMENT_FAILED, self.StatusChoices.PRICE_MISMATCH]:
            return 'failed'
        if self.status == self.StatusChoices.EXPIRED:
            return 'expired'
        if self.status == self.StatusChoices.CANCELLED:
            return 'cancelled'
        return 'pending'

    @property
    def can_proceed(self):
        return (
            self.is_verified
            and self.status in [self.StatusChoices.READY_FOR_PAYMENT, self.StatusChoices.PAYMENT_PENDING]
            and self.expires_at > timezone.now()
        )



class StripeProcessedEvent(BaseModel):
    event_id = models.CharField(max_length=255, unique=True, db_index=True)
    event_type = models.CharField(max_length=100)
    processed_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.event_type} ({self.event_id})"


class HealthCommitmentSignature(TenantAwareModel):
    user = models.ForeignKey(
        'users.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='health_commitment_signatures'
    )
    checkout_session = models.OneToOneField(
        ExternalCheckoutSession,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='health_commitment_signature'
    )
    signer_name = models.CharField(max_length=255)
    signer_email = models.EmailField(db_index=True)
    statement_version = models.PositiveIntegerField(default=1)
    statement_title = models.CharField(max_length=200)
    statement_body = models.TextField()
    checkbox_label = models.CharField(max_length=500)
    accepted = models.BooleanField(default=True)
    signed_at = models.DateTimeField(db_index=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(null=True, blank=True)
    source = models.CharField(max_length=50, default='website_checkout')

    class Meta:
        ordering = ['-signed_at']
        indexes = [
            models.Index(fields=['tenant', 'signer_email', '-signed_at']),
            models.Index(fields=['tenant', 'user', '-signed_at']),
        ]

    def __str__(self):
        return f"HealthCommitmentSignature ({self.signer_email} v{self.statement_version})"


class BillingPayment(TenantAwareModel):
    class StatusChoices(models.TextChoices):
        PAID = "paid", "Paid"
        PARTIALLY_REFUNDED = "partially_refunded", "Partially Refunded"
        REFUNDED = "refunded", "Refunded"
        FAILED = "failed", "Failed"

    subscription = models.ForeignKey(
        TenantBillingSubscription,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="billing_payments",
    )
    billing_plan = models.ForeignKey(
        BillingPlan,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="billing_payments",
    )
    plan_name = models.CharField(max_length=120, default="")
    features_snapshot = models.JSONField(default=list, blank=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    refunded_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    currency = models.CharField(max_length=3, default="usd")
    status = models.CharField(
        max_length=25,
        choices=StatusChoices.choices,
        default=StatusChoices.PAID,
        db_index=True,
    )
    billing_period_start = models.DateTimeField(null=True, blank=True)
    billing_period_end = models.DateTimeField(null=True, blank=True)
    billing_month = models.CharField(max_length=7, db_index=True)
    paid_at = models.DateTimeField(default=timezone.now, db_index=True)
    stripe_checkout_session_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    stripe_invoice_id = models.CharField(max_length=255, blank=True, null=True, unique=True)
    stripe_payment_intent_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    stripe_charge_id = models.CharField(max_length=255, blank=True, null=True, db_index=True)
    description = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-paid_at", "-created_at"]
        indexes = [
            models.Index(fields=["tenant", "billing_month", "-paid_at"], name="pay_bp_tenant_month_idx"),
        ]

    def save(self, *args, **kwargs):
        if not self.billing_month and self.paid_at:
            self.billing_month = self.paid_at.strftime("%Y-%m")
        if not self.plan_name and self.billing_plan_id:
            self.plan_name = self.billing_plan.name
        super().save(*args, **kwargs)

    @property
    def refundable_amount(self):
        from decimal import Decimal
        remaining = Decimal(str(self.amount)) - Decimal(str(self.refunded_amount))
        return max(Decimal("0.00"), remaining).quantize(Decimal("0.01"))

    def __str__(self):
        return f"BillingPayment {self.plan_name} {self.amount} {self.currency} ({self.status})"


class BillingRefundRequest(TenantAwareModel):
    class StatusChoices(models.TextChoices):
        PENDING = "pending", "Pending Review"
        PROCESSING = "processing", "Processing"
        REFUNDED = "refunded", "Refunded"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"

    billing_payment = models.ForeignKey(
        BillingPayment,
        on_delete=models.CASCADE,
        related_name="refund_requests",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="billing_refund_requests",
    )
    requested_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    approved_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default="usd")
    reason = models.TextField()
    status = models.CharField(
        max_length=20,
        choices=StatusChoices.choices,
        default=StatusChoices.PENDING,
        db_index=True,
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reviewed_billing_refunds",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    admin_notes = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True, default="")
    failure_reason = models.TextField(blank=True, default="")
    stripe_refund_id = models.CharField(max_length=255, blank=True, null=True, unique=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["tenant", "status", "-created_at"], name="pay_brr_tenant_status_idx"),
        ]

    def __str__(self):
        return f"BillingRefundRequest {self.billing_payment_id} ({self.status})"



