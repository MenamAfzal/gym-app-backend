import json
import stripe
from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
import logging
from apps.core.permissions import EnforcesManagerPermission
from apps.core.tenants.models import Tenant
from .models import (
    TenantSubscription,
    FeatureToggle,
    PlatformLedger,
    TenantPayout,
    BillingFeature,
    BillingPlan,
    TenantBillingSubscription,
)
from .services import LedgerService
from .billing_service import BillingValidationError, FeatureBillingService
from .billing_serializers import (
    BillingFeatureSerializer,
    BillingPlanSerializer,
    CheckoutRequestSerializer,
    TenantBillingSubscriptionSerializer,
)

logger = logging.getLogger(__name__)

stripe.api_key = settings.STRIPE_SECRET_KEY
stripe_webhook_secret = settings.STRIPE_WEBHOOK_SECRET
stripe_checkout_webhook_secret = getattr(settings, 'STRIPE_CHECKOUT_WEBHOOK_SECRET', stripe_webhook_secret)

from rest_framework.views import APIView
from rest_framework import generics
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework import status, viewsets
from apps.users.models import UserRole
from .serializers import PlatformLedgerSerializer, TenantPayoutSerializer, TenantSubscriptionSerializer, FeatureToggleSerializer


def _resolve_tenant_for_request(request):
    user = request.user
    tenant = getattr(user, 'tenant', None)
    if (user.is_superuser or user.is_staff or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN) and not tenant:
        tenant_id = (
            request.headers.get('X-Tenant-Id')
            or request.headers.get('X-Tenant-ID')
            or request.query_params.get('tenant_id')
        )
        if not tenant_id and hasattr(request, 'data') and isinstance(request.data, dict):
            tenant_id = request.data.get('tenant_id')
        if tenant_id:
            from apps.core.tenants.models import Tenant
            tenant = Tenant.objects.filter(id=tenant_id).first()
        elif hasattr(request, 'tenant') and request.tenant:
            tenant = request.tenant
    return tenant


def _apply_date_filters(queryset, start_date=None, end_date=None):
    if start_date:
        clean_start = str(start_date).strip()
        if len(clean_start) == 10:
            queryset = queryset.filter(created_at__date__gte=clean_start)
        else:
            queryset = queryset.filter(created_at__gte=clean_start)
    if end_date:
        clean_end = str(end_date).strip()
        if len(clean_end) == 10:
            queryset = queryset.filter(created_at__date__lte=clean_end)
        else:
            queryset = queryset.filter(created_at__lte=clean_end)
    return queryset


class TenantLedgerViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PlatformLedgerSerializer
    permission_app = 'payments'
    permission_resource = 'transactions'
    permission_classes = [IsAuthenticated, EnforcesManagerPermission]

    def get_queryset(self):
        user = self.request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'payments', 'transactions', 'view'):
                return PlatformLedger.all_objects.none()
        elif user.role not in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN] and not (user.is_staff or user.is_superuser):
            return PlatformLedger.all_objects.none()

        tenant = _resolve_tenant_for_request(self.request)
        if not tenant:
            return PlatformLedger.all_objects.none()

        queryset = PlatformLedger.all_objects.filter(tenant=tenant)
        queryset = _apply_date_filters(
            queryset,
            self.request.query_params.get('start_date'),
            self.request.query_params.get('end_date'),
        )
        tx_type = self.request.query_params.get('type')
        status_param = self.request.query_params.get('status')
        if tx_type:
            queryset = queryset.filter(type=tx_type)
        if status_param:
            queryset = queryset.filter(status=status_param)

        return queryset.order_by('-created_at')

class PlatformLedgerViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Allows Platform Admins to see ledgers across all tenants.
    Bypasses tenant isolation for cross-tenant visibility.
    """
    serializer_class = PlatformLedgerSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.role != UserRole.PLATFORM_ADMIN:
            return PlatformLedger.objects.none()
            
        from apps.core.tenants.context import bypass_tenant_isolation
        with bypass_tenant_isolation():
            queryset = PlatformLedger.all_objects.all()
            
            tenant_id = self.request.query_params.get('tenant') or self.request.query_params.get('tenant_id')
            start_date = self.request.query_params.get('start_date')
            end_date = self.request.query_params.get('end_date')
            tx_type = self.request.query_params.get('type')
            status_param = self.request.query_params.get('status')
            
            if tenant_id:
                queryset = queryset.filter(tenant_id=tenant_id)
            if start_date:
                queryset = queryset.filter(created_at__gte=start_date)
            if end_date:
                queryset = queryset.filter(created_at__lte=end_date)
            if tx_type:
                queryset = queryset.filter(type=tx_type)
            if status_param:
                queryset = queryset.filter(status=status_param)
                
            return queryset.order_by('-created_at')

def _is_unconnected_or_missing_stripe_account_error(exc) -> bool:
    msg = str(exc).lower()
    code = str(getattr(exc, 'code', '') or '').lower()
    if code in ('account_invalid', 'resource_missing'):
        return True
    needles = (
        'not connected to your platform',
        'does not exist',
        'no such account',
        'does not have access to account',
        'account_invalid',
    )
    return any(needle in msg for needle in needles)


class StripeConnectOnboardingView(APIView):
    """
    Endpoint for Gym Owners to initiate Stripe Connect Onboarding.
    Creates an Express account if none exists (or if the stored account ID is stale/unconnected
    to this Stripe platform), saves the ID, and returns the onboarding URL.
    """
    permission_classes = [IsAuthenticated]

    @staticmethod
    def _create_express_account(tenant, user, country="US"):
        account = stripe.Account.create(
            type="express",
            country=country,
            email=user.email,
            capabilities={
                "card_payments": {"requested": True},
                "transfers": {"requested": True},
            },
        )
        tenant.stripe_account_id = account.id
        tenant.save(update_fields=['stripe_account_id'])
        return account.id

    def post(self, request):
        user = request.user
        
        # Allow Gym Owners and authorized Managers to setup payouts
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'payments', 'gateways', 'edit'):
                return Response({"error": "You do not have permission to configure payment gateways."}, status=status.HTTP_403_FORBIDDEN)
        elif user.role != UserRole.GYM_OWNER and not (user.is_staff or user.is_superuser or user.role == UserRole.PLATFORM_ADMIN):
            return Response({"error": "Only Gym Owners can set up payouts."}, status=status.HTTP_403_FORBIDDEN)
            
        tenant = _resolve_tenant_for_request(request)
        if not tenant:
            return Response({"error": "No tenant associated with this user."}, status=status.HTTP_400_BAD_REQUEST)

        return_url = (
            (request.data.get("return_url") if isinstance(request.data, dict) else None)
            or "https://gym-owner-portal-iota.vercel.app/dashboard/finance?success=true"
        )
        refresh_url = (
            (request.data.get("refresh_url") if isinstance(request.data, dict) else None)
            or "https://gym-owner-portal-iota.vercel.app/dashboard/finance?refresh=true"
        )
        country = (
            (request.data.get("country") if isinstance(request.data, dict) else None)
            or "US"
        )

        try:
            # Step 1: Create an Express account if none is stored yet.
            account_id = (tenant.stripe_account_id or "").strip()
            if not account_id:
                account_id = self._create_express_account(tenant, user, country=country)

            # Step 2: Generate the onboarding link. If the stored account_id is stale, deleted,
            # or belongs to a different Stripe platform/mode, self-heal by creating a fresh Express account.
            try:
                account_link = stripe.AccountLink.create(
                    account=account_id,
                    refresh_url=refresh_url,
                    return_url=return_url,
                    type="account_onboarding",
                )
            except Exception as link_exc:
                if not _is_unconnected_or_missing_stripe_account_error(link_exc):
                    raise
                logger.warning(
                    "Stored Stripe Connect account %s for tenant %s is not connected or missing (%s). "
                    "Creating a fresh Express account and retrying AccountLink.",
                    account_id,
                    tenant.id,
                    link_exc,
                )
                account_id = self._create_express_account(tenant, user, country=country)
                account_link = stripe.AccountLink.create(
                    account=account_id,
                    refresh_url=refresh_url,
                    return_url=return_url,
                    type="account_onboarding",
                )

            return Response(
                {
                    "url": account_link.url,
                    "stripe_account_id": account_id,
                },
                status=status.HTTP_200_OK,
            )

        except stripe.error.InvalidRequestError as e:
            logger.error(f"Stripe Connect invalid request for tenant {tenant.id}: {str(e)}")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"Stripe Connect error for tenant {tenant.id}: {str(e)}")
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class TriggerPayoutView(APIView):
    """
    Endpoint for Platform Admins to manually trigger the payout aggregation job.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        
        # Only allow Platform Admins to trigger payouts
        if user.role != UserRole.PLATFORM_ADMIN:
            return Response({"error": "Only Platform Admins can trigger payouts."}, status=status.HTTP_403_FORBIDDEN)

        try:
            from .tasks import process_scheduled_payouts
            payouts_created = process_scheduled_payouts()
            return Response({
                "detail": f"Payout process triggered successfully. Created {payouts_created} payouts."
            }, status=status.HTTP_200_OK)
        except Exception as e:
            logger.error(f"Error triggering payouts manually: {str(e)}")
            return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)



