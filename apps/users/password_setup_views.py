from html import escape
from django.http import HttpResponse
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.users.services import AuthService


def _wants_json(request) -> bool:
    accept = request.META.get('HTTP_ACCEPT', '')
    content_type = request.META.get('CONTENT_TYPE', '')
    return (
        'application/json' in accept
        or 'application/json' in content_type
        or request.query_params.get('format') == 'json'
    )


def _extract_error_messages(exc) -> list:
    detail = getattr(exc, 'detail', None)
    messages = []
    if isinstance(detail, dict):
        for field, val in detail.items():
            prefix = ""
            if field == "confirm_password":
                prefix = "Confirm Password: "
            elif field == "new_password":
                prefix = "New Password: "
            if isinstance(val, (list, tuple)):
                for item in val:
                    msg = str(item)
                    if msg == "Passwords do not match.":
                        messages.append(msg)
                    else:
                        messages.append(f"{prefix}{msg}" if prefix else msg)
            else:
                msg = str(val)
                messages.append(f"{prefix}{msg}" if prefix else msg)
    elif isinstance(detail, (list, tuple)):
        messages.extend(str(item) for item in detail)
    elif detail is not None:
        messages.append(str(detail))
    else:
        messages.append(str(exc))
    return messages


def _render_setup_html(*, title: str, gym_name: str, uid: str = '', token: str = '', email: str = '', error: str = '', errors: list = None, success: bool = False) -> str:
    safe_gym = escape(gym_name or 'FitVerx')
    safe_email = escape(email or '')
    safe_error = escape(error or '')
    safe_uid = escape(uid or '')
    safe_token = escape(token or '')
    error_list = [e for e in (errors or []) if e]
    if safe_error and not error_list:
        error_list = [error]

    if success:
        body = f"""
        <div class="badge ok">Account Activated</div>
        <h1>Password Set Successfully</h1>
        <p>Your password for <strong>{safe_email}</strong> has been updated.</p>
        <p>You can now open the <strong>{safe_gym}</strong> Client App and log in with your email and new password.</p>
        """
    elif (error_list or safe_error) and not uid:
        err_text = escape(error_list[0]) if error_list else safe_error
        body = f"""
        <div class="badge err">Link Invalid or Expired</div>
        <h1>Unable to Set Password</h1>
        <p>{err_text}</p>
        <p>Please ask your gym staff to resend your account activation link or use Forgot Password in the app.</p>
        """
    else:
        if error_list:
            err_items = "".join(f"<li>{escape(msg)}</li>" for msg in error_list)
            err_block = f'<div class="alert" id="server-alert"><ul>{err_items}</ul></div>'
        else:
            err_block = ''
        pw_pattern = r"(?=.*[A-Z])(?=.*[0-9])(?=.*[^A-Za-z0-9\s]).{8,}"
        pw_title = "Minimum 8 characters, at least one uppercase letter, one number, and one special character."
        body = f"""
        <div class="badge">{safe_gym}</div>
        <h1>Set Your Account Password</h1>
        <p>Setting password for <strong>{safe_email}</strong></p>
        {err_block}
        <div class="alert" id="client-alert" style="display:none;"></div>
        <form method="post" id="setup-form" novalidate>
          <input type="hidden" name="uid" value="{safe_uid}" />
          <input type="hidden" name="token" value="{safe_token}" />
          <label for="new_password">New Password</label>
          <input id="new_password" name="new_password" type="password" minlength="8" pattern="{pw_pattern}" title="{pw_title}" required autocomplete="new-password" />
          <ul class="rules" id="new-pw-rules">
            <li data-rule="len">At least 8 characters</li>
            <li data-rule="upper">At least one uppercase letter (A-Z)</li>
            <li data-rule="num">At least one number (0-9)</li>
            <li data-rule="special">At least one special character (e.g. !@#$%^&amp;*)</li>
          </ul>
          <label for="confirm_password">Confirm Password</label>
          <input id="confirm_password" name="confirm_password" type="password" minlength="8" pattern="{pw_pattern}" title="{pw_title}" required autocomplete="new-password" />
          <ul class="rules" id="confirm-pw-rules">
            <li data-rule="len">At least 8 characters</li>
            <li data-rule="upper">At least one uppercase letter (A-Z)</li>
            <li data-rule="num">At least one number (0-9)</li>
            <li data-rule="special">At least one special character (e.g. !@#$%^&amp;*)</li>
            <li data-rule="match">Matches New Password</li>
          </ul>
          <button type="submit" id="submit-btn">Activate Account &amp; Set Password</button>
        </form>
        <script>
          (function() {{
            var form = document.getElementById('setup-form');
            var newPw = document.getElementById('new_password');
            var confirmPw = document.getElementById('confirm_password');
            var alertBox = document.getElementById('client-alert');
            var newRules = document.getElementById('new-pw-rules');
            var confirmRules = document.getElementById('confirm-pw-rules');

            function checkRules(val) {{
              return {{
                len: val.length >= 8,
                upper: /[A-Z]/.test(val),
                num: /[0-9]/.test(val),
                special: /[^A-Za-z0-9\\s]/.test(val)
              }};
            }}

            function updateChecklist(ul, checks) {{
              var items = ul.querySelectorAll('li[data-rule]');
              for (var i = 0; i < items.length; i++) {{
                var key = items[i].getAttribute('data-rule');
                if (checks[key]) {{
                  items[i].classList.add('met');
                }} else {{
                  items[i].classList.remove('met');
                }}
              }}
            }}

            function refreshState() {{
              var c1 = checkRules(newPw.value);
              var c2 = checkRules(confirmPw.value);
              c2.match = confirmPw.value.length > 0 && confirmPw.value === newPw.value;
              updateChecklist(newRules, c1);
              updateChecklist(confirmRules, c2);
              return {{ c1: c1, c2: c2 }};
            }}

            newPw.addEventListener('input', refreshState);
            confirmPw.addEventListener('input', refreshState);

            form.addEventListener('submit', function(e) {{
              var state = refreshState();
              var errs = [];
              if (!state.c1.len) errs.push('New Password must be at least 8 characters long.');
              if (!state.c1.upper) errs.push('New Password must contain at least one uppercase letter.');
              if (!state.c1.num) errs.push('New Password must contain at least one number.');
              if (!state.c1.special) errs.push('New Password must contain at least one special character.');
              if (!state.c2.len) errs.push('Confirm Password must be at least 8 characters long.');
              if (!state.c2.upper) errs.push('Confirm Password must contain at least one uppercase letter.');
              if (!state.c2.num) errs.push('Confirm Password must contain at least one number.');
              if (!state.c2.special) errs.push('Confirm Password must contain at least one special character.');
              if (newPw.value !== confirmPw.value) errs.push('Passwords do not match.');

              if (errs.length > 0) {{
                e.preventDefault();
                alertBox.innerHTML = '<ul>' + errs.map(function(m) {{ return '<li>' + m + '</li>'; }}).join('') + '</ul>';
                alertBox.style.display = 'block';
              }} else {{
                alertBox.style.display = 'none';
              }}
            }});
          }})();
        </script>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{escape(title)} - {safe_gym}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f3f4f6; margin: 0; padding: 24px; color: #111827; }}
    .card {{ max-width: 440px; margin: 48px auto; background: #fff; border-radius: 14px; padding: 32px; box-shadow: 0 10px 25px rgba(0,0,0,0.06); }}
    h1 {{ font-size: 22px; margin: 12px 0 8px; }}
    p {{ color: #4b5563; line-height: 1.5; font-size: 14px; }}
    label {{ display: block; font-size: 13px; font-weight: 600; margin: 16px 0 6px; color: #374151; }}
    input[type=password] {{ width: 100%; box-sizing: border-box; padding: 11px 12px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 15px; }}
    button {{ width: 100%; margin-top: 22px; padding: 12px; background: #2563eb; color: #fff; border: none; border-radius: 8px; font-size: 15px; font-weight: 600; cursor: pointer; }}
    button:hover {{ background: #1d4ed8; }}
    .badge {{ display: inline-block; font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 999px; background: #eff6ff; color: #1d4ed8; }}
    .badge.ok {{ background: #ecfdf5; color: #047857; }}
    .badge.err {{ background: #fef2f2; color: #b91c1c; }}
    .alert {{ background: #fef2f2; color: #b91c1c; border: 1px solid #fecaca; padding: 10px 12px; border-radius: 8px; font-size: 13px; margin-top: 12px; }}
    .alert ul {{ margin: 0; padding-left: 18px; }}
    .rules {{ list-style: none; padding: 0; margin: 8px 0 0; font-size: 12px; color: #6b7280; }}
    .rules li {{ margin: 3px 0; padding-left: 18px; position: relative; }}
    .rules li::before {{ content: "○"; position: absolute; left: 0; color: #9ca3af; }}
    .rules li.met {{ color: #047857; }}
    .rules li.met::before {{ content: "✓"; color: #047857; font-weight: 700; }}
  </style>
</head>
<body>
  <div class="card">{body}</div>
</body>
</html>"""


