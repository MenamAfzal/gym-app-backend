"""
LocalizationMiddleware:
Resolves the active language for every HTTP request in priority order:
  1. Explicit Accept-Language header
  2. Authenticated user's saved language preference (UserProfile.preferred_language)
  3. Gym's default language (Tenant.default_language)
  4. System default language (Language.get_default_code())

Activates Django gettext (`translation.activate`), stores the language in contextvars
and `request.language_code`, and sets the `Content-Language` response header.
"""
import jwt
from django.conf import settings
from django.utils import translation
from django.utils.deprecation import MiddlewareMixin

from apps.localization.context import (
    reset_current_language,
    set_current_language,
)
from apps.localization.services import LanguageResolutionService


class LocalizationMiddleware(MiddlewareMixin):
    @staticmethod
    def _peek_jwt_user(request):
        """
        DRF's JWTAuthentication runs inside the view rather than Django middleware.
        Peeking at the unverified `user_id` claim purely to read `preferred_language`
        matches TenantMiddleware's pattern; DRF still verifies the token signature
        and permissions in the view.
        """
        if getattr(request, 'user', None) and request.user.is_authenticated:
            return request.user

        auth_header = request.headers.get('Authorization') if hasattr(request, 'headers') else None
        if not auth_header or not auth_header.startswith('Bearer '):
            return None

        token = auth_header.split(' ', 1)[1].strip()
        try:
            payload = jwt.decode(token, options={'verify_signature': False})
            user_id = payload.get('user_id')
            if not user_id:
                return None
            from apps.users.models import User

            return User.objects.select_related('profile', 'tenant').filter(id=user_id).first()
        except Exception:
            return None

    def process_request(self, request):
        if not getattr(settings, 'LOCALIZATION_ENABLED', True):
            return None

        user = self._peek_jwt_user(request)
        tenant = getattr(request, 'tenant', None)
        lang_code = LanguageResolutionService.resolve_request_language(
            request,
            user=user,
            tenant=tenant,
        )

        request.language_code = lang_code
        request._localization_token = set_current_language(lang_code)
        translation.activate(lang_code)
        return None

    def process_response(self, request, response):
        lang_code = getattr(request, 'language_code', None)
        if lang_code and 'Content-Language' not in response:
            response['Content-Language'] = lang_code

        token = getattr(request, '_localization_token', None)
        if token is not None:
            reset_current_language(token)
        translation.deactivate()
        return response
