from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.tenants.context import reset_current_tenant, set_current_tenant
from apps.core.tenants.models import Tenant
from apps.scheduling.models import ClassSession, Location, Package, Room
from apps.users.models import User, UserProfile, UserRole


class ClassSubtypePackagesTestCase(TestCase):
    def setUp(self):
        self.tenant = Tenant.objects.create(name="Subtype Studio", subdomain="subtype-studio")
        self.token = set_current_tenant(self.tenant)

        self.owner = User.objects.create_user(
            email="owner@subtype.test", password="Password123!", role=UserRole.GYM_OWNER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.owner, nickname="Owner")

        self.trainer = User.objects.create_user(
            email="coach@subtype.test", password="Password123!", role=UserRole.TRAINER, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.trainer, nickname="Coach")

        self.member = User.objects.create_user(
            email="member@subtype.test", password="Password123!", role=UserRole.CLIENT, tenant=self.tenant
        )
        UserProfile.objects.create(user=self.member, nickname="Member")

        self.location = Location.all_objects.create(tenant=self.tenant, name="Studio 1", address="5 Main St")
        self.room = Room.all_objects.create(tenant=self.tenant, location=self.location, name="Reformer Room", capacity=10)

        self.owner_api = APIClient()
        self.owner_api.force_authenticate(user=self.owner)
        self.owner_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

        self.member_api = APIClient()
        self.member_api.force_authenticate(user=self.member)
        self.member_api.credentials(HTTP_X_TENANT_ID=str(self.tenant.id))

    def tearDown(self):
        reset_current_tenant(self.token)

    def test_class_subtypes_crud_subtype_packages_and_booking_enforcement(self):
        # 1. Owner creates subtypes: Solo & Semi Private
        r_solo = self.owner_api.post(
            "/api/v1/scheduling/class-subtypes/",
            {"name": "Solo", "description": "1-on-1 private class"},
            format="json",
        )
        self.assertEqual(r_solo.status_code, 201, r_solo.data)
        solo_id = r_solo.data["id"]

        r_semi = self.owner_api.post(
            "/api/v1/scheduling/class-subtypes/",
            {"name": "Semi Private", "description": "Small group 2-4 people"},
            format="json",
        )
        self.assertEqual(r_semi.status_code, 201, r_semi.data)
        semi_id = r_semi.data["id"]

        # Duplicate name rejected & client blocked from creating
        self.assertEqual(
            self.owner_api.post("/api/v1/scheduling/class-subtypes/", {"name": "solo"}, format="json").status_code,
            400,
        )
        self.assertEqual(
            self.member_api.post("/api/v1/scheduling/class-subtypes/", {"name": "Group"}, format="json").status_code,
            403,
        )

        # 2. Owner creates subtype-specific Class Package (Semi Private) & rejects subtype on Appointments package
        pkg_semi_resp = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.location.id),
                "service_type": "classes",
                "class_subtype": semi_id,
                "name": "Semi Private 5-Pack",
                "credit_count": 5,
                "price": "150.00",
                "validity_days": 30,
                "billing_cycle": "monthly",
            },
            format="json",
        )
        self.assertEqual(pkg_semi_resp.status_code, 201, pkg_semi_resp.data)
        self.assertEqual(pkg_semi_resp.data["class_subtype_name"], "Semi Private")

        bad_appt_pkg = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.location.id),
                "service_type": "appointments",
                "class_subtype": solo_id,
                "name": "Invalid Appt Subtype Pack",
                "credit_count": 5,
                "price": "100.00",
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(bad_appt_pkg.status_code, 400)

        # Filter package-types by class_subtype
        filtered = self.owner_api.get(f"/api/v1/scheduling/package-types/?class_subtype={semi_id}")
        self.assertEqual(filtered.status_code, 200)
        items = filtered.data.get("results", filtered.data) if isinstance(filtered.data, dict) else filtered.data
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "Semi Private 5-Pack")

        # 3. Create ClassTemplates tagged with Semi Private & Solo + schedule sessions
        t_semi = self.owner_api.post(
            "/api/v1/scheduling/class-templates/",
            {
                "location": str(self.location.id),
                "class_subtype": semi_id,
                "name": "Semi Private Reformer",
                "duration_min": 50,
                "default_capacity": 4,
            },
            format="json",
        )
        self.assertEqual(t_semi.status_code, 201, t_semi.data)
        self.assertEqual(t_semi.data["class_subtype_name"], "Semi Private")

        t_solo = self.owner_api.post(
            "/api/v1/scheduling/class-templates/",
            {
                "location": str(self.location.id),
                "class_subtype": solo_id,
                "name": "Solo Pilates",
                "duration_min": 50,
                "default_capacity": 1,
            },
            format="json",
        )
        self.assertEqual(t_solo.status_code, 201, t_solo.data)

        start = timezone.now() + timedelta(days=3)
        semi_session = ClassSession.all_objects.create(
            tenant=self.tenant, template_id=t_semi.data["id"], room=self.room, staff=self.trainer,
            start_at=start, end_at=start + timedelta(minutes=50), capacity=4,
        )
        solo_session = ClassSession.all_objects.create(
            tenant=self.tenant, template_id=t_solo.data["id"], room=self.room, staff=self.trainer,
            start_at=start + timedelta(hours=2), end_at=start + timedelta(hours=2, minutes=50), capacity=1,
        )

        # Assign Semi Private 5-Pack to member
        semi_pkg = Package.all_objects.create(
            tenant=self.tenant, client=self.member, package_type_id=pkg_semi_resp.data["id"],
            credits_remaining=5, expires_at=timezone.now() + timedelta(days=30), status="active",
        )

        # 4a. Member CAN book Semi Private class -> deducts 1 credit (5 -> 4)
        ok_book = self.member_api.post(
            "/api/v1/scheduling/bookings/", {"session": str(semi_session.id)}, format="json"
        )
        self.assertEqual(ok_book.status_code, 201, ok_book.data)
        semi_pkg.refresh_from_db()
        self.assertEqual(semi_pkg.credits_remaining, 4)

        # 4b. Member CANNOT book Solo class using Semi Private pack -> 400 with subtype error
        blocked_book = self.member_api.post(
            "/api/v1/scheduling/bookings/", {"session": str(solo_session.id)}, format="json"
        )
        self.assertEqual(blocked_book.status_code, 400, blocked_book.data)
        self.assertIn("subtype", blocked_book.data["detail"].lower())

        # 4c. General class package (class_subtype=None) CAN book Solo class (backward-compatible)
        gen_pkg_type = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.location.id),
                "service_type": "classes",
                "name": "All Classes 10-Pack",
                "credit_count": 10,
                "price": "120.00",
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(gen_pkg_type.status_code, 201, gen_pkg_type.data)
        gen_pkg = Package.all_objects.create(
            tenant=self.tenant, client=self.member, package_type_id=gen_pkg_type.data["id"],
            credits_remaining=10, expires_at=timezone.now() + timedelta(days=30), status="active",
        )
        solo_book = self.member_api.post(
            "/api/v1/scheduling/bookings/", {"session": str(solo_session.id)}, format="json"
        )
        self.assertEqual(solo_book.status_code, 201, solo_book.data)
        gen_pkg.refresh_from_db()
        self.assertEqual(gen_pkg.credits_remaining, 9)

        # 5. Full CRUD verification: Retrieve, PATCH (slug sync), PUT, filter sessions/templates, DELETE
        get_semi = self.owner_api.get(f"/api/v1/scheduling/class-subtypes/{semi_id}/")
        self.assertEqual(get_semi.status_code, 200)
        self.assertEqual(get_semi.data["slug"], "semi-private")
        self.assertEqual(get_semi.data["package_count"], 1)
        self.assertEqual(get_semi.data["class_count"], 1)

        patch_semi = self.owner_api.patch(
            f"/api/v1/scheduling/class-subtypes/{semi_id}/",
            {"name": "Semi-Private Duo", "description": "Updated 2-person class"},
            format="json",
        )
        self.assertEqual(patch_semi.status_code, 200, patch_semi.data)
        self.assertEqual(patch_semi.data["slug"], "semi-private-duo")

        put_solo = self.owner_api.put(
            f"/api/v1/scheduling/class-subtypes/{solo_id}/",
            {"name": "Solo 1-on-1", "description": "Private 1-on-1", "is_active": True},
            format="json",
        )
        self.assertEqual(put_solo.status_code, 200, put_solo.data)
        self.assertEqual(put_solo.data["slug"], "solo-1-on-1")

        # Filter class-templates & sessions by class_subtype
        tmpl_filt = self.owner_api.get(f"/api/v1/scheduling/class-templates/?class_subtype={semi_id}")
        self.assertEqual(tmpl_filt.status_code, 200)
        tmpl_items = tmpl_filt.data.get("results", tmpl_filt.data) if isinstance(tmpl_filt.data, dict) else tmpl_filt.data
        self.assertEqual(len(tmpl_items), 1)

        sess_filt = self.owner_api.get(f"/api/v1/scheduling/sessions/?class_subtype={solo_id}")
        self.assertEqual(sess_filt.status_code, 200)
        sess_items = sess_filt.data.get("results", sess_filt.data) if isinstance(sess_filt.data, dict) else sess_filt.data
        self.assertEqual(len(sess_items), 1)
        self.assertEqual(sess_items[0]["class_subtype_name"], "Solo 1-on-1")

        # DELETE subtype safely (sets FK to null, returns 204)
        del_resp = self.owner_api.delete(f"/api/v1/scheduling/class-subtypes/{solo_id}/")
        self.assertEqual(del_resp.status_code, 204)
        self.assertEqual(self.owner_api.get(f"/api/v1/scheduling/class-subtypes/{solo_id}/").status_code, 404)

    def test_multi_subtype_package_with_per_subtype_credits_deduct_refund_and_blocking(self):
        solo = self.owner_api.post("/api/v1/scheduling/class-subtypes/", {"name": "Solo"}, format="json").data["id"]
        semi = self.owner_api.post("/api/v1/scheduling/class-subtypes/", {"name": "Semi-Private"}, format="json").data["id"]
        group = self.owner_api.post("/api/v1/scheduling/class-subtypes/", {"name": "Group"}, format="json").data["id"]

        # Duplicate subtype rejected
        dup_resp = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.location.id),
                "service_type": "classes",
                "name": "Duplicate Subtype Pack",
                "subtype_credits": [
                    {"class_subtype": solo, "credit_count": 5},
                    {"class_subtype": solo, "credit_count": 3},
                ],
                "price": "200.00",
                "validity_days": 30,
            },
            format="json",
        )
        self.assertEqual(dup_resp.status_code, 400)

        # Create ONE combo package: Solo = 10 credits, Semi-Private = 7 credits
        combo_resp = self.owner_api.post(
            "/api/v1/scheduling/package-types/",
            {
                "location": str(self.location.id),
                "service_type": "classes",
                "name": "Solo + Semi-Private Combo",
                "subtype_credits": [
                    {"class_subtype": solo, "credit_count": 10},
                    {"class_subtype": semi, "credit_count": 7},
                ],
                "price": "250.00",
                "validity_days": 30,
                "billing_cycle": "monthly",
            },
            format="json",
        )
        self.assertEqual(combo_resp.status_code, 201, combo_resp.data)
        self.assertEqual(combo_resp.data["credit_count"], 17)
        self.assertEqual(len(combo_resp.data["subtype_credits"]), 2)
        combo_type_id = combo_resp.data["id"]

        # Filtering by either Solo or Semi-Private finds this combo package
        for st_id in (solo, semi):
            flt = self.owner_api.get(f"/api/v1/scheduling/package-types/?class_subtype={st_id}")
            items = flt.data.get("results", flt.data) if isinstance(flt.data, dict) else flt.data
            self.assertEqual([i["id"] for i in items], [combo_type_id])

        # Assign combo package to client -> subtype_balances auto-seeded (10 Solo, 7 Semi-Private)
        pkg = Package.all_objects.create(
            tenant=self.tenant,
            client=self.member,
            package_type_id=combo_type_id,
            credits_remaining=17,
            expires_at=timezone.now() + timedelta(days=30),
            status="active",
        )
        pkg_detail = self.owner_api.get(f"/api/v1/scheduling/packages/{pkg.id}/")
        self.assertEqual(pkg_detail.status_code, 200)
        bal_map = {b["class_subtype_name"]: b["credits_remaining"] for b in pkg_detail.data["subtype_balances"]}
        self.assertEqual(bal_map, {"Solo": 10, "Semi-Private": 7})

        # Create 3 class sessions: Solo, Semi-Private, and Group
        t_solo = self.owner_api.post(
            "/api/v1/scheduling/class-templates/",
            {"location": str(self.location.id), "class_subtype": solo, "name": "Solo Class", "duration_min": 50, "default_capacity": 1},
            format="json",
        ).data["id"]
        t_semi = self.owner_api.post(
            "/api/v1/scheduling/class-templates/",
            {"location": str(self.location.id), "class_subtype": semi, "name": "Semi Class", "duration_min": 50, "default_capacity": 4},
            format="json",
        ).data["id"]
        t_group = self.owner_api.post(
            "/api/v1/scheduling/class-templates/",
            {"location": str(self.location.id), "class_subtype": group, "name": "Group Class", "duration_min": 50, "default_capacity": 12},
            format="json",
        ).data["id"]

        start = timezone.now() + timedelta(days=3)
        s_solo = ClassSession.all_objects.create(tenant=self.tenant, template_id=t_solo, room=self.room, staff=self.trainer, start_at=start, end_at=start + timedelta(minutes=50), capacity=1)
        s_semi = ClassSession.all_objects.create(tenant=self.tenant, template_id=t_semi, room=self.room, staff=self.trainer, start_at=start + timedelta(hours=2), end_at=start + timedelta(hours=2, minutes=50), capacity=4)
        s_group = ClassSession.all_objects.create(tenant=self.tenant, template_id=t_group, room=self.room, staff=self.trainer, start_at=start + timedelta(hours=4), end_at=start + timedelta(hours=4, minutes=50), capacity=12)

        # Book Solo -> Solo 10->9, Semi-Private stays 7
        b_solo = self.member_api.post("/api/v1/scheduling/bookings/", {"session": str(s_solo.id)}, format="json")
        self.assertEqual(b_solo.status_code, 201, b_solo.data)
        bal_map = {b["class_subtype_name"]: b["credits_remaining"] for b in self.owner_api.get(f"/api/v1/scheduling/packages/{pkg.id}/").data["subtype_balances"]}
        self.assertEqual(bal_map, {"Solo": 9, "Semi-Private": 7})

        # Book Semi-Private -> Semi-Private 7->6, Solo stays 9
        b_semi = self.member_api.post("/api/v1/scheduling/bookings/", {"session": str(s_semi.id)}, format="json")
        self.assertEqual(b_semi.status_code, 201, b_semi.data)
        bal_map = {b["class_subtype_name"]: b["credits_remaining"] for b in self.owner_api.get(f"/api/v1/scheduling/packages/{pkg.id}/").data["subtype_balances"]}
        self.assertEqual(bal_map, {"Solo": 9, "Semi-Private": 6})

        # Book Group (not included in combo) -> blocked 400
        b_group = self.member_api.post("/api/v1/scheduling/bookings/", {"session": str(s_group.id)}, format="json")
        self.assertEqual(b_group.status_code, 400, b_group.data)

        # Early cancel Solo -> Solo refunds 9->10, Semi-Private stays 6
        self.assertEqual(self.member_api.delete(f"/api/v1/scheduling/bookings/{b_solo.data['id']}/").status_code, 200)
        bal_map = {b["class_subtype_name"]: b["credits_remaining"] for b in self.owner_api.get(f"/api/v1/scheduling/packages/{pkg.id}/").data["subtype_balances"]}
        self.assertEqual(bal_map, {"Solo": 10, "Semi-Private": 6})

        # Renewal refill resets both back to 10 & 7
        fields = pkg.refill_entitlements()
        pkg.save(update_fields=fields)
        bal_map = {b["class_subtype_name"]: b["credits_remaining"] for b in self.owner_api.get(f"/api/v1/scheduling/packages/{pkg.id}/").data["subtype_balances"]}
        self.assertEqual(bal_map, {"Solo": 10, "Semi-Private": 7})