class PasswordSetupView(APIView):
    """
    Public (no-auth) direct password setup endpoint & browser page for newly created clients.
    - GET  /api/v1/users/auth/setup-password/?uid=...&token=... -> Renders HTML form (or JSON validation if Accept: application/json)
    - POST /api/v1/users/auth/setup-password/                   -> Sets password & activates account (supports JSON or HTML form submit)
    """
    authentication_classes = []
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        uid = request.query_params.get('uid', '').strip()
        token = request.query_params.get('token', '').strip()
        user = AuthService.validate_password_setup_token(uid, token)

        if not user:
            if _wants_json(request):
                return Response(
                    {"valid": False, "detail": "This password setup link is invalid or has expired."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            html = _render_setup_html(
                title="Invalid Link",
                gym_name="FitVerx",
                error="This password setup link is invalid or has expired.",
            )
            return HttpResponse(html, status=400, content_type="text/html")

        gym_name = getattr(getattr(user, 'tenant', None), 'name', None) or 'FitVerx'
        if _wants_json(request):
            return Response(
                {
                    "valid": True,
                    "email": user.email,
                    "gym_name": gym_name,
                    "uid": uid,
                    "token": token,
                },
                status=status.HTTP_200_OK,
            )

        html = _render_setup_html(
            title="Set Your Password",
            gym_name=gym_name,
            uid=uid,
            token=token,
            email=user.email,
        )
        return HttpResponse(html, status=200, content_type="text/html")

    def post(self, request):
        uid = str(request.data.get('uid') or request.query_params.get('uid') or '').strip()
        token = str(request.data.get('token') or request.query_params.get('token') or '').strip()
        new_password = str(request.data.get('new_password') or request.data.get('password') or '')
        confirm_password = request.data.get('confirm_password')

        # For HTML form submissions, confirm_password is always required
        if confirm_password is None and not _wants_json(request):
            confirm_password = ''

        try:
            user = AuthService.complete_password_setup(
                uid=uid,
                token=token,
                new_password=new_password,
                confirm_password=confirm_password,
            )
        except Exception as exc:
            if _wants_json(request):
                detail = getattr(exc, 'detail', {"detail": str(exc)})
                return Response(detail, status=status.HTTP_400_BAD_REQUEST)
            valid_user = AuthService.validate_password_setup_token(uid, token)
            gym_name = getattr(getattr(valid_user, 'tenant', None), 'name', None) or 'FitVerx'
            err_messages = _extract_error_messages(exc) if valid_user else [
                "This password setup link is invalid or has expired."
            ]
            html = _render_setup_html(
                title="Set Your Password",
                gym_name=gym_name,
                uid=uid if valid_user else '',
                token=token if valid_user else '',
                email=valid_user.email if valid_user else '',
                errors=err_messages,
            )
            return HttpResponse(html, status=400, content_type="text/html")

        gym_name = getattr(getattr(user, 'tenant', None), 'name', None) or 'FitVerx'
        if _wants_json(request):
            return Response(
                {
                    "detail": "Password set successfully. You can now log in with your email and new password.",
                    "email": user.email,
                },
                status=status.HTTP_200_OK,
            )

        html = _render_setup_html(
            title="Password Set",
            gym_name=gym_name,
            email=user.email,
            success=True,
        )
        return HttpResponse(html, status=200, content_type="text/html")
