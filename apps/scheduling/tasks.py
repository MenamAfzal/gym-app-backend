from celery import shared_task
from django.utils import timezone
from datetime import timedelta
from django.db import transaction, models
import logging

from .models import (
    ClassSession, Booking, Waitlist, SubstituteRequest, Package,
    Location, StaffLocation
)
from apps.users.models import User, UserRole

logger = logging.getLogger(__name__)


@shared_task
def process_waitlist_promotion_job(session_id):
    """
    Event-triggered task. Also runs as a sweep periodically.
    Offers the open spot to the next waiting client on the waitlist.
    """
    logger.info(f"Running WaitlistPromotionJob for session {session_id}...")
    now = timezone.now()

    try:
        session = ClassSession.all_objects.get(id=session_id)
    except ClassSession.DoesNotExist:
        logger.error(f"ClassSession {session_id} not found.")
        return

    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    token = set_current_tenant(session.tenant)
    try:
        with transaction.atomic():
            # Sweep expired waitlist offers on this session
            expired_offers = Waitlist.objects.select_for_update().filter(
                session=session,
                status='offered',
                expires_at__lte=now
            )
            for offer in expired_offers:
                offer.status = 'expired'
                offer.save()
                logger.info(f"Waitlist offer expired for client {offer.client.email} on session {session_id}")

            session_locked = ClassSession.objects.select_for_update().get(id=session.id)
            if session_locked.status != 'scheduled':
                return

            # Check current booked count
            current_booked = session_locked.bookings.filter(status='booked').count()
            available_spots = session_locked.capacity - current_booked

            # Check if there are active offers currently pending (status='offered')
            pending_offers = session_locked.waitlists.filter(status='offered').count()
            net_available = available_spots - pending_offers

            if net_available <= 0:
                logger.info(f"No net available capacity for promotion on session {session_id}")
                return

            # Fetch the next waiting client
            next_waitlist = session_locked.waitlists.select_for_update().filter(
                status='waiting'
            ).order_by('position').first()

            if next_waitlist:
                next_waitlist.status = 'offered'
                next_waitlist.offered_at = now
                next_waitlist.expires_at = now + timedelta(hours=5)  # 5-hour offer window
                next_waitlist.save()

                # Enqueue offer notification
                from apps.notifications.services import NotificationService
                from apps.notifications.events import WaitlistOfferedEvent
                NotificationService.handle_event(WaitlistOfferedEvent(
                    tenant_id=next_waitlist.tenant_id,
                    recipient_id=next_waitlist.client_id,
                    entity_id=next_waitlist.id,
                    context_data={
                        'client_name': next_waitlist.client.profile.first_name if hasattr(next_waitlist.client, 'profile') else next_waitlist.client.email,
                        'class_name': session_locked.template.name,
                        'class_time': str(session_locked.start_at),
                    }
                ))
                logger.info(f"Promoted client {next_waitlist.client.email} to offered status for session {session_id}")
    finally:
        reset_current_tenant(token)


def _resolve_user_display_name(user, default_label: str = "your trainer") -> str:
    if not user:
        return default_label
    try:
        full_name = user.get_full_name() if hasattr(user, "get_full_name") else ""
        if full_name and full_name != getattr(user, "email", ""):
            return full_name
        profile = getattr(user, "profile", None)
        if profile:
            prof_name = f"{profile.first_name or ''} {profile.last_name or ''}".strip()
            if prof_name:
                return prof_name
            if profile.nickname:
                return profile.nickname
    except Exception:
        pass
    return getattr(user, "email", None) or default_label


def _format_activity_datetime(dt) -> str:
    if not dt:
        return ""
    try:
        return dt.strftime('%A, %b %d at %I:%M %p UTC')
    except Exception:
        return str(dt)


def get_tenant_admin_recipients(tenant, location=None, exclude_user_ids=None) -> list:
    if not tenant:
        return []
    excluded = {str(uid) for uid in (exclude_user_ids or []) if uid}
    location_id = getattr(location, 'id', location)

    owners = list(
        User.objects.filter(
            tenant=tenant,
            role=UserRole.GYM_OWNER,
            is_active=True,
        )
    )
    managers_qs = User.objects.filter(
        tenant=tenant,
        role=UserRole.GYM_MANAGER,
        is_active=True,
    )
    if location_id:
        managers_qs = managers_qs.filter(
            models.Q(staff_locations__location_id=location_id)
            | models.Q(profile__primary_location_id=location_id)
            | models.Q(staff_locations__isnull=True)
        ).distinct()

    recipients = []
    seen = set()
    for user in owners + list(managers_qs):
        uid_str = str(user.id)
        if uid_str in excluded or uid_str in seen:
            continue
        seen.add(uid_str)
        recipients.append(user)
    return recipients


def _emit_activity_notification(
    *,
    tenant_id,
    recipient_id,
    event_type: str,
    title: str,
    body: str,
    notification_type: str,
    priority: str = 'NORMAL',
    entity_id=None,
    extra_payload: dict | None = None,
    idempotency_suffix: str = '',
) -> None:
    if not tenant_id or not recipient_id:
        return
    try:
        from apps.notifications.events import NotificationEvent
        from apps.notifications.services import NotificationService
        import uuid as uuid_cls

        suffix = idempotency_suffix or str(entity_id or uuid_cls.uuid4())
        idempotency_key = f"{event_type}:{recipient_id}:{suffix}"
        payload = {
            'title': title,
            'body': body,
            'notification_type': notification_type,
            'priority': priority,
            'activity_type': event_type,
            'idempotency_key': idempotency_key,
            **(extra_payload or {}),
        }
        NotificationService.handle_event(
            NotificationEvent(
                tenant_id=tenant_id,
                recipient_id=recipient_id,
                entity_id=entity_id,
                event_type=event_type,
                context_data=payload,
            )
        )
    except Exception as exc:
        logger.warning("Failed to emit activity notification %s to %s: %s", event_type, recipient_id, exc)


