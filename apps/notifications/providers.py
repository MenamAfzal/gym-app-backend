"""
Notification Providers and Dispatcher

Provider Abstraction:
    PushProvider  → wraps existing FirebaseNotificationService (FCM HTTP v1 API)
    EmailProvider → wraps Django EmailMultiAlternatives

NotificationDispatcher:
    Single dispatch entry point. Reads delivery_policy from the inbox item
    and routes to the appropriate providers. Never independently decides
    whether to send email — that decision was already made by ChannelPolicyEngine
    at campaign creation time and stored on the inbox item.

Push delivery: per device (DeliveryRecord.device is set)
Email delivery: per recipient (DeliveryRecord.device is NULL, email_address is set)
"""
import logging
import re
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from django.conf import settings

logger = logging.getLogger(__name__)


# Push Provider

class PushProvider:
    """
    Wraps the existing FirebaseNotificationService for single-device push delivery.
    Returns (success: bool, response_data: dict).
    """

    @staticmethod
    def send(
        device_token: str,
        title: str,
        body: str,
        data: dict = None,
    ) -> tuple[bool, dict]:
        """
        Send a push notification to a single device token.

        Args:
            device_token: Firebase device registration token
            title: Notification title
            body: Notification body
            data: Optional custom data payload (will be stringified for FCM)

        Returns:
            (success, response_data)
            response_data keys: status, message_id, error_code, error_message
        """
        if data is None:
            data = {}

        try:
            from apps.notifications.utils import FirebaseNotificationService
            svc = FirebaseNotificationService()

            if not svc.project_id:
                logger.warning("PushProvider: Firebase project_id not configured. Push skipped.")
                return False, {
                    'status': 'failed',
                    'error_code': 'FIREBASE_NOT_CONFIGURED',
                    'error_message': 'Firebase credentials not configured.',
                }

            success = svc.send_fcm_message(device_token, title, body, data)

            if success:
                return True, {'status': 'sent', 'message_id': '', 'error_code': '', 'error_message': ''}
            else:
                return False, {
                    'status': 'failed',
                    'error_code': 'FCM_SEND_FAILED',
                    'error_message': 'FCM returned a non-200 response.',
                }

        except Exception as e:
            logger.error(f"PushProvider: Exception sending to {device_token[:20]}: {e}")
            return False, {
                'status': 'failed',
                'error_code': 'PROVIDER_EXCEPTION',
                'error_message': str(e),
            }


# Email Provider

_HTML_TAG_RE = re.compile(
    r'<\s*(p|br|div|ul|ol|li|a|strong|b|em|i|u|h[1-6]|span|blockquote|hr|table)\b',
    re.IGNORECASE,
)
_UNSAFE_BLOCK_RE = re.compile(r'<\s*(script|style|iframe|object|embed)[^>]*>.*?<\s*/\s*\1\s*>', re.IGNORECASE | re.DOTALL)
_EVENT_HANDLER_RE = re.compile(r'\s+on[a-z]+\s*=\s*(?:"[^"]*"|\'[^\']*\'|[^\s>]+)', re.IGNORECASE)
_JS_PROTOCOL_RE = re.compile(r'(href|src)\s*=\s*(["\'])\s*javascript:[^"\']*\2', re.IGNORECASE)
_MD_LINK_RE = re.compile(r'\[([^\]]+)\]\((https?://[^\s)]+)\)')
_BARE_URL_RE = re.compile(r'(?<!["\'>=])((?:https?://|www\.)[^\s<>"\']+)', re.IGNORECASE)
_BOLD_RE = re.compile(r'\*\*(.+?)\*\*')
_ITALIC_RE = re.compile(r'(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)')
_BULLET_LINE_RE = re.compile(r'^\s*(?:[•\-\*–—])\s+(.*)$')
_ORDERED_LINE_RE = re.compile(r'^\s*\d+[.)]\s+(.*)$')


