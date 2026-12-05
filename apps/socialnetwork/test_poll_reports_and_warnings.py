import uuid

from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.tenants.models import Tenant
from apps.notifications.models import DeliveryPolicy, NotificationInbox
from apps.socialnetwork.models import Poll, PostReport, SocialPost
from apps.users.models import User, UserRole


class PollReportingAndWarningNotificationTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Social Gym', subdomain='social-gym-rep')
        self.admin = User.objects.create_user(
            email='owner@socialgym.test',
            password='Password123!',
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        self.author = User.objects.create_user(
            email='author@socialgym.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.reporter_1 = User.objects.create_user(
            email='reporter1@socialgym.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.reporter_2 = User.objects.create_user(
            email='reporter2@socialgym.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        self.reporter_3 = User.objects.create_user(
            email='reporter3@socialgym.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )

        self.poll = Poll.all_objects.create(
            tenant=self.tenant,
            user=self.author,
            question='Best class time?',
            visible_to_clients=True,
        )
        self.post = SocialPost.all_objects.create(
            tenant=self.tenant,
            user=self.author,
            caption='Check out this workout',
            visible_to_clients=True,
        )

        self.admin_api = APIClient()
        self.admin_api.force_authenticate(user=self.admin)
        self.author_api = APIClient()
        self.author_api.force_authenticate(user=self.author)
        self.rep1_api = APIClient()
        self.rep1_api.force_authenticate(user=self.reporter_1)
        self.rep2_api = APIClient()
        self.rep2_api.force_authenticate(user=self.reporter_2)
        self.rep3_api = APIClient()
        self.rep3_api.force_authenticate(user=self.reporter_3)

    def test_report_poll_via_post_id_poll_id_camel_case_and_poll_endpoint(self):
        r1 = self.rep1_api.post(
            '/api/v1/socialnetwork/reports/',
            {'post_id': str(self.poll.id), 'reason': 'spam', 'description': 'Spam poll'},
            format='json',
        )
        self.assertEqual(r1.status_code, 201)
        self.assertEqual(r1.data['poll']['id'], str(self.poll.id))

        r2 = self.rep2_api.post(
            '/api/v1/socialnetwork/reports/',
            {'poll_id': str(self.poll.id), 'reason': 'inappropriate'},
            format='json',
        )
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(r2.data['poll']['id'], str(self.poll.id))

        r3 = self.rep3_api.post(
            f'/api/v1/socialnetwork/polls/{self.poll.id}/report/',
            {'reason': 'harassment', 'description': 'Offensive poll'},
            format='json',
        )
        self.assertEqual(r3.status_code, 201)
        self.assertEqual(r3.data['poll']['id'], str(self.poll.id))

        dup = self.rep1_api.post(
            '/api/v1/socialnetwork/reports/',
            {'pollId': str(self.poll.id), 'reason': 'spam'},
            format='json',
        )
        self.assertEqual(dup.status_code, 400)

        self_rep = self.author_api.post(
            '/api/v1/socialnetwork/reports/',
            {'poll_id': str(self.poll.id), 'reason': 'spam'},
            format='json',
        )
        self.assertEqual(self_rep.status_code, 400)

        missing = self.rep1_api.post(
            '/api/v1/socialnetwork/reports/',
            {'poll_id': str(uuid.uuid4()), 'reason': 'spam'},
            format='json',
        )
        self.assertEqual(missing.status_code, 400)
        self.assertIn('Poll does not exist', str(missing.data))

    def test_admin_warning_via_action_and_patch_delivers_notification_to_reported_member(self):
        post_report = PostReport.all_objects.create(
            tenant=self.tenant,
            reporter=self.reporter_1,
            reported_user=None,
            post=self.post,
            reason=PostReport.ReportReason.HARASSMENT,
        )
        action_resp = self.admin_api.post(
            f'/api/v1/socialnetwork/admin/reports/{post_report.id}/action/',
            {'action': 'warn_user', 'admin_notes': 'Please keep comments respectful.'},
            format='json',
        )
        self.assertEqual(action_resp.status_code, 200)
        self.assertEqual(action_resp.data['action_taken'], 'user_warned')

        inbox_after_action = NotificationInbox.all_objects.filter(
            tenant=self.tenant,
            recipient=self.author,
            title='Community Guidelines Warning',
        )
        self.assertEqual(inbox_after_action.count(), 1)
        self.assertIn('Please keep comments respectful.', inbox_after_action.first().body)
        self.assertEqual(inbox_after_action.first().delivery_policy, DeliveryPolicy.PUSH_AND_EMAIL)

        poll_report = PostReport.all_objects.create(
            tenant=self.tenant,
            reporter=self.reporter_2,
            reported_user=self.author,
            poll=self.poll,
            reason=PostReport.ReportReason.INAPPROPRIATE,
        )
        patch_resp = self.admin_api.patch(
            f'/api/v1/socialnetwork/admin/reports/{poll_report.id}/',
            {
                'status': 'resolved',
                'action_taken': 'user_warned',
                'admin_notes': 'Poll violated community guidelines.',
            },
            format='json',
        )
        self.assertEqual(patch_resp.status_code, 200)

        inbox_after_patch = NotificationInbox.all_objects.filter(
            tenant=self.tenant,
            recipient=self.author,
            title='Community Guidelines Warning',
        )
        self.assertEqual(inbox_after_patch.count(), 2)
        self.assertTrue(any('Poll violated community guidelines.' in n.body for n in inbox_after_patch))
