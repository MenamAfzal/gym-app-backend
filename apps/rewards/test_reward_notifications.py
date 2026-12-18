from decimal import Decimal
from django.test import TestCase

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.notifications.models import NotificationInbox
from apps.rewards.actions import ActionHandlerRegistry
from apps.rewards.models import Badge, RewardProgram, RewardRule
from apps.scheduling.models import Location, PackageType
from apps.users.models import User, UserProfile, UserRole


class RewardNotificationContextTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Iron Studio", subdomain="iron-studio-rw")
        self.token = set_current_tenant(self.tenant)

        self.member = User.objects.create_user(
            email="athlete@ironstudio.test",
            password="Password123!",
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.member, first_name="Alex", nickname="Alex")

        self.program = RewardProgram.all_objects.filter(tenant=self.tenant).first()
        if not self.program:
            self.program = RewardProgram.all_objects.create(
                tenant=self.tenant,
                name="Default Program",
                is_active=True,
            )

        self.rule = RewardRule.all_objects.create(
            tenant=self.tenant,
            program=self.program,
            name="30-Day Iron Challenge",
            event_type="booking.attended",
            conditions={},
            actions=[],
            status="active",
        )

        self.badge = Badge.all_objects.create(
            tenant=self.tenant,
            name="Iron Lifter",
            slug="iron-lifter",
            description="Complete 30 days of lifting",
        )

        self.location = Location.all_objects.create(tenant=self.tenant, name="Main", address="1 Main St")
        self.pkg_type = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="Bonus Class Pack",
            price=Decimal("0.00"),
            credit_count=2,
            validity_days=30,
        )

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_points_badge_and_package_notifications_include_challenge_name(self):
        # 1. Points action (even if generic description was stored on action)
        ActionHandlerRegistry.execute_action(
            action={"type": "POINTS", "amount": 200, "description": "Earned 200 points from a reward rule."},
            user=self.member,
            tenant_id=self.tenant.id,
            rule=self.rule,
        )

        # 2. Badge action
        ActionHandlerRegistry.execute_action(
            action={"type": "BADGE", "badge_slug": "iron-lifter"},
            user=self.member,
            tenant_id=self.tenant.id,
            rule=self.rule,
        )

        # 3. Free credits / package action
        ActionHandlerRegistry.execute_action(
            action={"type": "PACKAGE_CREDIT", "package_type_id": str(self.pkg_type.id), "credits": 2},
            user=self.member,
            tenant_id=self.tenant.id,
            rule=self.rule,
        )

        notifs = list(
            NotificationInbox.all_objects.filter(recipient=self.member).order_by("created_at")
        )
        self.assertEqual(len(notifs), 3)

        pts_notif, badge_notif, pkg_notif = notifs

        # Points notification
        self.assertIn("200 points", pts_notif.body)
        self.assertIn("30-Day Iron Challenge", pts_notif.body)
        self.assertNotIn("reward rule", pts_notif.body.lower())
        self.assertEqual(pts_notif.action_payload.get("challenge_name"), "30-Day Iron Challenge")

        # Badge notification
        self.assertIn("Iron Lifter", badge_notif.body)
        self.assertIn("30-Day Iron Challenge", badge_notif.body)
        self.assertEqual(badge_notif.action_payload.get("challenge_name"), "30-Day Iron Challenge")

        # Package / free credits notification
        self.assertIn("Bonus Class Pack", pkg_notif.body)
        self.assertIn("2 free credits", pkg_notif.body)
        self.assertIn("30-Day Iron Challenge", pkg_notif.body)
        self.assertEqual(pkg_notif.action_payload.get("challenge_name"), "30-Day Iron Challenge")