def notify_session_booking_activity(booking, *, action: str = 'booked', actor=None) -> None:
    try:
        session = getattr(booking, 'session', None)
        tenant = getattr(booking, 'tenant', None) or getattr(session, 'tenant', None)
        client = getattr(booking, 'client', None)
        if not session or not tenant or not client:
            return

        template = getattr(session, 'template', None)
        location = getattr(template, 'location', None)
        class_name = getattr(template, 'name', None) or 'Class Session'
        location_name = getattr(location, 'name', None) or ''
        room_name = getattr(getattr(session, 'room', None), 'name', None) or ''
        staff_user = getattr(session, 'staff', None)
        client_name = _resolve_user_display_name(client, default_label='A client')
        staff_name = _resolve_user_display_name(staff_user, default_label='Unassigned')
        time_str = _format_activity_datetime(getattr(session, 'start_at', None))
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'booking',
            'booking_id': str(booking.id),
            'session_id': str(session.id),
            'class_name': class_name,
            'class_time': time_str,
            'start_at': session.start_at.isoformat() if getattr(session, 'start_at', None) else '',
            'client_id': str(client.id),
            'client_name': client_name,
            'staff_id': str(staff_user.id) if staff_user else None,
            'staff_name': staff_name,
            'location_id': str(location.id) if location else None,
            'location_name': location_name,
            'room_name': room_name,
            'status': booking.status,
        }

        if action == 'booked':
            event_type = 'staff_booking_activity'
            staff_title = f"New Session Booking: {class_name}"
            staff_body = f"{client_name} booked your session '{class_name}' scheduled for {time_str}."
            admin_title = f"New Session Booking: {class_name}"
            admin_body = f"{client_name} booked '{class_name}' with {staff_name} for {time_str}."
        else:
            event_type = 'staff_booking_cancelled'
            reason = getattr(booking, 'cancellation_reason', '') or ''
            reason_suffix = f" Reason: {reason}." if reason else ""
            staff_title = f"Session Booking Cancelled: {class_name}"
            staff_body = f"{client_name} cancelled their booking for your session '{class_name}' on {time_str}.{reason_suffix}"
            admin_title = f"Session Booking Cancelled: {class_name}"
            admin_body = f"{client_name} cancelled their booking for '{class_name}' with {staff_name} on {time_str}.{reason_suffix}"

        notified_ids = set()
        if staff_user and getattr(staff_user, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=staff_user.id,
                event_type=event_type,
                title=staff_title,
                body=staff_body,
                notification_type='BOOKING',
                priority='NORMAL',
                entity_id=booking.id,
                extra_payload={**base_payload, 'recipient_role': 'staff'},
                idempotency_suffix=f"{booking.id}:{action}:{stamp}",
            )
            notified_ids.add(str(staff_user.id))

        for admin_user in get_tenant_admin_recipients(tenant, location=location, exclude_user_ids=notified_ids):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type=event_type,
                title=admin_title,
                body=admin_body,
                notification_type='BOOKING',
                priority='NORMAL',
                entity_id=booking.id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"{booking.id}:{action}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_session_booking_activity: %s", exc)


def notify_appointment_booking_activity(appointment, *, action: str = 'booked', is_early_cancel: bool = True) -> None:
    try:
        tenant = getattr(appointment, 'tenant', None)
        client = getattr(appointment, 'client', None)
        provider = getattr(appointment, 'provider', None)
        location = getattr(appointment, 'location', None)
        if not tenant or not client:
            return

        client_name = _resolve_user_display_name(client, default_label='A client')
        provider_name = _resolve_user_display_name(provider, default_label='Staff')
        location_name = getattr(location, 'name', None) or ''
        time_str = _format_activity_datetime(getattr(appointment, 'start_at', None))
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'appointment',
            'appointment_id': str(appointment.id),
            'start_at': appointment.start_at.isoformat() if getattr(appointment, 'start_at', None) else '',
            'end_at': appointment.end_at.isoformat() if getattr(appointment, 'end_at', None) else '',
            'appointment_time': time_str,
            'client_id': str(client.id),
            'client_name': client_name,
            'provider_id': str(provider.id) if provider else None,
            'provider_name': provider_name,
            'staff_id': str(provider.id) if provider else None,
            'staff_name': provider_name,
            'location_id': str(location.id) if location else None,
            'location_name': location_name,
            'status': appointment.status,
        }

        if action == 'booked':
            event_type = 'staff_appointment_booked'
            priority = 'NORMAL'
            staff_title = "New Appointment Booked"
            staff_body = f"{client_name} booked an appointment with you for {time_str}."
            admin_title = "New Appointment Booked"
            admin_body = f"{client_name} booked an appointment with {provider_name} for {time_str}."
        else:
            event_type = 'staff_appointment_cancelled'
            priority = 'HIGH'
            staff_title = "Appointment Cancelled"
            staff_body = f"Your appointment with {client_name} on {time_str} has been cancelled."
            admin_title = "Appointment Cancelled"
            admin_body = f"The appointment between {client_name} and {provider_name} on {time_str} has been cancelled."

        notified_ids = set()
        if provider and getattr(provider, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=provider.id,
                event_type=event_type,
                title=staff_title,
                body=staff_body,
                notification_type='APPOINTMENT',
                priority=priority,
                entity_id=appointment.id,
                extra_payload={**base_payload, 'recipient_role': 'staff'},
                idempotency_suffix=f"{appointment.id}:{action}:{stamp}",
            )
            notified_ids.add(str(provider.id))

        for admin_user in get_tenant_admin_recipients(tenant, location=location, exclude_user_ids=notified_ids):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type=event_type,
                title=admin_title,
                body=admin_body,
                notification_type='APPOINTMENT',
                priority=priority,
                entity_id=appointment.id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"{appointment.id}:{action}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_appointment_booking_activity: %s", exc)


def notify_staff_availability_activity(
    *,
    tenant,
    staff,
    weekday_or_date: str,
    start_time,
    end_time,
    is_blackout: bool,
    action: str = 'created',
    location=None,
    actor=None,
    entity_id=None,
) -> None:
    try:
        if not tenant or not staff:
            return
        staff_name = _resolve_user_display_name(staff, default_label=getattr(staff, 'email', 'Staff member'))
        actor_name = _resolve_user_display_name(actor, default_label=staff_name) if actor else staff_name
        location_name = getattr(location, 'name', None) or 'All Locations'
        window_str = f"{weekday_or_date} ({start_time} - {end_time})"
        stamp = timezone.now().isoformat()

        if is_blackout:
            event_type = 'staff_unavailable_marked'
            priority = 'HIGH'
            if action == 'deleted':
                title = f"Staff Unavailability Removed: {staff_name}"
                body = f"{actor_name} removed unavailability for {staff_name} on {window_str} ({location_name})."
            elif action == 'updated':
                title = f"Staff Unavailability Updated: {staff_name}"
                body = f"{actor_name} updated unavailability for {staff_name} to {window_str} ({location_name})."
            else:
                title = f"Staff Marked Unavailable: {staff_name}"
                body = f"{staff_name} has been marked unavailable for {window_str} ({location_name})."
        else:
            event_type = 'staff_availability_changed'
            priority = 'NORMAL'
            if action == 'deleted':
                title = f"Staff Working Hours Removed: {staff_name}"
                body = f"{actor_name} removed working hours for {staff_name} on {window_str} ({location_name})."
            elif action == 'updated':
                title = f"Staff Working Hours Updated: {staff_name}"
                body = f"{actor_name} updated working hours for {staff_name} to {window_str} ({location_name})."
            else:
                title = f"Staff Working Hours Added: {staff_name}"
                body = f"{actor_name} added working hours for {staff_name} on {window_str} ({location_name})."

        base_payload = {
            'entity_type': 'staff_availability',
            'availability_id': str(entity_id) if entity_id else None,
            'staff_id': str(staff.id),
            'staff_name': staff_name,
            'actor_id': str(actor.id) if actor else str(staff.id),
            'actor_name': actor_name,
            'weekday_or_date': str(weekday_or_date),
            'start_time': str(start_time),
            'end_time': str(end_time),
            'is_blackout': bool(is_blackout),
            'action': action,
            'location_id': str(location.id) if location else None,
            'location_name': location_name,
        }

        notified_ids = set()
        for admin_user in get_tenant_admin_recipients(tenant, location=location):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type=event_type,
                title=title,
                body=body,
                notification_type='SYSTEM',
                priority=priority,
                entity_id=entity_id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"{staff.id}:{action}:{stamp}",
            )
            notified_ids.add(str(admin_user.id))

        if actor and actor.id != staff.id and str(staff.id) not in notified_ids and getattr(staff, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=staff.id,
                event_type=event_type,
                title=title,
                body=body,
                notification_type='SYSTEM',
                priority=priority,
                entity_id=entity_id,
                extra_payload={**base_payload, 'recipient_role': 'staff'},
                idempotency_suffix=f"{staff.id}:{action}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_staff_availability_activity: %s", exc)


