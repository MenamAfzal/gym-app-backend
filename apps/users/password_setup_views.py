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


def _render_setup_html(*, title: str, gym_name: str, uid: str = '', token: str = '', email: str = '', error: str = '', success: bool = False) -> str:
    safe_gym = escape(gym_name or 'FitVerx')
    safe_email = escape(email or '')
    safe_error = escape(error or '')
    safe_uid = escape(uid or '')
    safe_token = escape(token or '')

    if success:
        body = f"""
        <div class="badge ok">Account Activated</div>
        <h1>Password Set Successfully</h1>
        <p>Your password for <strong>{safe_email}</strong> has been updated.</p>
        <p>You can now open the <strong>{safe_gym}</strong> Client App and log in with your email and new password.</p>
        """
    elif error and not uid:
        body = f"""
        <div class="badge err">Link Invalid or Expired</div>
        <h1>Unable to Set Password</h1>
        <p>{safe_error}</p>
        <p>Please ask your gym staff to resend your account activation link or use Forgot Password in the app.</p>
        """
    else:
        err_block = f'<div class="alert">{safe_error}</div>' if safe_error else ''
        body = f"""
        <div class="badge">{safe_gym}</div>
        <h1>Set Your Account Password</h1>
        <p>Setting password for <strong>{safe_email}</strong></p>
        {err_block}
        <form method="post">
          <input type="hidden" name="uid" value="{safe_uid}" />
          <input type="hidden" name="token" value="{safe_token}" />
          <label for="new_password">New Password (min 8 characters)</label>
          <input id="new_password" name="new_password" type="password" minlength="8" required autocomplete="new-password" />
          <label for="confirm_password">Confirm Password</label>
          <input id="confirm_password" name="confirm_password" type="password" minlength="8" required autocomplete="new-password" />
          <button type="submit">Activate Account &amp; Set Password</button>
        </form>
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

        if confirm_password is not None and str(confirm_password) != new_password:
            if _wants_json(request):
                return Response({"confirm_password": ["Passwords do not match."]}, status=status.HTTP_400_BAD_REQUEST)
            user = AuthService.validate_password_setup_token(uid, token)
            gym_name = getattr(getattr(user, 'tenant', None), 'name', None) or 'FitVerx'
            html = _render_setup_html(
                title="Set Your Password",
                gym_name=gym_name,
                uid=uid if user else '',
                token=token if user else '',
                email=user.email if user else '',
                error="Passwords do not match.",
            )
            return HttpResponse(html, status=400, content_type="text/html")

        try:
            user = AuthService.complete_password_setup(uid=uid, token=token, new_password=new_password)
        except Exception as exc:
            err_msg = str(getattr(exc, 'detail', exc))
            if _wants_json(request):
                detail = getattr(exc, 'detail', {"detail": str(exc)})
                return Response(detail, status=status.HTTP_400_BAD_REQUEST)
            valid_user = AuthService.validate_password_setup_token(uid, token)
            gym_name = getattr(getattr(valid_user, 'tenant', None), 'name', None) or 'FitVerx'
            html = _render_setup_html(
                title="Set Your Password",
                gym_name=gym_name,
                uid=uid if valid_user else '',
                token=token if valid_user else '',
                email=valid_user.email if valid_user else '',
                error="Password must be at least 8 characters long." if valid_user else "This password setup link is invalid or has expired.",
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
