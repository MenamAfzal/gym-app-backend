from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.rewards.models import (
    Badge,
    ExecutionStatus,
    ProcessedRewardEvent,
    ProgramStatus,
    ProgramType,
    RewardProgram,
    RewardRule,
    RewardTransaction,
    RuleStatus,
    UserStreak,
)
from apps.users.models import User, UserRole


class ClientChallengesAPITestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name='Summit Gym', subdomain='summit-gym')
        self.other_tenant = Tenant.objects.create(name='Other Gym', subdomain='other-gym')

        self.client_user = User.objects.create_user(
            email='member@summit.test',
            password='Password123!',
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )

        token = set_current_tenant(self.tenant)
        try:
            self.badge = Badge.objects.create(
                tenant=self.tenant,
                name='Consistency Champ',
                slug='consistency-champ',
                description='Completed the 10-day streak challenge',
                icon_url='https://cdn.example.com/badges/champ.png',
            )

            self.challenge_program = RewardProgram.objects.create(
                tenant=self.tenant,
                name='30-Day Consistency Challenge',
                program_type=ProgramType.CHALLENGE,
                description='Keep a 10-day attendance streak to unlock bonus rewards.',
                status=ProgramStatus.ACTIVE,
                start_date=timezone.now() - timedelta(days=2),
                end_date=timezone.now() + timedelta(days=28),
            )
            self.challenge_rule = RewardRule.objects.create(
                tenant=self.tenant,
                program=self.challenge_program,
                name='10-Day Attendance Streak',
                description='Attend classes 10 days in a row.',
                event_type='booking.attended',
                status=RuleStatus.ACTIVE,
                conditions=[
                    {'source': 'attendance_streak', 'operator': 'gte', 'value': 10},
                ],
                actions=[
                    {'type': 'POINTS', 'amount': 500},
                    {'type': 'BADGE', 'badge_id': str(self.badge.id)},
                    {'type': 'FREE_CLASS', 'credits': 1},
                ],
                max_executions_per_user=1,
            )

            self.loyalty_program = RewardProgram.objects.create(
                tenant=self.tenant,
                name='Workout Milestones',
                program_type=ProgramType.LOYALTY,
                description='Earn points whenever you complete workouts.',
                status=ProgramStatus.ACTIVE,
            )
            self.loyalty_rule = RewardRule.objects.create(
                tenant=self.tenant,
                program=self.loyalty_program,
                name='Complete a Workout',
                description='Log any completed workout session.',
                event_type='workout.completed',
                status=RuleStatus.ACTIVE,
                actions=[{'type': 'POINTS', 'amount': 100}],
                max_executions_per_user=1,
            )

            self.expired_program = RewardProgram.objects.create(
                tenant=self.tenant,
                name='Old Winter Challenge',
                program_type=ProgramType.CHALLENGE,
                status=ProgramStatus.ACTIVE,
                end_date=timezone.now() - timedelta(days=5),
            )
            RewardRule.objects.create(
                tenant=self.tenant,
                program=self.expired_program,
                name='Old Rule',
                event_type='booking.attended',
                status=RuleStatus.ACTIVE,
                actions=[{'type': 'POINTS', 'amount': 50}],
            )

            self.draft_program = RewardProgram.objects.create(
                tenant=self.tenant,
                name='Draft Challenge',
                program_type=ProgramType.CHALLENGE,
                status=ProgramStatus.DRAFT,
            )
            RewardRule.objects.create(
                tenant=self.tenant,
                program=self.draft_program,
                name='Draft Rule',
                event_type='booking.attended',
                status=RuleStatus.ACTIVE,
                actions=[{'type': 'POINTS', 'amount': 50}],
            )

            UserStreak.objects.create(
                tenant=self.tenant,
                user=self.client_user,
                activity_type='attendance',
                current_streak=4,
                longest_streak=4,
            )
        finally:
            reset_current_tenant(token)

        other_token = set_current_tenant(self.other_tenant)
        try:
            self.other_program = RewardProgram.objects.create(
                tenant=self.other_tenant,
                name='Other Tenant Challenge',
                program_type=ProgramType.CHALLENGE,
                status=ProgramStatus.ACTIVE,
            )
            RewardRule.objects.create(
                tenant=self.other_tenant,
                program=self.other_program,
                name='Other Rule',
                event_type='booking.attended',
                status=RuleStatus.ACTIVE,
                actions=[{'type': 'POINTS', 'amount': 200}],
            )
        finally:
            reset_current_tenant(other_token)

        self.api = APIClient()
        self.api.force_authenticate(user=self.client_user)

    def test_list_challenges_returns_requirements_rewards_and_progress(self):
        resp = self.api.get('/api/v1/rewards/client/challenges/')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 2)

        challenges = resp.data['challenges']
        self.assertEqual(challenges[0]['id'], str(self.challenge_program.id))
        self.assertEqual(challenges[1]['id'], str(self.loyalty_program.id))

        ch = challenges[0]
        self.assertEqual(ch['program_type'], 'challenge')
        self.assertIsNotNone(ch['days_remaining'])
        self.assertFalse(ch['is_completed'])
        self.assertEqual(ch['rewards_summary']['total_points'], 500)
        self.assertEqual(len(ch['rewards_summary']['badges']), 1)
        self.assertEqual(ch['rewards_summary']['badges'][0]['name'], 'Consistency Champ')
        self.assertEqual(len(ch['rewards_summary']['other_rewards']), 1)
        self.assertEqual(ch['rewards_summary']['other_rewards'][0]['label'], '1 Free Class Credit')

        req = ch['requirements'][0]
        self.assertEqual(req['activity_label'], 'Attend a Class')
        self.assertIn('Attendance streak at least 10', req['requirement_summary'])
        self.assertEqual(req['progress'], {'current': 4, 'target': 10, 'percentage': 40})
        self.assertEqual(len(req['rewards']), 3)

    def test_filter_by_program_type_and_search(self):
        resp = self.api.get('/api/v1/rewards/client/challenges/?program_type=challenge')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data['count'], 1)
        self.assertEqual(resp.data['challenges'][0]['id'], str(self.challenge_program.id))

        search_resp = self.api.get('/api/v1/rewards/client/challenges/?search=Workout')
        self.assertEqual(search_resp.status_code, 200)
        self.assertEqual(search_resp.data['count'], 1)
        self.assertEqual(search_resp.data['challenges'][0]['id'], str(self.loyalty_program.id))

    def test_retrieve_challenge_detail_and_tenant_isolation(self):
        detail = self.api.get(f'/api/v1/rewards/client/challenges/{self.challenge_program.id}/')
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data['name'], '30-Day Consistency Challenge')

        other_resp = self.api.get(f'/api/v1/rewards/client/challenges/{self.other_program.id}/')
        self.assertEqual(other_resp.status_code, 404)

    def test_challenge_marks_completed_when_client_earns_rule_reward(self):
        token = set_current_tenant(self.tenant)
        try:
            evt = ProcessedRewardEvent.objects.create(
                tenant=self.tenant,
                event_type='workout.completed',
                idempotency_key='workout-1-done',
                user=self.client_user,
                occurred_at=timezone.now(),
                payload={},
            )
            RewardTransaction.objects.create(
                tenant=self.tenant,
                user=self.client_user,
                rule=self.loyalty_rule,
                rule_version=1,
                rule_config_snapshot={},
                event_record=evt,
                action_type='POINTS',
                action_payload={'type': 'POINTS', 'amount': 100},
                result_status=ExecutionStatus.SUCCESS,
                result_data={'points_added': 100},
            )
        finally:
            reset_current_tenant(token)

        resp = self.api.get(f'/api/v1/rewards/client/challenges/{self.loyalty_program.id}/')
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.data['is_completed'])
        self.assertEqual(resp.data['completed_rules_count'], 1)
        self.assertTrue(resp.data['requirements'][0]['is_completed'])
        self.assertEqual(resp.data['requirements'][0]['progress'], {'current': 1, 'target': 1, 'percentage': 100})