def notify_substitute_activity(sub_req, *, action: str = 'requested', actor=None) -> None:
    try:
        session = getattr(sub_req, 'session', None)
        tenant = getattr(sub_req, 'tenant', None) or getattr(session, 'tenant', None)
        if not session or not tenant:
            return

        template = getattr(session, 'template', None)
        location = getattr(template, 'location', None)
        class_name = getattr(template, 'name', None) or 'Class Session'
        location_name = getattr(location, 'name', None) or ''
        time_str = _format_activity_datetime(getattr(session, 'start_at', None))
        requested_by = getattr(sub_req, 'requested_by_staff', None)
        accepted_by = getattr(sub_req, 'accepted_by_staff', None)
        requester_name = _resolve_user_display_name(requested_by, default_label='Staff member')
        substitute_name = _resolve_user_display_name(accepted_by, default_label='Substitute trainer')
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'substitute_request',
            'substitute_request_id': str(sub_req.id),
            'session_id': str(session.id),
            'class_name': class_name,
            'class_time': time_str,
            'start_at': session.start_at.isoformat() if getattr(session, 'start_at', None) else '',
            'requested_by_id': str(requested_by.id) if requested_by else None,
            'requested_by_name': requester_name,
            'accepted_by_id': str(accepted_by.id) if accepted_by else None,
            'accepted_by_name': substitute_name if accepted_by else None,
            'location_id': str(location.id) if location else None,
            'location_name': location_name,
            'status': sub_req.status,
        }

        if action == 'requested':
            title = f"Substitute Required: {class_name}"
            body = f"{requester_name} requested a substitute for '{class_name}' on {time_str} ({location_name})."
            for admin_user in get_tenant_admin_recipients(tenant, location=location):
                _emit_activity_notification(
                    tenant_id=tenant.id,
                    recipient_id=admin_user.id,
                    event_type='substitute_request_created',
                    title=title,
                    body=body,
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=sub_req.id,
                    extra_payload={**base_payload, 'recipient_role': 'admin'},
                    idempotency_suffix=f"{sub_req.id}:requested:{stamp}",
                )
        elif action == 'assigned':
            title = f"Substitute Assigned: {class_name}"
            admin_body = f"{substitute_name} is now covering '{class_name}' for {requester_name} on {time_str}."
            notified_ids = set()

            if requested_by and getattr(requested_by, 'is_active', True):
                _emit_activity_notification(
                    tenant_id=tenant.id,
                    recipient_id=requested_by.id,
                    event_type='substitute_assigned',
                    title=title,
                    body=f"{substitute_name} has been assigned to cover your session '{class_name}' on {time_str}.",
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=sub_req.id,
                    extra_payload={**base_payload, 'recipient_role': 'requesting_staff'},
                    idempotency_suffix=f"{sub_req.id}:assigned:{stamp}",
                )
                notified_ids.add(str(requested_by.id))

            if accepted_by and getattr(accepted_by, 'is_active', True) and str(accepted_by.id) not in notified_ids:
                _emit_activity_notification(
                    tenant_id=tenant.id,
                    recipient_id=accepted_by.id,
                    event_type='substitute_assigned',
                    title=title,
                    body=f"You have been assigned to cover '{class_name}' for {requester_name} on {time_str}.",
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=sub_req.id,
                    extra_payload={**base_payload, 'recipient_role': 'substitute_staff'},
                    idempotency_suffix=f"{sub_req.id}:assigned:{stamp}",
                )
                notified_ids.add(str(accepted_by.id))

            for admin_user in get_tenant_admin_recipients(tenant, location=location, exclude_user_ids=notified_ids):
                _emit_activity_notification(
                    tenant_id=tenant.id,
                    recipient_id=admin_user.id,
                    event_type='substitute_assigned',
                    title=title,
                    body=admin_body,
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=sub_req.id,
                    extra_payload={**base_payload, 'recipient_role': 'admin'},
                    idempotency_suffix=f"{sub_req.id}:assigned:{stamp}",
                )
    except Exception as exc:
        logger.warning("Failed in notify_substitute_activity: %s", exc)


def notify_event_enrollment_activity(enrollment, *, action: str = 'registered') -> None:
    try:
        event = getattr(enrollment, 'event', None)
        tenant = getattr(enrollment, 'tenant', None) or getattr(event, 'tenant', None)
        client = getattr(enrollment, 'client', None)
        if not event or not tenant or not client:
            return

        location = getattr(event, 'location', None)
        instructor = getattr(event, 'primary_instructor', None)
        client_name = _resolve_user_display_name(client, default_label='A client')
        instructor_name = _resolve_user_display_name(instructor, default_label='Unassigned')
        time_str = _format_activity_datetime(getattr(event, 'start_at', None))
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'event_enrollment',
            'enrollment_id': str(enrollment.id),
            'event_id': str(event.id),
            'event_title': event.title,
            'start_at': event.start_at.isoformat() if getattr(event, 'start_at', None) else '',
            'client_id': str(client.id),
            'client_name': client_name,
            'staff_id': str(instructor.id) if instructor else None,
            'staff_name': instructor_name,
            'location_id': str(location.id) if location else None,
            'location_name': getattr(location, 'name', '') if location else '',
            'status': enrollment.status,
        }

        if action == 'cancelled':
            title = f"Event Cancellation: {event.title}"
            staff_body = f"{client_name} cancelled their enrollment for your event '{event.title}' on {time_str}."
            admin_body = f"{client_name} cancelled their enrollment for '{event.title}' ({time_str})."
        else:
            label = 'Waitlisted' if action == 'waitlisted' else 'Enrolled'
            title = f"Event {label}: {event.title}"
            staff_body = f"{client_name} {action} for your event '{event.title}' on {time_str}."
            admin_body = f"{client_name} {action} for '{event.title}' with {instructor_name} on {time_str}."

        notified_ids = set()
        if instructor and getattr(instructor, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=instructor.id,
                event_type='event_enrollment_activity',
                title=title,
                body=staff_body,
                notification_type='BOOKING',
                priority='NORMAL',
                entity_id=enrollment.id,
                extra_payload={**base_payload, 'recipient_role': 'staff'},
                idempotency_suffix=f"{enrollment.id}:{action}:{stamp}",
            )
            notified_ids.add(str(instructor.id))

        for admin_user in get_tenant_admin_recipients(tenant, location=location, exclude_user_ids=notified_ids):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type='event_enrollment_activity',
                title=title,
                body=admin_body,
                notification_type='BOOKING',
                priority='NORMAL',
                entity_id=enrollment.id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"{enrollment.id}:{action}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_event_enrollment_activity: %s", exc)


