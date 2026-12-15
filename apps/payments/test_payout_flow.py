from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.notifications.models import DeliveryPolicy, NotificationInbox
from apps.payments.models import PlatformLedger, TenantPayout
from apps.users.models import User, UserRole


def _mock_stripe_account(payouts_enabled=True, charges_enabled=True, details_submitted=True, currently_due=None):
    return SimpleNamespace(
        payouts_enabled=payouts_enabled,
        charges_enabled=charges_enabled,
        details_submitted=details_submitted,
        requirements=SimpleNamespace(currently_due=currently_due or []),
    )


class GymOwnerPayoutFlowTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name='Apex Fitness',
            subdomain='apex-fitness',
            stripe_account_id='acct_test_apex123',
        )
        self.owner = User.objects.create_user(
            email='owner@apex.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        self.client_user = User.objects.create_user(
            email='member@apex.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.platform_admin = User.objects.create_user(
            email='admin@platform.test',
            password='Password123!',
            role=UserRole.PLATFORM_ADMIN,
        )

        self.ledger_1 = PlatformLedger.all_objects.create(
            tenant=self.tenant,
            transaction_id='ch_test_001',
            amount_gross=Decimal('100.00'),
            platform_fee=Decimal('5.00'),
            amount_net=Decimal('95.00'),
            currency='usd',
            type=PlatformLedger.TransactionType.CHARGE,
            status=PlatformLedger.StatusChoices.PENDING,
        )
        self.ledger_2 = PlatformLedger.all_objects.create(
            tenant=self.tenant,
            transaction_id='ch_test_002',
            amount_gross=Decimal('100.00'),
            platform_fee=Decimal('5.00'),
            amount_net=Decimal('95.00'),
            currency='usd',
            type=PlatformLedger.TransactionType.CHARGE,
            status=PlatformLedger.StatusChoices.PENDING,
        )

        tenant_headers = {'HTTP_X_TENANT_ID': str(self.tenant.id)}
        self.owner_api = APIClient(**tenant_headers)
        self.owner_api.force_authenticate(user=self.owner)
        self.client_api = APIClient(**tenant_headers)
        self.client_api.force_authenticate(user=self.client_user)
        self.admin_api = APIClient()
        self.admin_api.force_authenticate(user=self.platform_admin)

    @patch('apps.payments.payout_service.stripe.Transfer.create')
    @patch('apps.payments.payout_service.stripe.Account.retrieve')
    def test_gym_owner_requests_payout_and_admin_approves_via_stripe(self, mock_acct, mock_transfer):
        mock_acct.return_value = _mock_stripe_account(payouts_enabled=True)
        mock_transfer.return_value = SimpleNamespace(id='tr_test_approved_001')

        bal_before = self.owner_api.get('/api/v1/payments/tenant/payouts/balance/')
        self.assertEqual(bal_before.status_code, 200)
        self.assertEqual(bal_before.data['available_balance'], '190.00')
        self.assertEqual(bal_before.data['in_review_balance'], '0.00')

        req_resp = self.owner_api.post(
            '/api/v1/payments/tenant/payouts/request/',
            {'notes': 'Monthly settlement'},
            format='json',
        )
        self.assertEqual(req_resp.status_code, 201)
        self.assertEqual(req_resp.data['status'], 'pending')
        self.assertEqual(req_resp.data['amount'], '190.00')
        payout_id = req_resp.data['id']

        admin_notif = NotificationInbox.all_objects.filter(
            recipient=self.platform_admin,
            title__icontains='Payout Request from Apex Fitness',
        )
        self.assertEqual(admin_notif.count(), 1)

        dup_req = self.owner_api.post('/api/v1/payments/tenant/payouts/request/', {}, format='json')
        self.assertEqual(dup_req.status_code, 400)

        bal_review = self.owner_api.get('/api/v1/payments/tenant/payouts/balance/')
        self.assertEqual(bal_review.data['available_balance'], '0.00')
        self.assertEqual(bal_review.data['in_review_balance'], '190.00')

        list_resp = self.admin_api.get('/api/v1/payments/admin/payouts/?status=pending')
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.data), 1)

        detail_resp = self.admin_api.get(f'/api/v1/payments/admin/payouts/{payout_id}/')
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(len(detail_resp.data['ledger_entries']), 2)

        approve_resp = self.admin_api.post(f'/api/v1/payments/admin/payouts/{payout_id}/approve/')
        self.assertEqual(approve_resp.status_code, 200)
        self.assertEqual(approve_resp.data['status'], 'paid')
        self.assertEqual(approve_resp.data['stripe_payout_id'], 'tr_test_approved_001')
        self.assertIsNotNone(approve_resp.data['paid_at'])

        mock_transfer.assert_called_once()
        _, kwargs = mock_transfer.call_args
        self.assertEqual(kwargs['amount'], 19000)
        self.assertEqual(kwargs['currency'], 'usd')
        self.assertEqual(kwargs['destination'], 'acct_test_apex123')

        self.ledger_1.refresh_from_db()
        self.ledger_2.refresh_from_db()
        self.assertEqual(self.ledger_1.status, PlatformLedger.StatusChoices.PAID)
        self.assertEqual(self.ledger_2.status, PlatformLedger.StatusChoices.PAID)

        owner_notif = NotificationInbox.all_objects.filter(
            recipient=self.owner,
            title='Payout Approved & Transferred',
        )
        self.assertEqual(owner_notif.count(), 1)
        self.assertEqual(owner_notif.first().delivery_policy, DeliveryPolicy.PUSH_AND_EMAIL)

    @patch('apps.payments.payout_service.stripe.Account.retrieve')
    def test_admin_rejects_payout_with_reason_releases_balance_and_notifies_owner(self, mock_acct):
        mock_acct.return_value = _mock_stripe_account(payouts_enabled=True)

        req_resp = self.owner_api.post('/api/v1/payments/tenant/payouts/request/', {}, format='json')
        self.assertEqual(req_resp.status_code, 201)
        payout_id = req_resp.data['id']

        no_reason = self.admin_api.post(f'/api/v1/payments/admin/payouts/{payout_id}/reject/', {}, format='json')
        self.assertEqual(no_reason.status_code, 400)

        reject_resp = self.admin_api.post(
            f'/api/v1/payments/admin/payouts/{payout_id}/reject/',
            {'rejection_reason': 'Pending chargeback dispute on recent transaction.'},
            format='json',
        )
        self.assertEqual(reject_resp.status_code, 200)
        self.assertEqual(reject_resp.data['status'], 'rejected')
        self.assertEqual(
            reject_resp.data['rejection_reason'],
            'Pending chargeback dispute on recent transaction.',
        )

        self.ledger_1.refresh_from_db()
        self.assertIsNone(self.ledger_1.payout_id)
        self.assertEqual(self.ledger_1.status, PlatformLedger.StatusChoices.PENDING)

        bal_after = self.owner_api.get('/api/v1/payments/tenant/payouts/balance/')
        self.assertEqual(bal_after.data['available_balance'], '190.00')
        self.assertEqual(bal_after.data['in_review_balance'], '0.00')

        owner_notif = NotificationInbox.all_objects.filter(
            recipient=self.owner,
            title='Payout Request Rejected',
        ).first()
        self.assertIsNotNone(owner_notif)
        self.assertIn('Pending chargeback dispute on recent transaction.', owner_notif.body)
        self.assertEqual(owner_notif.delivery_policy, DeliveryPolicy.PUSH_AND_EMAIL)

        history_resp = self.owner_api.get('/api/v1/payments/tenant/payouts/')
        self.assertEqual(history_resp.status_code, 200)
        items = history_resp.data if isinstance(history_resp.data, list) else history_resp.data.get('results', [])
        self.assertEqual(items[0]['rejection_reason'], 'Pending chargeback dispute on recent transaction.')

    @patch('apps.payments.payout_service.stripe.Transfer.create')
    @patch('apps.payments.payout_service.stripe.Account.retrieve')
    def test_stripe_transfer_failure_marks_failed_and_allows_admin_retry(self, mock_acct, mock_transfer):
        mock_acct.return_value = _mock_stripe_account(payouts_enabled=True)

        req_resp = self.owner_api.post('/api/v1/payments/tenant/payouts/request/', {}, format='json')
        payout_id = req_resp.data['id']

        mock_transfer.side_effect = RuntimeError('Insufficient funds in platform Stripe balance')
        fail_resp = self.admin_api.post(f'/api/v1/payments/admin/payouts/{payout_id}/approve/')
        self.assertEqual(fail_resp.status_code, 502)
        self.assertEqual(fail_resp.data['status'], 'failed')
        self.assertIn('Insufficient funds', fail_resp.data['failure_reason'])

        self.ledger_1.refresh_from_db()
        self.assertEqual(self.ledger_1.status, PlatformLedger.StatusChoices.PENDING)

        mock_transfer.side_effect = None
        mock_transfer.return_value = SimpleNamespace(id='tr_test_retry_ok')
        retry_resp = self.admin_api.post(f'/api/v1/payments/admin/payouts/{payout_id}/approve/')
        self.assertEqual(retry_resp.status_code, 200)
        self.assertEqual(retry_resp.data['status'], 'paid')
        self.assertEqual(retry_resp.data['stripe_payout_id'], 'tr_test_retry_ok')

    @patch('apps.payments.payout_service.stripe.Account.retrieve')
    def test_onboarding_guard_and_role_permissions(self, mock_acct):
        mock_acct.return_value = _mock_stripe_account(payouts_enabled=False, currently_due=['external_account'])
        blocked = self.owner_api.post('/api/v1/payments/tenant/payouts/request/', {}, format='json')
        self.assertEqual(blocked.status_code, 400)

        self.assertEqual(self.client_api.get('/api/v1/payments/tenant/payouts/balance/').status_code, 403)
        self.assertEqual(self.client_api.post('/api/v1/payments/tenant/payouts/request/', {}, format='json').status_code, 403)
        self.assertEqual(self.owner_api.get('/api/v1/payments/admin/payouts/').status_code, 403)

    @patch('apps.payments.views.stripe.AccountLink.create')
    @patch('apps.payments.views.stripe.Account.create')
    def test_connect_onboarding_creates_account_when_missing_and_self_heals_unconnected_account(self, mock_acct_create, mock_link_create):
        import stripe

        # 1. Tenant has no stripe_account_id yet -> creates Express account + onboarding link
        self.tenant.stripe_account_id = None
        self.tenant.save(update_fields=['stripe_account_id'])
        mock_acct_create.return_value = SimpleNamespace(id='acct_fresh_001')
        mock_link_create.return_value = SimpleNamespace(url='https://connect.stripe.com/setup/e/acct_fresh_001')

        resp1 = self.owner_api.post('/api/v1/payments/connect/', {}, format='json')
        self.assertEqual(resp1.status_code, 200, resp1.data)
        self.assertEqual(resp1.data['url'], 'https://connect.stripe.com/setup/e/acct_fresh_001')
        self.assertEqual(resp1.data['stripe_account_id'], 'acct_fresh_001')
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.stripe_account_id, 'acct_fresh_001')

        # 2. Tenant has a stale/unconnected stripe_account_id -> self-heals instead of returning 500
        self.tenant.stripe_account_id = 'acct_stale_other_platform'
        self.tenant.save(update_fields=['stripe_account_id'])
        mock_acct_create.return_value = SimpleNamespace(id='acct_recreated_002')
        mock_link_create.side_effect = [
            stripe.error.InvalidRequestError(
                'You requested an account link for an account that is not connected to your platform or does not exist.',
                param='account',
            ),
            SimpleNamespace(url='https://connect.stripe.com/setup/e/acct_recreated_002'),
        ]

        resp2 = self.owner_api.post('/api/v1/payments/connect/', {}, format='json')
        self.assertEqual(resp2.status_code, 200, resp2.data)
        self.assertEqual(resp2.data['url'], 'https://connect.stripe.com/setup/e/acct_recreated_002')
        self.assertEqual(resp2.data['stripe_account_id'], 'acct_recreated_002')
        self.tenant.refresh_from_db()
        self.assertEqual(self.tenant.stripe_account_id, 'acct_recreated_002')

    @patch('apps.payments.payout_service.stripe.Account.retrieve')
    def test_connect_status_returns_disconnected_for_stale_account(self, mock_retrieve):
        import stripe

        mock_retrieve.side_effect = stripe.error.InvalidRequestError(
            'No such account: acct_test_apex123',
            param='account',
        )
        resp = self.owner_api.get('/api/v1/payments/connect/status/')
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertFalse(resp.data['is_connected'])
        self.assertIsNone(resp.data['stripe_account_id'])
