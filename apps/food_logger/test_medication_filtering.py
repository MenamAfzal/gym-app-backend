from datetime import date

from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.food_logger.models import UserMedication
from apps.users.models import User, UserRole


class MedicationFilteringTestCase(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name='Gym A', subdomain='gym-a-meds')
        self.tenant_b = Tenant.objects.create(name='Gym B', subdomain='gym-b-meds')

        self.owner_a = User.objects.create_user(
            email='owner@gyma.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant_a,
        )
        self.client_1 = User.objects.create_user(
            email='client1@gyma.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_a,
        )
        self.client_2 = User.objects.create_user(
            email='client2@gyma.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_a,
        )
        self.client_b = User.objects.create_user(
            email='clientb@gymb.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_b,
        )

        today = date.today()
        self.med_1 = UserMedication.objects.create(
            user=self.client_1,
            medicine_name='Vitamin D',
            purpose='Wellness',
            dosage='1000 IU',
            frequency='Daily',
            start_date=today,
        )
        self.med_2 = UserMedication.objects.create(
            user=self.client_2,
            medicine_name='Magnesium',
            purpose='Recovery',
            dosage='400 mg',
            frequency='Daily',
            start_date=today,
        )
        self.med_b = UserMedication.objects.create(
            user=self.client_b,
            medicine_name='Iron',
            purpose='Energy',
            dosage='65 mg',
            frequency='Daily',
            start_date=today,
        )

        self.owner_api = APIClient(HTTP_X_TENANT_ID=str(self.tenant_a.id))
        self.owner_api.force_authenticate(user=self.owner_a)
        self.client_api = APIClient(HTTP_X_TENANT_ID=str(self.tenant_a.id))
        self.client_api.force_authenticate(user=self.client_1)

    def test_staff_filters_medications_by_user_param_and_aliases(self):
        for param in ('user', 'user_id', 'client_id', 'client'):
            resp = self.owner_api.get(f'/api/v1/foodloger/medications/?{param}={self.client_1.id}')
            self.assertEqual(resp.status_code, 200)
            items = resp.data if isinstance(resp.data, list) else resp.data.get('results', [])
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]['id'], self.med_1.id)

    def test_staff_cannot_access_other_tenant_medications_and_invalid_uuid_rejected(self):
        cross_resp = self.owner_api.get(f'/api/v1/foodloger/medications/?user={self.client_b.id}')
        self.assertEqual(cross_resp.status_code, 200)
        items = cross_resp.data if isinstance(cross_resp.data, list) else cross_resp.data.get('results', [])
        self.assertEqual(len(items), 0)

        bad_resp = self.owner_api.get('/api/v1/foodloger/medications/?user=not-a-uuid')
        self.assertEqual(bad_resp.status_code, 400)

    def test_client_only_sees_own_medications_even_with_other_user_param(self):
        resp = self.client_api.get(f'/api/v1/foodloger/medications/?user={self.client_2.id}')
        self.assertEqual(resp.status_code, 200)
        items = resp.data if isinstance(resp.data, list) else resp.data.get('results', [])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], self.med_1.id)
