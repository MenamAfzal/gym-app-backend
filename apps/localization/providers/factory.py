"""
Translation provider factory & local deterministic mock provider for dev/test.
"""
from decimal import Decimal
from django.conf import settings

from apps.localization.providers.base import (
    BaseTranslationProvider,
    BatchTranslationResult,
    TranslationProviderError,
    TranslationResult,
)
from apps.localization.providers.google_cloud import GoogleCloudTranslationV3Provider


class MockTranslationProvider(BaseTranslationProvider):
    """
    Deterministic offline provider for local development or automated tests.
    Never makes external network calls.
    """

    provider_name = 'mock'

    SUPPORTED_CODES = {
        'en', 'es', 'fr', 'de', 'ar', 'ur', 'pt', 'it', 'nl', 'tr', 'zh-cn', 'ja', 'ko', 'hi', 'ru',
    }

    def translate_text(
        self,
        text: str,
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> TranslationResult:
        translated = f'[{target_language}] {text}' if text else ''
        return TranslationResult(
            translated_text=translated,
            detected_source_language=source_language or 'en',
            character_count=len(text or ''),
            estimated_cost_usd=Decimal('0.000000'),
            provider=self.provider_name,
        )

    def translate_batch(
        self,
        texts: list[str],
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> BatchTranslationResult:
        results = [
            self.translate_text(t, target_language, source_language, mime_type=mime_type, tenant=tenant)
            for t in texts
        ]
        return BatchTranslationResult(
            translations=results,
            total_characters=sum(r.character_count for r in results),
            total_estimated_cost_usd=Decimal('0.000000'),
            provider=self.provider_name,
        )

    def detect_language(self, text: str, *, tenant=None) -> str:
        return 'en'

    def get_supported_languages(self, display_language: str | None = None) -> list[dict]:
        return [
            {'code': code, 'name': code.upper(), 'support_source': True, 'support_target': True}
            for code in sorted(self.SUPPORTED_CODES)
        ]


PROVIDER_REGISTRY: dict[str, type[BaseTranslationProvider]] = {
    'google_cloud_v3': GoogleCloudTranslationV3Provider,
    'mock': MockTranslationProvider,
}


def register_provider(name: str, provider_cls: type[BaseTranslationProvider]) -> None:
    """Extension hook to register additional providers without modifying core services."""
    PROVIDER_REGISTRY[name] = provider_cls


def get_translation_provider(provider_name: str | None = None) -> BaseTranslationProvider:
    name = (provider_name or getattr(settings, 'LOCALIZATION_PROVIDER', 'google_cloud_v3')).strip()
    provider_cls = PROVIDER_REGISTRY.get(name)
    if not provider_cls:
        raise TranslationProviderError(
            f"Unknown translation provider '{name}'.",
            code='UNKNOWN_PROVIDER',
            retryable=False,
        )
    return provider_cls()
