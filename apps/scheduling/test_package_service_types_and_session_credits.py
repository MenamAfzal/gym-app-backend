from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.scheduling.models import (
    Booking,
    ClassSession,
    ClassTemplate,
    Event,
    Location,
    Package,
    PackageType,
    Room,
    StaffAvailability,
    StaffLocation,
)
from apps.users.models import User, UserRole


class PackageServiceTypeAndSessionCreditsTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Fitverx Club', subdomain='fitverx-club')
        self.owner = User.objects.create_user(
            email='owner@fitverxclub.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        self.trainer = User.objects.create_user(
            email='trainer@fitverxclub.test',
            password='Password123!',
            role=UserRole.TRAINER,
            tenant=self.tenant,
        )
        self.client_class = User.objects.create_user(
            email='classmember@fitverxclub.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.client_appt = User.objects.create_user(
            email='apptmember@fitverxclub.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.client_event = User.objects.create_user(
            email='eventmember@fitverxclub.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )

        self.location = Location.all_objects.create(
            tenant=self.tenant,
            name='Downtown',
            address='100 Main St',
        )
        self.room = Room.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name='Studio 1',
            capacity=15,
        )
        StaffLocation.all_objects.create(tenant=self.tenant, staff=self.trainer, location=self.location)

        self.template = ClassTemplate.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name='Reformer Pilates',
            duration_min=60,
            default_capacity=10,
        )

        self.class_pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            service_type=PackageType.ServiceType.CLASSES,
            name='10 Class Pack',
            credit_count=10,
            price=Decimal('120.00'),
            validity_days=30,
        )
        self.appt_pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            service_type=PackageType.ServiceType.APPOINTMENTS,
            name='5 PT Appointments Pack',
            credit_count=5,
            price=Decimal('250.00'),
            validity_days=30,
        )
        self.event_pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            service_type=PackageType.ServiceType.EVENTS,
            name='3 Workshop Events Pack',
            credit_count=3,
            price=Decimal('90.00'),
            validity_days=30,
        )

        future_exp = timezone.now() + timedelta(days=30)
        self.class_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=self.client_class,
            package_type=self.class_pkg_type,
            credits_remaining=10,
            status='active',
            expires_at=future_exp,
        )
        self.appt_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=self.client_appt,
            package_type=self.appt_pkg_type,
            credits_remaining=5,
            status='active',
            expires_at=future_exp,
        )
        self.event_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=self.client_event,
            package_type=self.event_pkg_type,
            credits_remaining=3,
            status='active',
            expires_at=future_exp,
        )

        self.future_day = (timezone.now() + timedelta(days=3)).replace(hour=10, minute=0, second=0, microsecond=0)
        self.future_session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=self.future_day,
            end_at=self.future_day + timedelta(hours=1),
            capacity=10,
            status='scheduled',
        )

        appt_start = (timezone.now() + timedelta(days=4)).replace(hour=14, minute=0, second=0, microsecond=0)
        self.appt_start = appt_start
        self.appt_end = appt_start + timedelta(hours=1)
        StaffAvailability.all_objects.create(
            tenant=self.tenant,
            staff=self.trainer,
            location=self.location,
            weekday_or_date=appt_start.strftime('%A').lower(),
            start_time=appt_start.replace(hour=8, minute=0).time(),
            end_time=appt_start.replace(hour=20, minute=0).time(),
            is_blackout=False,
        )

        evt_start = (timezone.now() + timedelta(days=5)).replace(hour=12, minute=0, second=0, microsecond=0)
        self.paid_event = Event.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            title='Pilates Masterclass',
            start_at=evt_start,
            end_at=evt_start + timedelta(hours=2),
            capacity=20,
            is_free=False,
            credits_required=1,
            status='published',
        )

        tenant_headers = {'HTTP_X_TENANT_ID': str(self.tenant.id)}
        self.owner_api = APIClient(**tenant_headers)
        self.owner_api.force_authenticate(user=self.owner)
        self.class_api = APIClient(**tenant_headers)
        self.class_api.force_authenticate(user=self.client_class)
        self.appt_api = APIClient(**tenant_headers)
        self.appt_api.force_authenticate(user=self.client_appt)
        self.event_api = APIClient(**tenant_headers)
        self.event_api.force_authenticate(user=self.client_event)

    @patch('apps.payments.stripe_package_service.StripePackageService.sync_package_to_stripe', return_value=None)
    def test_owner_creates_and_filters_packages_by_service_type(self, _mock_stripe):
        create_resp = self.owner_api.post(
            '/api/v1/scheduling/package-types/',
            {
                'location': str(self.location.id),
                'service_type': 'events',
                'name': 'VIP Events Pass',
                'credit_count': 4,
                'price': '150.00',
                'validity_days': 60,
            },
            format='json',
        )
        self.assertEqual(create_resp.status_code, 201)
        self.assertEqual(create_resp.data['service_type'], 'events')

        events_only = self.owner_api.get('/api/v1/scheduling/package-types/?service_type=events')
        self.assertEqual(events_only.status_code, 200)
        items = events_only.data if isinstance(events_only.data, list) else events_only.data.get('results', [])
        self.assertTrue(all(p['service_type'] == 'events' for p in items))
        self.assertEqual(len(items), 2)

    def test_class_package_cannot_book_appointment_or_event(self):
        appt_resp = self.class_api.post(
            '/api/v1/scheduling/appointments/',
            {
                'provider': str(self.trainer.id),
                'location': str(self.location.id),
                'start_at': self.appt_start.isoformat(),
                'end_at': self.appt_end.isoformat(),
            },
            format='json',
        )
        self.assertEqual(appt_resp.status_code, 400)
        self.assertIn('appointments', str(appt_resp.data).lower())

        evt_resp = self.class_api.post(
            f'/api/v1/scheduling/workshops/{self.paid_event.id}/enroll/',
            {},
            format='json',
        )
        self.assertEqual(evt_resp.status_code, 400)
        self.assertIn('events', str(evt_resp.data).lower())

        cls_resp = self.class_api.post(
            '/api/v1/scheduling/bookings/',
            {'session': str(self.future_session.id)},
            format='json',
        )
        self.assertEqual(cls_resp.status_code, 201)
        self.class_pkg.refresh_from_db()
        self.assertEqual(self.class_pkg.credits_remaining, 9)

    def test_appointment_and_event_packages_are_strictly_scoped(self):
        cls_with_appt = self.appt_api.post(
            '/api/v1/scheduling/bookings/',
            {'session': str(self.future_session.id)},
            format='json',
        )
        self.assertEqual(cls_with_appt.status_code, 400)
        self.assertIn('classes', str(cls_with_appt.data).lower())

        appt_ok = self.appt_api.post(
            '/api/v1/scheduling/appointments/',
            {
                'provider': str(self.trainer.id),
                'location': str(self.location.id),
                'start_at': self.appt_start.isoformat(),
                'end_at': self.appt_end.isoformat(),
            },
            format='json',
        )
        self.assertEqual(appt_ok.status_code, 201)
        self.appt_pkg.refresh_from_db()
        self.assertEqual(self.appt_pkg.credits_remaining, 4)

        cls_with_evt = self.event_api.post(
            '/api/v1/scheduling/bookings/',
            {'session': str(self.future_session.id)},
            format='json',
        )
        self.assertEqual(cls_with_evt.status_code, 400)

        evt_ok = self.event_api.post(
            f'/api/v1/scheduling/workshops/{self.paid_event.id}/enroll/',
            {},
            format='json',
        )
        self.assertEqual(evt_ok.status_code, 201)
        self.event_pkg.refresh_from_db()
        self.assertEqual(self.event_pkg.credits_remaining, 2)

    def test_increase_credit_cost_for_future_scheduled_class_and_deduct_on_booking(self):
        set_resp = self.owner_api.patch(
            f'/api/v1/scheduling/sessions/{self.future_session.id}/set-credits/',
            {'credit_cost': 3},
            format='json',
        )
        self.assertEqual(set_resp.status_code, 200)
        self.assertEqual(set_resp.data['credit_cost'], 3)
        self.assertEqual(set_resp.data['effective_credit_cost'], 3)

        book_resp = self.class_api.post(
            '/api/v1/scheduling/bookings/',
            {'session': str(self.future_session.id)},
            format='json',
        )
        self.assertEqual(book_resp.status_code, 201)
        self.class_pkg.refresh_from_db()
        self.assertEqual(self.class_pkg.credits_remaining, 7)
        booking = Booking.all_objects.get(id=book_resp.data['id'])
        self.assertEqual(booking.credits_used, 3)

        client_forbidden = self.class_api.patch(
            f'/api/v1/scheduling/sessions/{self.future_session.id}/set-credits/',
            {'credit_cost': 5},
            format='json',
        )
        self.assertEqual(client_forbidden.status_code, 403)

    def test_cannot_set_credits_for_cancelled_or_past_class_and_bulk_by_day_filters_properly(self):
        cancelled_session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=self.future_day + timedelta(hours=2),
            end_at=self.future_day + timedelta(hours=3),
            capacity=10,
            status='cancelled',
        )
        past_start = timezone.now() - timedelta(days=2)
        past_session = ClassSession.all_objects.create(
            tenant=self.tenant,
            template=self.template,
            room=self.room,
            staff=self.trainer,
            start_at=past_start,
            end_at=past_start + timedelta(hours=1),
            capacity=10,
            status='completed',
        )

        cancel_resp = self.owner_api.patch(
            f'/api/v1/scheduling/sessions/{cancelled_session.id}/set-credits/',
            {'credit_cost': 2},
            format='json',
        )
        self.assertEqual(cancel_resp.status_code, 400)
        self.assertIn('cancelled', str(cancel_resp.data).lower())

        past_resp = self.owner_api.patch(
            f'/api/v1/scheduling/sessions/{past_session.id}/set-credits/',
            {'credit_cost': 2},
            format='json',
        )
        self.assertEqual(past_resp.status_code, 400)
        self.assertIn('future', str(past_resp.data).lower())

        bulk_past = self.owner_api.post(
            '/api/v1/scheduling/sessions/bulk-set-credits/',
            {'date': past_start.date().isoformat(), 'credit_cost': 2},
            format='json',
        )
        self.assertEqual(bulk_past.status_code, 400)

        bulk_ok = self.owner_api.post(
            '/api/v1/scheduling/sessions/bulk-set-credits/',
            {'date': self.future_day.date().isoformat(), 'credit_cost': 4},
            format='json',
        )
        self.assertEqual(bulk_ok.status_code, 200)
        self.assertEqual(bulk_ok.data['updated_count'], 1)
        self.assertEqual(bulk_ok.data['session_ids'], [str(self.future_session.id)])

        self.future_session.refresh_from_db()
        cancelled_session.refresh_from_db()
        self.assertEqual(self.future_session.credit_cost, 4)
        self.assertIsNone(cancelled_session.credit_cost)
