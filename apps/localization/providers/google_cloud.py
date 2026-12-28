"""
Google Cloud Translation Advanced (v3) provider implementation.

Features:
- Uses Google Cloud Translation v3 REST API authenticated via google-auth
  (service account JSON file, JSON env string, or Application Default Credentials).
- Never logs or exposes credentials or raw sensitive text.
- Enforces configurable HTTP timeouts, Redis-backed sliding-window rate limiting,
  transient retry with exponential backoff, and per-tenant/global cost & character budgets.
- Records character volume and estimated USD cost in TranslationUsageLog.
"""
import json
import logging
import time
from decimal import Decimal, ROUND_HALF_UP

import requests
from django.conf import settings
from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

from apps.localization.providers.base import (
    BaseTranslationProvider,
    BatchTranslationResult,
    TranslationBudgetExceededError,
    TranslationLanguageUnsupportedError,
    TranslationProviderError,
    TranslationRateLimitError,
    TranslationResult,
)

logger = logging.getLogger(__name__)

CLOUD_TRANSLATE_SCOPE = 'https://www.googleapis.com/auth/cloud-translation'
GOOGLE_V3_BASE_URL = 'https://translation.googleapis.com/v3'
SUPPORTED_LANGUAGES_CACHE_KEY = 'localization:google_v3:supported_languages:v1'
SUPPORTED_LANGUAGES_CACHE_TTL = 86400  # 24 hours


