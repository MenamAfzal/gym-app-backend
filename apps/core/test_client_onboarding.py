from django.test import TestCase
from rest_framework.test import APIClient


class ClientOnboardingCRUDTestCase(TestCase):
    def setUp(self):
        # Strictly unauthenticated client (no JWT, no X-Tenant-ID)
        self.client = APIClient()

    def test_full_no_auth_crud_and_search_by_gym_name(self):
        payload = {
            # Section 1
            "full_name": "Mike Johnson",
            "business_owner_name": "Mike Johnson",
            "contact_number": "+44 7700 900111",
            "email": "mike@corecain.co.uk",
            "country": "United Kingdom",
            "business_name": "Core & Cain Pilates",
            "business_type": "Reformer Pilates Studio",
            "expected_clients_count": "200-350",
            "preferred_contact_method": "WhatsApp",
            "preferred_contact_details": "+44 7700 900111",
            # Section 2
            "brand_name": "Core & Cain",
            "client_app_name": "Core & Cain Studio",
            "staff_app_name": "Core & Cain Staff",
            "has_existing_logo": "Yes",
            "logo_url": "https://drive.google.com/file/d/example-logo",
            "has_preferred_brand_colors": "Yes",
            "primary_color": "#4F74FF",
            "secondary_color": "#0F172A",
            "other_branding_preferences": "Minimal clean dark/light look",
            # Section 3
            "has_dedicated_email": "Yes",
            "dedicated_email_address": "fitverx@corecain.co.uk",
            "dedicated_email_ready_for_access": "Not yet",
            # Section 4
            "has_website": "Yes",
            "website_url": "https://corecain.co.uk",
            "has_website_source_code_access": "Not sure",
            "wants_fitverx_to_build_website": "No",
            # Section 5
            "has_apple_developer_account": "No",
            "has_google_play_console_account": "No",
            "wants_store_account_setup_help": "Yes",
            # Section 6
            "expected_launch_date": "2027-01-15",
            "tied_event_or_campaign": "New Year studio opening",
            "other_deadlines": "Pre-sale starts Jan 2",
            # Section 7
            "wants_marketing_services": "Yes",
            "wants_team_to_manage_marketing": "Yes",
            "marketing_channels": ["Facebook", "Instagram", "Google Ads"],
            "has_fb_ig_business_accounts": "Only one of them",
            "has_meta_business_manager": "Not sure",
            "has_existing_ad_account": "No",
            "has_twilio_account": "No",
            "has_sendgrid_account": "No",
            "third_party_accounts_management": "I want FitVerx to purchase and configure the accounts for me",
            # Section 8
            "specific_features_or_integrations": "Referral discount + 2 rooms",
            "existing_systems_or_software": "GoHighLevel",
            "additional_notes": "Please prioritize mobile app submission.",
            # Section 9
            "confirmation_accepted": True,
            "confirmed_by_name": "Mike Johnson",
            "confirmed_business_name": "Core & Cain Pilates",
            "confirmed_date": "2026-12-07",
        }

        # 1. CREATE (no auth)
        create_resp = self.client.post("/api/v1/onboarding/", payload, format="json")
        self.assertEqual(create_resp.status_code, 201, create_resp.data)
        ref_id = create_resp.data["reference_id"]
        uuid_id = create_resp.data["id"]
        self.assertTrue(ref_id.startswith("FVX-"))
        self.assertEqual(create_resp.data["preferred_contact_method"], "whatsapp")
        self.assertEqual(create_resp.data["has_dedicated_email"], "yes")
        self.assertEqual(create_resp.data["dedicated_email_ready_for_access"], "not_yet")
        self.assertEqual(create_resp.data["has_fb_ig_business_accounts"], "only_one")
        self.assertEqual(create_resp.data["third_party_accounts_management"], "fitverx_managed")
        self.assertEqual(create_resp.data["status"], "submitted")

        # Create a second gym submission to verify search filtering
        r2 = self.client.post(
            "/api/v1/platform/onboarding/",
            {
                "full_name": "Sara Lee",
                "email": "sara@ironhouse.test",
                "gym_name": "Iron House Gym",
                "country": "United States",
            },
            format="json",
        )
        self.assertEqual(r2.status_code, 201, r2.data)

        # 2. RETRIEVE by reference_id (case-insensitive) and by UUID
        get_by_ref = self.client.get(f"/api/v1/onboarding/{ref_id.lower()}/")
        self.assertEqual(get_by_ref.status_code, 200)
        self.assertEqual(get_by_ref.data["business_name"], "Core & Cain Pilates")

        get_by_uuid = self.client.get(f"/api/v1/platform/onboarding/{uuid_id}/")
        self.assertEqual(get_by_uuid.status_code, 200)
        self.assertEqual(get_by_uuid.data["reference_id"], ref_id)

        # 3. UPDATE by reference_id (gym owner updates their submitted details)
        patch_resp = self.client.patch(
            f"/api/v1/onboarding/{ref_id}/",
            {
                "dedicated_email_ready_for_access": "Yes",
                "primary_color": "#1E40AF",
                "status": "in_review",
            },
            format="json",
        )
        self.assertEqual(patch_resp.status_code, 200, patch_resp.data)
        self.assertEqual(patch_resp.data["dedicated_email_ready_for_access"], "yes")
        self.assertEqual(patch_resp.data["primary_color"], "#1E40AF")
        self.assertEqual(patch_resp.data["status"], "in_review")

        # 4. LIST & SEARCH by gym_name on Platform Admin endpoint (no auth)
        list_resp = self.client.get("/api/v1/platform/onboarding/?gym_name=Core")
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.data["count"], 1)
        self.assertEqual(list_resp.data["results"][0]["reference_id"], ref_id)

        list_iron = self.client.get("/api/v1/platform/onboarding/?gym_name=Iron")
        self.assertEqual(list_iron.data["count"], 1)
        self.assertEqual(list_iron.data["results"][0]["business_name"], "Iron House Gym")

        # 5. DELETE by reference_id
        del_resp = self.client.delete(f"/api/v1/platform/onboarding/{ref_id}/")
        self.assertEqual(del_resp.status_code, 204)
        self.assertEqual(self.client.get(f"/api/v1/onboarding/{ref_id}/").status_code, 404)