def notify_event_session_substitute(event_session, *, old_instructor=None, new_instructor=None) -> None:
    try:
        event = getattr(event_session, 'event', None)
        tenant = getattr(event_session, 'tenant', None) or getattr(event, 'tenant', None)
        if not event or not tenant or not new_instructor:
            return

        location = getattr(event, 'location', None)
        session_label = event_session.title or f"{event.title} (Session {event_session.session_number})"
        time_str = _format_activity_datetime(event_session.start_at)
        old_name = _resolve_user_display_name(old_instructor, default_label='Previous instructor') if old_instructor else 'Unassigned'
        new_name = _resolve_user_display_name(new_instructor, default_label='Substitute instructor')
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'event_session',
            'event_id': str(event.id),
            'event_session_id': str(event_session.id),
            'event_title': event.title,
            'session_title': session_label,
            'start_at': event_session.start_at.isoformat() if event_session.start_at else '',
            'old_instructor_id': str(old_instructor.id) if old_instructor else None,
            'old_instructor_name': old_name,
            'new_instructor_id': str(new_instructor.id),
            'new_instructor_name': new_name,
            'location_id': str(location.id) if location else None,
            'location_name': getattr(location, 'name', '') if location else '',
        }

        title = f"Event Substitute Assigned: {session_label}"
        notified_ids = set()

        if getattr(new_instructor, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=new_instructor.id,
                event_type='substitute_assigned',
                title=title,
                body=f"You have been assigned to cover event session '{session_label}' on {time_str}.",
                notification_type='CLASS',
                priority='HIGH',
                entity_id=event_session.id,
                extra_payload={**base_payload, 'recipient_role': 'substitute_staff'},
                idempotency_suffix=f"event_sub:{event_session.id}:{stamp}",
            )
            notified_ids.add(str(new_instructor.id))

        if old_instructor and old_instructor.id != new_instructor.id and getattr(old_instructor, 'is_active', True):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=old_instructor.id,
                event_type='substitute_assigned',
                title=title,
                body=f"{new_name} has been assigned to cover your event session '{session_label}' on {time_str}.",
                notification_type='CLASS',
                priority='HIGH',
                entity_id=event_session.id,
                extra_payload={**base_payload, 'recipient_role': 'previous_staff'},
                idempotency_suffix=f"event_sub:{event_session.id}:{stamp}",
            )
            notified_ids.add(str(old_instructor.id))

        for admin_user in get_tenant_admin_recipients(tenant, location=location, exclude_user_ids=notified_ids):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type='substitute_assigned',
                title=title,
                body=f"{new_name} replaced {old_name} for event session '{session_label}' on {time_str}.",
                notification_type='CLASS',
                priority='HIGH',
                entity_id=event_session.id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"event_sub:{event_session.id}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_event_session_substitute: %s", exc)


def notify_waitlist_request_activity(waitlist) -> None:
    try:
        session = getattr(waitlist, 'session', None)
        tenant = getattr(waitlist, 'tenant', None) or getattr(session, 'tenant', None)
        client = getattr(waitlist, 'client', None)
        if not session or not tenant or not client:
            return

        template = getattr(session, 'template', None)
        location = getattr(template, 'location', None)
        class_name = getattr(template, 'name', None) or 'Class Session'
        location_name = getattr(location, 'name', None) or ''
        client_name = _resolve_user_display_name(client, default_label='A client')
        time_str = _format_activity_datetime(getattr(session, 'start_at', None))
        stamp = timezone.now().isoformat()

        base_payload = {
            'entity_type': 'waitlist',
            'waitlist_id': str(waitlist.id),
            'session_id': str(session.id),
            'class_name': class_name,
            'class_time': time_str,
            'start_at': session.start_at.isoformat() if getattr(session, 'start_at', None) else '',
            'client_id': str(client.id),
            'client_name': client_name,
            'position': waitlist.position,
            'status': waitlist.status,
            'location_id': str(location.id) if location else None,
            'location_name': location_name,
        }

        title = f"New Waitlist Request: {class_name}"
        body = f"{client_name} joined the waitlist (#{waitlist.position}) for '{class_name}' on {time_str}. Review to add manually or allow automatic promotion."

        for admin_user in get_tenant_admin_recipients(tenant, location=location):
            _emit_activity_notification(
                tenant_id=tenant.id,
                recipient_id=admin_user.id,
                event_type='waitlist_request_created',
                title=title,
                body=body,
                notification_type='WAITLIST',
                priority='NORMAL',
                entity_id=waitlist.id,
                extra_payload={**base_payload, 'recipient_role': 'admin'},
                idempotency_suffix=f"waitlist_req:{waitlist.id}:{stamp}",
            )
    except Exception as exc:
        logger.warning("Failed in notify_waitlist_request_activity: %s", exc)


def notify_free_credits_granted(grants, *, client, tenant, granted_by=None) -> None:
    try:
        if not grants or not client or not tenant:
            return
        cat_labels = {'sessions': 'Sessions', 'appointments': 'Appointments', 'events': 'Events'}
        summary_parts = []
        grants_payload = []
        all_categories = []

        for g in grants:
            cats = [cat_labels.get(c, c.title()) for c in (g.categories or [])]
            for c in (g.categories or []):
                if c not in all_categories:
                    all_categories.append(c)
            sub_bals = list(g.subtype_balances.all()) if hasattr(g, 'subtype_balances') else []
            subtype_desc = ''
            if 'sessions' in (g.categories or []):
                if sub_bals:
                    parts = [
                        f"{sb.class_subtype.name}: {sb.credits_granted}"
                        for sb in sub_bals
                        if sb.class_subtype
                    ]
                    if parts:
                        subtype_desc = f" ({', '.join(parts)})"
                elif getattr(g, 'class_subtype', None):
                    subtype_desc = f" ({g.class_subtype.name})"
                else:
                    subtype_desc = " (All Subtypes)"
            cats_text = ', '.join(cats) + subtype_desc
            exp_text = g.expires_at.strftime('%b %d, %Y')
            loc_text = f"Valid at {g.location.name} only" if g.location else "Valid at all gym locations"
            lim_parts = [loc_text]
            if g.limitations:
                lim_parts.append(g.limitations.strip())
            limitations_text = '. '.join(lim_parts)
            summary_parts.append(
                f"{g.credits_granted} free credit(s) for {cats_text} (valid for {g.validity_days} day(s) until {exp_text}; {limitations_text})"
            )
            grants_payload.append({
                'grant_id': str(g.id),
                'categories': g.categories,
                'all_subtypes': g.all_subtypes,
                'class_subtype': str(g.class_subtype_id) if g.class_subtype_id else None,
                'class_subtype_name': g.class_subtype.name if getattr(g, 'class_subtype', None) else None,
                'subtype_balances': [
                    {
                        'class_subtype': str(sb.class_subtype_id),
                        'class_subtype_name': sb.class_subtype.name if sb.class_subtype else None,
                        'credits_granted': sb.credits_granted,
                        'credits_remaining': sb.credits_remaining,
                    }
                    for sb in sub_bals
                ],
                'credits_granted': g.credits_granted,
                'validity_days': g.validity_days,
                'expires_at': g.expires_at.isoformat(),
                'location_id': str(g.location_id) if g.location_id else None,
                'location_name': g.location.name if g.location else None,
                'limitations': limitations_text,
            })

        gym_name = getattr(tenant, 'name', '') or 'Your gym'
        title = "You Received Free Credits!"
        body = f"{gym_name} granted you: " + "; ".join(summary_parts) + "."
        stamp = timezone.now().isoformat()

        _emit_activity_notification(
            tenant_id=tenant.id,
            recipient_id=client.id,
            event_type='free_credits_granted',
            title=title,
            body=body,
            notification_type='GENERAL',
            priority='NORMAL',
            entity_id=grants[0].id,
            extra_payload={
                'entity_type': 'free_credit_grant',
                'categories': all_categories,
                'grants': grants_payload,
                'granted_by': _resolve_user_display_name(granted_by, default_label='Gym Admin') if granted_by else 'Gym Admin',
                'recipient_role': 'client',
            },
            idempotency_suffix=f"free_credits:{client.id}:{grants[0].id}:{stamp}",
        )
    except Exception as exc:
        logger.warning("Failed in notify_free_credits_granted: %s", exc)


