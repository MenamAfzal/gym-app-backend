"""
User Services

Encapsulates all business logic for user management.
Strictly separates logic from Views and Serializers.
"""
from django.db import transaction
from django.core.exceptions import ValidationError
from apps.users.models import User, UserProfile, UserRole
import secrets
from datetime import timedelta
from django.conf import settings
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.core.mail import send_mail
from django.utils.html import strip_tags
from django.core.mail import EmailMultiAlternatives  
from django.template.loader import render_to_string
from rest_framework import serializers

from apps.users.models import (
    PendingRegistration, EmailOTP, OTPPurpose, UserProfile, UserRole
)
# Assuming you have a Tenant model imported
from apps.core.tenants.models import Tenant

User = get_user_model()

class UserService:
    """
    Service for handling User and Profile operations.
    """

    @staticmethod
    @transaction.atomic
    def create_user_with_profile(email, password, role, tenant=None, location_ids=None, **profile_data):
        """
        Atomically creates a User and their UserProfile.
        
        Args:
            email (str): User email
            password (str): Raw password
            role (str): UserRole constant
            tenant (Tenant, optional): Tenant instance. Required if role != PLATFORM_ADMIN.
            location_ids (list, optional): Locations to assign. Mandatory if role == GYM_MANAGER.
            **profile_data: Arbitrary fields for UserProfile (nickname, bio, etc.)
            
        Returns:
            User: The created user instance with profile attached.
        """
        # 1. Validation Logic
        if role != UserRole.PLATFORM_ADMIN and not tenant:
            raise ValidationError("Tenant is required for non-admin users.")
            
        if User.objects.filter(email=email).exists():
            raise ValidationError("A user with this email already exists.")

        # Extract and normalize location IDs
        raw_locs = []
        if location_ids:
            if isinstance(location_ids, (list, set, tuple)):
                raw_locs.extend(location_ids)
            else:
                raw_locs.append(location_ids)
        if profile_data.get('location_ids'):
            raw_locs.extend(profile_data.pop('location_ids'))
        if profile_data.get('location_id'):
            raw_locs.append(profile_data.pop('location_id'))
        if profile_data.get('locations'):
            locs_input = profile_data.pop('locations')
            for item in locs_input:
                if isinstance(item, dict) and 'id' in item:
                    raw_locs.append(item['id'])
                else:
                    raw_locs.append(item)

        clean_loc_ids = list(dict.fromkeys([str(l).strip() for l in raw_locs if l]))

        # Enforce mandatory location assignment for Gym Managers if tenant has locations
        tenant_has_locs = True
        if tenant:
            try:
                from apps.scheduling.models import Location
                from apps.core.tenants.context import bypass_tenant_isolation
                with bypass_tenant_isolation():
                    tenant_has_locs = Location.all_objects.filter(tenant=tenant).exists()
            except Exception:
                tenant_has_locs = True

        if role == UserRole.GYM_MANAGER and not clean_loc_ids and tenant_has_locs:
            raise ValidationError("At least one location must be assigned when creating a Manager.")

        loc_objs = []
        if clean_loc_ids:
            try:
                from apps.scheduling.models import Location
                from apps.core.tenants.context import bypass_tenant_isolation
                with bypass_tenant_isolation():
                    if tenant:
                        loc_objs = list(Location.all_objects.filter(id__in=clean_loc_ids, tenant=tenant))
                    else:
                        loc_objs = list(Location.all_objects.filter(id__in=clean_loc_ids))
            except Exception:
                loc_objs = []

            if role == UserRole.GYM_MANAGER and not loc_objs:
                raise ValidationError("At least one valid location must be assigned when creating a Manager.")

        # 2. Create User
        user = User.objects.create_user(
            email=email,
            password=password,
            role=role,
            tenant=tenant
        )

        # 3. Create Profile with all provided fields
        #Personal Information
        profile_fields = {
            'nickname': profile_data.get('nickname', ''),
            'bio': profile_data.get('bio', ''),
            'profile_image': profile_data.get('profile_image'),
            # Personal Information
            'first_name': profile_data.get('first_name', ''),
            'last_name': profile_data.get('last_name', ''),
            'phone_number': profile_data.get('phone_number', ''),
            'date_of_birth': profile_data.get('date_of_birth'),
            'gender': profile_data.get('gender', ''),
            'height': profile_data.get('height'),
            'weight': profile_data.get('weight'),
            'height_unit': profile_data.get('height_unit', ''),
            'weight_unit': profile_data.get('weight_unit', ''),
            'date_unit': profile_data.get('date_unit', ''),
            'level': profile_data.get('level', 'RX1'),
            # Address Information
            'address': profile_data.get('address', ''),
            'city': profile_data.get('city', ''),
            'country': profile_data.get('country', ''),
            'postal_code': profile_data.get('postal_code', ''),
            # Emergency Contact
            'emergency_contact_name': profile_data.get('emergency_contact_name', ''),
            'emergency_contact_phone': profile_data.get('emergency_contact_phone', ''),
            'is_available_for_scheduling': profile_data.get('is_available_for_scheduling', False),
        }
        
        # Filter out None values to avoid overwriting defaults
        profile_fields = {k: v for k, v in profile_fields.items() if v is not None}
        if loc_objs:
            profile_fields['primary_location'] = loc_objs[0]

        UserProfile.objects.create(user=user, **profile_fields)

        # Ensure default Male/Female nutrition goals for newly created users
        try:
            from apps.nutritionX.default_goals import ensure_default_nutrition_goals_for_user
            ensure_default_nutrition_goals_for_user(user)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to seed default nutrition goals for user {user.id}: {e}")

        # 4. Create StaffLocation mappings and Manager Policy
        if loc_objs:
            from apps.scheduling.models import StaffLocation
            from apps.core.tenants.context import bypass_tenant_isolation
            with bypass_tenant_isolation():
                for loc in loc_objs:
                    StaffLocation.all_objects.get_or_create(
                        staff=user,
                        location=loc,
                        defaults={'tenant': tenant or loc.tenant}
                    )

        if role == UserRole.GYM_MANAGER and tenant:
            from apps.users.permission_service import PermissionService
            PermissionService.get_or_create_policy(manager=user, tenant=tenant)

        # Referral processing
        referral_code = profile_data.get('referral_code')
        try:
            from apps.rewards.referral_service import ReferralService
            ReferralService.get_or_create_referral_code(user)
            ReferralService.check_and_complete_pending_referrals_for_user(user, referral_code=referral_code)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to process referral for new user {user.id}: {e}")

        # Trigger Day 0 Onboarding Email for newly registered clients
        if role == UserRole.CLIENT and tenant:
            try:
                from apps.retention.tasks import trigger_day_zero_onboarding_email_task
                transaction.on_commit(
                    lambda tid=str(tenant.id), uid=str(user.id): trigger_day_zero_onboarding_email_task.delay(tid, uid)
                )
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Failed to enqueue Day 0 onboarding email for user {user.id}: {e}")

        return user

    @staticmethod
    def get_user_profile(user_id):
        """
        Efficiently fetches user with profile using select_related.
        """
        return User.objects.select_related('profile').get(id=user_id)
    
    @staticmethod
    @transaction.atomic
    def update_user_profile(user, user_data=None, profile_data=None):
        """
        Optimized atomic update for User and UserProfile.
        """
        # 1. Update User fields if provided (e.g., email or name)
        if user_data:
            for attr, value in user_data.items():
                setattr(user, attr, value)
            user.save()

        # 2. Update Profile fields
        if profile_data:
            profile, _ = UserProfile.objects.get_or_create(user=user)
            old_gender = profile.gender
            has_assigned_trainer = 'assigned_trainer' in profile_data
            old_trainer = profile.assigned_trainer if has_assigned_trainer else None
            
            # Special handling for images to prevent clearing if not provided in partial update
            profile_image = profile_data.pop('profile_image', None)
            if profile_image:
                profile.profile_image = profile_image
            
            for attr, value in profile_data.items():
                setattr(profile, attr, value)
            profile.save()
            user.profile = profile

            if has_assigned_trainer:
                from apps.scheduling.models import StaffClientAssignment
                new_trainer = profile.assigned_trainer
                if old_trainer and old_trainer != new_trainer:
                    StaffClientAssignment.all_objects.filter(staff=old_trainer, client=user).delete()
                if new_trainer:
                    tenant = user.tenant or new_trainer.tenant
                    StaffClientAssignment.all_objects.get_or_create(
                        staff=new_trainer,
                        client=user,
                        defaults={'tenant': tenant},
                    )
                else:
                    # Coach explicitly cleared: remove existing staff-client assignments for this client
                    StaffClientAssignment.all_objects.filter(client=user).delete()

            if 'gender' in profile_data and profile.gender != old_gender:
                try:
                    user.profile = profile
                    from apps.nutritionX.default_goals import ensure_default_nutrition_goals_for_user
                    ensure_default_nutrition_goals_for_user(user, update_if_default=True)
                except Exception:
                    pass
        
        return user

    @staticmethod
    @transaction.atomic
    def delete_user(user):
        """
        Handles user deletion with safety checks.
        In SaaS, often better to 'deactivate' rather than hard-delete.
        """
        # Safety: Ensure we don't accidentally delete the last Gym Owner
        if user.role == UserRole.GYM_OWNER:
            owner_count = User.objects.filter(tenant=user.tenant, role=UserRole.GYM_OWNER).count()
            if owner_count <= 1:
                raise ValidationError("Cannot delete the last Gym Owner. Transfer ownership first.")
        
        # Hard delete cascades to UserProfile and PendingRegistrations
        user.delete()
        return True

    @staticmethod
    @transaction.atomic
    def deactivate_user(user):
        """
        Deactivates a user account.
        - Sets is_active = False and lifecycle_status = INACTIVE.
        - Cancels active bookings and refunds credits if the user is a client.
        - Triggers waitlist promotion.
        - Blacklists all outstanding JWT tokens for this user.
        """
        import logging
        from apps.users.models import ClientLifecycleStatus
        from apps.scheduling.models import Booking, Package
        from apps.scheduling.tasks import process_waitlist_promotion_job

        logger = logging.getLogger(__name__)

        user.is_active = False
        user.lifecycle_status = ClientLifecycleStatus.INACTIVE
        user.save(update_fields=['is_active', 'lifecycle_status'])

        active_bookings = Booking.objects.filter(client=user, status='booked').select_for_update()
        cancelled_count = active_bookings.count()

        now = timezone.now()
        for booking in active_bookings:
            booking.status = 'cancelled'
            booking.is_late_cancel = False
            booking.cancelled_at = now
            booking.cancellation_reason = 'User account deactivated'
            booking.save(update_fields=['status', 'is_late_cancel', 'cancelled_at', 'cancellation_reason'])

            # Refund credit if a package was used
            if booking.credit_source:
                pkg = Package.objects.select_for_update().get(id=booking.credit_source.id)
                pkg.credits_remaining += 1
                pkg.save(update_fields=['credits_remaining'])

            # Trigger waitlist promotion
            try:
                process_waitlist_promotion_job.delay(str(booking.session.id))
            except Exception:
                pass

        # Invalidate all outstanding JWT tokens for this user
        try:
            from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken
            for token in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=token)
        except Exception as e:
            logger.warning(f"Failed to blacklist tokens for user {user.id}: {e}")

        return cancelled_count

    @staticmethod
    @transaction.atomic
    def activate_user(user):
        """
        Activates a user account.
        - Sets is_active = True and lifecycle_status = ACTIVE.
        - Sets reactivated_at to current timestamp.
        """
        from apps.users.models import ClientLifecycleStatus

        user.is_active = True
        user.lifecycle_status = ClientLifecycleStatus.ACTIVE
        user.reactivated_at = timezone.now()
        user.save(update_fields=['is_active', 'lifecycle_status', 'reactivated_at'])
        return user


