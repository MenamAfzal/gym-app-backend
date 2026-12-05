from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.inventory.models import Product, StockTransaction
from apps.scheduling.models import (
    Appointment,
    Booking,
    ClassSession,
    ClassTemplate,
    FacilityAccessLog,
    Location,
    Package,
    PackageType,
    Payment,
    Room,
    StaffAttendanceLog,
)
from apps.users.models import User, UserProfile, UserRole


class FitVorxGymBackendTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(
            name="Core & Cain Pilates",
            subdomain="core-cain-pilates",
        )
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="mike@corecain.test",
            password="Password123!",
            role=UserRole.GYM_OWNER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(user=self.owner, first_name="Mike", last_name="Owner")

        self.trainer = User.objects.create_user(
            email="coach@corecain.test",
            password="Password123!",
            role=UserRole.TRAINER,
            tenant=self.tenant,
        )
        UserProfile.objects.create(
            user=self.trainer, first_name="Sarah", last_name="Coach", hourly_rate=Decimal("25.00")
        )

        self.location = Location.all_objects.create(
            tenant=self.tenant, name="Main Studio", address="12 High St"
        )
        self.room = Room.all_objects.create(
            tenant=self.tenant, location=self.location, name="Studio 2", capacity=12
        )

        self.monthly_plan = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="Unlimited Monthly",
            service_type="classes",
            credit_count=30,
            price=Decimal("80.00"),
            validity_days=30,
            billing_cycle="monthly",
        )
        self.reformer_plan = PackageType.all_objects.create(
            tenant=self.tenant,
            location=self.location,
            name="Reformer 10 Pack",
            service_type="classes",
            credit_count=10,
            price=Decimal("120.00"),
            validity_days=60,
            billing_cycle="monthly",
        )

        self.api_owner = APIClient()
        self.api_owner.force_authenticate(user=self.owner)

        self.api_trainer = APIClient()
        self.api_trainer.force_authenticate(user=self.trainer)

    def tearDown(self):
        reset_current_tenant(self.token)

    def _create_member(self, email, first_name="Alex", tags=None, lead_source="Website", dob=None, parq=False):
        u = User.objects.create_user(
            email=email,
            password="Password123!",
            role=UserRole.CLIENT,
            tenant=self.tenant,
            tags=tags or [],
            lead_source=lead_source,
        )
        UserProfile.objects.create(
            user=u,
            first_name=first_name,
            last_name="Member",
            primary_location=self.location,
            date_of_birth=dob,
            parq_completed=parq,
            parq_completed_at=timezone.now() if parq else None,
        )
        return u

    def test_add_member_and_all_six_client_filters(self):
        # 1. Staff "Add new member" without providing password
        resp = self.api_owner.post(
            "/api/v1/users/profiles/add-member/",
            {
                "email": "walkin@corecain.test",
                "first_name": "Emma",
                "last_name": "Walkin",
                "lead_source": "Walk-in",
                "tags": ["vip", "pilates"],
                "parq_completed": True,
                "package_type_id": str(self.monthly_plan.id),
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        emma_id = resp.data["id"]
        self.assertEqual(resp.data["lead_source"], "Walk-in")
        self.assertEqual(resp.data["tags"], ["vip", "pilates"])
        self.assertTrue(resp.data["profile"]["parq_completed"])

        # Create a second member with frozen package & older last_seen
        bob = self._create_member("bob@corecain.test", first_name="Bob", tags=["morning"], lead_source="Facebook")
        bob_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=bob,
            package_type=self.reformer_plan,
            credits_remaining=5,
            expires_at=timezone.now() + timedelta(days=50),
            status="active",
        )
        # Freeze Bob's package
        freeze_resp = self.api_owner.post(
            f"/api/v1/payments/packages/{bob_pkg.id}/freeze/",
            {"reason": "Holiday", "freeze_end_date": (date.today() + timedelta(days=14)).isoformat()},
            format="json",
        )
        self.assertEqual(freeze_resp.status_code, 200, freeze_resp.data)
        self.assertEqual(freeze_resp.data["status"], "frozen")

        # Facility check-in for Emma today
        emma = User.objects.get(id=emma_id)
        FacilityAccessLog.all_objects.create(tenant=self.tenant, client=emma, location=self.location)

        url = "/api/v1/users/profiles/clients-detailed-scheduling/"
        # Filter 1: membership_type
        r1 = self.api_owner.get(f"{url}?membership_type=Unlimited")
        self.assertEqual(r1.status_code, 200)
        self.assertEqual([c["id"] for c in r1.data["results"]], [emma_id])

        # Filter 2: membership_status (frozen vs live)
        r2 = self.api_owner.get(f"{url}?membership_status=frozen")
        self.assertEqual([c["id"] for c in r2.data["results"]], [str(bob.id)])
        r2b = self.api_owner.get(f"{url}?membership_status=live")
        self.assertEqual([c["id"] for c in r2b.data["results"]], [emma_id])

        # Filter 3: joined_from / joined_to
        today_str = date.today().isoformat()
        r3 = self.api_owner.get(f"{url}?joined_from={today_str}&joined_to={today_str}")
        self.assertEqual(len(r3.data["results"]), 2)

        # Filter 4: expiry_from / expiry_to (Bob expires in 50d, Emma in 30d)
        in_40 = (date.today() + timedelta(days=40)).isoformat()
        r4 = self.api_owner.get(f"{url}?expiry_from={in_40}")
        self.assertEqual([c["id"] for c in r4.data["results"]], [str(bob.id)])

        # Filter 5: tag
        r5 = self.api_owner.get(f"{url}?tag=vip")
        self.assertEqual([c["id"] for c in r5.data["results"]], [emma_id])

        # Filter 6: last_seen_from
        r6 = self.api_owner.get(f"{url}?last_seen_from={today_str}")
        self.assertEqual([c["id"] for c in r6.data["results"]], [emma_id])

        # Unfreeze Bob
        unfreeze_resp = self.api_owner.post(f"/api/v1/payments/packages/{bob_pkg.id}/unfreeze/")
        self.assertEqual(unfreeze_resp.status_code, 200)
        self.assertEqual(unfreeze_resp.data["status"], "active")

    @patch("apps.rewards.referral_discount_service.stripe.Subscription.modify")
    @patch("apps.rewards.referral_discount_service.stripe.Coupon.create")
    def test_automatic_stacking_referral_discount_and_reversion(self, mock_coupon_create, mock_sub_modify):
        mock_coupon_create.side_effect = [{"id": "cpn_ref_5"}, {"id": "cpn_ref_10"}, {"id": "cpn_ref_5_back"}]

        referrer = self._create_member("alice@corecain.test", first_name="Alice")
        ref_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=referrer,
            package_type=self.monthly_plan,
            credits_remaining=30,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
            stripe_subscription_id="sub_alice_123",
        )

        # Friend 1 joins with active package
        friend1 = self._create_member("friend1@corecain.test", first_name="Friend1")
        f1_pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=friend1,
            package_type=self.monthly_plan,
            credits_remaining=30,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
        )
        r1 = self.api_owner.post(
            "/api/v1/rewards/referral-discount/assign-referrer/",
            {"member_id": str(friend1.id), "referrer_id": str(referrer.id)},
            format="json",
        )
        self.assertEqual(r1.status_code, 200, r1.data)
        self.assertEqual(r1.data["discount_summary"]["active_referrals_count"], 1)
        self.assertEqual(r1.data["discount_summary"]["total_monthly_discount"], "5.00")

        # Friend 2 joins -> discount stacks to £10.00
        friend2 = self._create_member("friend2@corecain.test", first_name="Friend2")
        Package.all_objects.create(
            tenant=self.tenant,
            client=friend2,
            package_type=self.monthly_plan,
            credits_remaining=30,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
        )
        r2 = self.api_owner.post(
            "/api/v1/rewards/referral-discount/assign-referrer/",
            {"member_id": str(friend2.id), "referrer_id": str(referrer.id)},
            format="json",
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.data["discount_summary"]["active_referrals_count"], 2)
        self.assertEqual(r2.data["discount_summary"]["total_monthly_discount"], "10.00")

        ref_pkg.refresh_from_db()
        self.assertEqual(ref_pkg.referral_discount_amount, Decimal("10.00"))

        # Friend 1 cancels -> Alice's discount drops automatically back to £5.00
        cancel_resp = self.api_owner.post(f"/api/v1/payments/packages/{f1_pkg.id}/cancel/")
        self.assertEqual(cancel_resp.status_code, 200, cancel_resp.data)
        ref_pkg.refresh_from_db()
        self.assertEqual(ref_pkg.referral_discount_amount, Decimal("5.00"))

        # Check status endpoint
        status_resp = self.api_owner.get(f"/api/v1/rewards/referral-discount/status/?member_id={referrer.id}")
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.data["active_referrals_count"], 1)
        self.assertEqual(status_resp.data["total_monthly_discount"], "5.00")
        self.assertEqual(status_resp.data["active_package_effective_price"], "75.00")

    def test_all_21_fitvorx_reports_and_permissions(self):
        now = timezone.now()
        m1 = self._create_member(
            "m1@corecain.test", first_name="Mia", lead_source="Instagram",
            dob=date(1995, (date.today() + timedelta(days=5)).month, min((date.today() + timedelta(days=5)).day, 28)),
            parq=True,
        )
        m2 = self._create_member("m2@corecain.test", first_name="Noah", lead_source="Website", parq=False)

        pkg1 = Package.all_objects.create(
            tenant=self.tenant, client=m1, package_type=self.monthly_plan,
            credits_remaining=12, expires_at=now + timedelta(days=10),
            status="active", stripe_subscription_id="sub_dd_001",
            referral_discount_amount=Decimal("5.00"),
        )
        Package.all_objects.create(
            tenant=self.tenant, client=m2, package_type=self.reformer_plan,
            credits_remaining=4, expires_at=now + timedelta(days=40),
            status="frozen", frozen_at=now, freeze_end_date=date.today() + timedelta(days=15),
            freeze_reason="Injury",
        )
        Package.all_objects.create(
            tenant=self.tenant, client=m2, package_type=self.monthly_plan,
            credits_remaining=0, expires_at=now + timedelta(days=5),
            status="canceled", cancelled_at=now,
        )

        Payment.all_objects.create(
            tenant=self.tenant, client=m1, amount=Decimal("75.00"),
            type="package_purchase", package=pkg1, package_type=self.monthly_plan,
            status="completed", payment_method="direct_debit", handled_by=self.owner,
            idempotency_key="pay-1",
        )
        Payment.all_objects.create(
            tenant=self.tenant, client=m2, amount=Decimal("20.00"),
            type="drop_in", status="failed", payment_method="card",
            idempotency_key="pay-2",
        )

        # Product + Restock + Sale
        prod = Product.all_objects.create(
            tenant=self.tenant, name="Grip Socks", sku="GS-001", price=Decimal("12.00"),
            location=self.location, product_group="Apparel", nominal_code="4010", warning_level=5,
        )
        StockTransaction.all_objects.create(
            tenant=self.tenant, product=prod, quantity=6, transaction_type="restock", handled_by=self.owner
        )
        StockTransaction.all_objects.create(
            tenant=self.tenant, product=prod, quantity=-2, transaction_type="sale",
            handled_by=self.owner, client=m1, payment_method="cash",
        )

        # Staff Attendance (4 hours @ £25 = £100)
        StaffAttendanceLog.all_objects.create(
            tenant=self.tenant, staff=self.trainer, location=self.location,
            checked_in_at=now - timedelta(hours=4), checked_out_at=now,
            hourly_rate_snapshot=Decimal("25.00"),
        )

        # Class Session + Booking (no-show) + Appointment (tour show)
        tmpl = ClassTemplate.all_objects.create(
            tenant=self.tenant, location=self.location, name="Reformer Flow",
            duration_min=50, default_capacity=12,
        )
        sess = ClassSession.all_objects.create(
            tenant=self.tenant, template=tmpl, room=self.room, staff=self.trainer,
            start_at=now - timedelta(hours=2), end_at=now - timedelta(hours=1), capacity=12,
        )
        Booking.all_objects.create(
            tenant=self.tenant, client=m2, session=sess, status="no_show", no_show_at=now - timedelta(hours=1)
        )
        Appointment.all_objects.create(
            tenant=self.tenant, client=m1, provider=self.trainer, location=self.location,
            room=self.room, start_at=now - timedelta(days=1), end_at=now - timedelta(days=1) + timedelta(minutes=30),
            status="completed",
        )

        # Index
        idx = self.api_owner.get("/api/v1/reports/")
        self.assertEqual(idx.status_code, 200)
        total_listed = (
            len(idx.data["membership_and_finance"])
            + len(idx.data["sales_products_and_staff"])
            + len(idx.data["attendance_and_member_care"])
        )
        self.assertEqual(total_listed, 21)

        # Role checks: trainer cannot access operating-performance (owner-only) or cancelled-members (owner/manager)
        self.assertEqual(self.api_trainer.get("/api/v1/reports/operating-performance/").status_code, 403)
        self.assertEqual(self.api_trainer.get("/api/v1/reports/cancelled-members/").status_code, 403)

        # Verify all 21 report endpoints return 200 and accurate data for Owner
        r_bd = self.api_owner.get("/api/v1/reports/membership-breakdown/")
        self.assertEqual(r_bd.status_code, 200)
        self.assertEqual(r_bd.data["summary_by_status"]["live"], 1)
        self.assertEqual(r_bd.data["summary_by_status"]["frozen"], 1)
        self.assertEqual(r_bd.data["summary_by_status"]["cancelled"], 1)

        r_op = self.api_owner.get("/api/v1/reports/operating-performance/")
        self.assertEqual(r_op.status_code, 200)
        self.assertEqual(r_op.data["current"]["income"], "99.00")  # 75 + 24

        r_col = self.api_owner.get("/api/v1/reports/membership-collections/")
        self.assertEqual(r_col.status_code, 200)
        self.assertEqual(r_col.data["overall_collection_success_rate_percent"], 50.0)

        r_till = self.api_owner.get("/api/v1/reports/till-history/")
        self.assertEqual(r_till.status_code, 200)
        self.assertEqual(r_till.data["grand_total"], "99.00")
        self.assertIn("cash", r_till.data["by_payment_type"])
        self.assertIn("direct_debit", r_till.data["by_payment_type"])

        r_can = self.api_owner.get("/api/v1/reports/cancelled-members/")
        self.assertEqual(r_can.status_code, 200)
        self.assertEqual(r_can.data["total_cancelled"], 1)

        r_new = self.api_owner.get("/api/v1/reports/new-members/")
        self.assertEqual(r_new.status_code, 200)
        self.assertEqual(r_new.data["total_new_members"], 2)

        r_frz = self.api_owner.get("/api/v1/reports/frozen-members/")
        self.assertEqual(r_frz.status_code, 200)
        self.assertEqual(r_frz.data["total_frozen"], 1)

        r_dd = self.api_owner.get("/api/v1/reports/active-direct-debits/")
        self.assertEqual(r_dd.status_code, 200)
        self.assertEqual(r_dd.data["total_active_direct_debits"], 1)
        self.assertEqual(r_dd.data["direct_debits"][0]["next_amount"], "75.00")

        r_fc = self.api_owner.get("/api/v1/reports/membership-forecast/")
        self.assertEqual(r_fc.status_code, 200)
        self.assertEqual(len(r_fc.data["monthly_forecast"]), 6)

        r_mv = self.api_owner.get("/api/v1/reports/member-value/")
        self.assertEqual(r_mv.status_code, 200)
        self.assertEqual(r_mv.data["members"][0]["total_value"], "99.00")

        r_exp = self.api_owner.get("/api/v1/reports/expiring-members/?days=30")
        self.assertEqual(r_exp.status_code, 200)
        self.assertEqual(r_exp.data["total_expiring"], 1)

        r_oc = self.api_owner.get("/api/v1/reports/outstanding-credits/")
        self.assertEqual(r_oc.status_code, 200)
        self.assertEqual(r_oc.data["total_outstanding_credits"], 16)

        r_sales = self.api_owner.get("/api/v1/reports/sales/")
        self.assertEqual(r_sales.status_code, 200)
        self.assertEqual(r_sales.data["total_leads"], 2)
        self.assertEqual(r_sales.data["tour_shows"], 1)

        r_ps = self.api_owner.get("/api/v1/reports/product-sales/")
        self.assertEqual(r_ps.status_code, 200)
        self.assertEqual(r_ps.data["total_units_sold"], 2)
        self.assertEqual(r_ps.data["total_revenue"], "24.00")
        self.assertEqual(r_ps.data["grouped_by_product_group_and_nominal_code"][0]["nominal_code"], "4010")

        r_stk = self.api_owner.get("/api/v1/reports/stock-levels/")
        self.assertEqual(r_stk.status_code, 200)
        self.assertEqual(r_stk.data["low_stock_count"], 1)  # 6 - 2 = 4 <= 5

        r_pay = self.api_owner.get("/api/v1/reports/payroll/")
        self.assertEqual(r_pay.status_code, 200)
        self.assertEqual(r_pay.data["total_payroll"], "100.00")

        r_cb = self.api_owner.get("/api/v1/reports/class-booking-numbers/")
        self.assertEqual(r_cb.status_code, 200)
        self.assertEqual(r_cb.data["total_classes"], 1)

        r_na = self.api_owner.get("/api/v1/reports/non-attenders/?days=14")
        self.assertEqual(r_na.status_code, 200)
        self.assertEqual(r_na.data["total_non_attenders"], 2)

        r_ma = self.api_owner.get("/api/v1/reports/missed-attendance/")
        self.assertEqual(r_ma.status_code, 200)
        self.assertEqual(r_ma.data["total_missed"], 1)

        r_np = self.api_owner.get("/api/v1/reports/no-parq/")
        self.assertEqual(r_np.status_code, 200)
        self.assertEqual(r_np.data["total_missing_parq"], 1)

        r_bd_list = self.api_owner.get("/api/v1/reports/birthday-list/?days=30")
        self.assertEqual(r_bd_list.status_code, 200)
        self.assertEqual(r_bd_list.data["total_upcoming_birthdays"], 1)
