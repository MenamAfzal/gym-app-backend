"""
Subscription Enforcement Middleware

Blocks access to gated feature APIs immediately (no grace period) when a
tenant's subscription is past_due, canceled, incomplete, or past its
current_period_end without renewal.

Auth, Billing/Payments, Checkout, Profile, Support, Platform Admin, and Public
endpoints remain accessible so the gym owner can log in and renew their plan.
"""
import jwt
from django.http import JsonResponse
from django.utils import timezone
from django.utils.deprecation import MiddlewareMixin


EXEMPT_PREFIXES = (
    '/api/v1/users/',
    '/api/v1/payments/',
    '/api/v1/checkout/',
    '/api/v1/support/',
    '/api/v1/platform/',
    '/api/v1/public/',
    '/api/v1/onboarding/',
    '/api/v1/affiliates/',
    '/api/v1/auth/',
    '/api/v1/staff-requests/',
    '/join-gym',
    '/portal/',
    '/admin/',
    '/media/',
    '/static/',
    '/api/schema/',
    '/api/docs/',
)

GATED_PREFIXES = (
    '/api/v1/scheduling/',
    '/scheduling/',
    '/api/scheduling/',
    '/api/v1/workout/',
    '/api/v1/workouts/',
    '/api/v1/food/',
    '/food/',
    '/api/v1/foodlogger/',
    '/api/v1/foodloger/',
    '/api/v1/ai/',
    '/ai/',
    '/api/v1/nutrition/',
    '/api/v1/nutritionx/',
    '/api/v1/rewards/',
    '/rewards/',
    '/api/v1/retention/',
    '/retention/',
    '/api/v1/socialnetwork/',
    '/api/v1/assesments/',
    '/api/v1/inventory/',
    '/api/v1/crm/',
    '/api/v1/notifications/',
    '/api/v1/reports/',
    '/api/v1/reflection_logger/',
)


def _is_platform_admin_request(request) -> bool:
    user = getattr(request, 'user', None)
    if user and getattr(user, 'is_authenticated', False):
        if getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'platform_admin':
            return True
    auth_header = request.headers.get('Authorization', '')
    if auth_header.startswith('Bearer '):
        token = auth_header.split(' ', 1)[1].strip()
        try:
            payload = jwt.decode(token, options={'verify_signature': False})
            if payload.get('role') == 'platform_admin':
                return True
        except Exception:
            pass
    return False


def get_tenant_subscription_block_reason(tenant):
    """
    Returns (is_blocked: bool, status_label: str | None, message: str | None).
    Enforces strict expiration (no grace period):
    - If the tenant has any paid TenantBillingSubscription (slug != 'free'):
        * Allowed only if at least one paid subscription has `is_entitled == True`.
        * Otherwise blocked immediately (past_due, canceled, incomplete, or expired).
    - If the tenant only has a free TenantBillingSubscription:
        * Blocked if that subscription has `is_entitled == False` (e.g. expired/canceled/past_due).
    - If the tenant has no TenantBillingSubscription:
        * Checks legacy core TenantSubscription; blocked if latest is past_due/canceled/expired.
    """
    if not tenant:
        return False, None, None

    from apps.payments.models import TenantBillingSubscription

    subs = list(
        TenantBillingSubscription.all_objects
        .filter(tenant=tenant)
        .select_related('billing_plan')
        .order_by('-updated_at', '-created_at')
    )

    if subs:
        paid_subs = [
            s for s in subs
            if s.billing_plan_id and getattr(s.billing_plan, 'slug', '') != 'free'
        ]
        if paid_subs:
            if any(s.is_entitled for s in paid_subs):
                return False, None, None
            latest_paid = paid_subs[0]
            if (
                latest_paid.status == TenantBillingSubscription.StatusChoices.ACTIVE
                and latest_paid.current_period_end
                and latest_paid.current_period_end < timezone.now()
            ):
                status_label = 'expired'
            else:
                status_label = latest_paid.status
            return (
                True,
                status_label,
                'Your gym subscription has expired or failed to renew. Please renew your plan in Billing to restore access.',
            )

        # Only free-plan subscription row(s) exist
        if any(s.is_entitled for s in subs):
            return False, None, None
        latest_free = subs[0]
        return (
            True,
            latest_free.status,
            'Your gym subscription is inactive. Please renew or select a plan in Billing to restore access.',
        )

    # Fallback: legacy core TenantSubscription
    from apps.core.tenants.models import TenantSubscription as CoreTenantSubscription
    legacy_sub = CoreTenantSubscription.objects.filter(tenant=tenant).order_by('-started_at').first()
    if legacy_sub:
        now = timezone.now()
        if legacy_sub.status != 'active' or (legacy_sub.ends_at and legacy_sub.ends_at < now):
            status_label = 'expired' if (legacy_sub.status == 'active' and legacy_sub.ends_at and legacy_sub.ends_at < now) else legacy_sub.status
            return (
                True,
                status_label,
                'Your gym subscription has expired or failed to renew. Please renew your plan in Billing to restore access.',
            )

    return False, None, None


class SubscriptionEnforcementMiddleware(MiddlewareMixin):
    def process_request(self, request):
        if request.method == 'OPTIONS':
            return None

        path = request.path or ''
        if any(path.startswith(prefix) for prefix in EXEMPT_PREFIXES) or '/public/' in path:
            return None
        if not any(path.startswith(prefix) for prefix in GATED_PREFIXES):
            return None

        tenant = getattr(request, 'tenant', None)
        if not tenant:
            return None

        if _is_platform_admin_request(request):
            return None

        is_blocked, sub_status, message = get_tenant_subscription_block_reason(tenant)
        if is_blocked:
            return JsonResponse(
                {
                    'detail': message,
                    'code': 'subscription_inactive',
                    'subscription_status': sub_status,
                },
                status=402,
            )

        return None