def trigger_first_session_feedback_email(booking) -> bool:
    """
    Checks if `booking` is the client's FIRST attended/checked-in session in this gym (`tenant`).
    If so, triggers `FirstSessionCompletedEvent` (sending an automatic email asking the client
    about their experience with `trainer_name` in their first session at `gym_name`).
    """
    try:
        tenant = getattr(booking, "tenant", None)
        client = getattr(booking, "client", None)
        session = getattr(booking, "session", None)
        if not tenant or not client or not session:
            return False

        # Check if the client has any OTHER previously attended or checked-in bookings in this gym
        prior_attended_exists = (
            Booking.all_objects.filter(
                tenant=tenant,
                client=client,
                status__in=["checked_in", "attended"],
            )
            .exclude(id=booking.id)
            .exists()
        )
        if prior_attended_exists:
            return False

        client_name = _resolve_user_display_name(client, default_label="there")
        trainer_user = getattr(session, "staff", None)
        trainer_name = _resolve_user_display_name(trainer_user, default_label="your trainer")
        gym_name = getattr(tenant, "name", None) or "our gym"
        template = getattr(session, "template", None)
        class_name = getattr(template, "name", None) or "your session"

        title = f"How was your first session with {trainer_name} at {gym_name}?"
        body = (
            f"Hi {client_name},\n\n"
            f"Congratulations on completing your first session ({class_name}) in {gym_name}!\n\n"
            f"Since this was your first session with {trainer_name} in {gym_name}, we would love to hear from you — "
            f"how was your experience with {trainer_name} today?\n\n"
            f"Feel free to reply to this email and share your feedback. We're excited to have you training with us!\n\n"
            f"Best regards,\n"
            f"The {gym_name} Team"
        )

        from apps.notifications.events import FirstSessionCompletedEvent
        from apps.notifications.services import NotificationService

        NotificationService.handle_event(
            FirstSessionCompletedEvent(
                tenant_id=tenant.id,
                recipient_id=client.id,
                entity_id=booking.id,
                context_data={
                    "idempotency_key": f"first_session_completed:{tenant.id}:{client.id}",
                    "title": title,
                    "body": body,
                    "client_name": client_name,
                    "trainer_name": trainer_name,
                    "gym_name": gym_name,
                    "class_name": class_name,
                    "session_id": str(session.id),
                    "booking_id": str(booking.id),
                },
            )
        )
        return True
    except Exception as exc:
        logger.warning("Failed to trigger first session feedback email for booking %s: %s", getattr(booking, "id", None), exc)
        return False


def trigger_missed_session_email(booking) -> bool:
    """
    Triggers `SessionMissedEvent` (sending an automatic email to a client who missed their session / no_show).
    """
    try:
        tenant = getattr(booking, "tenant", None)
        client = getattr(booking, "client", None)
        session = getattr(booking, "session", None)
        if not tenant or not client or not session:
            return False

        client_name = _resolve_user_display_name(client, default_label="there")
        trainer_user = getattr(session, "staff", None)
        trainer_name = _resolve_user_display_name(trainer_user, default_label="your trainer")
        gym_name = getattr(tenant, "name", None) or "our gym"
        template = getattr(session, "template", None)
        class_name = getattr(template, "name", None) or "your session"

        title = f"We missed you at your session with {trainer_name} at {gym_name}"
        body = (
            f"Hi {client_name},\n\n"
            f"We missed you at your {class_name} session with {trainer_name} at {gym_name}!\n\n"
            f"We hope everything is okay. Whenever you're ready to get back on track, open the app or reply to this email "
            f"to book your next session with {trainer_name}.\n\n"
            f"We look forward to seeing you in {gym_name} soon!\n\n"
            f"Best regards,\n"
            f"The {gym_name} Team"
        )

        from apps.notifications.events import SessionMissedEvent
        from apps.notifications.services import NotificationService

        NotificationService.handle_event(
            SessionMissedEvent(
                tenant_id=tenant.id,
                recipient_id=client.id,
                entity_id=booking.id,
                context_data={
                    "idempotency_key": f"session_missed:{tenant.id}:{client.id}:{booking.id}",
                    "title": title,
                    "body": body,
                    "client_name": client_name,
                    "trainer_name": trainer_name,
                    "gym_name": gym_name,
                    "class_name": class_name,
                    "session_id": str(session.id),
                    "booking_id": str(booking.id),
                },
            )
        )
        return True
    except Exception as exc:
        logger.warning("Failed to trigger missed session email for booking %s: %s", getattr(booking, "id", None), exc)
        return False


@shared_task(name='scheduling.run_no_show_marking_job')
def run_no_show_marking_job():
    """
    Scheduled task. Checks sessions and appointments that have completed,
    updates their status to 'completed', marks missed bookings as no_show,
    and triggers first-session feedback and missed-session follow-up emails.
    """
    logger.info("Running NoShowMarkingJob...")
    now = timezone.now()
    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    from .models import Appointment

    # 1. Process Class Sessions
    sessions = ClassSession.all_objects.filter(
        models.Q(end_at__lte=now) | models.Q(end_at__isnull=True, start_at__lte=now)
    ).select_related('tenant', 'staff', 'template')

    for session in sessions:
        token = set_current_tenant(session.tenant)
        try:
            missed_bookings_to_notify = []
            attended_bookings_to_notify = []
            with transaction.atomic():
                if session.status == 'scheduled':
                    session.status = 'completed'
                    session.save(update_fields=['status'])

                attended_bookings = list(
                    Booking.objects.filter(
                        session=session,
                        status__in=['checked_in', 'attended'],
                    ).select_related('client', 'client__profile', 'tenant', 'session', 'session__staff', 'session__template')
                )
                attended_bookings_to_notify.extend(attended_bookings)

                bookings = Booking.objects.select_for_update().filter(
                    session=session,
                    status='booked',
                    checked_in_at__isnull=True
                ).select_related('client', 'client__profile', 'tenant', 'session', 'session__staff', 'session__template')
                for booking in bookings:
                    booking.status = 'no_show'
                    booking.no_show_at = now
                    booking.save(update_fields=['status', 'no_show_at'])
                    logger.info(f"Booking {booking.id} marked as no_show.")
                    missed_bookings_to_notify.append(booking)
                    try:
                        from apps.retention.tasks import recalculate_single_client_metrics
                        recalculate_single_client_metrics.delay(str(session.tenant_id), str(booking.client_id))
                    except Exception:
                        pass

            for attended_bk in attended_bookings_to_notify:
                trigger_first_session_feedback_email(attended_bk)

            for missed_bk in missed_bookings_to_notify:
                trigger_missed_session_email(missed_bk)
        finally:
            reset_current_tenant(token)

    # 2. Process Appointments
    Appointment.all_objects.filter(
        models.Q(status='scheduled') & (
            models.Q(end_at__lte=now) | models.Q(end_at__isnull=True, start_at__lte=now)
        )
    ).update(status='completed')


