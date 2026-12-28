"""
Request- and task-scoped localization context using contextvars.
"""
from contextlib import contextmanager
from contextvars import ContextVar

_current_language: ContextVar[str | None] = ContextVar('localization_current_language', default=None)
_skip_auto_translation: ContextVar[bool] = ContextVar('localization_skip_auto_translation', default=False)


def normalize_language_code(code: str | None) -> str:
    """Normalize a BCP-47 / ISO language code to canonical lowercase hyphenated form."""
    if not code:
        return ''
    cleaned = str(code).strip().replace('_', '-').lower()
    # Strip quality weights if accidentally passed (e.g. "es-MX;q=0.9")
    if ';' in cleaned:
        cleaned = cleaned.split(';', 1)[0].strip()
    return cleaned[:16]


def get_current_language() -> str | None:
    return _current_language.get()


def set_current_language(language_code: str | None):
    return _current_language.set(normalize_language_code(language_code) or None)


def reset_current_language(token) -> None:
    _current_language.reset(token)


def is_auto_translation_suppressed() -> bool:
    return _skip_auto_translation.get()


@contextmanager
def override_language(language_code: str | None):
    """Temporarily activate a language code in contextvars and Django's gettext runtime."""
    from django.utils import translation

    normalized = normalize_language_code(language_code)
    token = _current_language.set(normalized or None)
    prev_django_lang = translation.get_language()
    try:
        if normalized:
            translation.activate(normalized)
        yield normalized
    finally:
        _current_language.reset(token)
        if prev_django_lang:
            translation.activate(prev_django_lang)
        else:
            translation.deactivate()


@contextmanager
def suppress_auto_translation():
    """Temporarily disable automatic translation outbox queueing (e.g., migrations/fixtures)."""
    token = _skip_auto_translation.set(True)
    try:
        yield
    finally:
        _skip_auto_translation.reset(token)
