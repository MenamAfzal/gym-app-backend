from urllib.parse import parse_qs, urlparse
from django.core import mail
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.rewards.models import (
    ClientReferral,
    ProgramStatus,
    ProgramType,
    ReferralStatus,
    RewardProgram,
    RewardRule,
    RewardWallet,
    RuleStatus,
)
from apps.rewards.referral_service import ReferralService
from apps.users.models import User, UserProfile, UserRole


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ClientActivationAndReferralsTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Core Studio", subdomain="core-studio")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@corestudio.test",
            password="Password123!",
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.owner, first_name="Mike", last_name="Owner")

        self.referrer = User.objects.create_user(
            email="alice@corestudio.test",
            password="Password123!",
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        UserProfile.objects.create(
            user=self.referrer, first_name="Alice", last_name="Smith", nickname="Ali"
        )
        self.referrer_code = ReferralService.get_or_create_referral_code(self.referrer)

        # Configure an active referral reward rule (+100 points per referral)
        program = RewardProgram.all_objects.create(
            tenant=self.tenant,
            name="Referral Rewards",
            program_type=ProgramType.REFERRAL,
            status=ProgramStatus.ACTIVE,
        )
        RewardRule.all_objects.create(
            tenant=self.tenant,
            program=program,
            name="Refer a Friend +100 pts",
            event_type="referral.completed",
            status=RuleStatus.ACTIVE,
            actions=[{"type": "POINTS", "amount": 100}],
        )

        self.staff_api = APIClient()
        self.staff_api.force_authenticate(user=self.owner)
        self.public_api = APIClient()

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_password_setup_link_browser_page_and_direct_login(self):
        mail.outbox.clear()
        resp = self.staff_api.post(
            "/api/v1/users/profiles/",
            {
                "email": "newclient@corestudio.test",
                "role": "client",
                "first_name": "Emma",
                "last_name": "Jones",
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        self.assertTrue(resp.data["activation_email_sent"])
        setup_url = resp.data["password_setup_url"]
        self.assertIn("/api/v1/users/auth/setup-password/?uid=", setup_url)
        self.assertIn("&token=", setup_url)

        # Verify activation email was sent with clickable setup link
        self.assertTrue(any(setup_url in (m.body + str(m.alternatives)) for m in mail.outbox))

        # Parse uid & token from URL
        qs = parse_qs(urlparse(setup_url).query)
        uid = qs["uid"][0]
        tok = qs["token"][0]

        # GET browser HTML page -> 200 HTML form
        html_get = self.public_api.get(f"/api/v1/users/auth/setup-password/?uid={uid}&token={tok}")
        self.assertEqual(html_get.status_code, 200)
        self.assertIn(b"Set Your Account Password", html_get.content)

        # GET JSON validation -> 200 valid=True
        json_get = self.public_api.get(
            f"/api/v1/users/auth/setup-password/?uid={uid}&token={tok}",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(json_get.status_code, 200)
        self.assertTrue(json_get.data["valid"])

        # POST new password -> sets password directly
        post_resp = self.public_api.post(
            "/api/v1/users/auth/setup-password/",
            {
                "uid": uid,
                "token": tok,
                "new_password": "MyNewPassword123!",
                "confirm_password": "MyNewPassword123!",
            },
            format="json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(post_resp.status_code, 200, post_resp.data)

        # Single-use token is now invalidated
        reuse_resp = self.public_api.get(
            f"/api/v1/users/auth/setup-password/?uid={uid}&token={tok}",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(reuse_resp.status_code, 400)

        # Client can immediately log in with email + newly created password
        login_resp = self.public_api.post(
            "/api/v1/users/auth/login/",
            {
                "email": "newclient@corestudio.test",
                "password": "MyNewPassword123!",
                "tenant_id": str(self.tenant.id),
            },
            format="json",
        )
        self.assertEqual(login_resp.status_code, 200, login_resp.data)
        self.assertIn("access", login_resp.data)

    def test_referral_processing_with_uuid_and_code_and_referred_by_details(self):
        # 1. Create client passing referrer's UUID inside `referral_code`
        r1 = self.staff_api.post(
            "/api/v1/users/profiles/",
            {
                "email": "ref_by_uuid_in_code@corestudio.test",
                "role": "client",
                "first_name": "Liam",
                "referral_code": str(self.referrer.id),
            },
            format="json",
        )
        self.assertEqual(r1.status_code, 201, r1.data)
        self.assertIsNotNone(r1.data["referred_by"])
        self.assertEqual(r1.data["referred_by"]["id"], str(self.referrer.id))
        self.assertEqual(r1.data["referred_by"]["email"], "alice@corestudio.test")
        self.assertEqual(r1.data["referred_by"]["full_name"], "Alice Smith")
        self.assertEqual(r1.data["profile"]["referred_by_details"]["id"], str(self.referrer.id))

        # Verify ClientReferral completed + referrer received +100 reward points
        self.assertTrue(
            ClientReferral.all_objects.filter(
                referrer=self.referrer,
                referee_id=r1.data["id"],
                status=ReferralStatus.COMPLETED,
            ).exists()
        )
        wallet = RewardWallet.all_objects.get(tenant=self.tenant, user=self.referrer)
        self.assertEqual(wallet.balance, 100)

        # 2. Create client passing referrer's UUID inside `referred_by` on `add-member`
        r2 = self.staff_api.post(
            "/api/v1/users/profiles/add-member/",
            {
                "email": "ref_by_uuid_field@corestudio.test",
                "first_name": "Noah",
                "referred_by": str(self.referrer.id),
            },
            format="json",
        )
        self.assertEqual(r2.status_code, 201, r2.data)
        self.assertEqual(r2.data["referred_by"]["id"], str(self.referrer.id))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 200)

        # 3. Create client passing standard `REF-...` referral code -> still works & awards +100
        r3 = self.staff_api.post(
            "/api/v1/users/profiles/",
            {
                "email": "ref_by_std_code@corestudio.test",
                "role": "client",
                "first_name": "Olivia",
                "referral_code": self.referrer_code,
            },
            format="json",
        )
        self.assertEqual(r3.status_code, 201, r3.data)
        self.assertEqual(r3.data["referred_by"]["id"], str(self.referrer.id))
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 300)

        # 4. Verify Clients tab detailed scheduling endpoint also returns `referred_by` details
        sched = self.staff_api.get(
            f"/api/v1/users/profiles/clients-detailed-scheduling/?id={r1.data['id']}"
        )
        self.assertEqual(sched.status_code, 200)
        self.assertEqual(sched.data["results"][0]["referred_by"]["email"], "alice@corestudio.test")

    def test_password_setup_complexity_rules_on_both_fields(self):
        from apps.users.services import AuthService

        new_client = User.objects.create_user(
            email="pw_rules@corestudio.test",
            password=None,
            role=UserRole.CLIENT,
            tenant=self.tenant,
        )
        uid, token, _ = AuthService.build_password_setup_link(new_client)
        anon = APIClient()

        # 1. GET HTML page renders complexity rules & pattern on both fields
        get_html = anon.get(f"/api/v1/users/auth/setup-password/?uid={uid}&token={token}")
        self.assertEqual(get_html.status_code, 200)
        html_body = get_html.content.decode()
        self.assertIn('id="new-pw-rules"', html_body)
        self.assertIn('id="confirm-pw-rules"', html_body)
        self.assertIn("At least one uppercase letter", html_body)
        self.assertIn("At least one number", html_body)
        self.assertIn("At least one special character", html_body)

        # 2. Reject weak passwords missing each requirement (JSON)
        weak_cases = [
            ("Ab1!xyz", "8 characters"),       # < 8 chars
            ("lowercase1!", "uppercase"),      # missing uppercase
            ("Uppercase!", "number"),          # missing number
            ("Uppercase1", "special"),         # missing special character
        ]
        for weak_pw, expected_keyword in weak_cases:
            resp = anon.post(
                "/api/v1/users/auth/setup-password/",
                {
                    "uid": uid,
                    "token": token,
                    "new_password": weak_pw,
                    "confirm_password": weak_pw,
                },
                format="json",
            )
            self.assertEqual(resp.status_code, 400, f"Expected 400 for {weak_pw}, got {resp.status_code}: {resp.data}")
            self.assertIn("new_password", resp.data)
            self.assertIn("confirm_password", resp.data)
            self.assertIn(expected_keyword, " ".join(resp.data["new_password"]).lower())
            self.assertIn(expected_keyword, " ".join(resp.data["confirm_password"]).lower())

        # 3. Valid new_password + weak/mismatched confirm_password -> rejected with confirm_password errors
        resp_confirm = anon.post(
            "/api/v1/users/auth/setup-password/",
            {
                "uid": uid,
                "token": token,
                "new_password": "StrongPass1!",
                "confirm_password": "weak",
            },
            format="json",
        )
        self.assertEqual(resp_confirm.status_code, 400)
        self.assertNotIn("new_password", resp_confirm.data)
        self.assertIn("confirm_password", resp_confirm.data)
        confirm_err_text = " ".join(resp_confirm.data["confirm_password"]).lower()
        self.assertIn("8 characters", confirm_err_text)
        self.assertIn("uppercase", confirm_err_text)
        self.assertIn("number", confirm_err_text)
        self.assertIn("special", confirm_err_text)
        self.assertIn("do not match", confirm_err_text)

        # 4. HTML form POST with weak password returns 400 and shows specific rule errors
        resp_html_weak = anon.post(
            "/api/v1/users/auth/setup-password/",
            {
                "uid": uid,
                "token": token,
                "new_password": "password",
                "confirm_password": "password",
            },
        )
        self.assertEqual(resp_html_weak.status_code, 400)
        weak_html = resp_html_weak.content.decode()
        self.assertIn("uppercase letter", weak_html)
        self.assertIn("number", weak_html)
        self.assertIn("special character", weak_html)

        # 5. Strong matching password succeeds (HTML & login works)
        resp_ok = anon.post(
            "/api/v1/users/auth/setup-password/",
            {
                "uid": uid,
                "token": token,
                "new_password": "StrongPass1!",
                "confirm_password": "StrongPass1!",
            },
            format="json",
        )
        self.assertEqual(resp_ok.status_code, 200, resp_ok.data)
        new_client.refresh_from_db()
        self.assertTrue(new_client.check_password("StrongPass1!"))