def _linkify_escaped_text(text: str) -> str:
    """
    Converts Markdown links [label](url), bare http(s):// / www. URLs,
    **bold**, and *italic* inside already HTML-escaped text into safe HTML.
    """
    placeholders = {}

    def _stash(html_fragment: str) -> str:
        key = f"\x00LINK{len(placeholders)}\x00"
        placeholders[key] = html_fragment
        return key

    # 1. Markdown links [label](https://...)
    def _replace_md_link(match):
        label = match.group(1)
        url = match.group(2)
        return _stash(
            f'<a href="{url}" target="_blank" rel="noopener noreferrer" '
            f'style="color:#2563eb;text-decoration:underline;">{label}</a>'
        )

    out = _MD_LINK_RE.sub(_replace_md_link, text)

    # 2. Bare URLs (strip trailing sentence punctuation from href)
    def _replace_bare_url(match):
        raw_url = match.group(1)
        trailing = ''
        while raw_url and raw_url[-1] in '.,;:!?)]}':
            trailing = raw_url[-1] + trailing
            raw_url = raw_url[:-1]
        if not raw_url:
            return match.group(0)
        href = raw_url if raw_url.lower().startswith(('http://', 'https://')) else f'https://{raw_url}'
        return _stash(
            f'<a href="{href}" target="_blank" rel="noopener noreferrer" '
            f'style="color:#2563eb;text-decoration:underline;">{raw_url}</a>'
        ) + trailing

    out = _BARE_URL_RE.sub(_replace_bare_url, out)

    # 3. Inline **bold** and *italic*
    out = _BOLD_RE.sub(r'<strong>\1</strong>', out)
    out = _ITALIC_RE.sub(r'<em>\1</em>', out)

    # 4. Restore stashed <a> tags
    for key, fragment in placeholders.items():
        out = out.replace(key, fragment)
    return out


def _linkify_html_text_nodes(html_str: str) -> str:
    """
    Linkifies bare URLs in HTML text nodes while leaving existing <a> tags
    and HTML tag attributes untouched.
    """
    tokens = re.split(r'(<[^>]+>)', html_str)
    inside_anchor = False
    result = []
    for token in tokens:
        if token.startswith('<'):
            lower = token.lower()
            if re.match(r'^<\s*a\b', lower):
                inside_anchor = True
            elif re.match(r'^<\s*/\s*a\s*>', lower):
                inside_anchor = False
            result.append(token)
        else:
            if not inside_anchor and token:
                def _repl(match):
                    raw_url = match.group(1)
                    trailing = ''
                    while raw_url and raw_url[-1] in '.,;:!?)]}':
                        trailing = raw_url[-1] + trailing
                        raw_url = raw_url[:-1]
                    if not raw_url:
                        return match.group(0)
                    href = raw_url if raw_url.lower().startswith(('http://', 'https://')) else f'https://{raw_url}'
                    return (
                        f'<a href="{href}" target="_blank" rel="noopener noreferrer" '
                        f'style="color:#2563eb;text-decoration:underline;">{raw_url}</a>{trailing}'
                    )
                token = _BARE_URL_RE.sub(_repl, token)
            result.append(token)
    return ''.join(result)


