from django.core import mail
from django.test import TestCase

from apps.notifications.providers import EmailProvider, format_email_body_to_html


class EmailSeriesFormattingTestCase(TestCase):
    def test_plain_text_preserves_line_breaks_bullets_numbered_lists_and_clickable_links(self):
        body = (
            "Hi Alice,\r\n\r\n"
            "Welcome to FitVerx!\r\n"
            "Here is what to focus on:\r\n"
            "• Turn up\r\n"
            "• Follow the session\r\n"
            "- Bring a towel\r\n\r\n"
            "Next steps:\r\n"
            "1. Open https://fitverx.com/welcome-guide.\r\n"
            "2. Visit www.fitverx.com/book or [Manage Account](https://fitverx.com/manage)\r\n\r\n"
            "Remember to **stay consistent** and *enjoy the journey*.\r\n"
            "Speak soon,\r\n"
            "Studio 35"
        )

        ok, resp = EmailProvider.send(
            to_email="alice@example.com",
            subject="Welcome to FitVerx",
            body=body,
        )
        self.assertTrue(ok, resp)
        self.assertEqual(len(mail.outbox), 1)
        sent = mail.outbox[0]
        self.assertEqual(len(sent.alternatives), 1)
        html_part, mimetype = sent.alternatives[0]
        self.assertEqual(mimetype, "text/html")

        # Line breaks preserved via <br>
        self.assertIn("Welcome to FitVerx!<br>Here is what to focus on:", html_part)
        self.assertIn("Speak soon,<br>Studio 35", html_part)

        # Bullet list rendered as <ul><li>
        self.assertIn("<ul ", html_part)
        self.assertIn("Turn up</li>", html_part)
        self.assertIn("Follow the session</li>", html_part)
        self.assertIn("Bring a towel</li>", html_part)

        # Numbered list rendered as <ol><li>
        self.assertIn("<ol ", html_part)

        # Bare URLs & Markdown links rendered as clickable <a> tags (trailing period outside href)
        self.assertIn('<a href="https://fitverx.com/welcome-guide"', html_part)
        self.assertIn('>https://fitverx.com/welcome-guide</a>.', html_part)
        self.assertIn('<a href="https://www.fitverx.com/book"', html_part)
        self.assertIn('<a href="https://fitverx.com/manage"', html_part)
        self.assertIn('>Manage Account</a>', html_part)

        # Bold & italic preserved
        self.assertIn("<strong>stay consistent</strong>", html_part)
        self.assertIn("<em>enjoy the journey</em>", html_part)

    def test_rich_html_template_preserved_sanitized_and_bare_urls_linkified(self):
        rich_body = (
            "<p>Hello <strong>Bob</strong>,<br>Welcome aboard!</p>"
            "<ul><li>First item</li><li>Read more at https://fitverx.com/guide</li></ul>"
            '<p><a href="https://fitverx.com/portal">Open Portal</a></p>'
            "<script>alert('xss')</script>"
        )
        plain, html_out = format_email_body_to_html(rich_body)

        self.assertIn("Hello Bob,", plain)
        self.assertIn("<strong>Bob</strong>", html_out)
        self.assertIn("<ul><li>First item</li>", html_out)
        self.assertIn('<a href="https://fitverx.com/guide"', html_out)
        self.assertIn('<a href="https://fitverx.com/portal">Open Portal</a>', html_out)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("alert('xss')", html_out)

    def test_html_template_placeholder_substitution_and_multipart_email(self):
        from apps.notifications.templates_engine import TemplateRenderer

        saved_html = (
            "<p>Hi <i>{{first_name}}</i>,</p>\n"
            "<p>Welcome to {{studio_name}}, we're really glad you've joined us.</p>\n"
            "<ul>\n"
            "  <li>Turn up</li>\n"
            "  <li>Follow the session</li>\n"
            "</ul>\n"
            '<p><a href="https://youtube.com/">https://youtube.com/</a></p>'
        )
        rendered = TemplateRenderer.render(
            saved_html,
            {"first_name": "Alice", "studio_name": "FitVerx Studio"},
        )
        ok, _ = EmailProvider.send("alice@example.com", "Welcome", rendered)
        self.assertTrue(ok)

        sent = mail.outbox[-1]
        # Plain-text part has no raw HTML tags
        self.assertNotIn("<p>", sent.body)
        self.assertNotIn("<i>", sent.body)
        self.assertIn("Hi Alice,", sent.body)
        self.assertIn("Welcome to FitVerx Studio", sent.body)

        # HTML part preserves real tags (not escaped as &lt;p&gt;) and substituted values
        html_part, mimetype = sent.alternatives[0]
        self.assertEqual(mimetype, "text/html")
        self.assertNotIn("&lt;p&gt;", html_part)
        self.assertIn("<p>Hi <i>Alice</i>,</p>", html_part)
        self.assertIn("<li>Turn up</li>", html_part)
        self.assertIn('<a href="https://youtube.com/">https://youtube.com/</a>', html_part)
