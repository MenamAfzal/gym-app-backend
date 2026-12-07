import json
import uuid
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import parsers, permissions, serializers, status, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from apps.core.tenants.models import ClientOnboardingSubmission


_CONTACT_METHOD_ALIASES = {
    'whatsapp': 'whatsapp',
    'email': 'email',
    'phone': 'phone_call',
    'phone call': 'phone_call',
    'phone_call': 'phone_call',
    'other': 'other',
}

_YES_NOT_YET_ALIASES = {
    'yes': 'yes',
    'true': 'yes',
    'not yet': 'not_yet',
    'not_yet': 'not_yet',
    'no': 'not_yet',
    'false': 'not_yet',
}

_YES_NO_NOT_SURE_ALIASES = {
    'yes': 'yes',
    'true': 'yes',
    'no': 'no',
    'false': 'no',
    'not sure': 'not_sure',
    'not_sure': 'not_sure',
}

_SOCIAL_ACCOUNTS_ALIASES = {
    'yes': 'yes',
    'no': 'no',
    'only one': 'only_one',
    'only one of them': 'only_one',
    'only_one': 'only_one',
}

_ACCOUNT_MGMT_ALIASES = {
    'self_managed': 'self_managed',
    'i will purchase and manage the accounts myself': 'self_managed',
    'myself': 'self_managed',
    'fitverx_managed': 'fitverx_managed',
    'i want fitverx to purchase and configure the accounts for me': 'fitverx_managed',
    'fitverx': 'fitverx_managed',
}

_BOOL_FIELDS = (
    'has_existing_logo',
    'has_preferred_brand_colors',
    'has_website',
    'wants_fitverx_to_build_website',
    'has_apple_developer_account',
    'has_google_play_console_account',
    'wants_store_account_setup_help',
    'wants_marketing_services',
    'wants_team_to_manage_marketing',
    'has_existing_ad_account',
    'has_twilio_account',
    'has_sendgrid_account',
    'confirmation_accepted',
)


class OnboardingPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


class ClientOnboardingSubmissionSerializer(serializers.ModelSerializer):
    logo_file_url = serializers.SerializerMethodField()

    class Meta:
        model = ClientOnboardingSubmission
        fields = [
            'id',
            'reference_id',
            'status',
            'admin_notes',
            # Section 1: Client and business information (Q1-Q10)
            'full_name',
            'business_owner_name',
            'contact_number',
            'email',
            'country',
            'business_name',
            'business_type',
            'expected_clients_count',
            'preferred_contact_method',
            'preferred_contact_details',
            # Section 2: Brand and app information (Q11-Q18)
            'brand_name',
            'client_app_name',
            'staff_app_name',
            'has_existing_logo',
            'logo_file',
            'logo_file_url',
            'logo_url',
            'has_preferred_brand_colors',
            'primary_color',
            'secondary_color',
            'other_branding_preferences',
            # Section 3: Dedicated email account for FitVerx (Q19-Q21)
            'has_dedicated_email',
            'dedicated_email_address',
            'dedicated_email_ready_for_access',
            # Section 4: Website information (Q22-Q28)
            'has_website',
            'website_url',
            'has_website_source_code_access',
            'wants_fitverx_to_build_website',
            'desired_website_type',
            'example_websites_or_references',
            'desired_website_features',
            # Section 5: App Store and Google Play publishing (Q29-Q31)
            'has_apple_developer_account',
            'has_google_play_console_account',
            'wants_store_account_setup_help',
            # Section 6: Expected launch date (Q32-Q34)
            'expected_launch_date',
            'tied_event_or_campaign',
            'other_deadlines',
            # Section 7: Marketing requirements (Q35-Q43)
            'wants_marketing_services',
            'wants_team_to_manage_marketing',
            'marketing_channels',
            'marketing_other_channel',
            'has_fb_ig_business_accounts',
            'has_meta_business_manager',
            'has_existing_ad_account',
            'existing_ad_account_details',
            'has_twilio_account',
            'has_sendgrid_account',
            'third_party_accounts_management',
            # Section 8: Additional requirements and notes (Q44-Q46)
            'specific_features_or_integrations',
            'existing_systems_or_software',
            'additional_notes',
            # Section 9: Confirmation
            'confirmation_accepted',
            'confirmed_by_name',
            'confirmed_business_name',
            'confirmed_date',
            # Timestamps
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'reference_id', 'logo_file_url', 'created_at', 'updated_at']

    def get_logo_file_url(self, obj):
        if not obj.logo_file:
            return None
        request = self.context.get('request')
        try:
            url = obj.logo_file.url
            return request.build_absolute_uri(url) if request else url
        except Exception:
            return None

    def to_internal_value(self, data):
        raw = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))

        # Support gym_name alias for business_name
        if 'gym_name' in raw and not raw.get('business_name'):
            raw['business_name'] = raw['gym_name']

        # Normalize Yes/No strings for boolean fields
        for bf in _BOOL_FIELDS:
            if bf in raw and isinstance(raw[bf], str):
                val = raw[bf].strip().lower()
                if val in ('yes', 'true', '1', 'yes, i am interested in marketing services.'):
                    raw[bf] = True
                elif val in ('no', 'false', '0', 'no, i will manage my own marketing.'):
                    raw[bf] = False
                elif val == '':
                    raw[bf] = None if bf != 'confirmation_accepted' else False

        # Normalize human-readable choice values from PDF
        def _norm_choice(field, mapping):
            if field in raw and isinstance(raw[field], str):
                cleaned = raw[field].strip().lower()
                if cleaned in mapping:
                    raw[field] = mapping[cleaned]

        _norm_choice('preferred_contact_method', _CONTACT_METHOD_ALIASES)
        _norm_choice('has_dedicated_email', _YES_NOT_YET_ALIASES)
        _norm_choice('dedicated_email_ready_for_access', _YES_NOT_YET_ALIASES)
        _norm_choice('has_website_source_code_access', _YES_NO_NOT_SURE_ALIASES)
        _norm_choice('has_meta_business_manager', _YES_NO_NOT_SURE_ALIASES)
        _norm_choice('has_fb_ig_business_accounts', _SOCIAL_ACCOUNTS_ALIASES)
        _norm_choice('third_party_accounts_management', _ACCOUNT_MGMT_ALIASES)

        # Allow JSON-encoded list or comma-separated string for marketing_channels (helpful for multipart/form-data)
        if 'marketing_channels' in raw and isinstance(raw['marketing_channels'], str):
            txt = raw['marketing_channels'].strip()
            if not txt:
                raw['marketing_channels'] = []
            else:
                try:
                    parsed = json.loads(txt)
                    raw['marketing_channels'] = parsed if isinstance(parsed, list) else [str(parsed)]
                except (ValueError, TypeError):
                    raw['marketing_channels'] = [item.strip() for item in txt.split(',') if item.strip()]

        # Clear empty strings on optional date fields
        for df in ('expected_launch_date', 'confirmed_date'):
            if df in raw and raw[df] == '':
                raw[df] = None

        return super().to_internal_value(raw)


