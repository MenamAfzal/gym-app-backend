from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.notifications.models import DeliveryPolicy, NotificationInbox
from apps.payments.billing_service import FeatureBillingService
from apps.payments.models import (
    BillingPayment,
    BillingPlan,
    BillingRefundRequest,
    TenantBillingSubscription,
)
from apps.users.models import User, UserRole


class BillingPaymentsAndRefundsTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Pulse Gym', subdomain='pulse-gym-bill')
        self.owner = User.objects.create_user(
            email='owner@pulse.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        self.client_user = User.objects.create_user(
            email='member@pulse.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.super_admin = User.objects.create_user(
            email='super@platform.test',
            password='Password123!',
            role=UserRole.PLATFORM_ADMIN,
        )

        self.basic_plan, _ = BillingPlan.objects.get_or_create(
            slug=BillingPlan.PlanSlug.BASIC,
            defaults={'name': 'Basic Plan', 'allowed_feature_count': 3},
        )
        self.premium_plan, _ = BillingPlan.objects.get_or_create(
            slug=BillingPlan.PlanSlug.PREMIUM,
            defaults={'name': 'Premium Plan', 'allowed_feature_count': None},
        )

        now = timezone.now()
        self.basic_sub = TenantBillingSubscription.all_objects.create(
            tenant=self.tenant,
            billing_plan=self.basic_plan,
            stripe_subscription_id='sub_basic_old_001',
            status=TenantBillingSubscription.StatusChoices.CANCELED,
        )
        self.premium_sub = TenantBillingSubscription.all_objects.create(
            tenant=self.tenant,
            billing_plan=self.premium_plan,
            stripe_subscription_id='sub_premium_active_001',
            status=TenantBillingSubscription.StatusChoices.ACTIVE,
            current_period_end=now + timedelta(days=30),
        )

        self.basic_payment = BillingPayment.all_objects.create(
            tenant=self.tenant,
            subscription=self.basic_sub,
            billing_plan=self.basic_plan,
            plan_name='Basic Plan',
            amount=Decimal('49.00'),
            currency='usd',
            status=BillingPayment.StatusChoices.PAID,
            paid_at=now - timedelta(days=3),
            billing_month=(now - timedelta(days=3)).strftime('%Y-%m'),
            stripe_payment_intent_id='pi_basic_001',
            description='Feature Plan Purchase: Basic Plan',
        )
        self.premium_payment = BillingPayment.all_objects.create(
            tenant=self.tenant,
            subscription=self.premium_sub,
            billing_plan=self.premium_plan,
            plan_name='Premium Plan',
            amount=Decimal('99.00'),
            currency='usd',
            status=BillingPayment.StatusChoices.PAID,
            paid_at=now - timedelta(days=1),
            billing_month=(now - timedelta(days=1)).strftime('%Y-%m'),
            stripe_payment_intent_id='pi_premium_001',
            description='Feature Plan Purchase: Premium Plan',
        )

        old_date = now - timedelta(days=45)
        self.old_month_payment = BillingPayment.all_objects.create(
            tenant=self.tenant,
            subscription=self.basic_sub,
            billing_plan=self.basic_plan,
            plan_name='Basic Plan',
            amount=Decimal('49.00'),
            currency='usd',
            status=BillingPayment.StatusChoices.PAID,
            paid_at=old_date,
            billing_month=old_date.strftime('%Y-%m'),
            stripe_payment_intent_id='pi_basic_old_month',
            description='Monthly Renewal: Basic Plan',
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.client_user)
        self.admin_api = APIClient()
        self.admin_api.force_authenticate(user=self.super_admin)

    def test_monthly_billing_payments_history_and_invoice_renewal_recording(self):
        resp = self.owner_api.get('/api/v1/payments/billing/payments/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['refund_window_days'], 14)
        self.assertEqual(resp.data['summary']['payment_count'], 3)
        self.assertEqual(resp.data['summary']['total_paid'], '197.00')
        self.assertGreaterEqual(len(resp.data['monthly_groups']), 2)

        old_month = self.old_month_payment.billing_month
        filtered = self.owner_api.get(f'/api/v1/payments/billing/payments/?month={old_month}')
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(filtered.data['summary']['payment_count'], 1)
        self.assertFalse(filtered.data['payments'][0]['is_refund_eligible'])

        recorded = FeatureBillingService.record_subscription_invoice_payment({
            'id': 'in_renewal_001',
            'subscription': 'sub_premium_active_001',
            'amount_paid': 9900,
            'currency': 'usd',
            'payment_intent': 'pi_renewal_001',
            'billing_reason': 'subscription_cycle',
        })
        self.assertIsNotNone(recorded)
        self.assertEqual(recorded.amount, Decimal('99.00'))

        duplicate = FeatureBillingService.record_subscription_invoice_payment({
            'id': 'in_renewal_001',
            'subscription': 'sub_premium_active_001',
            'amount_paid': 9900,
            'currency': 'usd',
        })
        self.assertEqual(duplicate.id, recorded.id)

    @patch('apps.payments.billing_refund_service.stripe.Refund.create')
    def test_upgrade_basic_partial_and_full_stripe_refund_workflow(self, mock_refund):
        mock_refund.side_effect = [
            SimpleNamespace(id='re_partial_001'),
            SimpleNamespace(id='re_remaining_002'),
        ]

        req_resp = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{self.basic_payment.id}/refund-request/',
            {'reason': 'Upgraded from Basic to Premium within 3 days'},
            format='json',
        )
        self.assertEqual(req_resp.status_code, 201)
        self.assertEqual(req_resp.data['status'], 'pending')
        refund_id = req_resp.data['id']

        dup_req = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{self.basic_payment.id}/refund-request/',
            {'reason': 'Duplicate request'},
            format='json',
        )
        self.assertEqual(dup_req.status_code, 400)

        admin_notif = NotificationInbox.all_objects.filter(
            recipient=self.super_admin,
            title__icontains='Billing Refund Request from Pulse Gym',
        )
        self.assertEqual(admin_notif.count(), 1)

        partial_approve = self.admin_api.post(
            f'/api/v1/payments/admin/billing/refund-requests/{refund_id}/approve/',
            {'refund_amount': '25.00', 'admin_notes': 'Pro-rated partial refund for unused Basic days'},
            format='json',
        )
        self.assertEqual(partial_approve.status_code, 200)
        self.assertEqual(partial_approve.data['status'], 'refunded')
        self.assertEqual(partial_approve.data['approved_amount'], '25.00')
        self.assertEqual(partial_approve.data['stripe_refund_id'], 're_partial_001')

        self.basic_payment.refresh_from_db()
        self.premium_sub.refresh_from_db()
        self.assertEqual(self.basic_payment.status, BillingPayment.StatusChoices.PARTIALLY_REFUNDED)
        self.assertEqual(self.basic_payment.refunded_amount, Decimal('25.00'))
        self.assertEqual(self.premium_sub.status, TenantBillingSubscription.StatusChoices.ACTIVE)

        direct_rest = self.admin_api.post(
            f'/api/v1/payments/admin/billing/payments/{self.basic_payment.id}/refund/',
            {'reason': 'Refunding remaining balance after upgrade', 'refund_amount': '24.00'},
            format='json',
        )
        self.assertEqual(direct_rest.status_code, 200)
        self.basic_payment.refresh_from_db()
        self.assertEqual(self.basic_payment.status, BillingPayment.StatusChoices.REFUNDED)
        self.assertEqual(self.basic_payment.refunded_amount, Decimal('49.00'))

        tab_resp = self.owner_api.get('/api/v1/payments/billing/payments/')
        basic_row = next(p for p in tab_resp.data['payments'] if p['id'] == str(self.basic_payment.id))
        self.assertEqual(basic_row['status'], 'refunded')
        self.assertEqual(len(basic_row['refunds']), 2)
        self.assertEqual(tab_resp.data['summary']['total_refunded'], '49.00')

    @patch('apps.payments.billing_refund_service.stripe.Subscription.delete')
    @patch('apps.payments.billing_refund_service.stripe.Refund.create')
    def test_refund_on_active_plan_cancels_subscription_and_window_enforced(self, mock_refund, mock_sub_del):
        mock_refund.return_value = SimpleNamespace(id='re_active_cancel_001')

        expired_req = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{self.old_month_payment.id}/refund-request/',
            {'reason': 'Too old'},
            format='json',
        )
        self.assertEqual(expired_req.status_code, 400)
        self.assertIn('14 days', str(expired_req.data))

        active_req = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{self.premium_payment.id}/refund-request/',
            {'reason': 'No longer need Premium plan'},
            format='json',
        )
        self.assertEqual(active_req.status_code, 201)

        approve_resp = self.admin_api.post(
            f'/api/v1/payments/admin/billing/refund-requests/{active_req.data["id"]}/approve/',
            {},
            format='json',
        )
        self.assertEqual(approve_resp.status_code, 200)
        mock_sub_del.assert_called_once_with('sub_premium_active_001')

        self.premium_sub.refresh_from_db()
        self.assertEqual(self.premium_sub.status, TenantBillingSubscription.StatusChoices.CANCELED)

    def test_super_admin_rejection_with_reason_and_permissions(self):
        req_resp = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{self.basic_payment.id}/refund-request/',
            {'reason': 'Accidental purchase'},
            format='json',
        )
        refund_id = req_resp.data['id']

        no_reason = self.admin_api.post(
            f'/api/v1/payments/admin/billing/refund-requests/{refund_id}/reject/',
            {},
            format='json',
        )
        self.assertEqual(no_reason.status_code, 400)

        reject_resp = self.admin_api.post(
            f'/api/v1/payments/admin/billing/refund-requests/{refund_id}/reject/',
            {'rejection_reason': 'Features were actively used during the billing period.'},
            format='json',
        )
        self.assertEqual(reject_resp.status_code, 200)
        self.assertEqual(reject_resp.data['status'], 'rejected')

        owner_notif = NotificationInbox.all_objects.filter(
            recipient=self.owner,
            title='Billing Refund Request Rejected',
        ).first()
        self.assertIsNotNone(owner_notif)
        self.assertIn('Features were actively used', owner_notif.body)
        self.assertEqual(owner_notif.delivery_policy, DeliveryPolicy.PUSH_AND_EMAIL)

        self.assertEqual(self.client_api.get('/api/v1/payments/billing/payments/').status_code, 403)
        self.assertEqual(self.owner_api.get('/api/v1/payments/admin/billing/refund-requests/').status_code, 403)

    @patch('apps.payments.billing_refund_service.stripe.Invoice.retrieve')
    @patch('apps.payments.billing_refund_service.stripe.Refund.create')
    def test_stripe_2025_invoice_payments_refund_target_resolution(self, mock_refund, mock_inv_retrieve):
        """Stripe API >= 2025-03-31.basil moves payment_intent into invoice.payments.data."""
        payment = BillingPayment.all_objects.create(
            tenant=self.tenant,
            plan_name='Starter Monthly',
            amount=Decimal('29.00'),
            currency='usd',
            status=BillingPayment.StatusChoices.PAID,
            paid_at=timezone.now(),
            stripe_invoice_id='in_basil_2025_001',
            stripe_payment_intent_id=None,
            stripe_charge_id=None,
        )
        mock_inv_retrieve.return_value = {
            'id': 'in_basil_2025_001',
            'status': 'paid',
            'payments': {
                'data': [
                    {
                        'status': 'paid',
                        'payment': {
                            'type': 'payment_intent',
                            'payment_intent': 'pi_basil_2025_999',
                        },
                    }
                ]
            },
        }
        mock_refund.return_value = SimpleNamespace(id='re_basil_001')

        req_resp = self.owner_api.post(
            f'/api/v1/payments/billing/payments/{payment.id}/refund-request/',
            {'reason': 'Testing Stripe 2025+ invoice refund'},
            format='json',
        )
        self.assertEqual(req_resp.status_code, 201)

        approve_resp = self.admin_api.post(
            f'/api/v1/payments/admin/billing/refund-requests/{req_resp.data["id"]}/approve/',
            {'refund_amount': '10.00'},
            format='json',
        )
        self.assertEqual(approve_resp.status_code, 200)
        self.assertEqual(approve_resp.data['status'], 'refunded')
        payment.refresh_from_db()
        self.assertEqual(payment.stripe_payment_intent_id, 'pi_basil_2025_999')
        mock_refund.assert_called_once()
        self.assertEqual(mock_refund.call_args.kwargs['payment_intent'], 'pi_basil_2025_999')
