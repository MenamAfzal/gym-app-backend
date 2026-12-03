import uuid

from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.payments.models import TenantCheckoutConfig
from apps.scheduling.models import ClassTemplate, Location, Modality
from apps.users.models import User, UserRole


class ModalityAPITestCase(TestCase):
    def setUp(self):
        self.tenant_a = Tenant.objects.create(name='Fitverx Studio', subdomain='fitverx-studio')
        self.tenant_b = Tenant.objects.create(name='Other Studio', subdomain='other-studio')

        self.owner_a = User.objects.create_user(
            email='owner@fitverx.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant_a,
        )
        self.client_a = User.objects.create_user(
            email='client@fitverx.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant_a,
        )
        self.trainer_a = User.objects.create_user(
            email='trainer@fitverx.test',
            password='Password123!',
            role=UserRole.TRAINER,
            tenant=self.tenant_a,
        )
        self.owner_b = User.objects.create_user(
            email='owner@other.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant_b,
        )

        self.pilates = Modality.all_objects.create(
            tenant=self.tenant_a,
            name='Pilates',
            slug='pilates',
            description='Reformer and mat pilates sessions.',
            image_url='https://cdn.example.com/pilates.jpg',
            availability_status=Modality.AvailabilityStatus.AVAILABLE,
            display_order=1,
            is_active=True,
        )
        self.yoga = Modality.all_objects.create(
            tenant=self.tenant_a,
            name='Yoga',
            slug='yoga',
            description='Vinyasa and restorative yoga.',
            image_url='https://cdn.example.com/yoga.jpg',
            availability_status=Modality.AvailabilityStatus.COMING_SOON,
            display_order=2,
            is_active=True,
        )
        self.boxing = Modality.all_objects.create(
            tenant=self.tenant_a,
            name='Boxing',
            slug='boxing',
            description='High-intensity boxing.',
            availability_status=Modality.AvailabilityStatus.UNAVAILABLE,
            display_order=3,
            is_active=True,
        )
        self.inactive_modality = Modality.all_objects.create(
            tenant=self.tenant_a,
            name='Hidden Recovery',
            slug='hidden-recovery',
            availability_status=Modality.AvailabilityStatus.AVAILABLE,
            display_order=4,
            is_active=False,
        )
        self.tenant_b_modality = Modality.all_objects.create(
            tenant=self.tenant_b,
            name='Pilates',
            slug='pilates',
            description='Tenant B pilates.',
            availability_status=Modality.AvailabilityStatus.AVAILABLE,
            display_order=1,
            is_active=True,
        )

        self.public_api = APIClient()
        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner_a)

    def test_public_listing_returns_available_and_coming_soon_only_with_public_fields(self):
        for path in (
            f'/api/v1/scheduling/public/gym/{self.tenant_a.subdomain}/modalities/',
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/',
        ):
            resp = self.public_api.get(path)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.data['count'], 2)
            slugs = [m['slug'] for m in resp.data['results']]
            self.assertEqual(slugs, ['pilates', 'yoga'])

            expected_keys = {'id', 'name', 'slug', 'description', 'image', 'availability_status', 'display_order'}
            for item in resp.data['results']:
                self.assertEqual(set(item.keys()), expected_keys)

    def test_public_listing_filtering_ordering_and_pagination(self):
        avail = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?availability_status=available'
        )
        self.assertEqual(avail.status_code, 200)
        self.assertEqual([m['slug'] for m in avail.data['results']], ['pilates'])

        soon = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?availability_status=coming_soon'
        )
        self.assertEqual(soon.status_code, 200)
        self.assertEqual([m['slug'] for m in soon.data['results']], ['yoga'])

        unavail = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?availability_status=unavailable'
        )
        self.assertEqual(unavail.status_code, 200)
        self.assertEqual(unavail.data['count'], 0)

        ordered = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?ordering=-display_order'
        )
        self.assertEqual([m['slug'] for m in ordered.data['results']], ['yoga', 'pilates'])

        paged = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?page=1&page_size=1'
        )
        self.assertEqual(paged.status_code, 200)
        self.assertEqual(paged.data['count'], 2)
        self.assertEqual(len(paged.data['results']), 1)

    def test_public_detail_retrieval_by_slug_and_uuid(self):
        by_slug = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/pilates/'
        )
        self.assertEqual(by_slug.status_code, 200)
        self.assertEqual(by_slug.data['id'], str(self.pilates.id))
        self.assertEqual(by_slug.data['availability_status'], 'available')

        by_uuid = self.public_api.get(
            f'/api/v1/scheduling/public/gym/{self.tenant_a.id}/modalities/{self.yoga.id}/'
        )
        self.assertEqual(by_uuid.status_code, 200)
        self.assertEqual(by_uuid.data['slug'], 'yoga')
        self.assertEqual(by_uuid.data['availability_status'], 'coming_soon')

    def test_unavailable_and_inactive_modalities_excluded_from_detail(self):
        unavail_resp = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/boxing/'
        )
        self.assertEqual(unavail_resp.status_code, 404)

        inactive_resp = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/hidden-recovery/'
        )
        self.assertEqual(inactive_resp.status_code, 404)

    def test_invalid_identifiers_and_filters_rejected(self):
        self.assertEqual(
            self.public_api.get(f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/does-not-exist/').status_code,
            404,
        )
        self.assertEqual(
            self.public_api.get(f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/{uuid.uuid4()}/').status_code,
            404,
        )
        self.assertEqual(
            self.public_api.get('/api/v1/checkout/gym/unknown-tenant/modalities/').status_code,
            404,
        )
        self.assertEqual(
            self.public_api.get(
                f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/?availability_status=bogus'
            ).status_code,
            400,
        )

    def test_admin_launch_status_update_reflected_immediately_in_public_api(self):
        patch_resp = self.owner_api.patch(
            f'/api/v1/scheduling/modalities/{self.yoga.id}/',
            {'availability_status': 'available'},
            format='json',
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.data['availability_status'], 'available')

        pub_detail = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/yoga/'
        )
        self.assertEqual(pub_detail.status_code, 200)
        self.assertEqual(pub_detail.data['availability_status'], 'available')

    def test_tenant_isolation_across_public_and_admin_endpoints(self):
        cross_pub = self.public_api.get(
            f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/modalities/{self.tenant_b_modality.id}/'
        )
        self.assertEqual(cross_pub.status_code, 404)

        cross_admin = self.owner_api.patch(
            f'/api/v1/scheduling/modalities/{self.tenant_b_modality.id}/',
            {'name': 'Hijacked'},
            format='json',
        )
        self.assertEqual(cross_admin.status_code, 404)

        dup_slug = self.owner_api.post(
            '/api/v1/scheduling/modalities/',
            {'name': 'Pilates', 'slug': 'pilates', 'availability_status': 'available'},
            format='json',
        )
        self.assertEqual(dup_slug.status_code, 400)

    def test_admin_permission_checks(self):
        unauth = self.public_api.post(
            '/api/v1/scheduling/modalities/',
            {'name': 'Barre', 'availability_status': 'coming_soon'},
            format='json',
        )
        self.assertEqual(unauth.status_code, 401)

        for non_admin in (self.client_a, self.trainer_a):
            api = APIClient()
            api.force_authenticate(user=non_admin)
            create_resp = api.post(
                '/api/v1/scheduling/modalities/',
                {'name': 'Barre', 'availability_status': 'coming_soon'},
                format='json',
            )
            self.assertEqual(create_resp.status_code, 403)
            patch_resp = api.patch(
                f'/api/v1/scheduling/modalities/{self.yoga.id}/',
                {'availability_status': 'available'},
                format='json',
            )
            self.assertEqual(patch_resp.status_code, 403)
            del_resp = api.delete(f'/api/v1/scheduling/modalities/{self.yoga.id}/')
            self.assertEqual(del_resp.status_code, 403)

        created = self.owner_api.post(
            '/api/v1/scheduling/modalities/',
            {'name': 'Strength & Conditioning', 'availability_status': 'coming_soon', 'display_order': 5},
            format='json',
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.data['slug'], 'strength-conditioning')

    def test_existing_public_gym_and_scheduling_apis_unaffected(self):
        TenantCheckoutConfig.objects.update_or_create(
            tenant=self.tenant_a,
            defaults={'is_enabled': True},
        )
        gym_info = self.public_api.get(f'/api/v1/checkout/gym/{self.tenant_a.subdomain}/')
        self.assertEqual(gym_info.status_code, 200)

        loc = Location.all_objects.create(tenant=self.tenant_a, name='Main', address='123 Fit St')
        ClassTemplate.all_objects.create(
            tenant=self.tenant_a,
            location=loc,
            name='Reformer 101',
            duration_min=50,
            category='pilates',
        )
        tpl_resp = self.owner_api.get('/api/v1/scheduling/class-templates/')
        self.assertEqual(tpl_resp.status_code, 200)