class ClientOnboardingSubmissionViewSet(viewsets.ModelViewSet):
    """
    Public (no-auth) CRUD for FitVerx Client Onboarding submissions.
    - POST   /api/v1/platform/onboarding/               -> Submit details; returns reference_id (FVX-XXXXXXXX) + UUID id
    - GET    /api/v1/platform/onboarding/               -> List & search by gym_name / business_name / search / status / country
    - GET    /api/v1/platform/onboarding/{id_or_ref}/   -> Retrieve by reference_id (case-insensitive) OR UUID id
    - PATCH  /api/v1/platform/onboarding/{id_or_ref}/   -> Partial update by reference_id OR UUID id
    - PUT    /api/v1/platform/onboarding/{id_or_ref}/   -> Full update by reference_id OR UUID id
    - DELETE /api/v1/platform/onboarding/{id_or_ref}/   -> Delete by reference_id OR UUID id
    """
    queryset = ClientOnboardingSubmission.objects.all()
    serializer_class = ClientOnboardingSubmissionSerializer
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    parser_classes = [parsers.JSONParser, parsers.MultiPartParser, parsers.FormParser]
    pagination_class = OnboardingPagination
    lookup_field = 'identifier'

    def get_queryset(self):
        qs = ClientOnboardingSubmission.objects.all()
        params = self.request.query_params

        gym_name = params.get('gym_name') or params.get('business_name') or params.get('brand_name')
        if gym_name:
            qs = qs.filter(
                Q(business_name__icontains=gym_name.strip())
                | Q(brand_name__icontains=gym_name.strip())
            )

        search = params.get('search')
        if search:
            q = search.strip()
            qs = qs.filter(
                Q(business_name__icontains=q)
                | Q(brand_name__icontains=q)
                | Q(full_name__icontains=q)
                | Q(email__icontains=q)
                | Q(reference_id__icontains=q)
                | Q(country__icontains=q)
            )

        status_param = params.get('status')
        if status_param:
            qs = qs.filter(status__iexact=status_param.strip())

        country = params.get('country')
        if country:
            qs = qs.filter(country__icontains=country.strip())

        email = params.get('email')
        if email:
            qs = qs.filter(email__iexact=email.strip())

        return qs

    def get_object(self):
        identifier = str(self.kwargs.get(self.lookup_field, '')).strip()
        try:
            parsed_uuid = uuid.UUID(identifier)
            obj = get_object_or_404(ClientOnboardingSubmission, id=parsed_uuid)
        except ValueError:
            obj = get_object_or_404(ClientOnboardingSubmission, reference_id__iexact=identifier)
        self.check_object_permissions(self.request, obj)
        return obj