def cancel_session_bookings_and_refund(session, refund_credits: bool = True):
    """
    Iterates through all active (non-cancelled) bookings for a cancelled class session,
    updates their status to 'cancelled', and optionally refunds each booking's used
    credits back to the client's package or free credit grant.
    Returns (bookings_cancelled, bookings_refunded).
    """
    bookings_cancelled = 0
    bookings_refunded = 0
    with transaction.atomic():
        bookings = Booking.all_objects.select_for_update().filter(
            session=session
        ).exclude(status='cancelled')

        now = timezone.now()
        class_subtype = getattr(getattr(session, 'template', None), 'class_subtype', None)

        for booking in bookings:
            booking.status = 'cancelled'
            booking.is_late_cancel = False
            booking.cancelled_at = now
            booking.cancellation_reason = 'Class session cancelled by facility'
            booking.save()
            bookings_cancelled += 1

            if refund_credits:
                credits_to_refund = booking.credits_used or 1
                if booking.free_credit_grant_id:
                    from .services import refund_free_credit_grant
                    refund_free_credit_grant(
                        booking.free_credit_grant_id,
                        credits_to_refund,
                        class_subtype=class_subtype,
                    )
                    bookings_refunded += 1
                else:
                    pkg = None
                    if booking.credit_source_id:
                        pkg = (
                            Package.all_objects.select_for_update()
                            .select_related('package_type')
                            .filter(id=booking.credit_source_id)
                            .first()
                        )
                    if not pkg:
                        pkg = (
                            Package.all_objects.select_for_update()
                            .select_related('package_type')
                            .filter(client=booking.client, tenant=session.tenant)
                            .order_by('-purchased_at')
                            .first()
                        )
                    if pkg:
                        pkg.refund_entitlement(
                            'classes',
                            credits_to_refund,
                            class_subtype=class_subtype,
                        )
                        bookings_refunded += 1
                        logger.info(f"Refunded {credits_to_refund} credit(s) to package {pkg.id} for client {booking.client.email}")

            try:
                from apps.notifications.services import NotificationService
                from apps.notifications.events import SessionCancelledEvent
                client_name = booking.client.email
                if hasattr(booking.client, 'profile') and booking.client.profile and booking.client.profile.first_name:
                    client_name = booking.client.profile.first_name

                class_name = session.template.name if session.template else "Class"
                sess_body = (
                    f"Your class '{class_name}' has been cancelled. Your credits have been refunded."
                    if refund_credits
                    else f"Your class '{class_name}' has been cancelled."
                )
                import uuid as _uuid
                NotificationService.handle_event(SessionCancelledEvent(
                    tenant_id=booking.tenant_id,
                    recipient_id=booking.client_id,
                    entity_id=booking.id,
                    context_data={
                        'title': 'Class Cancelled',
                        'body': sess_body,
                        'client_name': client_name,
                        'class_name': class_name,
                        'class_time': str(session.start_at),
                        'refunded': bool(refund_credits),
                        'idempotency_key': f"session_cancelled:{booking.client_id}:{booking.id}:{_uuid.uuid4().hex}",
                    }
                ))
            except Exception as e:
                logger.warning(f"Failed to send cancellation notification for booking {booking.id}: {e}")

        if session.staff and getattr(session.staff, 'is_active', True) and session.tenant_id:
            class_name = session.template.name if session.template else "Class"
            time_str = _format_activity_datetime(session.start_at)
            _emit_activity_notification(
                tenant_id=session.tenant_id,
                recipient_id=session.staff.id,
                event_type='session_cancelled',
                title=f"Session Cancelled: {class_name}",
                body=f"Your scheduled session '{class_name}' on {time_str} has been cancelled.",
                notification_type='CLASS',
                priority='HIGH',
                entity_id=session.id,
                extra_payload={
                    'entity_type': 'session',
                    'session_id': str(session.id),
                    'class_name': class_name,
                    'class_time': time_str,
                    'recipient_role': 'staff',
                },
                idempotency_suffix=f"staff_cancelled:{session.id}",
            )
    return bookings_cancelled, bookings_refunded


@shared_task
def process_credit_refund_job(session_id):
    """
    Event-triggered task when a session is cancelled by the gym.
    Refunds all bookings associated with the session.
    """
    logger.info(f"Running CreditRefundJob for cancelled session {session_id}...")

    try:
        session = ClassSession.all_objects.get(id=session_id)
    except ClassSession.DoesNotExist:
        return

    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    token = set_current_tenant(session.tenant)
    try:
        cancel_session_bookings_and_refund(session)
    finally:
        reset_current_tenant(token)


def notify_session_rescheduled(session, *, old_start_at=None, old_staff=None, time_changed=False, trainer_changed=False):
    from apps.notifications.services import NotificationService
    from apps.notifications.events import SessionRescheduledEvent
    from .models import Booking

    class_name = session.template.name if (session.template and session.template.name) else "Class"
    new_time_str = session.start_at.strftime('%A, %b %d at %I:%M %p')
    old_time_str = old_start_at.strftime('%A, %b %d at %I:%M %p') if old_start_at else ""
    trainer_name = _resolve_user_display_name(session.staff, default_label="your instructor")
    old_trainer_name = _resolve_user_display_name(old_staff, default_label="previous instructor") if old_staff else ""

    if session.tenant_id:
        stamp = f"{session.id}:{session.start_at.isoformat()}:{session.staff_id}"
        if trainer_changed:
            if session.staff and getattr(session.staff, 'is_active', True):
                _emit_activity_notification(
                    tenant_id=session.tenant_id,
                    recipient_id=session.staff.id,
                    event_type='session_rescheduled',
                    title=f"Session Assigned: {class_name}",
                    body=f"You have been assigned to lead '{class_name}' on {new_time_str}.",
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=session.id,
                    extra_payload={
                        'entity_type': 'session',
                        'session_id': str(session.id),
                        'class_name': class_name,
                        'class_time': new_time_str,
                        'recipient_role': 'staff',
                    },
                    idempotency_suffix=f"assigned:{stamp}",
                )
            if old_staff and old_staff.id != getattr(session.staff, 'id', None) and getattr(old_staff, 'is_active', True):
                _emit_activity_notification(
                    tenant_id=session.tenant_id,
                    recipient_id=old_staff.id,
                    event_type='session_rescheduled',
                    title=f"Session Reassigned: {class_name}",
                    body=f"Your session '{class_name}' on {new_time_str} has been reassigned to {trainer_name}.",
                    notification_type='CLASS',
                    priority='HIGH',
                    entity_id=session.id,
                    extra_payload={
                        'entity_type': 'session',
                        'session_id': str(session.id),
                        'class_name': class_name,
                        'class_time': new_time_str,
                        'old_staff_name': old_trainer_name,
                        'new_staff_name': trainer_name,
                        'recipient_role': 'previous_staff',
                    },
                    idempotency_suffix=f"reassigned:{stamp}",
                )
        elif time_changed and session.staff and getattr(session.staff, 'is_active', True):
            _emit_activity_notification(
                tenant_id=session.tenant_id,
                recipient_id=session.staff.id,
                event_type='session_rescheduled',
                title=f"Session Rescheduled: {class_name}",
                body=f"Your session '{class_name}' has been moved to {new_time_str}.",
                notification_type='CLASS',
                priority='HIGH',
                entity_id=session.id,
                extra_payload={
                    'entity_type': 'session',
                    'session_id': str(session.id),
                    'class_name': class_name,
                    'class_time': new_time_str,
                    'old_time': old_time_str,
                    'recipient_role': 'staff',
                },
                idempotency_suffix=f"time_changed:{stamp}",
            )

    bookings = Booking.all_objects.filter(
        session=session,
        status='booked'
    ).select_related('client', 'client__profile', 'tenant')

    if not bookings.exists():
        return

    if time_changed and trainer_changed:
        title = f"Class Rescheduled: {class_name}"
        body = f"Your class '{class_name}' has been moved to {new_time_str} with instructor {trainer_name}."
    elif time_changed:
        title = f"Class Rescheduled: {class_name}"
        body = f"Your class '{class_name}' has been moved to {new_time_str}."
    elif trainer_changed:
        title = f"Instructor Update: {class_name}"
        body = f"The instructor for your class '{class_name}' on {new_time_str} has changed to {trainer_name}."
    else:
        title = f"Class Update: {class_name}"
        body = f"Your class '{class_name}' schedule has been updated to {new_time_str}."

    for booking in bookings:
        try:
            client_name = getattr(booking.client, 'profile', None) and booking.client.profile.first_name or booking.client.email
            idempotency_key = f"session_rescheduled:{booking.client_id}:{session.id}:{session.start_at.isoformat()}:{session.staff_id}"

            NotificationService.handle_event(SessionRescheduledEvent(
                tenant_id=booking.tenant_id,
                recipient_id=booking.client_id,
                entity_id=session.id,
                context_data={
                    'title': title,
                    'body': body,
                    'client_name': client_name,
                    'class_name': class_name,
                    'class_time': new_time_str,
                    'old_time': old_time_str,
                    'trainer_name': trainer_name,
                    'gym_name': session.tenant.name if session.tenant else '',
                    'time_changed': time_changed,
                    'trainer_changed': trainer_changed,
                    'idempotency_key': idempotency_key,
                }
            ))
            logger.info(f"Rescheduled notification sent to client {booking.client.email} for session {session.id}")
        except Exception as e:
            logger.warning(f"Failed to send rescheduled notification for booking {booking.id}: {e}")


