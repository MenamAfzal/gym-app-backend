"""
Multi-Location Feature Entitlement & Location Pause Helpers

Enforces Multi-Location restrictions at the backend level without deleting any
data:
- When a tenant's Multi-Location feature is active/entitled, all locations are
  active and usable.
- When Multi-Location expires or is not included in the active plan, ONLY the
  tenant's primary location (explicit `is_primary=True`, or oldest location as
  fallback) remains active; all additional locations are automatically paused.
- When Multi-Location is renewed, all previously configured additional locations
  and their data immediately become active again without recreating anything.
"""
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied


MULTI_LOCATION_FEATURE_CODES = {
    'multi_location',
    'multi-location',
    'multi_locations',
    'multi-locations',
    'multilocation',
    'multiple_locations',
    'multiple-locations',
}


def _is_multi_location_feature(code: str = '', name: str = '') -> bool:
    norm_code = str(code or '').strip().lower()
    norm_name = str(name or '').strip().lower()
    if norm_code in MULTI_LOCATION_FEATURE_CODES:
        return True
    if 'multi' in norm_code and 'location' in norm_code:
        return True
    if 'multi' in norm_name and 'location' in norm_name:
        return True
    return False


def has_multi_location_billing_feature_configured() -> bool:
    """
    Returns True if a Multi-Location BillingFeature exists in the database.
    Guards against restricting gyms in environments/tests where Multi-Location
    has not been configured as a purchasable BillingFeature.
    """
    from apps.payments.models import BillingFeature

    for code, name in BillingFeature.objects.values_list('code', 'name'):
        if _is_multi_location_feature(code, name):
            return True
    return False


def has_multi_location_entitlement(tenant) -> bool:
    """
    Returns True if `tenant` currently has an active, non-expired entitlement
    for the Multi-Location feature (via Premium plan, explicit active_features
    on an entitled TenantBillingSubscription, or an active TenantEntitlementOverride).
    """
    if not tenant:
        return True

    from apps.payments.models import TenantBillingSubscription

    active_subs = (
        TenantBillingSubscription.all_objects
        .filter(tenant=tenant, status=TenantBillingSubscription.StatusChoices.ACTIVE)
        .select_related('billing_plan')
        .prefetch_related('active_features')
    )
    for sub in active_subs:
        if not sub.is_entitled:
            continue
        plan = sub.billing_plan
        if plan and (plan.slug == 'premium' or plan.allowed_feature_count is None):
            return True
        for feat in sub.active_features.all():
            if _is_multi_location_feature(feat.code, feat.name):
                return True

    # Check tenant-specific entitlement overrides
    try:
        from apps.core.tenants.models import TenantEntitlementOverride
        now = timezone.now()
        overrides = (
            TenantEntitlementOverride.objects
            .filter(tenant=tenant)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .select_related('feature')
        )
        for ov in overrides:
            if ov.value and _is_multi_location_feature(ov.feature.key, ov.feature.name):
                return True
    except Exception:
        pass

    return False


def is_multi_location_restricted(tenant) -> bool:
    """
    Returns True when additional locations beyond the primary location must be
    paused for `tenant`.
    """
    if not tenant:
        return False
    if not has_multi_location_billing_feature_configured():
        return False
    return not has_multi_location_entitlement(tenant)


def get_primary_location_id(tenant):
    """
    Returns the UUID of the tenant's primary location:
    1. Explicit `is_primary=True` location (earliest created if multiple).
    2. Fallback: the earliest created location for the tenant.
    """
    if not tenant:
        return None
    from apps.scheduling.models import Location

    primary_id = (
        Location.all_objects
        .filter(tenant=tenant, is_primary=True)
        .order_by('created_at', 'id')
        .values_list('id', flat=True)
        .first()
    )
    if primary_id:
        return primary_id

    return (
        Location.all_objects
        .filter(tenant=tenant)
        .order_by('created_at', 'id')
        .values_list('id', flat=True)
        .first()
    )


def get_active_location_ids(tenant):
    """
    Returns:
    - None if all locations for `tenant` are active (Multi-Location entitled or not restricted).
    - [primary_location_id] (or []) if Multi-Location is restricted.
    """
    if not is_multi_location_restricted(tenant):
        return None
    primary_id = get_primary_location_id(tenant)
    return [primary_id] if primary_id else []


