from datetime import timedelta
from unittest.mock import patch
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase
from django.core.files.uploadedfile import SimpleUploadedFile
from apps.core.tenants.models import Tenant
from apps.users.models import User, UserRole
from apps.core.tenants.context import set_current_tenant
from .models import Location, Room, PackageType, Package, Event, EventSession, EventEnrollment


class MindbodyEventsTestCase(APITestCase):
    def setUp(self):
        self.patcher = patch('apps.scheduling.tasks.process_waitlist_promotion_job.delay')
        self.mock_waitlist_delay = self.patcher.start()
        self.addCleanup(self.patcher.stop)

        self.tenant = Tenant.objects.create(name="Mindbody Test Gym", subdomain="mb-test-gym")
        self.tenant_token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@mbtest.com", password="password123", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        self.trainer = User.objects.create_user(
            email="trainer@mbtest.com", password="password123", role=UserRole.TRAINER, tenant=self.tenant
        )
        self.client1 = User.objects.create_user(
            email="client1@mbtest.com", password="password123", role=UserRole.CLIENT, tenant=self.tenant
        )
        self.client2 = User.objects.create_user(
            email="client2@mbtest.com", password="password123", role=UserRole.CLIENT, tenant=self.tenant
        )
        self.client_no_pass = User.objects.create_user(
            email="nopass@mbtest.com", password="password123", role=UserRole.CLIENT, tenant=self.tenant
        )

        self.location = Location.objects.create(
            tenant=self.tenant, name="Downtown Center", address="100 Main St", timezone="UTC"
        )
        self.room = Room.objects.create(
            tenant=self.tenant, location=self.location, name="Workshop Hall", capacity=20
        )

        self.package_type = PackageType.objects.create(
            tenant=self.tenant, location=self.location, name="5-Class Pass", credit_count=5, price=50.00, validity_days=30
        )
        self.pkg1 = Package.objects.create(
            tenant=self.tenant, client=self.client1, package_type=self.package_type, credits_remaining=5,
            expires_at=timezone.now() + timedelta(days=30)
        )
        self.pkg2 = Package.objects.create(
            tenant=self.tenant, client=self.client2, package_type=self.package_type, credits_remaining=5,
            expires_at=timezone.now() + timedelta(days=30)
        )

    def test_owner_can_create_event_and_client_cannot(self):
        self.client.force_authenticate(user=self.owner)
        payload = {
            "title": "Kettlebell Masterclass",
            "description": "Intensive workshop on kettlebell biomechanics.",
            "category": "masterclass",
            "location": str(self.location.id),
            "room": str(self.room.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "single",
            "start_at": (timezone.now() + timedelta(days=5)).isoformat(),
            "end_at": (timezone.now() + timedelta(days=5, hours=3)).isoformat(),
            "capacity": 15,
            "waitlist_capacity": 5,
            "is_free": False,
            "credits_required": 2,
            "cancellation_cutoff_hours": 24
        }
        res = self.client.post('/api/v1/scheduling/workshops/', payload, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['title'], "Kettlebell Masterclass")
        self.assertEqual(res.data['credits_required'], 2)
        self.assertFalse(res.data['is_free'])

        # Client attempt to create should be 403 Forbidden
        self.client.force_authenticate(user=self.client1)
        res2 = self.client.post('/api/v1/scheduling/workshops/', payload, format='json')
        self.assertEqual(res2.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_can_create_event_with_sessions_missing_start_at(self):
        self.client.force_authenticate(user=self.owner)
        payload = {
            "title": "Bootcamp Series",
            "category": "bootcamp",
            "location": str(self.location.id),
            "room": str(self.room.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "series",
            "start_at": (timezone.now() + timedelta(days=5)).isoformat(),
            "end_at": (timezone.now() + timedelta(days=5, hours=3)).isoformat(),
            "capacity": 15,
            "waitlist_capacity": 5,
            "is_free": True,
            "sessions": [
                {"title": "Day 1"},
                {"title": "Day 2"}
            ]
        }
        res = self.client.post('/api/v1/scheduling/workshops/', payload, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(EventSession.objects.filter(event_id=res.data['id']).count(), 2)

    def test_owner_can_create_event_with_image_multipart(self):
        """Owner can upload image file and create event via multipart/form-data."""
        self.client.force_authenticate(user=self.owner)
        dummy_image = SimpleUploadedFile(
            name="test_banner.jpg",
            content=b"\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00\x05\x04\x04\x00\x00\x00\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b",
            content_type="image/jpeg"
        )
        payload = {
            "title": "Yoga Retreat Banner Event",
            "category": "retreat",
            "location": str(self.location.id),
            "room": str(self.room.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "single",
            "start_at": (timezone.now() + timedelta(days=10)).isoformat(),
            "end_at": (timezone.now() + timedelta(days=10, hours=4)).isoformat(),
            "capacity": "25",
            "waitlist_capacity": "10",
            "is_free": "true",
            "credits_required": "0",
            "image": dummy_image
        }
        res = self.client.post('/api/v1/scheduling/workshops/', payload, format='multipart')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertIsNotNone(res.data.get('image'))
        self.assertTrue(res.data['is_free'])
        self.assertEqual(res.data['capacity'], 25)

    def test_free_event_enrollment(self):
        """Client with NO passes can enroll in a free event."""
        free_event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Community Nutrition Seminar",
            category="seminar",
            start_at=timezone.now() + timedelta(days=2),
            end_at=timezone.now() + timedelta(days=2, hours=1),
            capacity=20,
            waitlist_capacity=5,
            is_free=True,
            credits_required=0,
            status='published'
        )

        self.client.force_authenticate(user=self.client_no_pass)
        res = self.client.post(f'/api/v1/scheduling/workshops/{free_event.id}/enroll/', {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['action'], 'registered')
        self.assertEqual(res.data['enrollment']['pricing_type'], 'free')
        self.assertEqual(res.data['enrollment']['credits_deducted'], 0)

        enrollment = EventEnrollment.objects.get(event=free_event, client=self.client_no_pass)
        self.assertEqual(enrollment.status, 'registered')
        self.assertIsNone(enrollment.credit_source)

    def test_paid_event_enrollment_with_active_pass(self):
        """Client enrolls in a paid workshop, deducting required credits from active pass."""
        paid_event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Handstand & Inversions Workshop",
            category="workshop",
            start_at=timezone.now() + timedelta(days=3),
            end_at=timezone.now() + timedelta(days=3, hours=2),
            capacity=10,
            waitlist_capacity=5,
            is_free=False,
            credits_required=2,
            status='published'
        )

        initial_credits = self.pkg1.credits_remaining
        self.assertEqual(initial_credits, 5)

        self.client.force_authenticate(user=self.client1)
        res = self.client.post(f'/api/v1/scheduling/workshops/{paid_event.id}/enroll/', {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data['action'], 'registered')
        self.assertEqual(res.data['enrollment']['pricing_type'], 'pass')
        self.assertEqual(res.data['enrollment']['credits_deducted'], 2)

        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 3)

        enrollment = EventEnrollment.objects.get(event=paid_event, client=self.client1)
        self.assertEqual(enrollment.credit_source, self.pkg1)
        self.assertEqual(enrollment.credits_deducted, 2)

    def test_paid_event_enrollment_rejected_without_pass(self):
        """Client without an active pass is rejected with HTTP 402 Payment Required."""
        paid_event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Olympic Weightlifting Clinic",
            category="clinic",
            start_at=timezone.now() + timedelta(days=3),
            end_at=timezone.now() + timedelta(days=3, hours=2),
            capacity=10,
            waitlist_capacity=5,
            is_free=False,
            credits_required=1,
            status='published'
        )

        self.client.force_authenticate(user=self.client_no_pass)
        res = self.client.post(f'/api/v1/scheduling/workshops/{paid_event.id}/enroll/', {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_402_PAYMENT_REQUIRED)
        self.assertEqual(res.data['error'], 'payment_required')

    def test_duplicate_enrollment_rejected(self):
        free_event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Mindfulness & Breathwork",
            category="workshop",
            start_at=timezone.now() + timedelta(days=1),
            end_at=timezone.now() + timedelta(days=1, hours=1),
            capacity=10,
            is_free=True,
            status='published'
        )

        self.client.force_authenticate(user=self.client1)
        res1 = self.client.post(f'/api/v1/scheduling/workshops/{free_event.id}/enroll/', {}, format='json')
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)

        res2 = self.client.post(f'/api/v1/scheduling/workshops/{free_event.id}/enroll/', {}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("already enrolled", str(res2.data['detail']).lower())

    def test_waitlist_and_automatic_promotion_with_credit_refund(self):
        """
        Event capacity=1, waitlist_capacity=1.
        - Client 1 registers (credits deducted: 5 -> 4).
        - Client 2 waitlisted (credits untouched: 5).
        - Client 1 cancels before cutoff:
          - Client 1 refunded (credits restored: 4 -> 5).
          - Client 2 promoted to registered (credits deducted: 5 -> 4).
        """
        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Exclusive High-Performance Camp",
            category="retreat",
            start_at=timezone.now() + timedelta(days=7),
            end_at=timezone.now() + timedelta(days=7, hours=4),
            capacity=1,
            waitlist_capacity=1,
            is_free=False,
            credits_required=1,
            cancellation_cutoff_hours=24,
            status='published'
        )

        # 1. Client 1 enrolls
        self.client.force_authenticate(user=self.client1)
        res1 = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.data['action'], 'registered')
        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 4)

        # 2. Client 2 enrolls - goes to waitlist
        self.client.force_authenticate(user=self.client2)
        res2 = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res2.status_code, status.HTTP_200_OK)
        self.assertEqual(res2.data['action'], 'waitlisted')
        self.pkg2.refresh_from_db()
        self.assertEqual(self.pkg2.credits_remaining, 5)  # NOT deducted yet!

        # 3. Third user attempts - capacity & waitlist full (409)
        self.client.force_authenticate(user=self.client_no_pass)
        res3 = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res3.status_code, status.HTTP_409_CONFLICT)

        # 4. Client 1 cancels enrollment early
        self.client.force_authenticate(user=self.client1)
        enr1 = EventEnrollment.objects.get(event=event, client=self.client1)
        cancel_res = self.client.post(f'/api/v1/scheduling/event-enrollments/{enr1.id}/cancel/', {"reason": "Schedule clash"}, format='json')
        self.assertEqual(cancel_res.status_code, status.HTTP_200_OK)

        # Check Client 1 got refunded
        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 5)

        # Check Client 2 was automatically promoted and pass was deducted!
        enr2 = EventEnrollment.objects.get(event=event, client=self.client2)
        self.assertEqual(enr2.status, 'registered')
        self.assertEqual(enr2.credits_deducted, 1)
        self.assertEqual(enr2.credit_source, self.pkg2)
        self.pkg2.refresh_from_db()
        self.assertEqual(self.pkg2.credits_remaining, 4)

    def test_late_cancellation_does_not_refund_credits(self):
        """Late cancellation (past cutoff) retains deducted credits."""
        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Late Cancellation Workshop",
            category="workshop",
            start_at=timezone.now() + timedelta(hours=6),
            end_at=timezone.now() + timedelta(hours=8),
            capacity=5,
            is_free=False,
            credits_required=1,
            cancellation_cutoff_hours=12,  # 12 hours cutoff, event in 6 hours
            status='published'
        )

        self.client.force_authenticate(user=self.client1)
        self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 4)

        enr = EventEnrollment.objects.get(event=event, client=self.client1)
        cancel_res = self.client.post(f'/api/v1/scheduling/event-enrollments/{enr.id}/cancel/', {"reason": "Can't make it"}, format='json')
        self.assertEqual(cancel_res.status_code, status.HTTP_200_OK)

        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 4)  # Not refunded due to late cutoff

    def test_staff_check_in_and_roster(self):
        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Pilates Workshop",
            category="workshop",
            start_at=timezone.now() + timedelta(days=1),
            end_at=timezone.now() + timedelta(days=1, hours=2),
            capacity=10,
            is_free=True,
            status='published'
        )

        enr = EventEnrollment.objects.create(
            tenant=self.tenant,
            event=event,
            client=self.client1,
            status='registered',
            pricing_type='free'
        )

        # Staff can view roster
        self.client.force_authenticate(user=self.trainer)
        roster_res = self.client.get(f'/api/v1/scheduling/workshops/{event.id}/roster/')
        self.assertEqual(roster_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(roster_res.data['roster']), 1)
        self.assertEqual(roster_res.data['roster'][0]['client_email'], self.client1.email)

        # Staff checks in attendee
        checkin_res = self.client.post(
            f'/api/v1/scheduling/workshops/{event.id}/check_in/',
            {"client_id": str(self.client1.id)},
            format='json'
        )
        self.assertEqual(checkin_res.status_code, status.HTTP_200_OK)
        enr.refresh_from_db()
        self.assertEqual(enr.status, 'attended')
        self.assertIsNotNone(enr.checked_in_at)

        # Client cannot view roster (403)
        self.client.force_authenticate(user=self.client1)
        client_roster_res = self.client.get(f'/api/v1/scheduling/workshops/{event.id}/roster/')
        self.assertEqual(client_roster_res.status_code, status.HTTP_403_FORBIDDEN)

    def test_event_host_cancellation_refunds_all_attendees(self):
        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Cancelled Masterclass",
            category="masterclass",
            start_at=timezone.now() + timedelta(days=2),
            end_at=timezone.now() + timedelta(days=2, hours=3),
            capacity=5,
            is_free=False,
            credits_required=2,
            status='published'
        )

        # Enroll client 1
        self.client.force_authenticate(user=self.client1)
        self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 3)

        # Enroll client 2
        self.client.force_authenticate(user=self.client2)
        self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.pkg2.refresh_from_db()
        self.assertEqual(self.pkg2.credits_remaining, 3)

        # Host (owner) cancels the event
        self.client.force_authenticate(user=self.owner)
        res = self.client.post(
            f'/api/v1/scheduling/workshops/{event.id}/cancel_event/',
            {"reason": "Instructor emergency"},
            format='json'
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        # Verify event is cancelled and both clients are refunded
        event.refresh_from_db()
        self.assertEqual(event.status, 'cancelled')

        self.pkg1.refresh_from_db()
        self.assertEqual(self.pkg1.credits_remaining, 5)

        self.pkg2.refresh_from_db()
        self.assertEqual(self.pkg2.credits_remaining, 5)

    def test_event_booking_validations(self):
        other_loc = Location.objects.create(
            tenant=self.tenant, name="Other Studio", address="456 Other St", timezone="UTC"
        )
        other_room = Room.objects.create(
            tenant=self.tenant, location=other_loc, name="Other Room", capacity=20
        )
        other_pkg_type = PackageType.objects.create(
            tenant=self.tenant, location=other_loc, name="Other Pack", credit_count=10, price=100.00, validity_days=30
        )
        Package.objects.filter(client=self.client1).delete()

        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Validation Test Event",
            category="workshop",
            start_at=timezone.now() + timedelta(days=5),
            end_at=timezone.now() + timedelta(days=5, hours=2),
            capacity=10,
            waitlist_capacity=5,
            is_free=False,
            credits_required=1,
            status='published'
        )

        self.client.force_authenticate(user=self.client1)
        res_no_pkg = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_no_pkg.status_code, 402)

        pkg_wrong_loc = Package.objects.create(
            tenant=self.tenant,
            client=self.client1,
            package_type=other_pkg_type,
            status='active',
            credits_remaining=5,
            expires_at=timezone.now() + timedelta(days=30)
        )
        res_wrong_loc = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_wrong_loc.status_code, 400)
        self.assertEqual(res_wrong_loc.data.get('detail'), "Your purchased package is not valid for this location.")

        pkg_wrong_loc.delete()
        pkg_canceled = Package.objects.create(
            tenant=self.tenant,
            client=self.client1,
            package_type=self.package_type,
            status='canceled',
            credits_remaining=5,
            expires_at=timezone.now() + timedelta(days=30)
        )
        res_canceled = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_canceled.status_code, 402)

        pkg_canceled.delete()
        pkg_expired = Package.objects.create(
            tenant=self.tenant,
            client=self.client1,
            package_type=self.package_type,
            status='active',
            credits_remaining=5,
            expires_at=timezone.now() - timedelta(days=1)
        )
        res_expired = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_expired.status_code, 402)

        pkg_expired.delete()
        pkg_insufficient = Package.objects.create(
            tenant=self.tenant,
            client=self.client1,
            package_type=self.package_type,
            status='active',
            credits_remaining=0,
            expires_at=timezone.now() + timedelta(days=30)
        )
        res_insufficient = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_insufficient.status_code, 402)

        pkg_insufficient.credits_remaining = 5
        pkg_insufficient.save()
        res_success = self.client.post(f'/api/v1/scheduling/workshops/{event.id}/enroll/', {}, format='json')
        self.assertEqual(res_success.status_code, 201)
        pkg_insufficient.refresh_from_db()
        self.assertEqual(pkg_insufficient.credits_remaining, 4)

        self.client.force_authenticate(user=self.owner)
        payload_mismatched_room = {
            "title": "Mismatched Room Event",
            "category": "workshop",
            "location": str(self.location.id),
            "room": str(other_room.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "single",
            "start_at": (timezone.now() + timedelta(days=6)).isoformat(),
            "end_at": (timezone.now() + timedelta(days=6, hours=2)).isoformat(),
            "capacity": 10,
            "is_free": True
        }
        res_room_mismatch = self.client.post('/api/v1/scheduling/workshops/', payload_mismatched_room, format='json')
        self.assertEqual(res_room_mismatch.status_code, 400)
        self.assertIn("room", res_room_mismatch.data)

    def test_event_enrollment_metadata_fields(self):
        from apps.users.models import UserProfile
        profile, _ = UserProfile.objects.get_or_create(user=self.client1)
        profile.first_name = "Jane"
        profile.last_name = "Doe"
        profile.level = "RX3"
        profile.save()

        trainer_profile, _ = UserProfile.objects.get_or_create(user=self.trainer)
        trainer_profile.first_name = "Coach"
        trainer_profile.last_name = "Smith"
        trainer_profile.save()

        event = Event.objects.create(
            tenant=self.tenant,
            location=self.location,
            room=self.room,
            primary_instructor=self.trainer,
            title="Metadata Test Event",
            category="workshop",
            start_at=timezone.now() + timedelta(days=4),
            end_at=timezone.now() + timedelta(days=4, hours=2),
            capacity=10,
            is_free=True,
            status='published'
        )

        enrollment = EventEnrollment.objects.create(
            tenant=self.tenant,
            event=event,
            client=self.client1,
            status='registered',
            pricing_type='free'
        )

        self.client.force_authenticate(user=self.client1)
        res_list = self.client.get('/api/v1/scheduling/event-enrollments/', format='json')
        self.assertEqual(res_list.status_code, 200)
        item = res_list.data['results'][0] if 'results' in res_list.data else res_list.data[0]
        self.assertEqual(item.get('client_name'), "Jane Doe")
        self.assertEqual(item.get('client_rx_level'), "RX3")
        self.assertEqual(item.get('client_level'), "RX3")
        self.assertIn('client_image', item)
        self.assertEqual(item.get('staff_name'), "Coach Smith")
        self.assertEqual(item.get('provider_name'), "Coach Smith")
        self.assertIn('staff_image', item)
        self.assertIn('provider_image', item)
        self.assertEqual(item.get('location_name'), "Downtown Center")
        self.assertEqual(item.get('room_name'), "Workshop Hall")

        self.client.force_authenticate(user=self.trainer)
        res_roster = self.client.get(f'/api/v1/scheduling/workshops/{event.id}/roster/', format='json')
        self.assertEqual(res_roster.status_code, 200)
        roster_item = res_roster.data['roster'][0]
        self.assertEqual(roster_item.get('client_name'), "Jane Doe")
        self.assertEqual(roster_item.get('client_rx_level'), "RX3")
        self.assertIn('client_image', roster_item)

        res_events = self.client.get('/api/v1/scheduling/workshops/', format='json')
        self.assertEqual(res_events.status_code, 200)
        ev_item = res_events.data['results'][0] if 'results' in res_events.data else res_events.data[0]
        self.assertIn('primary_instructor_name', ev_item)
        self.assertIn('staff_image', ev_item)

    def test_single_session_event_restricted_to_single_day(self):
        self.client.force_authenticate(user=self.owner)
        base_day = (timezone.now() + timedelta(days=5)).replace(hour=9, minute=0, second=0, microsecond=0)

        single_day_payload = {
            "title": "Single Day Workshop",
            "category": "workshop",
            "location": str(self.location.id),
            "room": str(self.room.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "single",
            "start_at": base_day.isoformat(),
            "end_at": (base_day + timedelta(hours=3)).isoformat(),
            "capacity": 15,
            "is_free": True,
        }
        res_ok = self.client.post('/api/v1/scheduling/workshops/', single_day_payload, format='json')
        self.assertEqual(res_ok.status_code, status.HTTP_201_CREATED)
        event_id = res_ok.data['id']

        multi_day_payload = {
            **single_day_payload,
            "title": "Multi Day Single Event Invalid",
            "end_at": (base_day + timedelta(days=2, hours=3)).isoformat(),
        }
        res_multi = self.client.post('/api/v1/scheduling/workshops/', multi_day_payload, format='json')
        self.assertEqual(res_multi.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_at", res_multi.data)

        month_span_payload = {
            **single_day_payload,
            "title": "Month Span Single Event Invalid",
            "end_at": (base_day + timedelta(days=30)).isoformat(),
        }
        res_month = self.client.post('/api/v1/scheduling/workshops/', month_span_payload, format='json')
        self.assertEqual(res_month.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("end_at", res_month.data)

        res_patch = self.client.patch(
            f'/api/v1/scheduling/workshops/{event_id}/',
            {"end_at": (base_day + timedelta(days=1, hours=2)).isoformat()},
            format='json'
        )
        self.assertEqual(res_patch.status_code, status.HTTP_400_BAD_REQUEST)

        series_payload = {
            **multi_day_payload,
            "title": "Valid Multi-Day Series",
            "event_type": "series",
        }
        res_series = self.client.post('/api/v1/scheduling/workshops/', series_payload, format='json')
        self.assertEqual(res_series.status_code, status.HTTP_201_CREATED)

        ny_location = Location.objects.create(
            tenant=self.tenant, name="New York Studio", address="200 Broadway", timezone="America/New_York"
        )
        ny_evening_payload = {
            "title": "NY Evening Workshop",
            "category": "workshop",
            "location": str(ny_location.id),
            "primary_instructor": str(self.trainer.id),
            "event_type": "single",
            "start_at": "2026-12-10T23:00:00Z",
            "end_at": "2026-12-11T02:00:00Z",
            "capacity": 15,
            "is_free": True,
        }
        res_ny = self.client.post('/api/v1/scheduling/workshops/', ny_evening_payload, format='json')
        self.assertEqual(res_ny.status_code, status.HTTP_201_CREATED)

    @patch('apps.notifications.tasks.deliver_inbox_task.delay')
    def test_event_session_staff_substitution_on_unavailability(self, mock_deliver):
        from datetime import time as time_cls
        from .models import StaffAvailability, StaffLocation
        from apps.notifications.models import NotificationInbox

        trainer2 = User.objects.create_user(
            email="trainer2@mbtest.com", password="password123", role=UserRole.TRAINER, tenant=self.tenant
        )
        trainer3 = User.objects.create_user(
            email="trainer3@mbtest.com", password="password123", role=UserRole.TRAINER, tenant=self.tenant
        )
        for tr in (self.trainer, trainer2, trainer3):
            StaffLocation.objects.create(tenant=self.tenant, staff=tr, location=self.location)

        day1_start = (timezone.now() + timedelta(days=5)).replace(hour=9, minute=0, second=0, microsecond=0)
        day2_start = day1_start + timedelta(days=1)

        self.client.force_authenticate(user=self.owner)
        res_create = self.client.post(
            '/api/v1/scheduling/workshops/',
            {
                "title": "2-Day Mobility Camp",
                "category": "bootcamp",
                "location": str(self.location.id),
                "room": str(self.room.id),
                "primary_instructor": str(self.trainer.id),
                "event_type": "series",
                "start_at": day1_start.isoformat(),
                "end_at": (day2_start + timedelta(hours=2)).isoformat(),
                "capacity": 15,
                "is_free": True,
                "sessions": [
                    {
                        "title": "Day 1 Mobility",
                        "start_at": day1_start.isoformat(),
                        "end_at": (day1_start + timedelta(hours=2)).isoformat(),
                        "instructor": str(self.trainer.id),
                    },
                    {
                        "title": "Day 2 Recovery",
                        "start_at": day2_start.isoformat(),
                        "end_at": (day2_start + timedelta(hours=2)).isoformat(),
                        "instructor": str(self.trainer.id),
                    },
                ],
            },
            format='json',
        )
        self.assertEqual(res_create.status_code, status.HTTP_201_CREATED)
        event_id = res_create.data['id']

        StaffAvailability.objects.create(
            tenant=self.tenant, staff=self.trainer, location=self.location,
            weekday_or_date=str(day2_start.date()), start_time=time_cls(8, 0), end_time=time_cls(12, 0), is_blackout=True
        )
        StaffAvailability.objects.create(
            tenant=self.tenant, staff=trainer2, location=self.location,
            weekday_or_date=day2_start.strftime('%A').lower(), start_time=time_cls(8, 0), end_time=time_cls(14, 0), is_blackout=False
        )
        StaffAvailability.objects.create(
            tenant=self.tenant, staff=trainer3, location=self.location,
            weekday_or_date=str(day2_start.date()), start_time=time_cls(9, 0), end_time=time_cls(11, 0), is_blackout=True
        )

        res_detail = self.client.get(f'/api/v1/scheduling/workshops/{event_id}/')
        self.assertEqual(res_detail.status_code, status.HTTP_200_OK)
        sessions = res_detail.data['sessions']
        self.assertEqual(len(sessions), 2)
        self.assertFalse(sessions[0]['is_instructor_unavailable'])
        self.assertTrue(sessions[1]['is_instructor_unavailable'])
        self.assertIsNotNone(sessions[1]['instructor_unavailability'])

        day1_session_id = sessions[0]['id']
        day2_session_id = sessions[1]['id']

        res_elig = self.client.get(
            f'/api/v1/scheduling/workshops/{event_id}/sessions/{day2_session_id}/eligible-substitutes/'
        )
        self.assertEqual(res_elig.status_code, status.HTTP_200_OK)
        by_id = {s['id']: s for s in res_elig.data['staff']}
        self.assertTrue(by_id[str(trainer2.id)]['is_eligible'])
        self.assertTrue(by_id[str(trainer2.id)]['is_within_working_hours'])
        self.assertFalse(by_id[str(trainer3.id)]['is_eligible'])
        self.assertTrue(by_id[str(trainer3.id)]['is_unavailable'])
        self.assertEqual(by_id[str(trainer3.id)]['conflict_type'], 'blackout')

        res_sub_fail = self.client.post(
            f'/api/v1/scheduling/workshops/{event_id}/sessions/{day2_session_id}/substitute/',
            {"instructor": str(trainer3.id)},
            format='json',
        )
        self.assertEqual(res_sub_fail.status_code, status.HTTP_400_BAD_REQUEST)

        res_sub_ok = self.client.post(
            f'/api/v1/scheduling/workshops/{event_id}/sessions/{day2_session_id}/substitute/',
            {"instructor": str(trainer2.id)},
            format='json',
        )
        self.assertEqual(res_sub_ok.status_code, status.HTTP_200_OK)
        self.assertEqual(str(res_sub_ok.data['session']['instructor']), str(trainer2.id))
        self.assertFalse(res_sub_ok.data['session']['is_instructor_unavailable'])

        day1_obj = EventSession.objects.get(id=day1_session_id)
        day2_obj = EventSession.objects.get(id=day2_session_id)
        self.assertEqual(day1_obj.instructor_id, self.trainer.id)
        self.assertEqual(day2_obj.instructor_id, trainer2.id)

        self.assertTrue(
            NotificationInbox.all_objects.filter(
                recipient=trainer2,
                action_payload__event_session_id=str(day2_session_id),
            ).exists()
        )
        self.assertTrue(
            NotificationInbox.all_objects.filter(
                recipient=self.trainer,
                action_payload__event_session_id=str(day2_session_id),
            ).exists()
        )
