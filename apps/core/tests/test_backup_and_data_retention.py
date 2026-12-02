import io
import json
import tempfile
import zipfile
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.data_retention_service import (
    generate_gym_backup,
    send_due_retention_reminders,
)
from apps.core.tasks import (
    process_data_retention_reminders_and_deletions,
    run_weekly_gym_backups,
)
from apps.core.tenants.models import (
    DataRetentionDeletionLog,
    GymDataBackup,
    Tenant,
    TenantDataRetentionPolicy,
)
from apps.notifications.models import DeliveryPolicy, NotificationInbox
from apps.reflection_logger.models import CycleDailyLog, DailyReflection, MenstrualCycle
from apps.scheduling.models import (
    Booking,
    ClassSession,
    ClassTemplate,
    FreeCreditGrant,
    Location,
    Package,
    PackageType,
    Payment,
    Room,
)
from apps.users.models import User, UserRole


class BackupAndDataRetentionTestCase(TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._media_override = override_settings(MEDIA_ROOT=self._tmpdir.name)
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)
        self.addCleanup(self._tmpdir.cleanup)

        self.tenant = Tenant.objects.create(name='Peak Gym', subdomain='peak-gym')
        self.owner = User.objects.create_user(
            email='owner@peakgym.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        self.client_user = User.objects.create_user(
            email='member@peakgym.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.trainer = User.objects.create_user(
            email='trainer@peakgym.test',
            password='Password123!',
            role=UserRole.TRAINER,
            tenant=self.tenant,
        )

        self.location = Location.objects.create(tenant=self.tenant, name='Main Studio')
        self.room = Room.objects.create(tenant=self.tenant, location=self.location, name='Studio A', capacity=20)
        self.class_template = ClassTemplate.objects.create(
            tenant=self.tenant,
            location=self.location,
            name='HIIT Blast',
            duration_min=60,
        )
        self.package_type = PackageType.objects.create(
            tenant=self.tenant,
            location=self.location,
            name='10 Class Pack',
            price=Decimal('100.00'),
            credit_count=10,
            validity_days=30,
        )

        self.api = APIClient()
        self.api.force_authenticate(user=self.owner)

    def _create_sample_records(self):
        now = timezone.now()
        old_time = now - timedelta(days=120)
        future_time = now + timedelta(days=5)

        old_session = ClassSession.objects.create(
            tenant=self.tenant,
            room=self.room,
            template=self.class_template,
            staff=self.trainer,
            start_at=old_time,
            end_at=old_time + timedelta(hours=1),
            capacity=10,
            status='completed',
        )
        upcoming_session = ClassSession.objects.create(
            tenant=self.tenant,
            room=self.room,
            template=self.class_template,
            staff=self.trainer,
            start_at=future_time,
            end_at=future_time + timedelta(hours=1),
            capacity=10,
            status='scheduled',
        )
        old_booking = Booking.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            session=old_session,
            status='attended',
        )
        upcoming_booking = Booking.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            session=upcoming_session,
            status='booked',
        )
        expired_pkg = Package.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            package_type=self.package_type,
            credits_remaining=0,
            status='canceled',
            expires_at=old_time,
        )
        active_pkg = Package.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            package_type=self.package_type,
            credits_remaining=8,
            status='active',
            expires_at=now + timedelta(days=60),
        )
        Package.all_objects.filter(id=active_pkg.id).update(created_at=old_time)

        expired_grant = FreeCreditGrant.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            location=self.location,
            granted_by=self.owner,
            categories=['sessions'],
            credits_granted=2,
            credits_remaining=2,
            validity_days=30,
            expires_at=old_time,
        )
        payment = Payment.objects.create(
            tenant=self.tenant,
            client=self.client_user,
            package=active_pkg,
            amount=Decimal('100.00'),
            status='succeeded',
        )
        Payment.all_objects.filter(id=payment.id).update(created_at=old_time)

        old_reflection = DailyReflection.objects.create(
            tenant=self.tenant,
            user=self.client_user,
            date=(old_time).date(),
        )
        old_cycle = MenstrualCycle.objects.create(
            tenant=self.tenant,
            user=self.client_user,
            last_period_start_date=(old_time).date(),
            cycle_length_days=28,
            period_duration_days=5,
        )
        MenstrualCycle.all_objects.filter(id=old_cycle.id).update(created_at=old_time)

        old_cycle_log = CycleDailyLog.objects.create(
            tenant=self.tenant,
            user=self.client_user,
            date=(old_time).date(),
        )

        return {
            'old_session': old_session,
            'upcoming_session': upcoming_session,
            'old_booking': old_booking,
            'upcoming_booking': upcoming_booking,
            'expired_pkg': expired_pkg,
            'active_pkg': active_pkg,
            'expired_grant': expired_grant,
            'payment': payment,
            'old_reflection': old_reflection,
            'old_cycle': old_cycle,
            'old_cycle_log': old_cycle_log,
        }

    def test_weekly_backup_generation_notification_download_and_pruning(self):
        self._create_sample_records()

        result = run_weekly_gym_backups()
        self.assertEqual(result['completed'], 1)
        self.assertEqual(result['failed'], 0)

        backup = GymDataBackup.objects.get(tenant=self.tenant, trigger_type=GymDataBackup.TriggerType.WEEKLY)
        self.assertEqual(backup.status, GymDataBackup.Status.COMPLETED)
        self.assertGreater(backup.file_size_bytes, 0)
        self.assertEqual(backup.record_counts['scheduling/class_sessions'], 2)
        self.assertEqual(backup.record_counts['scheduling/bookings'], 2)
        self.assertEqual(backup.record_counts['reflection_logger/daily_reflections'], 1)
        self.assertEqual(backup.record_counts['reflection_logger/cycle_daily_logs'], 1)

        inbox = NotificationInbox.all_objects.filter(
            tenant=self.tenant,
            recipient=self.owner,
            title__icontains='Weekly Gym Backup Complete',
        )
        self.assertEqual(inbox.count(), 1)
        self.assertEqual(inbox.first().delivery_policy, DeliveryPolicy.PUSH_AND_EMAIL)

        list_resp = self.api.get('/api/v1/platform/backups/')
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.data), 1)
        self.assertTrue(list_resp.data[0]['download_url'].endswith(f'/backups/{backup.id}/download/'))

        dl_resp = self.api.get(f'/api/v1/platform/backups/{backup.id}/download/')
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_resp['Content-Type'], 'application/zip')
        content = b''.join(dl_resp.streaming_content)
        with zipfile.ZipFile(io.BytesIO(content), 'r') as zf:
            names = zf.namelist()
            self.assertIn('manifest.json', names)
            self.assertIn('scheduling/bookings.json', names)
            self.assertIn('reflection_logger/daily_reflections.json', names)
            manifest = json.loads(zf.read('manifest.json'))
            self.assertEqual(manifest['tenant_id'], str(self.tenant.id))

        for _ in range(5):
            generate_gym_backup(self.tenant, trigger_type=GymDataBackup.TriggerType.WEEKLY, notify_owner=False)

        weekly_count = GymDataBackup.objects.filter(
            tenant=self.tenant,
            trigger_type=GymDataBackup.TriggerType.WEEKLY,
        ).count()
        self.assertEqual(weekly_count, 4)

        client_api = APIClient()
        client_api.force_authenticate(user=self.client_user)
        self.assertEqual(client_api.get('/api/v1/platform/backups/').status_code, 403)

    def test_dynamic_retention_policy_update_and_preview(self):
        self._create_sample_records()

        get_resp = self.api.get('/api/v1/platform/data-retention/policy/')
        self.assertEqual(get_resp.status_code, 200)
        self.assertEqual(get_resp.data['default_retention_days'], 90)
        self.assertEqual(get_resp.data['keep_weekly_backups_count'], 4)
        self.assertTrue(get_resp.data['pre_deletion_backup_enabled'])
        self.assertIn('reflection_logs', get_resp.data['available_categories'])

        patch_resp = self.api.patch(
            '/api/v1/platform/data-retention/policy/',
            {
                'default_retention_days': 60,
                'category_retention_days': {'reflection_logs': 30, 'cycle_tracking': 45},
            },
            format='json',
        )
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.data['default_retention_days'], 60)
        self.assertEqual(patch_resp.data['category_retention_days']['reflection_logs'], 30)

        bad_resp = self.api.patch(
            '/api/v1/platform/data-retention/policy/',
            {'category_retention_days': {'non_existent_cat': 30}},
            format='json',
        )
        self.assertEqual(bad_resp.status_code, 400)

        preview_resp = self.api.get('/api/v1/platform/data-retention/preview/')
        self.assertEqual(preview_resp.status_code, 200)
        self.assertGreaterEqual(preview_resp.data['total_eligible_records'], 7)
        self.assertEqual(preview_resp.data['categories']['bookings']['total'], 1)
        self.assertEqual(preview_resp.data['categories']['scheduling_sessions']['total'], 1)
        self.assertEqual(preview_resp.data['categories']['reflection_logs']['total'], 1)

    def test_four_stage_periodical_reminders_are_idempotent(self):
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(self.tenant)
        deletion_at = timezone.now() + timedelta(days=20)
        policy.next_deletion_at = deletion_at
        policy.reminders_sent = {}
        policy.save()

        stages = [
            (deletion_at - timedelta(days=13), '2_weeks'),
            (deletion_at - timedelta(days=6), '1_week'),
            (deletion_at - timedelta(hours=23), '24_hours'),
            (deletion_at - timedelta(minutes=45), '1_hour'),
        ]

        for check_time, expected_stage in stages:
            first_run = send_due_retention_reminders(tenant=self.tenant, now=check_time)
            self.assertEqual(len(first_run), 1)
            self.assertEqual(first_run[0]['stage'], expected_stage)

            duplicate_run = send_due_retention_reminders(tenant=self.tenant, now=check_time + timedelta(minutes=5))
            self.assertEqual(duplicate_run, [])

        policy.refresh_from_db()
        self.assertEqual(set(policy.reminders_sent.keys()), {'2_weeks', '1_week', '24_hours', '1_hour'})
        reminder_inbox = NotificationInbox.all_objects.filter(
            tenant=self.tenant,
            recipient=self.owner,
            title__startswith='Data Deletion in ',
        )
        self.assertEqual(reminder_inbox.count(), 4)

    def test_hard_deletion_creates_safety_backup_and_preserves_protected_records(self):
        records = self._create_sample_records()
        policy = TenantDataRetentionPolicy.get_or_create_for_tenant(self.tenant)
        policy.next_deletion_at = timezone.now() - timedelta(minutes=5)
        policy.reminders_sent = {'2_weeks': 'sent', '1_week': 'sent', '24_hours': 'sent', '1_hour': 'sent'}
        policy.save()

        outcome = process_data_retention_reminders_and_deletions()
        self.assertEqual(len(outcome['deletions_executed']), 1)

        safety_backup = GymDataBackup.objects.filter(
            tenant=self.tenant,
            trigger_type=GymDataBackup.TriggerType.PRE_DELETION,
            status=GymDataBackup.Status.COMPLETED,
        ).first()
        self.assertIsNotNone(safety_backup)
        self.assertEqual(safety_backup.record_counts['scheduling/bookings'], 2)

        self.assertFalse(ClassSession.all_objects.filter(id=records['old_session'].id).exists())
        self.assertFalse(Booking.all_objects.filter(id=records['old_booking'].id).exists())
        self.assertFalse(Package.all_objects.filter(id=records['expired_pkg'].id).exists())
        self.assertFalse(FreeCreditGrant.all_objects.filter(id=records['expired_grant'].id).exists())
        self.assertFalse(DailyReflection.all_objects.filter(id=records['old_reflection'].id).exists())
        self.assertFalse(MenstrualCycle.all_objects.filter(id=records['old_cycle'].id).exists())
        self.assertFalse(CycleDailyLog.all_objects.filter(id=records['old_cycle_log'].id).exists())

        self.assertTrue(User.objects.filter(id=self.client_user.id).exists())
        self.assertTrue(PackageType.all_objects.filter(id=self.package_type.id).exists())
        self.assertTrue(Package.all_objects.filter(id=records['active_pkg'].id).exists())
        self.assertTrue(ClassSession.all_objects.filter(id=records['upcoming_session'].id).exists())
        self.assertTrue(Booking.all_objects.filter(id=records['upcoming_booking'].id).exists())
        self.assertTrue(Payment.all_objects.filter(id=records['payment'].id).exists())

        log = DataRetentionDeletionLog.objects.get(tenant=self.tenant)
        self.assertEqual(log.status, DataRetentionDeletionLog.Status.COMPLETED)
        self.assertEqual(log.safety_backup_id, safety_backup.id)
        self.assertGreaterEqual(log.total_deleted, 7)

        policy.refresh_from_db()
        self.assertIsNotNone(policy.last_deletion_at)
        self.assertGreater(policy.next_deletion_at, timezone.now() + timedelta(days=89))
        self.assertEqual(policy.reminders_sent, {})

        logs_resp = self.api.get('/api/v1/platform/data-retention/logs/')
        self.assertEqual(logs_resp.status_code, 200)
        self.assertEqual(len(logs_resp.data), 1)

        completed_notif = NotificationInbox.all_objects.filter(
            tenant=self.tenant,
            recipient=self.owner,
            title='Scheduled Data Retention Cleanup Complete',
        )
        self.assertEqual(completed_notif.count(), 1)
