from decimal import Decimal

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.payments.models import PlatformLedger, TenantPayout
from apps.scheduling.models import Location, PackageType, Payment
from apps.users.models import User, UserRole


class FinancePaymentsSubtabTestCase(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name='Gym Alpha', subdomain='gym-alpha-fin')
        self.tenant_b = Tenant.objects.create(name='Gym Beta', subdomain='gym-beta-fin')

        self.owner_a = User.objects.create_user(
            email='owner@alpha.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant_a,
        )
        self.client_a = User.objects.create_user(
            email='member@alpha.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_a,
        )
        self.client_b = User.objects.create_user(
            email='member@beta.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_b,
        )

        self.loc_a = Location.all_objects.create(tenant=self.tenant_a, name='Main', address='1 St')
        self.pkg_type_a = PackageType.all_objects.create(
            tenant=self.tenant_a,
            location=self.loc_a,
            name='10 Class Pack',
            credit_count=10,
            price=Decimal('100.00'),
            validity_days=30,
        )

        self.pay_pkg = Payment.all_objects.create(
            tenant=self.tenant_a,
            client=self.client_a,
            amount=Decimal('100.00'),
            type='package_purchase',
            package_type=self.pkg_type_a,
            status='completed',
            provider_ref='pi_alpha_001',
            idempotency_key='idem_alpha_001',
        )
        self.pay_dropin = Payment.all_objects.create(
            tenant=self.tenant_a,
            client=self.client_a,
            amount=Decimal('25.00'),
            type='drop_in',
            status='completed',
            provider_ref='pi_alpha_002',
            idempotency_key='idem_alpha_002',
        )
        self.pay_other_tenant = Payment.all_objects.create(
            tenant=self.tenant_b,
            client=self.client_b,
            amount=Decimal('200.00'),
            type='package_purchase',
            status='completed',
            provider_ref='pi_beta_001',
            idempotency_key='idem_beta_001',
        )

        self.ledger_only = PlatformLedger.all_objects.create(
            tenant=self.tenant_a,
            transaction_id='ch_ledger_only_003',
            amount_gross=Decimal('50.00'),
            platform_fee=Decimal('2.50'),
            amount_net=Decimal('47.50'),
            currency='usd',
            description='Direct Stripe Charge',
            type=PlatformLedger.TransactionType.CHARGE,
            status=PlatformLedger.StatusChoices.PENDING,
        )
        self.ledger_beta = PlatformLedger.all_objects.create(
            tenant=self.tenant_b,
            transaction_id='ch_beta_001',
            amount_gross=Decimal('200.00'),
            platform_fee=Decimal('10.00'),
            amount_net=Decimal('190.00'),
            currency='usd',
            type=PlatformLedger.TransactionType.CHARGE,
            status=PlatformLedger.StatusChoices.PENDING,
        )
        self.payout_a = TenantPayout.all_objects.create(
            tenant=self.tenant_a,
            amount=Decimal('95.00'),
            currency='usd',
            status=TenantPayout.StatusChoices.PAID,
        )

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner_a)

    def test_finance_summary_returns_payments_without_tenant_header_and_includes_today(self):
        today = timezone.now().date().isoformat()
        resp = self.owner_api.get(f'/api/v1/payments/tenant/finance/summary/?start_date={today}&end_date={today}')
        self.assertEqual(resp.status_code, 200)

        payments = resp.data['payments_history']
        refs = {p['provider_ref'] for p in payments}
        self.assertEqual(refs, {'pi_alpha_001', 'pi_alpha_002', 'ch_ledger_only_003'})
        self.assertNotIn('pi_beta_001', refs)
        self.assertEqual(Decimal(resp.data['summary']['total_sales']), Decimal('175.00'))
        self.assertEqual(len(resp.data['payouts_history']), 1)

    def test_tenant_ledgers_and_payouts_work_without_tenant_header_and_stay_isolated(self):
        ledgers_resp = self.owner_api.get('/api/v1/payments/tenant-ledgers/')
        self.assertEqual(ledgers_resp.status_code, 200)
        items = ledgers_resp.data if isinstance(ledgers_resp.data, list) else ledgers_resp.data.get('results', [])
        tx_ids = {i['transaction_id'] for i in items}
        self.assertIn('ch_ledger_only_003', tx_ids)
        self.assertIn(str(self.pay_pkg.id), tx_ids)
        self.assertIn(str(self.pay_dropin.id), tx_ids)
        self.assertNotIn('ch_beta_001', tx_ids)

        payouts_resp = self.owner_api.get('/api/v1/payments/tenant/payouts/')
        self.assertEqual(payouts_resp.status_code, 200)
        p_items = payouts_resp.data if isinstance(payouts_resp.data, list) else payouts_resp.data.get('results', [])
        self.assertEqual(len(p_items), 1)
        self.assertEqual(p_items[0]['id'], str(self.payout_a.id))