def format_email_body_to_html(body: str) -> tuple[str, str]:
    """
    Converts a saved email template body (plain text, Markdown-style, or rich HTML)
    into email-safe HTML preserving line breaks, paragraphs, bullet/numbered lists,
    inline formatting, and clickable links.

    Returns:
        (plain_text_fallback, inner_html)
    """
    import html as html_lib
    from django.utils.html import strip_tags

    normalized = (body or '').replace('\r\n', '\n').replace('\r', '\n')
    if not normalized.strip():
        return '', ''

    # Case A: Rich HTML saved by a WYSIWYG editor
    if _HTML_TAG_RE.search(normalized):
        safe_html = _UNSAFE_BLOCK_RE.sub('', normalized)
        safe_html = _EVENT_HANDLER_RE.sub('', safe_html)
        safe_html = _JS_PROTOCOL_RE.sub(r'\1=\2#\2', safe_html)
        safe_html = _linkify_html_text_nodes(safe_html)
        plain_text = strip_tags(
            re.sub(r'<\s*br\s*/?\s*>', '\n', safe_html, flags=re.IGNORECASE)
        ).strip()
        wrapped = (
            "<div style='font-size:15px;color:#374151;line-height:1.6;'>"
            f"{safe_html}"
            "</div>"
        )
        return plain_text, wrapped

    # Case B: Plain text / Markdown-style template
    blocks = []
    paragraph_lines = []
    list_type = None  # 'ul' or 'ol'
    list_items = []

    def _flush_paragraph():
        if paragraph_lines:
            joined = '<br>'.join(
                _linkify_escaped_text(html_lib.escape(ln)) for ln in paragraph_lines
            )
            blocks.append(
                f"<p style='font-size:15px;color:#374151;line-height:1.6;margin:0 0 14px 0;'>{joined}</p>"
            )
            paragraph_lines.clear()

    def _flush_list():
        nonlocal list_type
        if list_items and list_type:
            items_html = ''.join(
                f"<li style='margin:0 0 6px 0;'>{_linkify_escaped_text(html_lib.escape(it))}</li>"
                for it in list_items
            )
            blocks.append(
                f"<{list_type} style='margin:0 0 14px 0;padding-left:22px;color:#374151;font-size:15px;line-height:1.6;'>"
                f"{items_html}</{list_type}>"
            )
            list_items.clear()
            list_type = None

    for line in normalized.split('\n'):
        if not line.strip():
            _flush_paragraph()
            _flush_list()
            continue

        bullet_match = _BULLET_LINE_RE.match(line)
        if bullet_match:
            _flush_paragraph()
            if list_type == 'ol':
                _flush_list()
            list_type = 'ul'
            list_items.append(bullet_match.group(1).strip())
            continue

        ordered_match = _ORDERED_LINE_RE.match(line)
        if ordered_match:
            _flush_paragraph()
            if list_type == 'ul':
                _flush_list()
            list_type = 'ol'
            list_items.append(ordered_match.group(1).strip())
            continue

        _flush_list()
        paragraph_lines.append(line)

    _flush_paragraph()
    _flush_list()

    return normalized, ''.join(blocks)


class EmailProvider:
    """
    Wraps Django's email backend for notification email delivery.
    Uses the same EmailMultiAlternatives pattern as AuthService.send_email_otp().
    """

    @staticmethod
    def send(
        to_email: str,
        subject: str,
        body: str,
    ) -> tuple[bool, dict]:
        """
        Send a notification email to a single recipient.

        Args:
            to_email: Recipient email address
            subject: Email subject line
            body: Plain text, Markdown-style, or HTML template body

        Returns:
            (success, response_data)
        """
        try:
            import html as html_lib
            from_email = getattr(settings, 'DEFAULT_FROM_EMAIL', 'no-reply@example.com')

            plain_body, body_html = format_email_body_to_html(body)

            msg = EmailMultiAlternatives(
                subject=subject,
                body=plain_body,
                from_email=from_email,
                to=[to_email],
            )
            html_content = (
                "<!DOCTYPE html><html><body style='margin:0;padding:0;background-color:#f4f6f9;"
                "font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;'>"
                "<div style='width:100%;background-color:#f4f6f9;padding:30px 15px;box-sizing:border-box;'>"
                "<div style='max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;"
                "padding:32px;box-shadow:0 2px 8px rgba(0,0,0,0.06);'>"
                f"<h2 style='margin:0 0 20px 0;font-size:20px;font-weight:700;color:#111827;'>{html_lib.escape(subject)}</h2>"
                f"{body_html}"
                "</div></div></body></html>"
            )
            msg.attach_alternative(html_content, "text/html")
            msg.send(fail_silently=False)

            return True, {'status': 'sent', 'error_code': '', 'error_message': ''}

        except Exception as e:
            logger.error(f"EmailProvider: Failed to send to {to_email}: {e}")
            return False, {
                'status': 'failed',
                'error_code': 'EMAIL_SEND_FAILED',
                'error_message': str(e),
            }


# Notification Dispatcher