def notify_appointment_rescheduled(appointment, *, old_start_at=None, old_provider=None, time_changed=False, trainer_changed=False):
    """
    Notifies the client when a 1-on-1 appointment's date, time, or provider is changed.
    """
    from apps.notifications.services import NotificationService
    from apps.notifications.events import AppointmentRescheduledEvent

    new_time_str = appointment.start_at.strftime('%A, %b %d at %I:%M %p')
    old_time_str = old_start_at.strftime('%A, %b %d at %I:%M %p') if old_start_at else ""

    trainer_name = "your trainer"
    if appointment.provider:
        if hasattr(appointment.provider, 'profile') and appointment.provider.profile and appointment.provider.profile.first_name:
            trainer_name = appointment.provider.profile.first_name
        else:
            trainer_name = appointment.provider.email

    if time_changed and trainer_changed:
        title = "Appointment Rescheduled"
        body = f"Your appointment has been moved to {new_time_str} with {trainer_name}."
    elif time_changed:
        title = "Appointment Rescheduled"
        body = f"Your appointment with {trainer_name} has been moved to {new_time_str}."
    elif trainer_changed:
        title = "Trainer Changed"
        body = f"Your appointment on {new_time_str} will now be with {trainer_name}."
    else:
        title = "Appointment Update"
        body = f"Your appointment with {trainer_name} has been updated to {new_time_str}."

    client_name = getattr(appointment.client, 'profile', None) and appointment.client.profile.first_name or appointment.client.email
    idempotency_key = f"appointment_rescheduled:{appointment.client_id}:{appointment.id}:{appointment.start_at.isoformat()}:{appointment.provider_id}"

    try:
        NotificationService.handle_event(AppointmentRescheduledEvent(
            tenant_id=appointment.tenant_id,
            recipient_id=appointment.client_id,
            entity_id=appointment.id,
            context_data={
                'title': title,
                'body': body,
                'client_name': client_name,
                'trainer_name': trainer_name,
                'appointment_time': new_time_str,
                'old_time': old_time_str,
                'time_changed': time_changed,
                'trainer_changed': trainer_changed,
                'gym_name': appointment.tenant.name if appointment.tenant else '',
                'idempotency_key': idempotency_key,
            }
        ))
        logger.info(f"Rescheduled notification sent to client {appointment.client.email} for appointment {appointment.id}")
    except Exception as e:
        logger.warning(f"Failed to send appointment rescheduled notification for appointment {appointment.id}: {e}")

    if appointment.tenant_id:
        stamp = f"{appointment.id}:{appointment.start_at.isoformat()}:{appointment.provider_id}"
        if trainer_changed:
            if appointment.provider and getattr(appointment.provider, 'is_active', True):
                _emit_activity_notification(
                    tenant_id=appointment.tenant_id,
                    recipient_id=appointment.provider.id,
                    event_type='appointment_rescheduled',
                    title="Appointment Assigned",
                    body=f"You have been assigned a 1-on-1 appointment with {client_name} on {new_time_str}.",
                    notification_type='APPOINTMENT',
                    priority='HIGH',
                    entity_id=appointment.id,
                    extra_payload={
                        'entity_type': 'appointment',
                        'appointment_id': str(appointment.id),
                        'client_name': client_name,
                        'appointment_time': new_time_str,
                        'recipient_role': 'staff',
                    },
                    idempotency_suffix=f"assigned:{stamp}",
                )
            if old_provider and old_provider.id != getattr(appointment.provider, 'id', None) and getattr(old_provider, 'is_active', True):
                _emit_activity_notification(
                    tenant_id=appointment.tenant_id,
                    recipient_id=old_provider.id,
                    event_type='appointment_rescheduled',
                    title="Appointment Reassigned",
                    body=f"Your appointment with {client_name} on {new_time_str} has been reassigned to {trainer_name}.",
                    notification_type='APPOINTMENT',
                    priority='HIGH',
                    entity_id=appointment.id,
                    extra_payload={
                        'entity_type': 'appointment',
                        'appointment_id': str(appointment.id),
                        'client_name': client_name,
                        'appointment_time': new_time_str,
                        'recipient_role': 'previous_staff',
                    },
                    idempotency_suffix=f"reassigned:{stamp}",
                )
        elif time_changed and appointment.provider and getattr(appointment.provider, 'is_active', True):
            _emit_activity_notification(
                tenant_id=appointment.tenant_id,
                recipient_id=appointment.provider.id,
                event_type='appointment_rescheduled',
                title="Appointment Rescheduled",
                body=f"Your appointment with {client_name} has been moved to {new_time_str}.",
                notification_type='APPOINTMENT',
                priority='HIGH',
                entity_id=appointment.id,
                extra_payload={
                    'entity_type': 'appointment',
                    'appointment_id': str(appointment.id),
                    'client_name': client_name,
                    'appointment_time': new_time_str,
                    'old_time': old_time_str,
                    'recipient_role': 'staff',
                },
                idempotency_suffix=f"time_changed:{stamp}",
            )