@csrf_exempt
@require_POST
def stripe_webhook(request):
    """
    Webhook handler for Stripe events.
    """
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE')
    event = None

    try:
        # Avoid verifying signature if secret is a mock string during dev tests
        if stripe_webhook_secret == 'whsec_mock':
            event = json.loads(payload)
        else:
            event = stripe.Webhook.construct_event(
                payload, sig_header, stripe_webhook_secret
            )
    except ValueError as e:
        # Invalid payload
        logger.error(f"Invalid payload: {str(e)}")
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError as e:
        # Invalid signature
        logger.error(f"Invalid signature: {str(e)}")
        return HttpResponse(status=400)
    except Exception as e:
        logger.error(f"Webhook processing error: {str(e)}")
        return HttpResponse(status=400)

    if isinstance(event, dict):
        event_type = event.get('type')
        data_object = event.get('data', {}).get('object', {})
    else:
        event_type = event.type
        data_object = event.data.object

    logger.info(f"Received Stripe webhook event: {event_type}")

    if event_type == 'customer.subscription.updated':
        _handle_subscription_updated(data_object)
        # Also sync the new TenantBillingSubscription status
        FeatureBillingService.handle_subscription_updated(data_object)
    elif event_type == 'customer.subscription.deleted':
        _handle_subscription_deleted(data_object)
        FeatureBillingService.handle_subscription_deleted(data_object)
    elif event_type == 'invoice.payment_succeeded':
        _handle_invoice_payment_succeeded(data_object)
    elif event_type == 'invoice.payment_failed':
        try:
            FeatureBillingService.handle_invoice_payment_failed(data_object)
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_invoice_payment_failed(data_object)
        except Exception as exc:
            logger.exception("Error handling invoice.payment_failed in stripe_webhook: %s", exc)
    elif event_type == 'charge.refunded':
        try:
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_charge_refunded(data_object)
        except Exception as exc:
            logger.exception("Error handling charge.refunded in stripe_webhook: %s", exc)
    else:
        logger.info(f"Unhandled Stripe event type: {event_type}")

    return HttpResponse(status=200)

def _handle_subscription_updated(subscription_obj):
    def _get(obj, key, default=None):
        if isinstance(obj, dict):
            return obj.get(key, default)
        if hasattr(obj, key):
            return getattr(obj, key)
        try:
            return obj[key]
        except (KeyError, TypeError, Exception):
            pass
        return default

    stripe_sub_id = _get(subscription_obj, 'id')
    status = _get(subscription_obj, 'status')
    # Optional logic to update local TenantSubscription
    try:
        sub = TenantSubscription.objects.get(stripe_subscription_id=stripe_sub_id)
        sub.status = status
        sub.save()
        logger.info(f"Updated subscription {stripe_sub_id} status to {status}")
    except TenantSubscription.DoesNotExist:
        logger.warning(f"Subscription {stripe_sub_id} not found in local DB.")

    try:
        from apps.payments.stripe_package_service import StripePackageService
        StripePackageService.handle_subscription_updated(subscription_obj)
    except Exception as exc:
        logger.exception("Error handling package subscription update in stripe_webhook: %s", exc)

def _handle_subscription_deleted(subscription_obj):
    def _get(obj, key, default=None):
        if isinstance(obj, dict):
            return obj.get(key, default)
        if hasattr(obj, key):
            return getattr(obj, key)
        try:
            return obj[key]
        except (KeyError, TypeError, Exception):
            pass
        return default

    stripe_sub_id = _get(subscription_obj, 'id')
    try:
        sub = TenantSubscription.objects.get(stripe_subscription_id=stripe_sub_id)
        sub.status = TenantSubscription.StatusChoices.CANCELED
        sub.save()
        logger.info(f"Canceled subscription {stripe_sub_id}")
    except TenantSubscription.DoesNotExist:
        pass

    try:
        from apps.payments.stripe_package_service import StripePackageService
        StripePackageService.handle_subscription_deleted(subscription_obj)
    except Exception as exc:
        logger.exception("Error handling package subscription delete in stripe_webhook: %s", exc)

def _handle_invoice_payment_succeeded(invoice_obj):
    # Depending on the billing architecture, you might record this as a ledger charge.
    def _get(obj, key, default=None):
        if isinstance(obj, dict):
            return obj.get(key, default)
        if hasattr(obj, key):
            return getattr(obj, key)
        try:
            return obj[key]
        except (KeyError, TypeError, Exception):
            pass
        return default

    invoice_id = _get(invoice_obj, 'id')
    amount_paid = _get(invoice_obj, 'amount_paid', 0)
    logger.info(f"Invoice {invoice_id} paid for amount {amount_paid}")
    try:
        from apps.payments.stripe_package_service import StripePackageService
        StripePackageService.handle_invoice_payment_succeeded(invoice_obj)
    except Exception as exc:
        logger.exception("Error handling package invoice payment in stripe_webhook: %s", exc)
    try:
        FeatureBillingService.record_subscription_invoice_payment(invoice_obj)
    except Exception as exc:
        logger.exception("Error recording tenant billing invoice payment in stripe_webhook: %s", exc)


class BillingFeatureListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        is_platform_admin = (
            request.user.is_staff and 
            getattr(request.user, 'tenant', None) is None
        )
        if is_platform_admin:
            features = BillingFeature.objects.all().order_by('name')
        else:
            features = BillingFeature.objects.filter(is_active=True).order_by('name')
        serializer = BillingFeatureSerializer(features, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        is_platform_admin = (
            request.user.is_staff and 
            getattr(request.user, 'tenant', None) is None
        )
        if not is_platform_admin:
            return Response({"detail": "Only platform administrators can create features."}, status=status.HTTP_403_FORBIDDEN)
            
        serializer = BillingFeatureSerializer(data=request.data)
        if serializer.is_valid():
            feature = serializer.save()
            try:
                FeatureBillingService.sync_feature_to_stripe(feature)
                feature.save()
            except Exception as e:
                feature.delete()
                return Response({"error": f"Stripe integration failed: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)
                
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class BillingFeatureDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def get_object(self, pk):
        try:
            return BillingFeature.objects.get(pk=pk)
        except BillingFeature.DoesNotExist:
            return None

    def get(self, request, pk):
        feature = self.get_object(pk)
        if not feature:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = BillingFeatureSerializer(feature)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def put(self, request, pk):
        is_platform_admin = (
            request.user.is_staff and 
            getattr(request.user, 'tenant', None) is None
        )
        if not is_platform_admin:
            return Response({"detail": "Only platform administrators can edit features."}, status=status.HTTP_403_FORBIDDEN)
            
        feature = self.get_object(pk)
        if not feature:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            
        old_price = feature.price
        old_cycle = feature.billing_cycle
        
        serializer = BillingFeatureSerializer(feature, data=request.data, partial=False)
        if serializer.is_valid():
            updated_feature = serializer.save()
            try:
                FeatureBillingService.sync_feature_to_stripe(
                    updated_feature,
                    old_price=old_price,
                    old_cycle=old_cycle
                )
                updated_feature.save()
            except Exception as e:
                return Response({"error": f"Stripe update failed: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)
                
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def patch(self, request, pk):
        is_platform_admin = (
            request.user.is_staff and 
            getattr(request.user, 'tenant', None) is None
        )
        if not is_platform_admin:
            return Response({"detail": "Only platform administrators can edit features."}, status=status.HTTP_403_FORBIDDEN)
            
        feature = self.get_object(pk)
        if not feature:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            
        old_price = feature.price
        old_cycle = feature.billing_cycle
        
        serializer = BillingFeatureSerializer(feature, data=request.data, partial=True)
        if serializer.is_valid():
            updated_feature = serializer.save()
            try:
                FeatureBillingService.sync_feature_to_stripe(
                    updated_feature,
                    old_price=old_price,
                    old_cycle=old_cycle
                )
                updated_feature.save()
            except Exception as e:
                return Response({"error": f"Stripe update failed: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)
                
            return Response(serializer.data, status=status.HTTP_200_OK)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        is_platform_admin = (
            request.user.is_staff and 
            getattr(request.user, 'tenant', None) is None
        )
        if not is_platform_admin:
            return Response({"detail": "Only platform administrators can delete features."}, status=status.HTTP_403_FORBIDDEN)
            
        feature = self.get_object(pk)
        if not feature:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
            
        try:
            FeatureBillingService.delete_feature_from_stripe(feature)
              
            from apps.core.tenants.context import bypass_tenant_isolation
            with bypass_tenant_isolation():
                has_purchased = feature.subscriptions.exists()
                
            if has_purchased:
                feature.is_active = False
                feature.save(update_fields=['is_active'])
            else:
                feature.delete()
                
        except Exception as e:
            return Response({"error": f"Stripe delete failed: {str(e)}"}, status=status.HTTP_502_BAD_GATEWAY)
            
        return Response(status=status.HTTP_204_NO_CONTENT)


class BillingPlanListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        plans = BillingPlan.objects.filter(is_public=True).order_by('name')
        serializer = BillingPlanSerializer(plans, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class TenantBillingSubscriptionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tenant = _resolve_tenant_for_request(request)
        if not tenant:
            return Response(
                {"error": "No tenant associated with your account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        active_subs = (
            TenantBillingSubscription.all_objects
            .filter(tenant=tenant)
            .exclude(status__in=[
                TenantBillingSubscription.StatusChoices.CANCELED,
                TenantBillingSubscription.StatusChoices.INCOMPLETE
            ])
            .select_related('billing_plan')
            .prefetch_related('active_features')
            .order_by('-created_at')
        )

        if not active_subs.exists():
            return Response([], status=status.HTTP_200_OK)

        # Sync all active subscriptions with Stripe on-the-fly
        for sub in active_subs:
            # Self-healing: if stripe_subscription_id is missing, try to recover it from the checkout session
            if not sub.stripe_subscription_id and sub.stripe_checkout_session_id:
                try:
                    import stripe
                    from django.conf import settings
                    stripe.api_key = settings.STRIPE_SECRET_KEY
                    if sub.stripe_checkout_session_id.startswith("cs_"):
                        session = stripe.checkout.Session.retrieve(sub.stripe_checkout_session_id)
                        sub_id = session.get("subscription")
                        if sub_id:
                            sub.stripe_subscription_id = sub_id
                            sub.save(update_fields=["stripe_subscription_id"])
                except Exception as e:
                    logger.error(
                        "Failed to recover subscription ID from checkout session %s: %s",
                        sub.stripe_checkout_session_id,
                        e
                    )

            if sub.stripe_subscription_id:
                try:
                    import stripe
                    from django.conf import settings
                    stripe.api_key = settings.STRIPE_SECRET_KEY
                    stripe_sub = stripe.Subscription.retrieve(sub.stripe_subscription_id)
                     
                    cancel_at_period_end = getattr(stripe_sub, "cancel_at_period_end", False)
                    sub.cancel_at_period_end = cancel_at_period_end
                    update_fields = ["cancel_at_period_end", "stripe_subscription_id"]

                    current_period_end_ts = getattr(stripe_sub, "current_period_end", None)
                    if not current_period_end_ts:
                        items = getattr(stripe_sub, "items", None)
                        if items and hasattr(items, "data"):
                            current_period_end_ts = max(
                                [getattr(item, "current_period_end", None) for item in items.data if getattr(item, "current_period_end", None)],
                                default=None
                            )
                    if current_period_end_ts:
                        from datetime import datetime, timezone as dt_timezone
                        sub.current_period_end = datetime.fromtimestamp(
                            current_period_end_ts, tz=dt_timezone.utc
                        )
                        update_fields.append("current_period_end")
                        
                    sub.save(update_fields=update_fields)
                except Exception as e:
                    logger.error(
                        "Failed to fetch stripe subscription details for %s in view: %s",
                        sub.stripe_subscription_id,
                        e
                    )

        # Build list of active subscriptions with customized feature entitlement status & end dates
        from .billing_serializers import TenantBillingSubscriptionSerializer
        serializer_data = [TenantBillingSubscriptionSerializer(sub).data for sub in active_subs]

        return Response(serializer_data, status=status.HTTP_200_OK)


class TenantBillingSubscriptionCancelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not (
                PermissionService.has_permission(user, 'payments', 'subscriptions', 'edit')
                or PermissionService.has_permission(user, 'payments', 'billing', 'edit')
            ):
                return Response(
                    {"error": "You do not have permission to cancel subscriptions."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        elif user.role not in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN] and not (user.is_staff or user.is_superuser):
            return Response(
                {"error": "Only Gym Owners can cancel a subscription."},
                status=status.HTTP_403_FORBIDDEN,
            )

        tenant = _resolve_tenant_for_request(request)
        if not tenant:
            return Response(
                {"error": "No tenant associated with your account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        subscription_id = request.data.get("subscription_id")
        
        if subscription_id:
            billing_sub = (
                TenantBillingSubscription.objects
                .filter(tenant=tenant, id=subscription_id)
                .first()
            )
            if not billing_sub:
                return Response(
                    {"error": "No billing subscription found with the provided ID for this tenant."},
                    status=status.HTTP_404_NOT_FOUND,
                )
        else:
            from django.db.models import Case, When, Value, IntegerField
            billing_sub = (
                TenantBillingSubscription.objects
                .filter(tenant=tenant)
                .annotate(
                    is_active_sort=Case(
                        When(status=TenantBillingSubscription.StatusChoices.ACTIVE, then=Value(1)),
                        default=Value(0),
                        output_field=IntegerField()
                    )
                )
                .order_by('-is_active_sort', '-created_at')
                .first()
            )

            if not billing_sub:
                return Response(
                    {"error": "No billing subscription found for this tenant."},
                    status=status.HTTP_404_NOT_FOUND,
                )

        if not billing_sub.stripe_subscription_id:
            return Response(
                {"error": "No active Stripe subscription associated with this plan."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if billing_sub.status == TenantBillingSubscription.StatusChoices.CANCELED or billing_sub.cancel_at_period_end:
            return Response(
                {"error": "Subscription is already canceled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            import stripe
            from django.conf import settings
            stripe.api_key = settings.STRIPE_SECRET_KEY
            
            stripe.Subscription.modify(
                billing_sub.stripe_subscription_id,
                cancel_at_period_end=True
            )
            billing_sub.cancel_at_period_end = True
            billing_sub.save(update_fields=['cancel_at_period_end'])
            return Response(
                {"detail": "Subscription will be canceled at the end of the billing period."},
                status=status.HTTP_200_OK
            )
        except Exception as e:
            logger.error(
                "Error canceling tenant subscription %s: %s",
                billing_sub.stripe_subscription_id,
                e
            )
            return Response(
                {"error": "Failed to cancel subscription on Stripe."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class TenantSubscriptionPlatformFeaturesView(APIView):
    permission_classes = [IsAuthenticated]

    def _resolve_subscription(self, request, subscription_id=None):
        tenant = _resolve_tenant_for_request(request)
        user = request.user
        is_admin = user.is_superuser or user.is_staff or getattr(user, 'role', None) == UserRole.PLATFORM_ADMIN

        if not tenant and subscription_id and is_admin:
            sub = TenantBillingSubscription.all_objects.filter(id=subscription_id).first()
            if sub:
                return sub, None

        if not tenant:
            return None, Response({'error': 'No tenant context found.'}, status=status.HTTP_400_BAD_REQUEST)

        if subscription_id:
            sub = TenantBillingSubscription.all_objects.filter(id=subscription_id, tenant=tenant).first()
        else:
            sub = (
                TenantBillingSubscription.all_objects
                .filter(tenant=tenant)
                .exclude(status__in=[
                    TenantBillingSubscription.StatusChoices.CANCELED,
                    TenantBillingSubscription.StatusChoices.INCOMPLETE
                ])
                .order_by('-created_at')
                .first()
            )

        if not sub:
            return None, Response({'error': 'No active billing subscription found for this tenant.'}, status=status.HTTP_404_NOT_FOUND)

        return sub, None

    def get(self, request, subscription_id=None):
        sub, err = self._resolve_subscription(request, subscription_id)
        if err:
            return err
        from .billing_serializers import TenantBillingSubscriptionSerializer
        serializer = TenantBillingSubscriptionSerializer(sub)
        return Response({
            'subscription_id': str(sub.id),
            'android': serializer.data.get('android'),
            'ios': serializer.data.get('ios')
        }, status=status.HTTP_200_OK)

    def post(self, request, subscription_id=None):
        return self._update_platform_features(request, subscription_id)

    def patch(self, request, subscription_id=None):
        return self._update_platform_features(request, subscription_id)

    def _update_platform_features(self, request, subscription_id=None):
        sub, err = self._resolve_subscription(request, subscription_id)
        if err:
            return err

        data = request.data
        platform_features = dict(sub.platform_features or {})

        platform = data.get('platform')
        if platform:
            platform = str(platform).strip().lower()
            if platform not in ['android', 'ios']:
                return Response({'error': "Platform must be 'android' or 'ios'."}, status=status.HTTP_400_BAD_REQUEST)

            action = str(data.get('action', 'set')).lower()
            if action == 'reset':
                platform_features.pop(platform, None)
            elif action == 'add':
                feature_val = data.get('feature') or data.get('feature_code') or data.get('feature_id')
                if not feature_val:
                    return Response({'error': 'feature is required for add action.'}, status=status.HTTP_400_BAD_REQUEST)
                current_list = list(platform_features.get(platform, []))
                if not platform_features.get(platform):
                    current_list = [f.code for f in sub.active_features.all()]
                if str(feature_val) not in current_list:
                    current_list.append(str(feature_val))
                platform_features[platform] = current_list
            elif action == 'remove':
                feature_val = data.get('feature') or data.get('feature_code') or data.get('feature_id')
                if not feature_val:
                    return Response({'error': 'feature is required for remove action.'}, status=status.HTTP_400_BAD_REQUEST)
                current_list = list(platform_features.get(platform, []))
                if not platform_features.get(platform):
                    current_list = [f.code for f in sub.active_features.all()]
                if str(feature_val) in current_list:
                    current_list.remove(str(feature_val))
                platform_features[platform] = current_list
            else:
                features = data.get('features')
                if features is None:
                    return Response({'error': 'features list is required when setting platform features.'}, status=status.HTTP_400_BAD_REQUEST)
                platform_features[platform] = [str(f) for f in features]
        else:
            if 'android' in data:
                android_val = data.get('android')
                if android_val is None:
                    platform_features.pop('android', None)
                else:
                    platform_features['android'] = [str(f) for f in android_val]
            if 'ios' in data:
                ios_val = data.get('ios')
                if ios_val is None:
                    platform_features.pop('ios', None)
                else:
                    platform_features['ios'] = [str(f) for f in ios_val]

        sub.platform_features = platform_features
        sub.save(update_fields=['platform_features'])

        from .billing_serializers import TenantBillingSubscriptionSerializer
        serializer = TenantBillingSubscriptionSerializer(sub)
        return Response({
            'subscription_id': str(sub.id),
            'android': serializer.data.get('android'),
            'ios': serializer.data.get('ios')
        }, status=status.HTTP_200_OK)


class CreateCheckoutSessionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user

        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not (
                PermissionService.has_permission(user, 'payments', 'subscriptions', 'edit')
                or PermissionService.has_permission(user, 'payments', 'billing', 'edit')
            ):
                return Response(
                    {"error": "You do not have permission to initiate a subscription checkout."},
                    status=status.HTTP_403_FORBIDDEN,
                )
        elif user.role not in [UserRole.GYM_OWNER, UserRole.PLATFORM_ADMIN] and not (user.is_staff or user.is_superuser):
            return Response(
                {"error": "Only Gym Owners can initiate a subscription checkout."},
                status=status.HTTP_403_FORBIDDEN,
            )

        tenant = getattr(user, 'tenant', None)
        if not tenant:
            return Response(
                {"error": "No tenant is associated with your account."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = CheckoutRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        plan_slug = serializer.validated_data['plan']
        feature_ids = serializer.validated_data['feature_ids']

        try:
            result = FeatureBillingService.create_checkout_session(
                tenant=tenant,
                plan_slug=plan_slug,
                feature_ids=feature_ids,
                customer_email=user.email,
            )
        except BillingValidationError as exc:
            return Response(
                {"error": str(exc)},
                status=getattr(exc, 'status_code', status.HTTP_400_BAD_REQUEST),
            )
        except stripe.error.StripeError as exc:
            logger.error(
                "Stripe error during checkout for tenant %s: %s",
                tenant.id, str(exc),
            )
            return Response(
                {"error": "Payment provider error. Please try again later."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        except Exception as exc:
            logger.exception(
                "Unexpected error during checkout for tenant %s: %s",
                tenant.id, str(exc),
            )
            return Response(
                {"error": "An unexpected error occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(result, status=status.HTTP_200_OK)


@csrf_exempt
@require_POST
def stripe_checkout_webhook(request):
    payload = request.body
    sig_header = request.META.get('HTTP_STRIPE_SIGNATURE')
    event = None

    try:
        if stripe_checkout_webhook_secret == 'whsec_mock':
            event = json.loads(payload)
        else:
            event = stripe.Webhook.construct_event(
                payload, sig_header, stripe_checkout_webhook_secret
            )
    except ValueError:
        logger.error("Checkout webhook: invalid payload.")
        return HttpResponse(status=400)
    except stripe.error.SignatureVerificationError:
        logger.error("Checkout webhook: invalid Stripe signature.")
        return HttpResponse(status=400)
    except Exception as exc:
        logger.exception("Checkout webhook: unexpected parse error: %s", exc)
        return HttpResponse(status=400)

    if isinstance(event, dict):
        event_type = event.get('type')
        data_object = event.get('data', {}).get('object', {})
    else:
        event_type = event.type
        data_object = event.data.object

    logger.info("Checkout webhook received event: %s", event_type)

    if event_type == 'checkout.session.completed':
        session_dict = data_object if isinstance(data_object, dict) else data_object.to_dict()
        metadata = session_dict.get('metadata', {})
        if metadata.get('type') == 'package_purchase':
            try:
                from apps.payments.stripe_package_service import StripePackageService
                StripePackageService.handle_checkout_session_completed(session_dict)
            except Exception as exc:
                logger.exception("Error handling package checkout session: %s", exc)
        elif metadata.get('type') == 'external_package_checkout':
            try:
                from apps.payments.checkout_service import CheckoutIntegrationService
                event_dict = event if isinstance(event, dict) else (event.to_dict() if hasattr(event, 'to_dict') else {'id': getattr(event, 'id', None), 'type': event_type, 'data': {'object': session_dict}})
                CheckoutIntegrationService.fulfill_checkout_webhook(event_dict)
            except Exception as exc:
                logger.exception("Error handling external package checkout: %s", exc)
        else:
            try:
                billing_sub = FeatureBillingService.fulfill_checkout(session_dict)
                logger.info(
                    "checkout.session.completed fulfilled: sub_id=%s tenant=%s",
                    billing_sub.stripe_subscription_id,
                    billing_sub.tenant_id,
                )
            except ValueError as exc:
                logger.error("Checkout fulfillment error: %s", str(exc))
            except Exception as exc:
                logger.exception("Unexpected error fulfilling checkout: %s", exc)
                return HttpResponse(status=500)
    elif event_type == 'customer.subscription.updated':
        try:
            FeatureBillingService.handle_subscription_updated(data_object)
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_subscription_updated(data_object)
            logger.info("customer.subscription.updated handled in checkout webhook.")
        except Exception as exc:
            logger.exception("Error handling subscription.updated in checkout webhook: %s", exc)
    elif event_type == 'customer.subscription.deleted':
        try:
            FeatureBillingService.handle_subscription_deleted(data_object)
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_subscription_deleted(data_object)
            logger.info("customer.subscription.deleted handled in checkout webhook.")
        except Exception as exc:
            logger.exception("Error handling subscription.deleted in checkout webhook: %s", exc)
    elif event_type == 'invoice.payment_succeeded':
        try:
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_invoice_payment_succeeded(data_object)
            logger.info("invoice.payment_succeeded handled in checkout webhook.")
        except Exception as exc:
            logger.exception("Error handling invoice.payment_succeeded in checkout webhook: %s", exc)

        # Trigger referral reward processing/update if gym was referred by another gym
        try:
            from apps.payments.stripe_package_service import StripePackageService
            inv = data_object if isinstance(data_object, dict) else (data_object.to_dict() if hasattr(data_object, 'to_dict') else {})
            stripe_sub_id = StripePackageService.extract_subscription_id_from_invoice(inv)
            if stripe_sub_id:
                from apps.payments.models import TenantBillingSubscription
                from apps.core.tenants.services import TenantAdministrationService
                import decimal
                billing_sub = (
                    TenantBillingSubscription.all_objects
                    .select_related('tenant', 'tenant__referred_by')
                    .filter(stripe_subscription_id=stripe_sub_id)
                    .first()
                )
                if billing_sub and billing_sub.tenant and billing_sub.tenant.referred_by:
                    inv_amount = inv.get('amount_paid') or inv.get('total')
                    amount_dec = (decimal.Decimal(inv_amount) / decimal.Decimal(100)) if inv_amount else None
                    TenantAdministrationService.process_tenant_referral_reward(
                        tenant=billing_sub.tenant,
                        billing_subscription=billing_sub,
                        amount=amount_dec,
                        is_trial=False
                    )
        except Exception as exc:
            logger.exception("Error processing referral reward on invoice.payment_succeeded: %s", exc)

        # Trigger affiliate renewal points if gym was referred by an affiliate partner
        try:
            from apps.payments.stripe_package_service import StripePackageService
            inv = data_object if isinstance(data_object, dict) else (data_object.to_dict() if hasattr(data_object, 'to_dict') else {})
            billing_reason = inv.get('billing_reason')
            stripe_sub_id = StripePackageService.extract_subscription_id_from_invoice(inv)
            invoice_id = inv.get('id')
            if stripe_sub_id and billing_reason in ('subscription_cycle', 'subscription_update', 'manual'):
                from apps.payments.models import TenantBillingSubscription
                from apps.core.tenants.affiliate_service import AffiliateService
                billing_sub = (
                    TenantBillingSubscription.all_objects
                    .select_related('tenant', 'tenant__affiliate')
                    .filter(stripe_subscription_id=stripe_sub_id)
                    .first()
                )
                if billing_sub and billing_sub.tenant and getattr(billing_sub.tenant, 'affiliate_id', None):
                    AffiliateService.award_renewal_subscription_points(
                        tenant=billing_sub.tenant,
                        subscription=billing_sub,
                        invoice_id=invoice_id
                    )
        except Exception as exc:
            logger.exception("Error awarding affiliate renewal points on invoice.payment_succeeded: %s", exc)
    elif event_type == 'invoice.payment_failed':
        try:
            FeatureBillingService.handle_invoice_payment_failed(data_object)
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_invoice_payment_failed(data_object)
            logger.info("invoice.payment_failed handled in checkout webhook.")
        except Exception as exc:
            logger.exception("Error handling invoice.payment_failed in checkout webhook: %s", exc)
    elif event_type == 'charge.refunded':
        try:
            from apps.payments.stripe_package_service import StripePackageService
            StripePackageService.handle_charge_refunded(data_object)
            logger.info("charge.refunded handled in checkout webhook.")
        except Exception as exc:
            logger.exception("Error handling charge.refunded in checkout webhook: %s", exc)
    else:
        logger.info("Checkout webhook: unhandled event type '%s'", event_type)

    return HttpResponse(status=200)

class PackageCheckoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        if user.role != UserRole.CLIENT:
            return Response({"error": "Only clients can purchase packages."}, status=status.HTTP_403_FORBIDDEN)

        package_type_id = request.data.get('package_type_id')
        if not package_type_id:
            return Response({"error": "package_type_id is required."}, status=status.HTTP_400_BAD_REQUEST)

        from apps.scheduling.models import PackageType
        try:
            package_type = PackageType.objects.get(id=package_type_id, tenant=user.tenant)
        except PackageType.DoesNotExist:
            return Response({"error": "Package not found."}, status=status.HTTP_404_NOT_FOUND)

        from apps.payments.stripe_package_service import StripePackageService
        stripe.api_key = settings.STRIPE_SECRET_KEY
        tenant_currency = (user.tenant.currency or 'usd').lower() if user.tenant else 'usd'
        needs_price_sync = False
        if not package_type.stripe_price_id:
            needs_price_sync = True
        else:
            try:
                curr_price = stripe.Price.retrieve(package_type.stripe_price_id)
                if (
                    not getattr(curr_price, 'active', False)
                    or (getattr(curr_price, 'currency', '') or '').lower() != tenant_currency
                ):
                    needs_price_sync = True
            except Exception:
                needs_price_sync = True

        if needs_price_sync:
            StripePackageService.sync_package_to_stripe(package_type, currency=tenant_currency, archive_existing=True)
            package_type = PackageType.all_objects.get(id=package_type.id)

        if not package_type.is_active or not package_type.stripe_price_id:
            return Response({"error": "This package is not available for purchase."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            app_scheme = user.tenant.branding.get('app_scheme') if user.tenant.branding else None
            if not app_scheme:
                app_scheme = getattr(settings, 'DEEPLINK_SCHEME', 'fitverx')

            default_success = f"{app_scheme}://payment/success"
            default_cancel = f"{app_scheme}://payment/cancel"

            success_url = request.data.get('success_url', default_success)
            cancel_url = request.data.get('cancel_url', default_cancel)

            session = stripe.checkout.Session.create(
                line_items=[{
                    'price': package_type.stripe_price_id,
                    'quantity': 1,
                }],
                mode='subscription',
                customer_email=user.email,
                metadata={
                    "type": "package_purchase",
                    "tenant_id": str(user.tenant.id),
                    "client_id": str(user.id),
                    "package_type_id": str(package_type.id)
                },
                success_url=success_url,
                cancel_url=cancel_url,
            )
            return Response({"url": session.url}, status=status.HTTP_200_OK)
        except Exception as e:
            logger.error(f"Error creating checkout session for package {package_type_id}: {str(e)}")
            return Response({"error": "Failed to create checkout session."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class PackageCancelView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, package_id):
        user = request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'scheduling', 'packages', 'cancel'):
                return Response({"error": "You do not have permission to cancel packages."}, status=status.HTTP_403_FORBIDDEN)
        is_staff_actor = user.role in [
            UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.PLATFORM_ADMIN
        ] or user.is_superuser
        if user.role != UserRole.CLIENT and not is_staff_actor:
            return Response({"error": "Not authorized to cancel packages."}, status=status.HTTP_403_FORBIDDEN)

        from apps.scheduling.models import Package
        qs = Package.all_objects.filter(id=package_id, tenant=user.tenant)
        if not is_staff_actor:
            qs = qs.filter(client=user)
        package = qs.first()
        if not package:
            return Response({"error": "Package not found."}, status=status.HTTP_404_NOT_FOUND)

        if package.status == 'canceled' or package.cancel_at_period_end:
            return Response({"error": "Package is already canceled."}, status=status.HTTP_400_BAD_REQUEST)

        if not package.stripe_subscription_id:
            package.status = 'canceled'
            package.cancelled_at = timezone.now()
            package.save(update_fields=['status', 'cancelled_at'])
            try:
                from apps.rewards.referral_discount_service import ReferralDiscountService
                ReferralDiscountService.recalculate_for_referee(package.client)
            except Exception:
                pass
            return Response({"detail": "Package has been canceled successfully."}, status=status.HTTP_200_OK)

        try:
            stripe.Subscription.modify(
                package.stripe_subscription_id,
                cancel_at_period_end=True
            )
            package.cancel_at_period_end = True
            package.cancelled_at = timezone.now()
            package.save(update_fields=['cancel_at_period_end', 'cancelled_at'])
            return Response({"detail": "Subscription will be canceled at the end of the billing period."}, status=status.HTTP_200_OK)
        except Exception as e:
            logger.error(f"Error canceling subscription for package {package_id}: {str(e)}")
            return Response({"error": "Failed to cancel subscription."}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class PackageFreezeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, package_id):
        user = request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'scheduling', 'packages', 'freeze'):
                return Response({"error": "You do not have permission to freeze packages."}, status=status.HTTP_403_FORBIDDEN)
        if user.role not in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.PLATFORM_ADMIN] and not user.is_superuser:
            return Response({"error": "Only gym staff or owners can freeze memberships."}, status=status.HTTP_403_FORBIDDEN)

        from apps.scheduling.models import Package
        from django.utils.dateparse import parse_date
        package = Package.all_objects.filter(id=package_id, tenant=user.tenant).first()
        if not package:
            return Response({"error": "Package not found."}, status=status.HTTP_404_NOT_FOUND)
        if package.status == 'canceled':
            return Response({"error": "Cannot freeze a canceled package."}, status=status.HTTP_400_BAD_REQUEST)
        if package.status == 'frozen':
            return Response({"error": "Package is already frozen."}, status=status.HTTP_400_BAD_REQUEST)

        freeze_end_raw = request.data.get('freeze_end_date')
        freeze_end_date = parse_date(str(freeze_end_raw)) if freeze_end_raw else None
        freeze_reason = str(request.data.get('reason') or request.data.get('freeze_reason') or '').strip()

        if package.stripe_subscription_id:
            try:
                pause_payload = {'behavior': 'void'}
                if freeze_end_date:
                    from datetime import datetime, time as dt_time, timezone as dt_tz
                    resumes_at = int(datetime.combine(freeze_end_date, dt_time.min, tzinfo=dt_tz.utc).timestamp())
                    pause_payload['resumes_at'] = resumes_at
                stripe.Subscription.modify(package.stripe_subscription_id, pause_collection=pause_payload)
            except Exception as e:
                logger.warning(f"Stripe pause_collection failed for package {package_id}: {e}")

        package.status = 'frozen'
        package.frozen_at = timezone.now()
        package.freeze_end_date = freeze_end_date
        package.freeze_reason = freeze_reason
        package.save(update_fields=['status', 'frozen_at', 'freeze_end_date', 'freeze_reason'])
        try:
            from apps.rewards.referral_discount_service import ReferralDiscountService
            ReferralDiscountService.recalculate_for_referee(package.client)
        except Exception:
            pass
        return Response({
            "detail": "Membership frozen successfully.",
            "package_id": str(package.id),
            "status": package.status,
            "frozen_at": package.frozen_at.isoformat(),
            "freeze_end_date": package.freeze_end_date.isoformat() if package.freeze_end_date else None,
            "freeze_reason": package.freeze_reason,
        }, status=status.HTTP_200_OK)


class PackageUnfreezeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, package_id):
        user = request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'scheduling', 'packages', 'unfreeze'):
                return Response({"error": "You do not have permission to unfreeze packages."}, status=status.HTTP_403_FORBIDDEN)
        if user.role not in [UserRole.GYM_OWNER, UserRole.GYM_MANAGER, UserRole.FRONT_DESK, UserRole.PLATFORM_ADMIN] and not user.is_superuser:
            return Response({"error": "Only gym staff or owners can unfreeze memberships."}, status=status.HTTP_403_FORBIDDEN)

        from apps.scheduling.models import Package
        package = Package.all_objects.filter(id=package_id, tenant=user.tenant).first()
        if not package:
            return Response({"error": "Package not found."}, status=status.HTTP_404_NOT_FOUND)
        if package.status != 'frozen':
            return Response({"error": "Package is not currently frozen."}, status=status.HTTP_400_BAD_REQUEST)

        if package.stripe_subscription_id:
            try:
                stripe.Subscription.modify(package.stripe_subscription_id, pause_collection='')
            except Exception as e:
                logger.warning(f"Stripe resume pause_collection failed for package {package_id}: {e}")

        package.status = 'active'
        package.frozen_at = None
        package.freeze_end_date = None
        package.freeze_reason = ''
        package.save(update_fields=['status', 'frozen_at', 'freeze_end_date', 'freeze_reason'])
        try:
            from apps.rewards.referral_discount_service import ReferralDiscountService
            ReferralDiscountService.recalculate_for_referee(package.client)
        except Exception:
            pass
        return Response({
            "detail": "Membership unfrozen successfully.",
            "package_id": str(package.id),
            "status": package.status,
        }, status=status.HTTP_200_OK)


class TenantFinanceSummaryAPIView(APIView):
    """
    Returns a comprehensive financial summary for the Gym Owner's dashboard.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'payments', 'transactions', 'view'):
                return Response({"error": "Only Gym Owners can view financial summaries."}, status=status.HTTP_403_FORBIDDEN)
        elif user.role != UserRole.GYM_OWNER and not (user.is_staff or user.is_superuser or user.role == UserRole.PLATFORM_ADMIN):
            return Response({"error": "Only Gym Owners can view financial summaries."}, status=status.HTTP_403_FORBIDDEN)

        tenant = _resolve_tenant_for_request(request)
        if not tenant:
            return Response({"error": "No tenant associated with your account."}, status=status.HTTP_400_BAD_REQUEST)

        from django.db.models import Sum, Q
        import decimal
        from apps.scheduling.models import Package, PackageType, Payment

        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')

        charges = _apply_date_filters(
            PlatformLedger.all_objects.filter(tenant=tenant, type=PlatformLedger.TransactionType.CHARGE),
            start_date,
            end_date,
        )
        total_sales_gross = charges.aggregate(val=Sum('amount_gross'))['val'] or decimal.Decimal('0.00')
        total_platform_fees = charges.aggregate(val=Sum('platform_fee'))['val'] or decimal.Decimal('0.00')
        total_net_earned = charges.aggregate(val=Sum('amount_net'))['val'] or decimal.Decimal('0.00')

        payouts = _apply_date_filters(
            TenantPayout.all_objects.filter(tenant=tenant),
            start_date,
            end_date,
        ).order_by('-created_at')
        total_paid_payouts = payouts.filter(status=TenantPayout.StatusChoices.PAID).aggregate(val=Sum('amount'))['val'] or decimal.Decimal('0.00')
        total_pending_payouts = charges.filter(status=PlatformLedger.StatusChoices.PENDING).aggregate(val=Sum('amount_net'))['val'] or decimal.Decimal('0.00')

        subs = _apply_date_filters(
            PlatformLedger.all_objects.filter(tenant=tenant, type=PlatformLedger.TransactionType.SUBSCRIPTION),
            start_date,
            end_date,
        )
        total_expenses = subs.aggregate(val=Sum('amount_gross'))['val'] or decimal.Decimal('0.00')

        from django.db.models import Count
        package_types = PackageType.all_objects.filter(tenant=tenant).annotate(
            sales_count=Count('purchased_packages'),
            active_subscribers=Count('purchased_packages', filter=Q(purchased_packages__status='active'))
        )
        package_wise_revenue = []
        total_package_sales_count = 0

        for pt in package_types:
            completed_payments = Payment.all_objects.filter(
                tenant=tenant,
                status='completed',
                type='package_purchase',
            ).filter(Q(package_type=pt) | Q(package__package_type=pt))
            payment_tx_count = completed_payments.count()
            payments_sum = completed_payments.aggregate(val=Sum('amount'))['val']

            sales_count = max(pt.sales_count, payment_tx_count)
            total_package_sales_count += sales_count
            active_subscribers = pt.active_subscribers
            if payments_sum is not None and payments_sum > decimal.Decimal('0.00'):
                revenue = decimal.Decimal(str(payments_sum)).quantize(decimal.Decimal('0.01'))
            else:
                revenue = (decimal.Decimal(str(pt.price)) * pt.sales_count).quantize(decimal.Decimal('0.01'))

            package_wise_revenue.append({
                "package_id": str(pt.id),
                "package_name": pt.name,
                "price": str(pt.price),
                "billing_cycle": pt.billing_cycle,
                "total_sales_count": sales_count,
                "total_revenue": str(revenue),
                "active_subscribers_count": active_subscribers
            })

        unique_customers_count = Package.all_objects.filter(tenant=tenant).values('client').distinct().count()

        packages_list = Package.all_objects.filter(tenant=tenant).select_related('client', 'client__profile', 'package_type').order_by('-purchased_at')
        subscribers_data = []
        for p in packages_list:
            subscribers_data.append({
                "package_id": str(p.id),
                "client_id": str(p.client.id),
                "client_name": p.client.full_name,
                "client_email": p.client.email,
                "package_name": p.package_type.name,
                "purchased_at": p.purchased_at.isoformat() if p.purchased_at else None,
                "expires_at": p.expires_at.isoformat() if p.expires_at else None,
                "status": p.status,
                "credits_remaining": p.credits_remaining
            })

        tenant_currency = (tenant.currency or 'usd').lower()

        payments_qs = _apply_date_filters(
            Payment.all_objects.filter(tenant=tenant).select_related(
                'client', 'client__profile', 'package_type', 'package__package_type'
            ),
            start_date,
            end_date,
        )
        payment_type_filter = request.query_params.get('type')
        if payment_type_filter:
            payments_qs = payments_qs.filter(type=payment_type_filter)
        payment_status_filter = request.query_params.get('status')
        if payment_status_filter:
            payments_qs = payments_qs.filter(status=payment_status_filter)

        payments_data = []
        seen_refs = set()
        for pm in payments_qs.order_by('-created_at'):
            pkg_type = pm.package_type or (pm.package.package_type if pm.package_id and pm.package else None)
            if pm.provider_ref:
                seen_refs.add(pm.provider_ref)
            seen_refs.add(str(pm.id))
            payments_data.append({
                "id": str(pm.id),
                "payment_id": str(pm.id),
                "client_name": pm.client.full_name,
                "client_email": pm.client.email,
                "amount": str(pm.amount),
                "currency": tenant_currency,
                "type": pm.type,
                "package_name": pkg_type.name if pkg_type else None,
                "status": pm.status,
                "created_at": pm.created_at.isoformat() if pm.created_at else None,
                "provider_ref": pm.provider_ref
            })

        if not payment_type_filter:
            ledger_fallback = _apply_date_filters(
                PlatformLedger.all_objects.filter(
                    tenant=tenant,
                    type__in=[PlatformLedger.TransactionType.CHARGE, PlatformLedger.TransactionType.REFUND],
                ),
                start_date,
                end_date,
            ).order_by('-created_at')
            for entry in ledger_fallback:
                if entry.transaction_id in seen_refs:
                    continue
                payments_data.append({
                    "id": str(entry.id),
                    "payment_id": str(entry.id),
                    "client_name": entry.description or "Client Payment",
                    "client_email": "",
                    "amount": str(entry.amount_gross),
                    "currency": (entry.currency or tenant_currency).lower(),
                    "type": entry.type,
                    "package_name": entry.description or None,
                    "status": "refunded" if entry.type == PlatformLedger.TransactionType.REFUND else "completed",
                    "created_at": entry.created_at.isoformat() if entry.created_at else None,
                    "provider_ref": entry.transaction_id,
                })

        payouts_data = TenantPayoutSerializer(payouts, many=True).data

        from apps.payments.checkout_service import CheckoutIntegrationService
        currency_symbol = CheckoutIntegrationService.CURRENCY_SYMBOLS.get(tenant_currency, '$')

        return Response({
            "summary": {
                "currency": tenant_currency,
                "currency_symbol": currency_symbol,
                "total_sales": str(total_sales_gross),
                "total_platform_fees": str(total_platform_fees),
                "total_net_earnings": str(total_net_earned),
                "total_expenses": str(total_expenses),
                "total_paid_payouts": str(total_paid_payouts),
                "total_pending_payouts": str(total_pending_payouts),
            },
            "stripe_connect": {
                "is_connected": bool(tenant.stripe_account_id),
                "stripe_account_id": tenant.stripe_account_id,
            },
            "package_wise_revenue": package_wise_revenue,
            "analytics": {
                "total_package_sales": total_package_sales_count,
                "number_of_users_purchased": unique_customers_count,
            },
            "subscribers": subscribers_data,
            "payments_history": payments_data,
            "payouts_history": payouts_data,
        }, status=status.HTTP_200_OK)


class TenantPayoutListView(generics.ListAPIView):
    """
    Lists payout history for the current Gym Owner (tenant-scoped).
    """
    permission_classes = [IsAuthenticated]
    serializer_class = TenantPayoutSerializer

    def get_queryset(self):
        user = self.request.user
        if user.role == UserRole.GYM_MANAGER:
            from apps.users.permission_service import PermissionService
            if not PermissionService.has_permission(user, 'payments', 'transactions', 'view'):
                return TenantPayout.all_objects.none()
        elif user.role != UserRole.GYM_OWNER and not (user.is_staff or user.is_superuser or user.role == UserRole.PLATFORM_ADMIN):
            return TenantPayout.all_objects.none()

        tenant = _resolve_tenant_for_request(self.request)
        if not tenant:
            return TenantPayout.all_objects.none()

        queryset = _apply_date_filters(
            TenantPayout.all_objects.filter(tenant=tenant),
            self.request.query_params.get('start_date'),
            self.request.query_params.get('end_date'),
        )
        return queryset.order_by('-created_at')


class PlatformTenantFinanceBreakdownAPIView(APIView):
    """
    Returns a gym-by-gym financial breakdown list for Platform Admins.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if user.role != UserRole.PLATFORM_ADMIN:
            return Response({"error": "Only Platform Admins can view gym breakdowns."}, status=status.HTTP_403_FORBIDDEN)

        from django.db.models import Sum, Q
        from apps.core.tenants.context import bypass_tenant_isolation
        import decimal

        search = request.query_params.get('search')
        start_date = request.query_params.get('start_date')
        end_date = request.query_params.get('end_date')

        # Standard page & page_size pagination
        try:
            page = int(request.query_params.get('page', 1))
            page_size = int(request.query_params.get('page_size', 10))
        except ValueError:
            page = 1
            page_size = 10

        breakdown = []
        with bypass_tenant_isolation():
            tenants = Tenant.objects.all().order_by('name')
            if search:
                tenants = tenants.filter(Q(name__icontains=search) | Q(subdomain__icontains=search))
            
            total_count = tenants.count()
            start_idx = (page - 1) * page_size
            end_idx = start_idx + page_size
            paginated_tenants = tenants[start_idx:end_idx]

            for tenant in paginated_tenants:
                charges_filter = Q(tenant=tenant, type=PlatformLedger.TransactionType.CHARGE)
                payouts_filter = Q(tenant=tenant)

                if start_date:
                    charges_filter &= Q(created_at__gte=start_date)
                    payouts_filter &= Q(created_at__gte=start_date)
                if end_date:
                    charges_filter &= Q(created_at__lte=end_date)
                    payouts_filter &= Q(created_at__lte=end_date)

                charges = PlatformLedger.all_objects.filter(charges_filter)
                total_sales_gross = charges.aggregate(val=Sum('amount_gross'))['val'] or decimal.Decimal('0.00')
                total_platform_fees = charges.aggregate(val=Sum('platform_fee'))['val'] or decimal.Decimal('0.00')

                payouts = TenantPayout.all_objects.filter(payouts_filter)
                total_paid_payouts = payouts.filter(status=TenantPayout.StatusChoices.PAID).aggregate(val=Sum('amount'))['val'] or decimal.Decimal('0.00')
                total_pending_payouts = charges.filter(status=PlatformLedger.StatusChoices.PENDING).aggregate(val=Sum('amount_net'))['val'] or decimal.Decimal('0.00')

                breakdown.append({
                    "tenant_id": str(tenant.id),
                    "tenant_name": tenant.name,
                    "subdomain": tenant.subdomain,
                    "total_client_sales_gross": str(total_sales_gross),
                    "total_platform_fees": str(total_platform_fees),
                    "total_paid_payouts": str(total_paid_payouts),
                    "total_pending_payouts": str(total_pending_payouts),
                    "stripe_connect_status": "Connected" if tenant.stripe_account_id else "Not Connected"
                })

        return Response({
            "count": total_count,
            "page": page,
            "page_size": page_size,
            "results": breakdown
        }, status=status.HTTP_200_OK)