class AuthService:
    """
    Centralized Authentication Logic.
    """

    @staticmethod
    def create_pending_registration(validated_data: dict, files=None):
        """
        Step 1: Store registration data temporarily.
        """
        email = validated_data["email"]
        tenant = validated_data["tenant"] # This is the resolved Tenant instance
        
        # Security: Hash password immediately
        password_hash = make_password(validated_data["password"])

        # Update or Create Pending Record
        # If user retries registration before verifying, we update the existing pending record
        defaults = {
            "password_hash": password_hash,
            "role": validated_data["role"],
            "tenant": tenant,
            # Basic Profile
            "nickname": validated_data.get("nickname", ""),
            "bio": validated_data.get("bio", ""),
            # Personal Information
            "first_name": validated_data.get("first_name", ""),
            "last_name": validated_data.get("last_name", ""),
            "phone_number": validated_data.get("phone_number", ""),
            "date_of_birth": validated_data.get("date_of_birth"),
            "gender": validated_data.get("gender", ""),
            "height": validated_data.get("height"),
            "weight": validated_data.get("weight"),
            "height_unit": validated_data.get("height_unit", ""),
            "weight_unit": validated_data.get("weight_unit", ""),
            "date_unit": validated_data.get("date_unit", ""),
            "level": validated_data.get("level", "RX1"),
            # Address Information
            "address": validated_data.get("address", ""),
            "city": validated_data.get("city", ""),
            "country": validated_data.get("country", ""),
            "postal_code": validated_data.get("postal_code", ""),
            # Emergency Contact
            "emergency_contact_name": validated_data.get("emergency_contact_name", ""),
            "emergency_contact_phone": validated_data.get("emergency_contact_phone", ""),
            # Referral Code
            "referral_code": validated_data.get("referral_code"),
        }

        # Handle Image if present
        if files and 'profile_image' in files:
            defaults['profile_image'] = files['profile_image']

        PendingRegistration.objects.update_or_create(
            email=email,
            defaults=defaults
        )

    @staticmethod
    def create_email_otp(email: str, purpose: str) -> str:
        """
        Generates a 6-digit OTP and stores the hash.
        """
        # Logic: Don't allow registration OTP if user already exists
        if purpose == OTPPurpose.REGISTRATION and User.objects.filter(email=email).exists():
            raise serializers.ValidationError("This email is already registered.")

        # Rate Limiting (Cooldown)
        now = timezone.now()
        latest = EmailOTP.objects.filter(email=email, purpose=purpose).order_by("-created_at").first()
        cooldown = 60 # 60 seconds
        
        if latest and (now - latest.created_at).total_seconds() < cooldown:
            raise serializers.ValidationError(f"Please wait {cooldown} seconds before requesting a new code.")

        # Generate Code
        code = ''.join(str(secrets.randbelow(10)) for _ in range(6))
        otp_hash = EmailOTP.hash_code(code)
        expires_at = now + timedelta(seconds=300) # 5 minutes expiry

        EmailOTP.objects.create(
            email=email, 
            otp_hash=otp_hash, 
            purpose=purpose, 
            expires_at=expires_at
        )

        return code

    @staticmethod
    def send_email_otp(email: str, code: str, purpose: str, platform_name: str = None):
        """Send OTP email to user, called explicitly once."""
        is_registration = purpose == OTPPurpose.REGISTRATION
        resolved_platform = platform_name or getattr(settings, 'PLATFORM_NAME', 'FitVerx')
        subject = (
            f"{resolved_platform} – Verify Your Email" if is_registration
            else f"{resolved_platform} – Password Reset Code"
        )
        template = (
            "emails/registration_otp.html" if is_registration
            else "emails/password_reset_otp.html"
        )

        html_message = render_to_string(template, {
            "code": code,
            "platform_name": resolved_platform
        })
        msg = EmailMultiAlternatives(subject, strip_tags(html_message), settings.DEFAULT_FROM_EMAIL, [email])
        msg.attach_alternative(html_message, "text/html")
        msg.send(fail_silently=False)

    @staticmethod
    def build_password_setup_link(user: User, request=None) -> tuple:
        """
        Generates a single-use, time-limited password setup link using Django's
        default_token_generator (automatically invalidated once password is set).
        Returns (uid, token, setup_url).
        """
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uid = urlsafe_base64_encode(force_bytes(str(user.pk)))
        token = default_token_generator.make_token(user)

        custom_frontend_url = getattr(settings, 'PASSWORD_SETUP_URL', None)
        if custom_frontend_url:
            sep = '&' if '?' in custom_frontend_url else '?'
            setup_url = f"{custom_frontend_url.rstrip('/')}{sep}uid={uid}&token={token}"
        elif request is not None:
            setup_url = request.build_absolute_uri(f"/api/v1/users/auth/setup-password/?uid={uid}&token={token}")
        else:
            base = (
                getattr(settings, 'BACKEND_BASE_URL', None)
                or getattr(settings, 'SITE_URL', None)
                or 'https://api.fitverx.com'
            ).rstrip('/')
            setup_url = f"{base}/api/v1/users/auth/setup-password/?uid={uid}&token={token}"

        return uid, token, setup_url

    @classmethod
    def send_password_setup_email(cls, user: User, request=None, platform_name: str = None) -> str:
        """
        Sends an account activation email containing a direct clickable password setup link
        so newly created clients can set their password directly in the browser.
        Returns the generated setup URL.
        """
        _, _, setup_url = cls.build_password_setup_link(user, request=request)
        tenant_name = getattr(getattr(user, 'tenant', None), 'name', None)
        resolved_platform = platform_name or tenant_name or getattr(settings, 'PLATFORM_NAME', 'FitVerx')
        prof = getattr(user, 'profile', None)
        display_name = (
            getattr(prof, 'first_name', '') or user.first_name or user.email.split('@')[0]
        )

        subject = f"Set Up Your {resolved_platform} Password"
        html_message = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 560px; margin: 0 auto; padding: 28px; color: #111827;">
          <h2 style="margin: 0 0 12px; color: #111827;">Welcome to {resolved_platform}, {display_name}!</h2>
          <p style="line-height: 1.6; color: #374151;">
            Your member account has been created. Click the button below to set your password and activate your account so you can log in to the Client App:
          </p>
          <p style="margin: 28px 0; text-align: center;">
            <a href="{setup_url}" style="display: inline-block; background-color: #2563eb; color: #ffffff; text-decoration: none; font-weight: 600; padding: 14px 28px; border-radius: 8px;">
              Set Your Password
            </a>
          </p>
          <p style="font-size: 13px; color: #6b7280; word-break: break-all;">
            If the button doesn't work, copy and paste this link into your browser:<br/>
            <a href="{setup_url}" style="color: #2563eb;">{setup_url}</a>
          </p>
          <p style="font-size: 12px; color: #9ca3af; margin-top: 24px;">
            After setting your password, open the Client App and sign in with <strong>{user.email}</strong> and your new password.
          </p>
        </div>
        """
        msg = EmailMultiAlternatives(subject, strip_tags(html_message), settings.DEFAULT_FROM_EMAIL, [user.email])
        msg.attach_alternative(html_message, "text/html")
        msg.send(fail_silently=False)
        return setup_url

    @staticmethod
    def validate_password_setup_token(uid: str, token: str):
        """Returns the User if (uid, token) is valid, else None."""
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_str
        from django.utils.http import urlsafe_base64_decode

        if not uid or not token:
            return None
        try:
            user_id = force_str(urlsafe_base64_decode(uid))
            user = User.objects.select_related('tenant', 'profile').filter(pk=user_id).first()
        except Exception:
            return None
        if not user:
            return None
        if not default_token_generator.check_token(user, token):
            return None
        return user

    @staticmethod
    def validate_password_complexity(password: str) -> list:
        """
        Enforces password complexity rules:
        - Minimum 8 characters
        - At least one uppercase letter (A-Z)
        - At least one number (0-9)
        - At least one special character (non-alphanumeric, non-whitespace)
        """
        import re
        pw = password or ""
        errors = []
        if len(pw) < 8:
            errors.append("Password must be at least 8 characters long.")
        if not re.search(r'[A-Z]', pw):
            errors.append("Password must contain at least one uppercase letter.")
        if not re.search(r'[0-9]', pw):
            errors.append("Password must contain at least one number.")
        if not re.search(r'[^A-Za-z0-9\s]', pw):
            errors.append("Password must contain at least one special character.")
        return errors

    @classmethod
    def complete_password_setup(cls, uid: str, token: str, new_password: str, confirm_password=None) -> User:
        user = cls.validate_password_setup_token(uid, token)
        if not user:
            raise serializers.ValidationError({"token": ["This password setup link is invalid or has expired."]})

        errors = {}
        new_pw_errors = cls.validate_password_complexity(new_password)
        if new_pw_errors:
            errors["new_password"] = new_pw_errors

        if confirm_password is not None:
            confirm_str = str(confirm_password)
            confirm_pw_errors = cls.validate_password_complexity(confirm_str)
            if confirm_str != (new_password or ""):
                confirm_pw_errors.append("Passwords do not match.")
            if confirm_pw_errors:
                errors["confirm_password"] = confirm_pw_errors

        if errors:
            raise serializers.ValidationError(errors)

        user.set_password(new_password)
        user.is_active = True
        user.save(update_fields=['password', 'is_active'])
        return user

    @staticmethod
    def verify_email_otp(email: str, code: str, purpose: str, request=None):
        now = timezone.now()
        otp = EmailOTP.objects.filter(
            email=email, purpose=purpose, used=False, expires_at__gte=now
        ).order_by("-created_at").first()

        if not otp:
            raise serializers.ValidationError({"otp": "Invalid or expired OTP."})

        if otp.attempts >= 5:
            otp.used = True
            otp.save(update_fields=['used'])
            raise serializers.ValidationError({"otp": "Maximum verification attempts exceeded. Please request a new code."})

        if not otp.check_code(code):
            otp.attempts += 1
            if otp.attempts >= 5:
                otp.used = True
                otp.save(update_fields=['attempts', 'used'])
                raise serializers.ValidationError({"otp": "Maximum verification attempts exceeded. Please request a new code."})
            otp.save(update_fields=['attempts'])
            raise serializers.ValidationError({"otp": "Invalid code."})

        with transaction.atomic():
            locked_otp = EmailOTP.objects.select_for_update().filter(id=otp.id, used=False).first()
            if not locked_otp:
                raise serializers.ValidationError({"otp": "OTP already used."})
            locked_otp.used = True
            locked_otp.save(update_fields=['used'])
            return True

    @staticmethod
    @transaction.atomic
    def finalize_registration(email: str) -> User: # type: ignore
        """
        Step 2: Move data from PendingRegistration to User + UserProfile.
        """
        try:
            pending = PendingRegistration.objects.select_related('tenant').get(email=email)
        except PendingRegistration.DoesNotExist:
            raise serializers.ValidationError("Registration session expired or invalid.")

        # 1. Create User (Strict Tenant Isolation)
        user = User.objects.create(
            email=pending.email,
            password=pending.password_hash, # Already hashed
            role=pending.role,
            tenant=pending.tenant, # Crucial: Link to Tenant
            is_active=True,
            # We assume email is verified because they passed OTP
            # is_email_verified=True (Add this field to User model if you strictly need it)
        )

        # 2. Create/Update Profile with all fields from PendingRegistration
        # Note: User creation signal might create an empty profile, so we update it.
        profile, created = UserProfile.objects.get_or_create(user=user)
        
        # Basic Profile
        profile.nickname = pending.nickname
        profile.bio = pending.bio
        
        # Personal Information
        profile.first_name = pending.first_name
        profile.last_name = pending.last_name
        profile.phone_number = pending.phone_number
        profile.date_of_birth = pending.date_of_birth
        profile.gender = pending.gender
        profile.height = pending.height
        profile.weight = pending.weight
        profile.height_unit = pending.height_unit
        profile.weight_unit = pending.weight_unit
        profile.date_unit = pending.date_unit
        profile.level = pending.level
        
        # Address Information
        profile.address = pending.address
        profile.city = pending.city
        profile.country = pending.country
        profile.postal_code = pending.postal_code
        
        # Emergency Contact
        profile.emergency_contact_name = pending.emergency_contact_name
        profile.emergency_contact_phone = pending.emergency_contact_phone
        
        # Move Image: Assign the file object from Pending to Profile
        if pending.profile_image:
            profile.profile_image.save(pending.profile_image.name, pending.profile_image, save=False)
        
        profile.save()

        # Ensure default Male/Female nutrition goals for newly verified users
        try:
            from apps.nutritionX.default_goals import ensure_default_nutrition_goals_for_user
            ensure_default_nutrition_goals_for_user(user)
        except Exception as e:
            import logging
            logging.getLogger(__name__).warning(f"Failed to seed default nutrition goals for verified user {user.id}: {e}")

        if user.role == UserRole.GYM_MANAGER and user.tenant:
            from apps.users.permission_service import PermissionService
            PermissionService.get_or_create_policy(manager=user, tenant=user.tenant)

        # 3. Cleanup & referral completion
        referral_code = pending.referral_code
        pending.delete()

        try:
            from apps.rewards.referral_service import ReferralService
            ReferralService.get_or_create_referral_code(user)
            ReferralService.check_and_complete_pending_referrals_for_user(user, referral_code=referral_code)
        except Exception as e:
            logger.warning(f"Failed to process referral for verified user {user.id}: {e}")

        # Trigger Day 0 Onboarding Email for newly verified clients
        if user.role == UserRole.CLIENT and user.tenant:
            try:
                from apps.retention.tasks import trigger_day_zero_onboarding_email_task
                transaction.on_commit(
                    lambda tid=str(user.tenant.id), uid=str(user.id): trigger_day_zero_onboarding_email_task.delay(tid, uid)
                )
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Failed to enqueue Day 0 onboarding email for verified user {user.id}: {e}")

        return user
    
    @staticmethod
    @transaction.atomic
    def change_password(user, new_password):
        """
        Updates the user's password and handles security side effects.
        """
        user.set_password(new_password)
        user.save()
        
        # Optional: Invalidate tokens if rotation/blacklisting is enabled
        # Optional: AuthService.send_security_notification(user.email, "password_change")
        
        return user
        