class GoogleCloudTranslationV3Provider(BaseTranslationProvider):
    """
    Production implementation for Google Cloud Translation API v3 (Advanced).
    """

    provider_name = 'google_cloud_v3'

    def __init__(
        self,
        *,
        project_id: str | None = None,
        location: str | None = None,
        credentials_file: str | None = None,
        credentials_json: str | None = None,
        timeout_seconds: int | None = None,
        rate_limit_per_minute: int | None = None,
        cost_per_million_chars_usd: Decimal | None = None,
    ):
        self.project_id = (
            project_id
            if project_id is not None
            else getattr(settings, 'GOOGLE_CLOUD_PROJECT_ID', '')
        ).strip()
        self.location = (
            location
            if location is not None
            else getattr(settings, 'GOOGLE_CLOUD_TRANSLATE_LOCATION', 'global')
        ).strip() or 'global'
        self.credentials_file = (
            credentials_file
            if credentials_file is not None
            else getattr(settings, 'GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_FILE', '')
        ).strip()
        self.credentials_json = (
            credentials_json
            if credentials_json is not None
            else getattr(settings, 'GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_JSON', '')
        ).strip()
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else int(getattr(settings, 'LOCALIZATION_PROVIDER_TIMEOUT_SECONDS', 15))
        )
        self.rate_limit_per_minute = (
            rate_limit_per_minute
            if rate_limit_per_minute is not None
            else int(getattr(settings, 'LOCALIZATION_RATE_LIMIT_PER_MINUTE', 300))
        )
        raw_cost = (
            cost_per_million_chars_usd
            if cost_per_million_chars_usd is not None
            else getattr(settings, 'LOCALIZATION_COST_PER_MILLION_CHARS_USD', '20.00')
        )
        self.cost_per_million_chars_usd = Decimal(str(raw_cost))
        self._credentials = None

    @property
    def parent_path(self) -> str:
        if not self.project_id:
            raise TranslationProviderError(
                'GOOGLE_CLOUD_PROJECT_ID is not configured.',
                code='MISSING_CONFIGURATION',
                retryable=False,
            )
        return f'projects/{self.project_id}/locations/{self.location}'

    def _get_access_token(self) -> str:
        """Obtain a valid OAuth2 Bearer token via google-auth without ever logging secrets."""
        try:
            import google.auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
            from google.oauth2 import service_account
        except ImportError as exc:
            raise TranslationProviderError(
                'google-auth package is required for Google Cloud Translation v3.',
                code='MISSING_DEPENDENCY',
                retryable=False,
            ) from exc

        if self._credentials is None:
            if self.credentials_json:
                try:
                    info = json.loads(self.credentials_json)
                except json.JSONDecodeError as exc:
                    raise TranslationProviderError(
                        'Invalid GOOGLE_CLOUD_TRANSLATE_CREDENTIALS_JSON format.',
                        code='INVALID_CREDENTIALS',
                        retryable=False,
                    ) from exc
                self._credentials = service_account.Credentials.from_service_account_info(
                    info,
                    scopes=[CLOUD_TRANSLATE_SCOPE],
                )
            elif self.credentials_file:
                self._credentials = service_account.Credentials.from_service_account_file(
                    self.credentials_file,
                    scopes=[CLOUD_TRANSLATE_SCOPE],
                )
            else:
                self._credentials, detected_project = google.auth.default(
                    scopes=[CLOUD_TRANSLATE_SCOPE]
                )
                if not self.project_id and detected_project:
                    self.project_id = detected_project

        if not self._credentials.valid or self._credentials.expired:
            self._credentials.refresh(GoogleAuthRequest())

        return self._credentials.token

    def _estimate_cost(self, char_count: int) -> Decimal:
        if char_count <= 0:
            return Decimal('0.000000')
        cost = (Decimal(char_count) / Decimal('1000000')) * self.cost_per_million_chars_usd
        return cost.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)

    def _check_rate_limit(self) -> None:
        """Fixed-window per-minute rate limiter backed by Redis/Django cache."""
        if self.rate_limit_per_minute <= 0:
            return
        minute_bucket = int(time.time() // 60)
        key = f'localization:ratelimit:{self.provider_name}:{minute_bucket}'
        try:
            current = cache.get(key, 0)
            if int(current) >= self.rate_limit_per_minute:
                raise TranslationRateLimitError(
                    f'Rate limit of {self.rate_limit_per_minute} requests/minute reached.'
                )
            cache.set(key, int(current) + 1, timeout=70)
        except TranslationRateLimitError:
            raise
        except Exception:
            # Never fail translation purely because cache is unavailable
            pass

    def _check_budget(self, char_count: int, tenant=None) -> None:
        """Enforce tenant-specific and global character/USD cost budgets."""
        from apps.localization.models import TranslationBudget, TranslationUsageLog

        budgets = []
        if tenant is not None:
            tenant_budget = TranslationBudget.objects.filter(tenant=tenant, is_active=True).first()
            if tenant_budget:
                budgets.append((tenant_budget, tenant))
        global_budget = TranslationBudget.objects.filter(tenant__isnull=True, is_active=True).first()
        if global_budget:
            budgets.append((global_budget, None))

        if not budgets:
            return

        now = timezone.now()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month_start = day_start.replace(day=1)
        projected_cost = self._estimate_cost(char_count)

        for budget, scope_tenant in budgets:
            base_qs = TranslationUsageLog.objects.filter(succeeded=True)
            if scope_tenant is not None:
                base_qs = base_qs.filter(tenant=scope_tenant)

            if budget.daily_character_limit > 0:
                daily_used = base_qs.filter(created_at__gte=day_start).aggregate(
                    total=Sum('character_count')
                )['total'] or 0
                if daily_used + char_count > budget.daily_character_limit:
                    raise TranslationBudgetExceededError('Daily translation character limit exceeded.')

            if budget.monthly_character_limit > 0 or budget.monthly_cost_cap_usd > 0:
                monthly_agg = base_qs.filter(created_at__gte=month_start).aggregate(
                    chars=Sum('character_count'),
                    cost=Sum('estimated_cost_usd'),
                )
                monthly_chars = monthly_agg['chars'] or 0
                monthly_cost = monthly_agg['cost'] or Decimal('0.000000')

                if budget.monthly_character_limit > 0 and monthly_chars + char_count > budget.monthly_character_limit:
                    raise TranslationBudgetExceededError('Monthly translation character limit exceeded.')
                if budget.monthly_cost_cap_usd > 0 and (monthly_cost + projected_cost) > budget.monthly_cost_cap_usd:
                    raise TranslationBudgetExceededError('Monthly translation USD cost cap exceeded.')

    def _record_usage(
        self,
        *,
        tenant,
        source_language: str,
        target_language: str,
        character_count: int,
        succeeded: bool,
        error_code: str = '',
    ) -> None:
        from apps.localization.models import TranslationUsageLog

        try:
            TranslationUsageLog.objects.create(
                tenant=tenant,
                provider=self.provider_name,
                source_language=(source_language or '')[:16],
                target_language=(target_language or '')[:16],
                character_count=max(0, int(character_count)),
                request_count=1,
                estimated_cost_usd=self._estimate_cost(character_count) if succeeded else Decimal('0.000000'),
                succeeded=succeeded,
                error_code=error_code[:64],
            )
        except Exception as exc:
            logger.warning('Failed to persist TranslationUsageLog: %s', exc)

    def _request(self, method: str, url: str, *, json_body: dict | None = None, params: dict | None = None) -> dict:
        """Perform an authenticated HTTP request to Google Cloud Translation v3 with retries."""
        self._check_rate_limit()
        token = self._get_access_token()
        headers = {
            'Authorization': f'Bearer {token}',
            'Content-Type': 'application/json; charset=utf-8',
        }

        last_exc = None
        for attempt in range(3):
            try:
                response = requests.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=self.timeout_seconds,
                )
            except requests.Timeout as exc:
                last_exc = TranslationProviderError(
                    'Google Cloud Translation request timed out.',
                    code='TIMEOUT',
                    retryable=True,
                )
                if attempt < 2:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise last_exc from exc
            except requests.RequestException as exc:
                last_exc = TranslationProviderError(
                    f'Network error calling Google Cloud Translation: {type(exc).__name__}',
                    code='NETWORK_ERROR',
                    retryable=True,
                )
                if attempt < 2:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise last_exc from exc

            if response.status_code == 200:
                return response.json()

            if response.status_code == 429:
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise TranslationRateLimitError('Google Cloud Translation returned 429 Too Many Requests.')

            if response.status_code >= 500:
                if attempt < 2:
                    time.sleep(0.5 * (2 ** attempt))
                    continue
                raise TranslationProviderError(
                    f'Google Cloud Translation server error (HTTP {response.status_code}).',
                    code=f'HTTP_{response.status_code}',
                    retryable=True,
                )

            # 4xx client error (non-retryable)
            err_msg = f'Google Cloud Translation error (HTTP {response.status_code}).'
            try:
                err_data = response.json().get('error', {})
                if err_data.get('message'):
                    err_msg = str(err_data['message'])[:300]
            except Exception:
                pass
            if 'unsupported' in err_msg.lower() or 'invalid language' in err_msg.lower():
                raise TranslationLanguageUnsupportedError(err_msg)
            raise TranslationProviderError(
                err_msg,
                code=f'HTTP_{response.status_code}',
                retryable=False,
            )

        raise last_exc or TranslationProviderError('Unknown translation provider error.')

    def translate_text(
        self,
        text: str,
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> TranslationResult:
        batch = self.translate_batch(
            [text],
            target_language=target_language,
            source_language=source_language,
            mime_type=mime_type,
            tenant=tenant,
        )
        return batch.translations[0]

    def translate_batch(
        self,
        texts: list[str],
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> BatchTranslationResult:
        if not texts:
            return BatchTranslationResult(
                translations=[],
                total_characters=0,
                total_estimated_cost_usd=Decimal('0.000000'),
                provider=self.provider_name,
            )

        total_chars = sum(len(t or '') for t in texts)
        self._check_budget(total_chars, tenant=tenant)

        payload: dict = {
            'contents': [t or '' for t in texts],
            'targetLanguageCode': target_language,
            'mimeType': mime_type,
        }
        if source_language:
            payload['sourceLanguageCode'] = source_language

        url = f'{GOOGLE_V3_BASE_URL}/{self.parent_path}:translateText'
        try:
            data = self._request('POST', url, json_body=payload)
        except TranslationProviderError as exc:
            self._record_usage(
                tenant=tenant,
                source_language=source_language or '',
                target_language=target_language,
                character_count=total_chars,
                succeeded=False,
                error_code=exc.code,
            )
            raise

        raw_translations = data.get('translations', [])
        if len(raw_translations) != len(texts):
            raise TranslationProviderError(
                f'Provider returned {len(raw_translations)} translations for {len(texts)} inputs.',
                code='COUNT_MISMATCH',
                retryable=True,
            )

        results: list[TranslationResult] = []
        for orig, item in zip(texts, raw_translations):
            char_len = len(orig or '')
            results.append(
                TranslationResult(
                    translated_text=item.get('translatedText', ''),
                    detected_source_language=item.get('detectedLanguageCode', source_language or ''),
                    character_count=char_len,
                    estimated_cost_usd=self._estimate_cost(char_len),
                    provider=self.provider_name,
                )
            )

        total_cost = self._estimate_cost(total_chars)
        self._record_usage(
            tenant=tenant,
            source_language=source_language or (results[0].detected_source_language if results else ''),
            target_language=target_language,
            character_count=total_chars,
            succeeded=True,
        )
        return BatchTranslationResult(
            translations=results,
            total_characters=total_chars,
            total_estimated_cost_usd=total_cost,
            provider=self.provider_name,
        )

    def detect_language(self, text: str, *, tenant=None) -> str:
        if not (text or '').strip():
            return ''
        url = f'{GOOGLE_V3_BASE_URL}/{self.parent_path}:detectLanguage'
        data = self._request('POST', url, json_body={'content': text[:1000], 'mimeType': 'text/plain'})
        languages = data.get('languages', [])
        if not languages:
            return ''
        return str(languages[0].get('languageCode', '')).lower()

    def get_supported_languages(self, display_language: str | None = None) -> list[dict]:
        cache_key = f'{SUPPORTED_LANGUAGES_CACHE_KEY}:{display_language or "raw"}'
        try:
            cached = cache.get(cache_key)
            if cached is not None:
                return cached
        except Exception:
            pass

        url = f'{GOOGLE_V3_BASE_URL}/{self.parent_path}/supportedLanguages'
        params = {}
        if display_language:
            params['displayLanguageCode'] = display_language
        data = self._request('GET', url, params=params)
        languages = [
            {
                'code': item.get('languageCode', ''),
                'name': item.get('displayName', item.get('languageCode', '')),
                'support_source': bool(item.get('supportSource', True)),
                'support_target': bool(item.get('supportTarget', True)),
            }
            for item in data.get('languages', [])
            if item.get('languageCode')
        ]
        try:
            cache.set(cache_key, languages, SUPPORTED_LANGUAGES_CACHE_TTL)
        except Exception:
            pass
        return languages
