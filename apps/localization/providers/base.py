"""
Provider-independent translation abstraction.

Any translation provider (Google Cloud Translation v3, DeepL, AWS Translate, etc.)
implements BaseTranslationProvider so application services never couple to a vendor SDK.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal


class TranslationProviderError(Exception):
    """Base exception for translation provider failures."""

    def __init__(self, message: str, *, code: str = 'PROVIDER_ERROR', retryable: bool = True):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class TranslationRateLimitError(TranslationProviderError):
    """Raised when local or remote provider rate limits are exceeded."""

    def __init__(self, message: str = 'Translation provider rate limit exceeded.'):
        super().__init__(message, code='RATE_LIMITED', retryable=True)


class TranslationBudgetExceededError(TranslationProviderError):
    """Raised when daily or monthly character/cost budgets are exhausted."""

    def __init__(self, message: str = 'Translation character or cost budget exceeded.'):
        super().__init__(message, code='BUDGET_EXCEEDED', retryable=False)


class TranslationLanguageUnsupportedError(TranslationProviderError):
    """Raised when a source/target language pair is not supported by the provider."""

    def __init__(self, message: str):
        super().__init__(message, code='UNSUPPORTED_LANGUAGE', retryable=False)


@dataclass(frozen=True)
class TranslationResult:
    translated_text: str
    detected_source_language: str = ''
    character_count: int = 0
    estimated_cost_usd: Decimal = Decimal('0.000000')
    provider: str = ''


@dataclass(frozen=True)
class BatchTranslationResult:
    translations: list[TranslationResult] = field(default_factory=list)
    total_characters: int = 0
    total_estimated_cost_usd: Decimal = Decimal('0.000000')
    provider: str = ''


class BaseTranslationProvider(ABC):
    """Abstract base class for all translation providers."""

    provider_name: str = 'base'

    @abstractmethod
    def translate_text(
        self,
        text: str,
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> TranslationResult:
        """Translate a single text string."""

    @abstractmethod
    def translate_batch(
        self,
        texts: list[str],
        target_language: str,
        source_language: str | None = None,
        *,
        mime_type: str = 'text/plain',
        tenant=None,
    ) -> BatchTranslationResult:
        """Translate a batch of strings in a single provider request where supported."""

    @abstractmethod
    def detect_language(self, text: str, *, tenant=None) -> str:
        """Detect the ISO language code of the given text."""

    @abstractmethod
    def get_supported_languages(self, display_language: str | None = None) -> list[dict]:
        """Return provider-supported languages as [{'code': ..., 'name': ..., 'support_source': ..., 'support_target': ...}]."""

    def validate_language_pair(self, source_language: str | None, target_language: str) -> bool:
        """Validate that the provider supports translating between source and target languages."""
        supported = self.get_supported_languages()
        if not supported:
            return True
        by_code = {str(item.get('code', '')).lower(): item for item in supported}
        tgt = (target_language or '').strip().lower()
        if tgt not in by_code and tgt.split('-')[0] not in by_code:
            return False
        if source_language:
            src = source_language.strip().lower()
            if src not in by_code and src.split('-')[0] not in by_code:
                return False
        return True