def notify_appointment_cancelled(appointment, *, is_early_cancel=True):
    """
    Notifies the client when a 1-on-1 appointment is cancelled.
    """
    from apps.notifications.services import NotificationService
    from apps.notifications.events import AppointmentCancelledEvent

    time_str = appointment.start_at.strftime('%A, %b %d at %I:%M %p')
    trainer_name = "your trainer"
    if appointment.provider:
        if hasattr(appointment.provider, 'profile') and appointment.provider.profile and appointment.provider.profile.first_name:
            trainer_name = appointment.provider.profile.first_name
        else:
            trainer_name = appointment.provider.email

    client_name = getattr(appointment.client, 'profile', None) and appointment.client.profile.first_name or appointment.client.email
    refund_text = " Your credit has been refunded." if is_early_cancel else ""
    body = f"Your appointment with {trainer_name} on {time_str} has been cancelled.{refund_text}"
    idempotency_key = f"appointment_cancelled:{appointment.client_id}:{appointment.id}"

    try:
        NotificationService.handle_event(AppointmentCancelledEvent(
            tenant_id=appointment.tenant_id,
            recipient_id=appointment.client_id,
            entity_id=appointment.id,
            context_data={
                'title': "Appointment Cancelled",
                'body': body,
                'client_name': client_name,
                'trainer_name': trainer_name,
                'appointment_time': time_str,
                'gym_name': appointment.tenant.name if appointment.tenant else '',
                'idempotency_key': idempotency_key,
            }
        ))
        logger.info(f"Cancellation notification sent to client {appointment.client.email} for appointment {appointment.id}")
    except Exception as e:
        logger.warning(f"Failed to send appointment cancellation notification for appointment {appointment.id}: {e}")

    notify_appointment_booking_activity(appointment, action='cancelled', is_early_cancel=is_early_cancel)


@shared_task
def process_substitute_broadcast_job(substitute_request_id):
    """
    Event-triggered task when a substitute request is opened.
    Broadcasts a notification to eligible staff at the session location.
    """
    logger.info(f"Running SubstituteBroadcastJob for request {substitute_request_id}...")

    try:
        sub_req = SubstituteRequest.all_objects.get(id=substitute_request_id)
    except SubstituteRequest.DoesNotExist:
        return

    session = sub_req.session
    location = session.template.location

    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    token = set_current_tenant(sub_req.tenant)
    try:
        eligible_staff = User.objects.filter(
            role__in=[UserRole.TRAINER, UserRole.GYM_MANAGER, UserRole.GYM_OWNER],
            staff_locations__location=location
        ).exclude(id=sub_req.requested_by_staff.id).distinct()

        requester_name = _resolve_user_display_name(sub_req.requested_by_staff, default_label='A trainer')
        time_str = _format_activity_datetime(session.start_at)
        for staff in eligible_staff:
            from apps.notifications.services import NotificationService
            from apps.notifications.events import NotificationEvent
            NotificationService.handle_event(NotificationEvent(
                tenant_id=sub_req.tenant_id,
                event_type='substitute_request_broadcast',
                recipient_id=staff.id,
                entity_id=sub_req.id,
                context_data={
                    'title': f"Substitute Needed: {session.template.name}",
                    'body': f"{requester_name} requested a substitute for '{session.template.name}' on {time_str} at {location.name}.",
                    'entity_type': 'substitute_request',
                    'substitute_request_id': str(sub_req.id),
                    'session_id': str(session.id),
                    'staff_name': _resolve_user_display_name(staff, default_label=staff.email),
                    'requested_by_name': requester_name,
                    'class_name': session.template.name,
                    'class_time': time_str,
                    'room_name': location.name,
                    'location_id': str(location.id),
                    'location_name': location.name,
                }
            ))
            logger.info(f"Substitute notification sent to {staff.email} for request {sub_req.id}")
    finally:
        reset_current_tenant(token)


@shared_task
def auto_assign_unassigned(layout_id):
    """
    Glofox Background Worker:
    When an operator edits a layout mid-season, spots may be removed.
    Bookings on removed spots were marked status='unassigned'.
    This task reassigns them to the next free bookable spots in future sessions.
    Optimized with set operations to prevent N+1 queries.
    """
    from .models import RoomLayout, Spot
    logger.info(f"Running auto_assign_unassigned for RoomLayout {layout_id}...")
    try:
        layout = RoomLayout.all_objects.select_related('tenant', 'room').get(id=layout_id)
    except RoomLayout.DoesNotExist:
        logger.error(f"RoomLayout {layout_id} not found.")
        return

    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    token = set_current_tenant(layout.tenant)
    try:
        now = timezone.now()
        future_sessions = ClassSession.objects.filter(
            layout=layout,
            status='scheduled',
            start_at__gte=now
        ).order_by('start_at')

        # Preload all active bookable spots in this layout once (single query)
        layout_bookable_spots = list(
            layout.spots.filter(spot_type__is_bookable=True, is_blocked=False)
            .select_related('spot_type')
            .order_by('spot_type__name', 'number')
        )

        for session_summary in future_sessions:
            with transaction.atomic():
                session = ClassSession.objects.select_for_update().get(id=session_summary.id)
                unassigned_bookings = list(
                    session.bookings.filter(status='unassigned').select_related('client')
                )
                if not unassigned_bookings:
                    continue

                # Single query to get all occupied spot IDs for this session
                taken_spot_ids = set(
                    session.bookings.filter(status='booked', spot__isnull=False)
                    .values_list('spot_id', flat=True)
                )
                blocked_ids = {str(bid) for bid in (session.blocked_spots or [])}

                available_spots = [
                    s for s in layout_bookable_spots
                    if s.id not in taken_spot_ids and str(s.id) not in blocked_ids
                ]

                for b in unassigned_bookings:
                    if not available_spots:
                        logger.warning(
                            f"No available spots left to reassign booking {b.id} for session {session.id}"
                        )
                        break

                    reassigned_spot = available_spots.pop(0)
                    b.spot = reassigned_spot
                    b.status = 'booked'
                    b.save(update_fields=['spot', 'status'])
                    logger.info(
                        f"Reassigned booking {b.id} for client {b.client.email} to spot {reassigned_spot.label}"
                    )
    finally:
        reset_current_tenant(token)


@shared_task
def auto_assign_guest_bookings(session_id):
    """
    Glofox Background Worker:
    Auto-allocates remaining free spots to guest bookings or web bookings
    without pre-selected spots before class starts.
    """
    logger.info(f"Running auto_assign_guest_bookings for session {session_id}...")
    try:
        session_obj = ClassSession.all_objects.select_related('tenant', 'layout').get(id=session_id)
    except ClassSession.DoesNotExist:
        return

    if not session_obj.layout or session_obj.status != 'scheduled':
        return

    from apps.core.tenants.context import set_current_tenant, reset_current_tenant
    token = set_current_tenant(session_obj.tenant)
    try:
        with transaction.atomic():
            session = ClassSession.objects.select_for_update().get(id=session_id)
            unseated_bookings = list(
                session.bookings.filter(
                    status='booked',
                    spot__isnull=True
                ).order_by('created_at')
            )
            if not unseated_bookings:
                return

            layout_bookable_spots = list(
                session.layout.spots.filter(spot_type__is_bookable=True, is_blocked=False)
                .select_related('spot_type')
                .order_by('spot_type__name', 'number')
            )

            taken_spot_ids = set(
                session.bookings.filter(status='booked', spot__isnull=False)
                .values_list('spot_id', flat=True)
            )
            blocked_ids = {str(bid) for bid in (session.blocked_spots or [])}

            available_spots = [
                s for s in layout_bookable_spots
                if s.id not in taken_spot_ids and str(s.id) not in blocked_ids
            ]

            for b in unseated_bookings:
                if not available_spots:
                    break
                assigned_spot = available_spots.pop(0)
                b.spot = assigned_spot
                b.save(update_fields=['spot'])
                logger.info(f"Auto-assigned guest booking {b.id} to spot {assigned_spot.label}")
    finally:
        reset_current_tenant(token)