class NotificationDispatcher:
    """
    Dispatches a NotificationInbox item to all appropriate channels.

    Reads delivery_policy from the inbox item (set at creation by ChannelPolicyEngine).
    Does NOT independently decide whether to send email.

    Push: sends to all active FCM devices for the recipient in this tenant.
          Per-device DeliveryRecord created for each attempt.
          Invalid tokens (UNREGISTERED) → device deactivated, other devices continue.

    Email: sends to recipient's email address.
           Per-recipient (not per-device) DeliveryRecord created.
           Email failure does NOT affect push delivery state.
    """

    @staticmethod
    def dispatch(inbox_item) -> None:
        """
        Dispatch a NotificationInbox item to all configured channels.

        Args:
            inbox_item: NotificationInbox instance (must have recipient + tenant loaded)
        """
        from apps.notifications.models import (
            FCMDevice, DeliveryRecord, DeliveryPolicy, NotificationCampaign,
            NotificationPreference
        )
        from apps.notifications.services import ChannelPolicyEngine
        from django.db.models import F

        user   = inbox_item.recipient
        tenant = inbox_item.tenant

        push_sent_any  = False
        email_sent     = False

        pref = NotificationPreference.get_or_create_for_user(user)
        template = inbox_item.campaign.template if inbox_item.campaign_id else None
        is_mandatory = (
            ChannelPolicyEngine.is_mandatory(inbox_item.notification_type, template)
            or inbox_item.delivery_policy == DeliveryPolicy.PUSH_AND_EMAIL
        )

        should_send_push = is_mandatory or (pref.push_enabled and pref.is_type_enabled(inbox_item.notification_type))
        should_send_email = is_mandatory or (pref.email_enabled and pref.is_type_enabled(inbox_item.notification_type))

        if should_send_push and inbox_item.delivery_policy in [DeliveryPolicy.PUSH_ONLY, DeliveryPolicy.PUSH_AND_EMAIL]:
            devices = FCMDevice.all_objects.filter(user=user, tenant=tenant, active=True)

            if not devices.exists():
                logger.info(f"Dispatcher: No active FCM devices for user {user.id}")
            else:
                for device in devices:
                    record = DeliveryRecord(
                        inbox_item=inbox_item,
                        channel='push',
                        device=device,
                        status='pending',
                        attempted_at=timezone.now(),
                    )

                    success, response = PushProvider.send(
                        device_token=device.registration_id,
                        title=inbox_item.title,
                        body=inbox_item.body,
                        data={
                            'notification_id': str(inbox_item.id),
                            'action_payload': str(inbox_item.action_payload),
                            'notification_type': inbox_item.notification_type,
                        },
                    )

                    record.status               = 'sent' if success else 'failed'
                    record.provider_status      = response.get('status', '')
                    record.provider_message_id  = response.get('message_id', '')
                    record.error_code           = response.get('error_code', '')
                    record.error_message        = response.get('error_message', '')
                    record.save()

                    if success:
                        push_sent_any = True
                    elif 'UNREGISTERED' in response.get('error_code', ''):
                        # Token invalid — deactivate this device
                        device.active = False
                        device.save(update_fields=['active'])
                        logger.info(f"Dispatcher: Deactivated unregistered token for user {user.id}")

            # Update inbox item delivery state
            if push_sent_any != inbox_item.push_sent:
                inbox_item.push_sent = push_sent_any
                inbox_item.save(update_fields=['push_sent'])

            # Update campaign push counters (if linked to a campaign)
            if inbox_item.campaign_id and push_sent_any:
                NotificationCampaign.all_objects.filter(id=inbox_item.campaign_id).update(
                    push_sent_count=F('push_sent_count') + 1
                )
            elif inbox_item.campaign_id and not push_sent_any:
                NotificationCampaign.all_objects.filter(id=inbox_item.campaign_id).update(
                    push_failed_count=F('push_failed_count') + 1
                )

        if should_send_email and inbox_item.delivery_policy == DeliveryPolicy.PUSH_AND_EMAIL:
            record = DeliveryRecord(
                inbox_item=inbox_item,
                channel='email',
                device=None,                 
                email_address=user.email,
                status='pending',
                attempted_at=timezone.now(),
            )

            success, response = EmailProvider.send(
                to_email=user.email,
                subject=inbox_item.title,
                body=inbox_item.body,
            )

            record.status        = 'sent' if success else 'failed'
            record.provider_status = response.get('status', '')
            record.error_code    = response.get('error_code', '')
            record.error_message = response.get('error_message', '')
            record.save()

            email_sent = success

            # Update inbox item
            if email_sent != inbox_item.email_sent:
                inbox_item.email_sent = email_sent
                inbox_item.save(update_fields=['email_sent'])

            # Update campaign email counters
            if inbox_item.campaign_id:
                if email_sent:
                    NotificationCampaign.all_objects.filter(id=inbox_item.campaign_id).update(
                        email_sent_count=F('email_sent_count') + 1
                    )
                else:
                    NotificationCampaign.all_objects.filter(id=inbox_item.campaign_id).update(
                        email_failed_count=F('email_failed_count') + 1
                    )
