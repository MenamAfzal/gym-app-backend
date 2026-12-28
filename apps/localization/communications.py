"""
Recipient-centric communication localization for Emails, Push, SMS, and WhatsApp.

Key rule:
Always resolve the RECIPIENT'S preferred language (recipient.profile.preferred_language ->
tenant.default_language -> system default), NEVER the administrator's request language.
"""
import logging
from apps.localization.cache import get_translations_for_objects
from apps.localization.context import normalize_language_code, override_language
from apps.localization.models import Language
from apps.localization.registry import registry
from apps.localization.services import LanguageResolutionService, TranslationService

logger = logging.getLogger(__name__)


class CommunicationLocalizer:
    """
    Localizes outbound notification/email/SMS/WhatsApp content for a specific recipient.
    Preserves template placeholders ({{first_name}}, {name}, etc.) and HTML structure.
    """

    @classmethod
    def get_recipient_language(cls, recipient, tenant=None) -> str:
        return LanguageResolutionService.resolve_recipient_language(recipient, tenant=tenant)

    @classmethod
    def localize_template_pair(
        cls,
        template,
        *,
        recipient,
        tenant=None,
        fallback_title: str = '',
        fallback_body: str = '',
    ) -> tuple[str, str, str]:
        """
        Return (localized_title_template, localized_body_template, recipient_language)
        for a NotificationTemplate instance.
        Uses pre-translated TranslationEntry records (cached in Redis) when available,
        and falls back to cached ad-hoc translation or original source text.
        """
        recipient_lang = cls.get_recipient_language(recipient, tenant=tenant)
        source_lang = registry.resolve_source_language(template) if template is not None else Language.get_default_code()

        title_tpl = getattr(template, 'title_template', fallback_title) if template is not None else fallback_title
        body_tpl = getattr(template, 'body_template', fallback_body) if template is not None else fallback_body

        if not recipient_lang or recipient_lang == source_lang:
            return title_tpl, body_tpl, recipient_lang

        if template is not None and getattr(template, 'pk', None) is not None:
            fetched = get_translations_for_objects(
                template.__class__,
                [str(template.pk)],
                recipient_lang,
                tenant_id=getattr(tenant, 'id', None),
            ).get(str(template.pk), {})
            if fetched.get('title_template'):
                title_tpl = fetched['title_template']
            elif title_tpl:
                title_tpl = TranslationService.translate_ad_hoc_text(
                    title_tpl,
                    recipient_lang,
                    source_language=source_lang,
                    tenant=tenant,
                    mime_type='text/plain',
                )
            if fetched.get('body_template'):
                body_tpl = fetched['body_template']
            elif body_tpl:
                body_tpl = TranslationService.translate_ad_hoc_text(
                    body_tpl,
                    recipient_lang,
                    source_language=source_lang,
                    tenant=tenant,
                    mime_type='text/html' if '<' in body_tpl else 'text/plain',
                )
            return title_tpl, body_tpl, recipient_lang

        return cls.localize_message_pair(
            title_tpl,
            body_tpl,
            recipient=recipient,
            tenant=tenant,
            source_language=source_lang,
        )

    @classmethod
    def localize_message_pair(
        cls,
        title: str,
        body: str,
        *,
        recipient,
        tenant=None,
        source_language: str | None = None,
    ) -> tuple[str, str, str]:
        """
        Localize an ad-hoc (title, body) pair for Push, Email, SMS, or WhatsApp in the
        recipient's preferred language.
        """
        recipient_lang = cls.get_recipient_language(recipient, tenant=tenant)
        src = normalize_language_code(source_language) or Language.get_default_code()
        if not recipient_lang or recipient_lang == src:
            return title, body, recipient_lang

        loc_title = TranslationService.translate_ad_hoc_text(
            title,
            recipient_lang,
            source_language=src,
            tenant=tenant,
            mime_type='text/plain',
        ) if title else title
        loc_body = TranslationService.translate_ad_hoc_text(
            body,
            recipient_lang,
            source_language=src,
            tenant=tenant,
            mime_type='text/html' if (body and '<' in body) else 'text/plain',
        ) if body else body
        return loc_title, loc_body, recipient_lang

    @classmethod
    def localize_sms_or_whatsapp(
        cls,
        message: str,
        *,
        recipient,
        tenant=None,
        source_language: str | None = None,
        max_length: int | None = None,
    ) -> tuple[str, str]:
        """
        Localize an SMS or WhatsApp message for the recipient while preserving
        provider-specific constraints (placeholders and optional max_length).
        """
        recipient_lang = cls.get_recipient_language(recipient, tenant=tenant)
        src = normalize_language_code(source_language) or Language.get_default_code()
        if not recipient_lang or recipient_lang == src or not message:
            out = message
        else:
            out = TranslationService.translate_ad_hoc_text(
                message,
                recipient_lang,
                source_language=src,
                tenant=tenant,
                mime_type='text/plain',
            )
        if max_length and out and len(out) > max_length:
            out = out[: max_length - 1].rstrip() + '…'
        return out, recipient_lang

    @classmethod
    def recipient_language_context(cls, recipient, tenant=None):
        """Context manager activating Django gettext in the recipient's language."""
        return override_language(cls.get_recipient_language(recipient, tenant=tenant))