def is_location_paused(location_or_id, tenant=None) -> bool:
    if not location_or_id:
        return False

    from apps.scheduling.models import Location

    loc_id = getattr(location_or_id, 'id', location_or_id)
    if tenant is None:
        tenant = getattr(location_or_id, 'tenant', None)
    if tenant is None:
        loc_obj = Location.all_objects.select_related('tenant').filter(id=loc_id).first()
        if not loc_obj:
            return False
        tenant = loc_obj.tenant

    if not is_multi_location_restricted(tenant):
        return False

    primary_id = get_primary_location_id(tenant)
    if not primary_id:
        return False
    return str(loc_id) != str(primary_id)


def get_paused_location_message(user=None) -> str:
    role = getattr(user, 'role', None)
    if role in ('gym_manager', 'trainer', 'front_desk'):
        return (
            "This location is currently inactive because the Multi-Location feature has expired. "
            "Please contact your Gym Admin to renew the Multi-Location feature."
        )
    return (
        "This location is currently paused because the Multi-Location feature has expired or is not active. "
        "Please renew the Multi-Location feature in Billing to restore access."
    )


def assert_location_active(location_or_id, user=None, tenant=None) -> None:
    if not location_or_id:
        return
    if user and (getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'platform_admin'):
        return
    if is_location_paused(location_or_id, tenant=tenant):
        raise PermissionDenied(detail=get_paused_location_message(user))


class PausedLocationGuardMixin:
    """
    DRF ViewSet mixin that enforces Multi-Location pause restrictions:
    - Blocks requests targeting a paused location via URL kwarg (`location_pk`),
      query params (`location`, `location_id`, `locationId`), or JSON body
      (`location`, `location_id`, `locationId`, `grants[*].location`).
    - On `list`, automatically excludes records belonging to paused locations
      when `location_filter_field` is configured on the ViewSet (preserving
      null/tenant-wide records).
    - On detail actions, raises 403 with a clear role-specific message if the
      target object belongs to a paused location.
    """
    location_filter_field = None  # e.g. 'location_id' or 'template__location_id'

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        user = getattr(request, 'user', None)
        if not user or not getattr(user, 'is_authenticated', False):
            return
        if getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'platform_admin':
            return
        tenant = getattr(request, 'tenant', None) or getattr(user, 'tenant', None)
        if not is_multi_location_restricted(tenant):
            return

        loc_pk = kwargs.get('location_pk')
        if loc_pk:
            assert_location_active(loc_pk, user=user, tenant=tenant)

        for qkey in ('location', 'location_id', 'locationId'):
            qval = request.query_params.get(qkey)
            if qval:
                assert_location_active(qval, user=user, tenant=tenant)

        if request.method in ('POST', 'PUT', 'PATCH'):
            data = getattr(request, 'data', None)
            if isinstance(data, dict):
                for dkey in ('location', 'location_id', 'locationId'):
                    dval = data.get(dkey)
                    if dval:
                        assert_location_active(dval, user=user, tenant=tenant)
                grants = data.get('grants')
                if isinstance(grants, list):
                    for g in grants:
                        if isinstance(g, dict) and g.get('location'):
                            assert_location_active(g.get('location'), user=user, tenant=tenant)

    def filter_queryset(self, queryset):
        qs = super().filter_queryset(queryset)
        if not self.location_filter_field or getattr(self, 'action', None) != 'list':
            return qs
        user = getattr(self.request, 'user', None)
        if not user or not getattr(user, 'is_authenticated', False):
            return qs
        if getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'platform_admin':
            return qs
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        active_ids = get_active_location_ids(tenant)
        if active_ids is None:
            return qs
        return qs.filter(
            Q(**{f'{self.location_filter_field}__in': active_ids})
            | Q(**{f'{self.location_filter_field}__isnull': True})
        )

    def get_object(self):
        obj = super().get_object()
        if not self.location_filter_field:
            return obj
        user = getattr(self.request, 'user', None)
        if not user or not getattr(user, 'is_authenticated', False):
            return obj
        if getattr(user, 'is_superuser', False) or getattr(user, 'role', None) == 'platform_admin':
            return obj
        tenant = getattr(self.request, 'tenant', None) or getattr(user, 'tenant', None)
        if not is_multi_location_restricted(tenant):
            return obj
        # Traverse dotted/dunder path (e.g. 'location_id' or 'template__location_id')
        val = obj
        for part in self.location_filter_field.split('__'):
            val = getattr(val, part, None)
            if val is None:
                break
        if val is not None:
            assert_location_active(val, user=user, tenant=tenant)
        return obj
