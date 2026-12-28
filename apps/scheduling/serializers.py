from datetime import timedelta, datetime
from django.utils import timezone
from rest_framework import serializers
from django.db import transaction
from django.db.models import Q
from .models import (
    Location, Room, SpotType, RoomLayout, Spot, StaffLocation, StaffAvailability, ClassSubtype, ClassTemplate,
    RecurrenceRule, ClassSession, ZoomClass, Booking, Appointment, Waitlist,
    SubstituteRequest, PackageType, Package, PackageGrantSource, Payment, CancellationPolicy,
    PackageTypeSubtypeCredit, PackageSubtypeBalance,
    StaffClientAssignment, FacilityAccessLog, ClientBookingPreference,
    Event, EventSession, EventEnrollment, TenantBookingSettings, FreeCreditGrant, FreeCreditGrantSubtypeBalance
)
from apps.users.models import User, UserRole
from apps.localization.mixins import LocalizedModelSerializerMixin

class LocationSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    is_primary = serializers.BooleanField(required=False)
    is_paused = serializers.SerializerMethodField()
    pause_reason = serializers.SerializerMethodField()

    class Meta:
        model = Location
        fields = ['id', 'name', 'address', 'timezone', 'phone', 'is_primary', 'is_paused', 'pause_reason', 'created_at']
        read_only_fields = ['id', 'is_paused', 'pause_reason', 'created_at']

    def validate_is_primary(self, value):
        if value is False and self.instance is not None:
            from .location_entitlement import get_primary_location_id
            primary_id = get_primary_location_id(self.instance.tenant)
            if primary_id is not None and str(self.instance.id) == str(primary_id):
                raise serializers.ValidationError(
                    "A gym must have one primary location. To change the primary location, set is_primary=true on another location instead."
                )
        return value

    def to_representation(self, instance):
        data = super().to_representation(instance)
        from .location_entitlement import get_primary_location_id
        primary_id = get_primary_location_id(instance.tenant)
        data['is_primary'] = primary_id is not None and str(instance.id) == str(primary_id)
        return data

    def get_is_paused(self, obj):
        from .location_entitlement import is_location_paused
        return is_location_paused(obj, tenant=obj.tenant)

    def get_pause_reason(self, obj):
        from .location_entitlement import is_location_paused, get_paused_location_message
        if not is_location_paused(obj, tenant=obj.tenant):
            return None
        request = self.context.get('request')
        user = getattr(request, 'user', None) if request else None
        return get_paused_location_message(user)


class RoomSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    location_name = serializers.CharField(source='location.name', read_only=True)

    class Meta:
        model = Room
        fields = [
            'id', 'location', 'location_name', 'name', 'room_type',
            'capacity', 'default_capacity', 'description', 'image',
            'is_active', 'is_deleted', 'equipment_tags', 'created_at'
        ]
        read_only_fields = ['id', 'location_name', 'created_at', 'is_deleted']
        extra_kwargs = {
            'location': {'required': False}
        }


class SpotTypeSerializer(serializers.ModelSerializer):
    location_name = serializers.CharField(source='location.name', read_only=True)
    spots_count = serializers.SerializerMethodField()

    class Meta:
        model = SpotType
        fields = [
            'id', 'location', 'location_name', 'name', 'prefix',
            'is_bookable', 'color', 'spots_count', 'created_at'
        ]
        read_only_fields = ['id', 'location_name', 'spots_count', 'created_at']
        extra_kwargs = {
            'location': {'required': False}
        }

    def get_spots_count(self, obj):
        from .models import Spot
        return Spot.all_objects.filter(spot_type=obj).count()

    def validate(self, attrs):
        location = attrs.get('location') or (self.instance.location if self.instance else None)

        # Check maximum spot types per location
        if location and (not self.instance or self.instance.location != location):
            if SpotType.objects.filter(location=location).count() >= SpotType.MAX_PER_LOCATION:
                raise serializers.ValidationError(
                    {"detail": f"Maximum of {SpotType.MAX_PER_LOCATION} spot types allowed per location."}
                )

        # Prevent changing location if spots are already in use
        if self.instance and 'location' in attrs and attrs['location'] != self.instance.location:
            from .models import Spot
            if Spot.all_objects.filter(spot_type=self.instance).exists():
                raise serializers.ValidationError(
                    {"location": "Cannot change the location of a spot type that is already referenced by layout spots."}
                )

        # Case-insensitive name uniqueness within location
        name = attrs.get('name')
        if name and location:
            name_clean = name.strip()
            qs = SpotType.all_objects.filter(location=location, name__iexact=name_clean)
            if self.instance:
                qs = qs.exclude(id=self.instance.id)
            if qs.exists():
                raise serializers.ValidationError(
                    {"name": f"A spot type with the name '{name_clean}' already exists for this location."}
                )

        prefix = attrs.get('prefix')
        if prefix:
            attrs['prefix'] = prefix.strip()

        return attrs

    def update(self, instance, validated_data):
        old_prefix = instance.prefix
        instance = super().update(instance, validated_data)
        new_prefix = instance.prefix
        if old_prefix != new_prefix:
            from .models import Spot
            # Sync spot labels in layouts
            for spot in Spot.all_objects.filter(spot_type=instance):
                spot.label = f"{new_prefix}{spot.number}"
                spot.save(update_fields=['label'])
        return instance


class SpotInputSerializer(serializers.Serializer):
    row = serializers.IntegerField(min_value=0)
    col = serializers.IntegerField(min_value=0)
    spot_type = serializers.UUIDField(required=True)
    is_blocked = serializers.BooleanField(default=False, required=False)


class SpotSerializer(serializers.ModelSerializer):
    spot_type_name = serializers.CharField(source='spot_type.name', read_only=True)
    spot_type_prefix = serializers.CharField(source='spot_type.prefix', read_only=True)
    spot_type_color = serializers.CharField(source='spot_type.color', read_only=True)
    is_bookable = serializers.BooleanField(source='spot_type.is_bookable', read_only=True)

    class Meta:
        model = Spot
        fields = [
            'id', 'row', 'col', 'number', 'label', 'spot_type',
            'spot_type_name', 'spot_type_prefix', 'spot_type_color',
            'is_bookable', 'is_blocked'
        ]
        read_only_fields = ['id', 'number', 'label']


class RoomLayoutSerializer(serializers.ModelSerializer):
    spots = SpotSerializer(many=True, read_only=True)
    capacity = serializers.IntegerField(read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True)

    class Meta:
        model = RoomLayout
        fields = [
            'id', 'room', 'room_name', 'name', 'grid_rows', 'grid_cols',
            'capacity', 'version', 'is_deleted', 'spots', 'created_at'
        ]
        read_only_fields = ['id', 'room_name', 'capacity', 'version', 'is_deleted', 'created_at']


class RoomLayoutCreateSerializer(serializers.ModelSerializer):
    spots = SpotInputSerializer(many=True, required=False, default=list)

    class Meta:
        model = RoomLayout
        fields = ['id', 'room', 'name', 'grid_rows', 'grid_cols', 'spots']
        read_only_fields = ['id']
        extra_kwargs = {
            'room': {'required': False}
        }

    def validate_spots(self, spots):
        seen = set()
        for s in spots:
            coord = (s['row'], s['col'])
            if coord in seen:
                raise serializers.ValidationError(f"Duplicate spot position at row {s['row']}, col {s['col']}.")
            seen.add(coord)
        return spots


class StaffLocationSerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source='staff.profile.nickname', read_only=True)
    staff_email = serializers.CharField(source='staff.email', read_only=True)
    location_name = serializers.CharField(source='location.name', read_only=True)

    class Meta:
        model = StaffLocation
        fields = ['id', 'staff', 'staff_name', 'staff_email', 'location', 'location_name', 'created_at']
        read_only_fields = ['id', 'staff_name', 'staff_email', 'location_name', 'created_at']


class StaffAvailabilitySerializer(serializers.ModelSerializer):
    staff_name = serializers.CharField(source='staff.profile.nickname', read_only=True)
    location_name = serializers.CharField(source='location.name', read_only=True)
    location = serializers.PrimaryKeyRelatedField(
        queryset=Location.all_objects.all(), required=False, allow_null=True
    )

    class Meta:
        model = StaffAvailability
        fields = [
            'id', 'staff', 'staff_name', 'location', 'location_name',
            'weekday_or_date', 'start_time', 'end_time',
            'slot_duration_minutes', 'is_blackout', 'created_at'
        ]
        read_only_fields = ['id', 'staff_name', 'location_name', 'created_at']
        extra_kwargs = {
            'staff': {'required': False},
            'location': {'required': False, 'allow_null': True},
            'slot_duration_minutes': {'required': False},
        }

    def to_internal_value(self, data):
        import re
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        if 'location_id' in data_copy and 'location' not in data_copy:
            data_copy['location'] = data_copy.get('location_id')
        for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
            if alias in data_copy and 'class_subtype' not in data_copy:
                data_copy['class_subtype'] = data_copy.get(alias)
                break
        for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
            if alias in data_copy and 'subtype_credits' not in data_copy:
                data_copy['subtype_credits'] = data_copy.get(alias)
                break

        if 'slot_duration_minutes' not in data_copy or data_copy.get('slot_duration_minutes') in (None, ''):
            for alias in (
                'slot_duration',
                'duration_min',
                'duration_minutes',
                'slot_minutes',
                'time_slot',
                'time_slot_minutes',
                'interval_minutes',
                'slotDuration',
                'slotDurationMinutes',
                'durationMin',
                'duration',
            ):
                if alias in data_copy and data_copy.get(alias) not in (None, ''):
                    data_copy['slot_duration_minutes'] = data_copy.get(alias)
                    break

        if 'slot_duration_minutes' in data_copy and isinstance(data_copy['slot_duration_minutes'], str):
            raw_str = data_copy['slot_duration_minutes'].strip()
            match = re.match(r'^(\d+)', raw_str)
            if match:
                data_copy['slot_duration_minutes'] = int(match.group(1))

        return super().to_internal_value(data_copy)

    def to_representation(self, instance):
        rep = super().to_representation(instance)
        rep['slot_duration'] = rep['slot_duration_minutes']
        rep['duration_min'] = rep['slot_duration_minutes']
        return rep

    def validate_slot_duration_minutes(self, value):
        if value is not None and (value < 5 or value > 480):
            raise serializers.ValidationError("Slot duration must be between 5 and 480 minutes.")
        return value

    def validate_weekday_or_date(self, value):
        if value is None:
            return value
        cleaned = str(value).strip()
        if cleaned.lower() in {'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'}:
            return cleaned.lower()
        return cleaned

    def validate(self, attrs):
        start_time = attrs.get('start_time', getattr(self.instance, 'start_time', None))
        end_time = attrs.get('end_time', getattr(self.instance, 'end_time', None))
        if start_time is not None and end_time is not None and start_time == end_time:
            raise serializers.ValidationError({"end_time": "Start time and end time cannot be equal."})

        request = self.context.get('request')
        request_user = getattr(request, 'user', None) if request else None
        target_staff = attrs.get('staff') or getattr(self.instance, 'staff', None) or request_user
        weekday_or_date = attrs.get('weekday_or_date', getattr(self.instance, 'weekday_or_date', None))
        is_blackout = attrs.get('is_blackout', getattr(self.instance, 'is_blackout', False))
        location = attrs.get('location', getattr(self.instance, 'location', None))

        from .services import validate_staff_availability_overlap
        validate_staff_availability_overlap(
            staff=target_staff,
            weekday_or_date=weekday_or_date,
            start_time=start_time,
            end_time=end_time,
            is_blackout=is_blackout,
            location=location,
            exclude_pk=getattr(self.instance, 'pk', None) if self.instance else None,
        )

        return attrs


class ClassTemplateSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    location = serializers.PrimaryKeyRelatedField(queryset=Location.all_objects.all())
    location_name = serializers.CharField(source='location.name', read_only=True)
    class_subtype = serializers.PrimaryKeyRelatedField(
        queryset=ClassSubtype.all_objects.all(), required=False, allow_null=True
    )
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True, default=None)

    class Meta:
        model = ClassTemplate
        fields = [
            'id', 'location', 'location_name', 'class_subtype', 'class_subtype_name',
            'name', 'description',
            'duration_min', 'default_capacity', 'intensity', 'category', 'created_at'
        ]
        read_only_fields = ['id', 'location_name', 'class_subtype_name', 'created_at']

    def to_internal_value(self, data):
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
            if alias in data_copy and 'class_subtype' not in data_copy:
                data_copy['class_subtype'] = data_copy.get(alias)
                break
        for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
            if alias in data_copy and 'subtype_credits' not in data_copy:
                data_copy['subtype_credits'] = data_copy.get(alias)
                break
        return super().to_internal_value(data_copy)

    def validate_class_subtype(self, value):
        if value is not None:
            request = self.context.get('request')
            tenant = getattr(request, 'tenant', None) or getattr(getattr(request, 'user', None), 'tenant', None)
            if tenant and value.tenant_id != tenant.id:
                raise serializers.ValidationError("Selected class subtype does not belong to your gym.")
        return value


class RecurrenceRuleSerializer(serializers.ModelSerializer):
    template_name = serializers.CharField(source='template.name', read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True)
    staff_name = serializers.CharField(source='staff.profile.nickname', read_only=True)

    class Meta:
        model = RecurrenceRule
        fields = [
            'id', 'template', 'template_name', 'days_of_week', 'start_date', 
            'end_date', 'start_time', 'room', 'room_name', 'staff', 'staff_name', 'created_at'
        ]
        read_only_fields = ['id', 'template_name', 'room_name', 'staff_name', 'created_at']

    def validate(self, data):
        days = data.get('days_of_week')
        if not isinstance(days, list) or not all(isinstance(d, str) for d in days):
            raise serializers.ValidationError({"days_of_week": "Must be a list of weekday strings (e.g. ['monday', 'tuesday'])"})
        
        valid_days = {'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'}
        for day in days:
            if day.lower() not in valid_days:
                raise serializers.ValidationError({"days_of_week": f"'{day}' is not a valid weekday name."})
        
        if data.get('start_date') >= data.get('end_date'):
            raise serializers.ValidationError("End date must be after start date.")
            
        return data


_UNSET = object()


class ZoomClassSerializer(serializers.ModelSerializer):
    session = serializers.PrimaryKeyRelatedField(queryset=ClassSession.all_objects.all())
    link = serializers.URLField(max_length=1000)
    zoom_meeting_id = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True, default=''
    )
    passcode = serializers.CharField(
        max_length=100, required=False, allow_blank=True, allow_null=True, default=''
    )

    class Meta:
        model = ZoomClass
        fields = ['id', 'session', 'link', 'zoom_meeting_id', 'passcode', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_zoom_meeting_id(self, value):
        return (value or '').strip()

    def validate_passcode(self, value):
        return (value or '').strip()

    def validate_session(self, session):
        request = self.context.get('request')
        tenant = (
            getattr(request, 'tenant', None)
            or getattr(getattr(request, 'user', None), 'tenant', None)
        )
        if tenant and session.tenant_id != tenant.id:
            raise serializers.ValidationError("Selected session does not belong to your gym.")
        return session

    def create(self, validated_data):
        session = validated_data['session']
        request = self.context.get('request')
        tenant = (
            validated_data.pop('tenant', None)
            or session.tenant
            or (getattr(request, 'tenant', None) if request else None)
        )
        defaults = {
            'tenant': tenant,
            'link': validated_data['link'],
            'zoom_meeting_id': validated_data.get('zoom_meeting_id', ''),
            'passcode': validated_data.get('passcode', ''),
        }
        zoom_obj, _ = ZoomClass.all_objects.update_or_create(
            session=session,
            defaults=defaults,
        )
        return zoom_obj


class ClassSessionSerializer(serializers.ModelSerializer):
    template_name = serializers.CharField(source='template.name', read_only=True)
    description = serializers.CharField(source='template.description', read_only=True, default='')
    duration_min = serializers.IntegerField(source='template.duration_min', read_only=True, default=0)
    category = serializers.CharField(source='template.category', read_only=True, default='')
    class_subtype = serializers.UUIDField(source='template.class_subtype_id', read_only=True, default=None)
    class_subtype_name = serializers.CharField(source='template.class_subtype.name', read_only=True, default=None)
    intensity = serializers.CharField(source='template.intensity', read_only=True, default='')
    location_id = serializers.UUIDField(source='template.location_id', read_only=True, default=None)
    location_name = serializers.CharField(source='template.location.name', read_only=True, default='')
    room_name = serializers.CharField(source='room.name', read_only=True, default='')
    layout_name = serializers.CharField(source='layout.name', read_only=True, default='')
    
    staff_name = serializers.SerializerMethodField()
    staff_email = serializers.CharField(source='staff.email', read_only=True, default='')
    staff_image = serializers.SerializerMethodField()
    
    booked_count = serializers.SerializerMethodField()
    waitlist_count = serializers.SerializerMethodField()
    bookings = serializers.SerializerMethodField()
    user_booking_status = serializers.SerializerMethodField()
    user_waitlist_id = serializers.SerializerMethodField()

    blocked_spots = serializers.JSONField(required=False, default=list)
    end_at = serializers.DateTimeField(required=False, allow_null=True)
    capacity = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    credit_cost = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    effective_credit_cost = serializers.SerializerMethodField()
    zoom_class = serializers.SerializerMethodField()
    meeting_link = serializers.URLField(max_length=1000, required=False, allow_blank=True, allow_null=True)

    class Meta:
        model = ClassSession
        fields = [
            'id', 'template', 'template_name', 'description', 'duration_min', 'category',
            'class_subtype', 'class_subtype_name', 'intensity',
            'location_id', 'location_name', 'recurrence_rule', 'room', 'room_name',
            'layout', 'layout_name', 'layout_version', 'blocked_spots',
            'staff', 'staff_name', 'staff_email', 'staff_image',
            'start_at', 'end_at', 'capacity', 'credit_cost', 'effective_credit_cost',
            'status', 'is_full',
            'booked_count', 'waitlist_count', 'bookings', 'user_booking_status', 'user_waitlist_id',
            'zoom_class', 'meeting_link',
            'created_at'
        ]
        read_only_fields = [
            'id', 'template_name', 'description', 'duration_min', 'category',
            'class_subtype', 'class_subtype_name', 'intensity',
            'location_id', 'location_name', 'room_name', 'layout_name', 'staff_name', 'staff_email', 'staff_image',
            'effective_credit_cost', 'is_full', 'booked_count', 'waitlist_count', 'bookings', 'user_booking_status', 'user_waitlist_id',
            'zoom_class',
            'created_at'
        ]

    def to_representation(self, instance):
        now = timezone.now()
        is_past = (instance.end_at and instance.end_at <= now) or (not instance.end_at and instance.start_at and instance.start_at <= now)
        if instance.status == 'scheduled' and is_past:
            instance.status = 'completed'
            if getattr(instance, 'pk', None):
                ClassSession.all_objects.filter(id=instance.id, status='scheduled').update(status='completed')
        return super().to_representation(instance)

    def _sync_meeting_link(self, session, meeting_link):
        if meeting_link is _UNSET:
            return
        cleaned = (meeting_link or '').strip()
        if cleaned:
            ZoomClass.all_objects.update_or_create(
                session=session,
                defaults={'tenant': session.tenant, 'link': cleaned},
            )
        else:
            ZoomClass.all_objects.filter(session=session).delete()
        session._state.fields_cache.pop('zoom_class', None)

    def create(self, validated_data):
        meeting_link = validated_data.pop('meeting_link', _UNSET)
        start_at = validated_data.get('start_at')
        end_at = validated_data.get('end_at')
        template = validated_data.get('template')

        if not end_at and template and start_at:
            duration = template.duration_min or 60
            end_at = start_at + timedelta(minutes=duration)
            validated_data['end_at'] = end_at

        if not validated_data.get('capacity') and template:
            validated_data['capacity'] = template.default_capacity

        if validated_data.get('layout') and not validated_data.get('layout_version'):
            validated_data['layout_version'] = validated_data['layout'].version

        now = timezone.now()
        is_past = (end_at and end_at <= now) or (not end_at and start_at and start_at <= now)
        if is_past and validated_data.get('status', 'scheduled') == 'scheduled':
            validated_data['status'] = 'completed'

        request = self.context.get('request')
        if request and not validated_data.get('tenant'):
            validated_data['tenant'] = getattr(request, 'tenant', None) or (request.user.tenant if getattr(request, 'user', None) else None)

        session = super().create(validated_data)
        self._sync_meeting_link(session, meeting_link)
        return session

    def update(self, instance, validated_data):
        meeting_link = validated_data.pop('meeting_link', _UNSET)
        session = super().update(instance, validated_data)
        self._sync_meeting_link(session, meeting_link)
        return session

    def get_zoom_class(self, obj):
        try:
            zc = obj.zoom_class
        except ZoomClass.DoesNotExist:
            return None
        return ZoomClassSerializer(zc, context=self.context).data

    def get_effective_credit_cost(self, obj):
        return obj.get_effective_credit_cost()

    def get_staff_name(self, obj):
        if not obj.staff:
            return ""
        profile = getattr(obj.staff, 'profile', None)
        if profile:
            name = getattr(profile, 'nickname', None) or f"{getattr(profile, 'first_name', '')} {getattr(profile, 'last_name', '')}".strip()
            if name:
                return name
        return obj.staff.email

    def get_staff_image(self, obj):
        if not obj.staff:
            return None
        profile = getattr(obj.staff, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_booked_count(self, obj):
        if hasattr(obj, 'bookings'):
            return obj.bookings.filter(status__in=['booked', 'checked_in', 'attended']).count()
        return 0

    def get_waitlist_count(self, obj):
        waitlist_qs = getattr(obj, 'waitlists', None) or getattr(obj, 'waitlist_entries', None)
        if waitlist_qs is not None:
            return waitlist_qs.filter(status__in=['waiting', 'offered']).count()
        return 0

    def get_bookings(self, obj):
        request = self.context.get('request')
        if request and request.user and request.user.role in ['trainer', 'gym_owner', 'gym_manager', 'staff', 'front_desk']:
            if hasattr(obj, 'bookings'):
                active_bookings = obj.bookings.filter(status__in=['booked', 'checked_in', 'attended']).select_related('client', 'client__profile').order_by('-created_at')
                results = []
                for b in active_bookings:
                    c = b.client
                    prof = getattr(c, 'profile', None)
                    name = getattr(prof, 'nickname', '') or f"{getattr(prof, 'first_name', '')} {getattr(prof, 'last_name', '')}".strip() or c.email
                    img = None
                    if prof and getattr(prof, 'profile_image', None) and hasattr(prof.profile_image, 'url'):
                        img = request.build_absolute_uri(prof.profile_image.url)
                    results.append({
                        "id": str(b.id),
                        "client_id": str(c.id),
                        "client_email": c.email,
                        "client_name": name,
                        "client_image": img,
                        "status": b.status,
                        "checked_in_at": b.checked_in_at,
                        "join_mode": b.join_mode,
                    })
                return results
        return []

    def get_user_booking_status(self, obj):
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            if hasattr(obj, 'bookings'):
                user_booking = obj.bookings.filter(client=request.user, status__in=['booked', 'checked_in', 'attended']).first()
                if user_booking:
                    return user_booking.status
            waitlist_qs = getattr(obj, 'waitlists', None) or getattr(obj, 'waitlist_entries', None)
            if waitlist_qs is not None:
                wl = waitlist_qs.filter(client=request.user, status__in=['waiting', 'offered']).first()
                if wl:
                    return 'waitlist_offered' if wl.status == 'offered' else 'waitlist'
        return None

    def get_user_waitlist_id(self, obj):
        request = self.context.get('request')
        if request and request.user and request.user.is_authenticated:
            waitlist_qs = getattr(obj, 'waitlists', None) or getattr(obj, 'waitlist_entries', None)
            if waitlist_qs is not None:
                wl = waitlist_qs.filter(client=request.user, status__in=['waiting', 'offered']).first()
                if wl:
                    return str(wl.id)
        return None

    def validate(self, data):
        start = data.get('start_at', self.instance.start_at if self.instance else None)
        end = data.get('end_at', self.instance.end_at if self.instance else None)
        template = data.get('template', self.instance.template if self.instance else None)
        if not end and template and start:
            duration = template.duration_min or 60
            end = start + timedelta(minutes=duration)
            data['end_at'] = end
        if start and end and start >= end:
            raise serializers.ValidationError("End time must be after start time.")

        # Capacity validation against layout bookable spots
        capacity = data.get('capacity', self.instance.capacity if self.instance else None)
        if not capacity and template:
            capacity = template.default_capacity
            data['capacity'] = capacity
        layout = data.get('layout') or (self.instance.layout if self.instance else None)
        if capacity and layout:
            from .services import validate_event_capacity
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                validate_event_capacity(capacity=capacity, layout=layout)
            except DjangoValidationError as e:
                raise serializers.ValidationError({"capacity": e.messages if hasattr(e, 'messages') else str(e)})

        if 'staff' in data:
            staff = data['staff']
        elif self.instance:
            staff = self.instance.staff
        else:
            staff = None

        if 'room' in data:
            room = data['room']
        elif self.instance:
            room = self.instance.room
        else:
            room = None

        if 'status' in data:
            session_status = data['status']
        elif self.instance:
            session_status = self.instance.status
        else:
            session_status = 'scheduled'

        if staff and start and end and session_status != 'cancelled':
            from .services import check_staff_schedule_and_cooldown_conflict
            request = self.context.get('request')
            tenant = (
                getattr(request, 'tenant', None)
                or (getattr(self.instance, 'tenant', None) if self.instance else None)
                or getattr(staff, 'tenant', None)
            )
            loc = getattr(template, 'location', None) if template else None
            conflict = check_staff_schedule_and_cooldown_conflict(
                staff=staff,
                start_at=start,
                end_at=end,
                tenant=tenant,
                location=loc,
                exclude_session_id=self.instance.id if self.instance else None,
                check_blackout=True,
            )
            if conflict:
                raise serializers.ValidationError({
                    "detail": conflict["detail"],
                    "staff": conflict["detail"],
                })

        if room and start and end and session_status != 'cancelled':
            room_conflict_qs = ClassSession.all_objects.filter(
                room=room,
                start_at__lt=end,
                end_at__gt=start,
            ).exclude(status='cancelled')
            if self.instance:
                room_conflict_qs = room_conflict_qs.exclude(id=self.instance.id)

            if room_conflict_qs.exists():
                raise serializers.ValidationError({
                    "detail": "This room is already reserved for another session at the same time slot.",
                    "room": "This room is already reserved for another session at the same time slot.",
                })

        if 'credit_cost' in data and data['credit_cost'] is not None:
            if session_status == 'cancelled':
                raise serializers.ValidationError({
                    'credit_cost': 'Cannot set or update credit cost for a cancelled class session.',
                })
            if session_status != 'scheduled' or not start or start <= timezone.now():
                raise serializers.ValidationError({
                    'credit_cost': 'Credit cost can only be set or updated for future scheduled class sessions.',
                })

        return data


class PackageTypeSubtypeCreditSerializer(serializers.ModelSerializer):
    class_subtype = serializers.PrimaryKeyRelatedField(queryset=ClassSubtype.all_objects.all())
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True)

    class Meta:
        model = PackageTypeSubtypeCredit
        fields = ['id', 'class_subtype', 'class_subtype_name', 'credit_count']
        read_only_fields = ['id', 'class_subtype_name']

    def to_internal_value(self, data):
        data_copy = dict(data) if not isinstance(data, dict) else data.copy()
        for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
            if alias in data_copy and 'class_subtype' not in data_copy:
                data_copy['class_subtype'] = data_copy.get(alias)
                break
        for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
            if alias in data_copy and 'subtype_credits' not in data_copy:
                data_copy['subtype_credits'] = data_copy.get(alias)
                break
        for alias in ('credits', 'count', 'credits_count'):
            if alias in data_copy and 'credit_count' not in data_copy:
                data_copy['credit_count'] = data_copy.get(alias)
                break
        return super().to_internal_value(data_copy)


class PackageSubtypeBalanceSerializer(serializers.ModelSerializer):
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True)

    class Meta:
        model = PackageSubtypeBalance
        fields = ['id', 'class_subtype', 'class_subtype_name', 'credits_remaining', 'total_credits_allocated']
        read_only_fields = fields


class PackageTypeSerializer(LocalizedModelSerializerMixin, serializers.ModelSerializer):
    location = serializers.PrimaryKeyRelatedField(queryset=Location.all_objects.all())
    location_name = serializers.CharField(source='location.name', read_only=True)
    class_subtype = serializers.PrimaryKeyRelatedField(
        queryset=ClassSubtype.all_objects.all(), required=False, allow_null=True
    )
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True, default=None)
    subtype_credits = PackageTypeSubtypeCreditSerializer(many=True, required=False)
    currency = serializers.CharField(source='tenant.currency', read_only=True)
    subscriber_count = serializers.SerializerMethodField()
    billing_period_display = serializers.CharField(read_only=True)

    class Meta:
        model = PackageType
        fields = [
            'id', 'location', 'location_name', 'service_type',
            'class_subtype', 'class_subtype_name', 'subtype_credits',
            'name', 'description', 'credit_count',
            'class_credits', 'appointment_credits', 'event_credits',
            'unlimited_classes', 'unlimited_appointments', 'unlimited_events',
            'price', 'currency', 'validity_days', 'billing_cycle',
            'custom_billing_interval', 'custom_billing_interval_count',
            'billing_period_display', 'is_active',
            'is_featured', 'feature_badge',
            'stripe_product_id', 'stripe_price_id', 'subscriber_count', 'created_at'
        ]
        read_only_fields = [
            'id', 'location_name', 'class_subtype_name', 'billing_period_display',
            'stripe_product_id', 'stripe_price_id', 'subscriber_count', 'created_at'
        ]
        extra_kwargs = {
            'credit_count': {'required': False},
        }

    def to_internal_value(self, data):
        data_copy = data.dict() if hasattr(data, 'dict') else (data.copy() if hasattr(data, 'copy') else dict(data))
        raw_service_type = data_copy.get('service_type')
        if isinstance(raw_service_type, str):
            svc_map = {
                'class': 'classes', 'classes': 'classes', 'session': 'classes', 'sessions': 'classes',
                'appointment': 'appointments', 'appointments': 'appointments',
                'event': 'events', 'events': 'events',
                'membership': 'membership', 'memberships': 'membership',
            }
            mapped_svc = svc_map.get(raw_service_type.strip().lower())
            if mapped_svc:
                data_copy['service_type'] = mapped_svc

        # Friendly aliases for multi-entitlement Membership allowances
        for alias in ('classes_included', 'classes_count', 'num_classes', 'max_classes'):
            if alias in data_copy and 'class_credits' not in data_copy:
                data_copy['class_credits'] = data_copy.get(alias)
                break
        for alias in ('appointments_included', 'appointments_count', 'num_appointments', 'max_appointments'):
            if alias in data_copy and 'appointment_credits' not in data_copy:
                data_copy['appointment_credits'] = data_copy.get(alias)
                break
        for alias in ('events_included', 'events_count', 'num_events', 'max_events'):
            if alias in data_copy and 'event_credits' not in data_copy:
                data_copy['event_credits'] = data_copy.get(alias)
                break
        if 'location_id' in data_copy and 'location' not in data_copy:
            data_copy['location'] = data_copy.get('location_id')
        for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
            if alias in data_copy and 'class_subtype' not in data_copy:
                data_copy['class_subtype'] = data_copy.get(alias)
                break
        for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
            if alias in data_copy and 'subtype_credits' not in data_copy:
                data_copy['subtype_credits'] = data_copy.get(alias)
                break

        # Accept friendly aliases for custom_billing_interval ('days', 'weeks', 'months', 'years', or 'interval' / 'billing_interval')
        for alias in ('interval', 'billing_interval', 'custom_interval'):
            if alias in data_copy and not data_copy.get('custom_billing_interval'):
                data_copy['custom_billing_interval'] = data_copy.get(alias)
                break
        for alias in ('interval_count', 'billing_interval_count', 'custom_interval_count'):
            if alias in data_copy and not data_copy.get('custom_billing_interval_count'):
                data_copy['custom_billing_interval_count'] = data_copy.get(alias)
                break

        raw_interval = data_copy.get('custom_billing_interval')
        if isinstance(raw_interval, str):
            norm_map = {
                'day': 'day', 'days': 'day', 'daily': 'day',
                'week': 'week', 'weeks': 'week', 'weekly': 'week',
                'month': 'month', 'months': 'month', 'monthly': 'month',
                'year': 'year', 'years': 'year', 'yearly': 'year',
            }
            mapped = norm_map.get(raw_interval.strip().lower())
            if mapped:
                data_copy['custom_billing_interval'] = mapped

        return super().to_internal_value(data_copy)

    def validate(self, attrs):
        service_type = attrs.get('service_type', getattr(self.instance, 'service_type', PackageType.ServiceType.CLASSES))
        class_subtype = attrs.get('class_subtype', getattr(self.instance, 'class_subtype', None))
        if class_subtype is not None:
            request = self.context.get('request')
            tenant = getattr(request, 'tenant', None) or getattr(getattr(request, 'user', None), 'tenant', None)
            if tenant and class_subtype.tenant_id != tenant.id:
                raise serializers.ValidationError({
                    "class_subtype": "Selected class subtype does not belong to your gym."
                })
            if service_type not in (
                PackageType.ServiceType.CLASSES,
                PackageType.ServiceType.MEMBERSHIP,
            ):
                raise serializers.ValidationError({
                    "class_subtype": "Class subtype can only be set on 'classes' packages or 'membership' plans."
                })
        subtype_credits = attrs.get('subtype_credits')
        if subtype_credits is not None and len(subtype_credits) > 0:
            if service_type not in (
                PackageType.ServiceType.CLASSES,
                PackageType.ServiceType.MEMBERSHIP,
            ):
                raise serializers.ValidationError({
                    "subtype_credits": "Class subtypes can only be configured on 'classes' packages or 'membership' plans."
                })
            request = self.context.get('request')
            tenant = getattr(request, 'tenant', None) or getattr(getattr(request, 'user', None), 'tenant', None)
            seen_ids = set()
            total_subtype_credits = 0
            for item in subtype_credits:
                st = item['class_subtype']
                if tenant and st.tenant_id != tenant.id:
                    raise serializers.ValidationError({
                        "subtype_credits": f"Class subtype '{st.name}' does not belong to your gym."
                    })
                if st.id in seen_ids:
                    raise serializers.ValidationError({
                        "subtype_credits": f"Duplicate class subtype '{st.name}' in subtype_credits."
                    })
                seen_ids.add(st.id)
                total_subtype_credits += int(item['credit_count'])

            if service_type == PackageType.ServiceType.MEMBERSHIP:
                attrs['class_credits'] = total_subtype_credits
            else:
                attrs['credit_count'] = total_subtype_credits

            if len(subtype_credits) == 1:
                attrs['class_subtype'] = subtype_credits[0]['class_subtype']
            else:
                attrs['class_subtype'] = None

        if service_type == PackageType.ServiceType.MEMBERSHIP:
            c_cr = attrs.get('class_credits', getattr(self.instance, 'class_credits', 0)) or 0
            a_cr = attrs.get('appointment_credits', getattr(self.instance, 'appointment_credits', 0)) or 0
            e_cr = attrs.get('event_credits', getattr(self.instance, 'event_credits', 0)) or 0
            u_c = attrs.get('unlimited_classes', getattr(self.instance, 'unlimited_classes', False))
            u_a = attrs.get('unlimited_appointments', getattr(self.instance, 'unlimited_appointments', False))
            u_e = attrs.get('unlimited_events', getattr(self.instance, 'unlimited_events', False))
            if not any([c_cr > 0, a_cr > 0, e_cr > 0, u_c, u_a, u_e]):
                raise serializers.ValidationError(
                    "A membership must include at least one class, appointment, or event allowance (or unlimited access)."
                )
            attrs['credit_count'] = c_cr + a_cr + e_cr
        else:
            credit_count = attrs.get('credit_count', getattr(self.instance, 'credit_count', None))
            if credit_count is None or credit_count <= 0:
                raise serializers.ValidationError({"credit_count": "Credit count must be a positive integer."})

        billing_cycle = attrs.get('billing_cycle', getattr(self.instance, 'billing_cycle', 'monthly'))
        custom_interval = attrs.get('custom_billing_interval', getattr(self.instance, 'custom_billing_interval', None))
        custom_count = attrs.get('custom_billing_interval_count', getattr(self.instance, 'custom_billing_interval_count', 1))

        if billing_cycle == 'custom':
            if not custom_interval:
                raise serializers.ValidationError({
                    "custom_billing_interval": "This field is required when billing_cycle is 'custom' (choose 'day', 'week', 'month', or 'year')."
                })
            if not custom_count or int(custom_count) < 1:
                raise serializers.ValidationError({
                    "custom_billing_interval_count": "Must be a positive integer (>= 1) when billing_cycle is 'custom'."
                })
            count_int = int(custom_count)
            # Enforce Stripe's maximum 3-year billing interval limit
            max_limits = {'day': 1095, 'week': 156, 'month': 36, 'year': 3}
            max_allowed = max_limits.get(custom_interval, 36)
            if count_int > max_allowed:
                raise serializers.ValidationError({
                    "custom_billing_interval_count": f"Stripe allows a maximum custom billing interval of 3 years ({max_allowed} {custom_interval}s)."
                })
            attrs['custom_billing_interval_count'] = count_int
            # Auto-calculate validity_days if not explicitly provided
            if 'validity_days' not in attrs and not self.instance:
                approx_days = {'day': 1, 'week': 7, 'month': 30, 'year': 365}
                attrs['validity_days'] = count_int * approx_days.get(custom_interval, 30)
        else:
            # Clear custom interval fields when a standard cycle is selected
            if 'billing_cycle' in attrs and billing_cycle != 'custom':
                attrs['custom_billing_interval'] = None
                attrs['custom_billing_interval_count'] = 1

        return attrs

    def get_subscriber_count(self, obj):
        return obj.purchased_packages.filter(status='active').count()

    def _save_subtype_credits(self, instance, subtype_credits_data):
        if subtype_credits_data is None:
            return
        instance.subtype_credits.all().delete()
        for item in subtype_credits_data:
            PackageTypeSubtypeCredit.objects.create(
                package_type=instance,
                class_subtype=item['class_subtype'],
                credit_count=item['credit_count'],
            )

    def create(self, validated_data):
        from apps.payments.stripe_package_service import StripePackageService
        subtype_credits_data = validated_data.pop('subtype_credits', None)
        instance = super().create(validated_data)
        self._save_subtype_credits(instance, subtype_credits_data)
        StripePackageService.sync_package_to_stripe(instance)
        return instance

    def update(self, instance, validated_data):
        from apps.payments.stripe_package_service import StripePackageService
        subtype_credits_data = validated_data.pop('subtype_credits', None)
        instance = super().update(instance, validated_data)
        self._save_subtype_credits(instance, subtype_credits_data)
        StripePackageService.sync_package_to_stripe(instance, archive_existing=True)
        return instance


class PackageSerializer(serializers.ModelSerializer):
    package_type = serializers.PrimaryKeyRelatedField(queryset=PackageType.all_objects.all())
    package_type_name = serializers.CharField(source='package_type.name', read_only=True)
    service_type = serializers.CharField(source='package_type.service_type', read_only=True)
    class_subtype = serializers.UUIDField(source='package_type.class_subtype_id', read_only=True)
    class_subtype_name = serializers.CharField(source='package_type.class_subtype.name', read_only=True, default=None)
    subtype_balances = PackageSubtypeBalanceSerializer(many=True, read_only=True)
    is_membership = serializers.BooleanField(read_only=True)
    unlimited_classes = serializers.BooleanField(source='package_type.unlimited_classes', read_only=True)
    unlimited_appointments = serializers.BooleanField(source='package_type.unlimited_appointments', read_only=True)
    unlimited_events = serializers.BooleanField(source='package_type.unlimited_events', read_only=True)
    entitlements = serializers.SerializerMethodField()
    client_name = serializers.CharField(source='client.profile.nickname', read_only=True)
    client_email = serializers.CharField(source='client.email', read_only=True)
    location = LocationSerializer(source='package_type.location', read_only=True)
    is_canceled = serializers.SerializerMethodField()
    is_frozen = serializers.SerializerMethodField()
    freeze_reason = serializers.SerializerMethodField()
    assigned_by_email = serializers.CharField(source='assigned_by.email', read_only=True)

    class Meta:
        model = Package
        fields = [
            'id', 'client', 'client_name', 'client_email', 'package_type',
            'package_type_name', 'service_type', 'class_subtype', 'class_subtype_name', 'subtype_balances', 'is_membership',
            'credits_remaining', 'total_credits_allocated',
            'class_credits_remaining', 'total_class_credits_allocated', 'unlimited_classes',
            'appointment_credits_remaining', 'total_appointment_credits_allocated', 'unlimited_appointments',
            'event_credits_remaining', 'total_event_credits_allocated', 'unlimited_events',
            'entitlements',
            'purchased_at', 'expires_at', 'created_at',
            'location', 'status', 'cancel_at_period_end', 'is_canceled',
            'is_frozen', 'frozen_at', 'freeze_end_date', 'freeze_reason', 'cancelled_at',
            'grant_source', 'is_complimentary', 'assigned_by', 'assigned_by_email', 'price'
        ]
        read_only_fields = [
            'id', 'client_name', 'client_email', 'package_type_name', 'service_type', 'is_membership',
            'unlimited_classes', 'unlimited_appointments', 'unlimited_events', 'entitlements',
            'created_at', 'location', 'is_canceled', 'is_frozen', 'frozen_at', 'freeze_end_date',
            'freeze_reason', 'cancelled_at', 'grant_source', 'is_complimentary',
            'assigned_by', 'assigned_by_email', 'total_credits_allocated',
            'total_class_credits_allocated', 'total_appointment_credits_allocated', 'total_event_credits_allocated',
        ]
        extra_kwargs = {
            'credits_remaining': {'required': False},
            'class_credits_remaining': {'required': False},
            'appointment_credits_remaining': {'required': False},
            'event_credits_remaining': {'required': False},
            'expires_at': {'required': False},
            'price': {'required': False}
        }

    def get_entitlements(self, obj):
        if obj.is_membership:
            return {
                'classes': {
                    'unlimited': bool(obj.package_type.unlimited_classes),
                    'remaining': None if obj.package_type.unlimited_classes else obj.class_credits_remaining,
                    'total_allocated': None if obj.package_type.unlimited_classes else obj.total_class_credits_allocated,
                },
                'appointments': {
                    'unlimited': bool(obj.package_type.unlimited_appointments),
                    'remaining': None if obj.package_type.unlimited_appointments else obj.appointment_credits_remaining,
                    'total_allocated': None if obj.package_type.unlimited_appointments else obj.total_appointment_credits_allocated,
                },
                'events': {
                    'unlimited': bool(obj.package_type.unlimited_events),
                    'remaining': None if obj.package_type.unlimited_events else obj.event_credits_remaining,
                    'total_allocated': None if obj.package_type.unlimited_events else obj.total_event_credits_allocated,
                },
            }
        svc = obj.package_type.service_type
        return {
            'classes': {'unlimited': False, 'remaining': obj.credits_remaining if svc == 'classes' else 0, 'total_allocated': obj.total_credits_allocated if svc == 'classes' else 0},
            'appointments': {'unlimited': False, 'remaining': obj.credits_remaining if svc == 'appointments' else 0, 'total_allocated': obj.total_credits_allocated if svc == 'appointments' else 0},
            'events': {'unlimited': False, 'remaining': obj.credits_remaining if svc == 'events' else 0, 'total_allocated': obj.total_credits_allocated if svc == 'events' else 0},
        }

    def get_is_canceled(self, obj):
        return obj.status == 'canceled' or obj.cancel_at_period_end

    def get_is_frozen(self, obj):
        return obj.status == 'frozen'

    def get_freeze_reason(self, obj):
        if obj.status == 'frozen' and obj.freeze_reason:
            return obj.freeze_reason
        return None

    def validate(self, attrs):
        request = self.context.get('request')
        client = attrs.get('client')
        package_type = attrs.get('package_type')
        credits_remaining = attrs.get('credits_remaining')
        expires_at = attrs.get('expires_at')

        # Only apply manual assignment validations on creation
        if not self.instance:
            tenant = getattr(request, 'tenant', None) if request else None
            if not tenant and client:
                tenant = client.tenant

            if not client:
                raise serializers.ValidationError({"client": "Client is required."})
            if not package_type:
                raise serializers.ValidationError({"package_type": "Package type is required."})

            # Anti-Fraud 1: Tenant Isolation
            if tenant:
                if client.tenant_id != tenant.id:
                    raise serializers.ValidationError({"client": "Target client does not belong to your gym."})
                if package_type.tenant_id != tenant.id:
                    raise serializers.ValidationError({"package_type": "Package type does not belong to your gym."})

            # Anti-Fraud 2: Target user must be an active CLIENT
            if client.role != UserRole.CLIENT:
                raise serializers.ValidationError({"client": "Packages can only be assigned to clients."})
            if not client.is_active:
                raise serializers.ValidationError({"client": "Cannot assign a package to an inactive client."})

            # Anti-Fraud 3: PackageType must be active
            if not package_type.is_active:
                raise serializers.ValidationError({"package_type": "This package type is inactive."})

            # Anti-Fraud 4: Strict credit limit check (allow unlimited flags for memberships)
            is_membership = package_type.service_type == PackageType.ServiceType.MEMBERSHIP
            has_unlimited = is_membership and (
                package_type.unlimited_classes
                or package_type.unlimited_appointments
                or package_type.unlimited_events
            )
            if not has_unlimited and package_type.credit_count <= 0:
                raise serializers.ValidationError({"package_type": "Package type must have a positive credit count."})

            if not is_membership and credits_remaining is not None:
                if credits_remaining <= 0:
                    raise serializers.ValidationError({"credits_remaining": "Credits remaining must be greater than zero."})
                if credits_remaining > package_type.credit_count:
                    raise serializers.ValidationError({
                        "credits_remaining": f"Credits cannot exceed the package type limit of {package_type.credit_count}."
                    })

            # Anti-Fraud 5: Expiration date validation (finite duration)
            if expires_at is not None:
                if expires_at <= timezone.now():
                    raise serializers.ValidationError({"expires_at": "Expiration date must be in the future."})
                max_validity = timezone.now() + timedelta(days=max(package_type.validity_days * 2, 365))
                if expires_at > max_validity:
                    raise serializers.ValidationError({"expires_at": "Expiration date exceeds the maximum allowable validity period."})

            if request and tenant:
                now = timezone.now()
                month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

                monthly_tenant_free_count = Package.objects.filter(
                    tenant=tenant,
                    is_complimentary=True,
                    assigned_by__isnull=False,
                    created_at__gte=month_start
                ).exclude(
                    grant_source__in=[
                        PackageGrantSource.REWARD_RULE,
                        PackageGrantSource.REWARD_REDEMPTION,
                    ]
                ).count()

                if monthly_tenant_free_count >= 3:
                    raise serializers.ValidationError({
                        "detail": "Monthly limit of 3 free package assignments for this gym has been reached for this month."
                    })

                monthly_client_free_count = Package.objects.filter(
                    tenant=tenant,
                    client=client,
                    is_complimentary=True,
                    assigned_by__isnull=False,
                    created_at__gte=month_start
                ).exclude(
                    grant_source__in=[
                        PackageGrantSource.REWARD_RULE,
                        PackageGrantSource.REWARD_REDEMPTION,
                    ]
                ).count()

                if monthly_client_free_count >= 3:
                    raise serializers.ValidationError({
                        "detail": "This client has already received the maximum of 3 free packages for this month."
                    })

        return attrs

    def create(self, validated_data):
        request = self.context.get('request')
        pkg_type = validated_data['package_type']
        if not validated_data.get('credits_remaining'):
            validated_data['credits_remaining'] = pkg_type.credit_count
        if not validated_data.get('expires_at'):
            validated_data['expires_at'] = timezone.now() + timedelta(days=pkg_type.validity_days)

        # Mark as complimentary/free manual assignment
        validated_data['is_complimentary'] = True
        validated_data['grant_source'] = PackageGrantSource.MANUAL_COMPLIMENTARY
        if validated_data.get('price') is None:
            from decimal import Decimal
            validated_data['price'] = Decimal('0.00')

        if request and request.user:
            validated_data['assigned_by'] = request.user
            if not validated_data.get('tenant'):
                validated_data['tenant'] = getattr(request, 'tenant', None) or request.user.tenant

        return super().create(validated_data)


class BookingCreateSerializer(serializers.ModelSerializer):
    session = serializers.PrimaryKeyRelatedField(
        queryset=ClassSession.all_objects.all()
    )
    client = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        required=False,
        allow_null=True
    )
    spot = serializers.PrimaryKeyRelatedField(
        queryset=Spot.all_objects.all(),
        required=False,
        allow_null=True
    )
    is_guest = serializers.BooleanField(required=False, default=False)

    class Meta:
        model = Booking
        fields = ['id', 'session', 'join_mode', 'music_preference', 'client', 'spot', 'is_guest']
        validators = []  # Clear default UniqueTogetherValidator to prevent DRF from requiring client field

    def validate(self, data):
        session = data['session']
        if session.status != 'scheduled':
            raise serializers.ValidationError("Cannot book a session that is not in scheduled status.")

        spot = data.get('spot')
        if spot:
            if not session.layout:
                raise serializers.ValidationError({"spot": "This class does not have an assigned room layout."})
            if spot.layout_id != session.layout_id:
                raise serializers.ValidationError({"spot": "Selected spot does not belong to this class's room layout."})
            if not spot.spot_type.is_bookable:
                raise serializers.ValidationError({"spot": "Selected spot is non-bookable."})
            if spot.is_blocked:
                raise serializers.ValidationError({"spot": "Selected spot is blocked."})
            blocked_list = [str(b) for b in (session.blocked_spots or [])]
            if str(spot.id) in blocked_list:
                raise serializers.ValidationError({"spot": "Selected spot is blocked for this class occurrence."})

        return data


class BookingReadSerializer(serializers.ModelSerializer):
    session = ClassSessionSerializer(read_only=True)
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_name = serializers.SerializerMethodField()
    client_first_name = serializers.CharField(source='client.first_name', read_only=True, default='')
    client_last_name = serializers.CharField(source='client.last_name', read_only=True, default='')
    session_name = serializers.CharField(source='session.template.name', read_only=True, default='')
    staff_name = serializers.SerializerMethodField()
    spot_label = serializers.CharField(source='spot.label', read_only=True, default=None)
    spot_number = serializers.IntegerField(source='spot.number', read_only=True, default=None)

    class Meta:
        model = Booking
        fields = [
            'id', 'client', 'client_email', 'client_name', 'client_first_name', 'client_last_name',
            'session', 'session_name', 'staff_name', 'spot', 'spot_label',
            'spot_number', 'is_guest', 'status', 'credit_source', 'credits_used', 'checked_in_at',
            'checked_out_at', 'join_mode', 'music_preference', 'is_late_cancel', 'cancelled_at',
            'cancellation_reason', 'created_at', 'updated_at'
        ]

    def get_client_name(self, obj):
        if not obj.client:
            return ""
        profile = getattr(obj.client, 'profile', None)
        if profile:
            full_name = f"{profile.first_name or ''} {profile.last_name or ''}".strip()
            if full_name:
                return full_name
            if profile.nickname:
                return profile.nickname
        user_name = f"{obj.client.first_name or ''} {obj.client.last_name or ''}".strip()
        if user_name:
            return user_name
        return obj.client.email.split('@')[0] if obj.client.email else ""

    def get_staff_name(self, obj):
        session = getattr(obj, 'session', None)
        staff = getattr(session, 'staff', None) if session else None
        if not staff:
            return ""
        profile = getattr(staff, 'profile', None)
        if profile:
            full_name = f"{profile.first_name or ''} {profile.last_name or ''}".strip()
            if full_name:
                return full_name
            if profile.nickname:
                return profile.nickname
        user_name = f"{staff.first_name or ''} {staff.last_name or ''}".strip()
        if user_name:
            return user_name
        return staff.email.split('@')[0] if staff.email else ""


class BookingChangeSpotSerializer(serializers.Serializer):
    spot_id = serializers.UUIDField(required=True)


class BookingEditSerializer(serializers.ModelSerializer):
    class Meta:
        model = Booking
        fields = ['join_mode', 'music_preference', 'status', 'checked_in_at']


class AppointmentSerializer(serializers.ModelSerializer):
    client = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        required=False,
        allow_null=True
    )
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_name = serializers.SerializerMethodField()
    client_image = serializers.SerializerMethodField()
    client_rx_level = serializers.SerializerMethodField()
    client_level = serializers.SerializerMethodField()
    provider_name = serializers.SerializerMethodField()
    staff_name = serializers.SerializerMethodField()
    staff_image = serializers.SerializerMethodField()
    provider_image = serializers.SerializerMethodField()
    location_name = serializers.CharField(source='location.name', read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True)

    class Meta:
        model = Appointment
        fields = [
            'id', 'client', 'client_email', 'client_name', 'client_image',
            'client_rx_level', 'client_level', 'provider', 'provider_name',
            'staff_name', 'staff_image', 'provider_image',
            'location', 'location_name', 'room', 'room_name',
            'start_at', 'end_at', 'status', 'credit_source', 'credits_used', 'created_at'
        ]
        read_only_fields = [
            'id', 'client_email', 'client_name', 'client_image',
            'client_rx_level', 'client_level', 'provider_name', 'staff_name',
            'staff_image', 'provider_image', 'location_name', 'room_name',
            'credits_used', 'created_at'
        ]

    def get_client_name(self, obj):
        if not obj.client:
            return ""
        profile = getattr(obj.client, 'profile', None)
        if profile:
            full_name = f"{profile.first_name or ''} {profile.last_name or ''}".strip()
            if full_name:
                return full_name
            if profile.nickname:
                return profile.nickname
        user_name = f"{obj.client.first_name or ''} {obj.client.last_name or ''}".strip()
        if user_name:
            return user_name
        return obj.client.email.split('@')[0] if obj.client.email else ""

    def get_client_image(self, obj):
        if not obj.client:
            return None
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_client_rx_level(self, obj):
        if not obj.client:
            return "RX1"
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'level', None):
            return profile.level
        return "RX1"

    def get_client_level(self, obj):
        return self.get_client_rx_level(obj)

    def get_provider_name(self, obj):
        staff = getattr(obj, 'provider', None) or getattr(obj, 'staff', None)
        if not staff:
            return ""
        profile = getattr(staff, 'profile', None)
        if profile:
            nickname = getattr(profile, 'nickname', None)
            if nickname:
                return nickname
            full_name = f"{getattr(profile, 'first_name', '')} {getattr(profile, 'last_name', '')}".strip()
            if full_name:
                return full_name
        return staff.email if staff else ""

    def get_staff_name(self, obj):
        return self.get_provider_name(obj)

    def get_staff_image(self, obj):
        staff = getattr(obj, 'provider', None) or getattr(obj, 'staff', None)
        if not staff:
            return None
        profile = getattr(staff, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_provider_image(self, obj):
        return self.get_staff_image(obj)

    def to_representation(self, instance):
        now = timezone.now()
        is_past = (instance.end_at and instance.end_at <= now) or (not instance.end_at and instance.start_at and instance.start_at <= now)
        if instance.status == 'scheduled' and is_past:
            instance.status = 'completed'
            if getattr(instance, 'pk', None):
                Appointment.all_objects.filter(id=instance.id, status='scheduled').update(status='completed')
        return super().to_representation(instance)

    def create(self, validated_data):
        start_at = validated_data.get('start_at')
        end_at = validated_data.get('end_at')
        now = timezone.now()
        is_past = (end_at and end_at <= now) or (not end_at and start_at and start_at <= now)
        if is_past and validated_data.get('status', 'scheduled') == 'scheduled':
            validated_data['status'] = 'completed'

        request = self.context.get('request')
        if request and not validated_data.get('tenant'):
            validated_data['tenant'] = getattr(request, 'tenant', None) or (request.user.tenant if getattr(request, 'user', None) else None)

        return super().create(validated_data)

    def validate(self, data):
        start = data.get('start_at') or (self.instance.start_at if self.instance else None)
        end = data.get('end_at') or (self.instance.end_at if self.instance else None)
        if start and end and start >= end:
            raise serializers.ValidationError("End time must be after start time.")
        location = data.get('location') or (self.instance.location if self.instance else None)
        room = data.get('room') or (self.instance.room if self.instance else None)
        if location and room and room.location_id != location.id:
            raise serializers.ValidationError({"room": "Selected room does not belong to the selected location."})
        return data


class WaitlistSerializer(serializers.ModelSerializer):
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_name = serializers.SerializerMethodField()
    client_image = serializers.SerializerMethodField()
    session_title = serializers.CharField(source='session.template.name', read_only=True)
    session_start_at = serializers.DateTimeField(source='session.start_at', read_only=True)
    session_end_at = serializers.DateTimeField(source='session.end_at', read_only=True)
    location_id = serializers.UUIDField(source='session.template.location_id', read_only=True)
    location_name = serializers.CharField(source='session.template.location.name', read_only=True)
    staff_name = serializers.SerializerMethodField()
    session_capacity = serializers.IntegerField(source='session.capacity', read_only=True)
    session_booked_count = serializers.SerializerMethodField()

    class Meta:
        model = Waitlist
        fields = [
            'id', 'client', 'client_email', 'client_name', 'client_image',
            'session', 'session_title', 'session_start_at', 'session_end_at',
            'location_id', 'location_name', 'staff_name', 'session_capacity', 'session_booked_count',
            'position', 'status', 'offered_at', 'expires_at', 'created_at',
        ]
        read_only_fields = [
            'id', 'client_email', 'client_name', 'client_image',
            'session_title', 'session_start_at', 'session_end_at',
            'location_id', 'location_name', 'staff_name', 'session_capacity', 'session_booked_count',
            'position', 'created_at',
        ]

    def get_client_name(self, obj):
        return _format_user_name(obj.client)

    def get_client_image(self, obj):
        profile = getattr(obj.client, 'profile', None) if obj.client else None
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            return request.build_absolute_uri(profile.profile_image.url) if request else profile.profile_image.url
        return None

    def get_staff_name(self, obj):
        session = getattr(obj, 'session', None)
        return _format_user_name(session.staff) if session and session.staff else ""

    def get_session_booked_count(self, obj):
        session = getattr(obj, 'session', None)
        if session and hasattr(session, 'bookings'):
            return session.bookings.filter(status__in=['booked', 'checked_in', 'attended']).count()
        return 0


class SubstituteRequestSerializer(serializers.ModelSerializer):
    session_details = ClassSessionSerializer(source='session', read_only=True)
    requested_by_email = serializers.CharField(source='requested_by_staff.email', read_only=True)
    accepted_by_email = serializers.CharField(source='accepted_by_staff.email', read_only=True)

    class Meta:
        model = SubstituteRequest
        fields = [
            'id', 'session', 'session_details', 'requested_by_staff', 'requested_by_email',
            'accepted_by_staff', 'accepted_by_email', 'status', 'created_at'
        ]
        read_only_fields = ['id', 'session_details', 'requested_by_email', 'accepted_by_email', 'created_at']


class PaymentSerializer(serializers.ModelSerializer):
    client_email = serializers.CharField(source='client.email', read_only=True)

    class Meta:
        model = Payment
        fields = ['id', 'client', 'client_email', 'amount', 'type', 'related_booking', 'package', 'package_type', 'status', 'provider_ref', 'idempotency_key', 'created_at']
        read_only_fields = ['id', 'client_email', 'created_at']


class CancellationPolicySerializer(serializers.ModelSerializer):
    template_name = serializers.CharField(source='template.name', read_only=True)

    class Meta:
        model = CancellationPolicy
        fields = ['id', 'scope_type', 'template', 'template_name', 'membership_tier', 'cutoff_hours', 'late_fee_amount', 'created_at']
        read_only_fields = ['id', 'template_name', 'created_at']


class StaffAssignClientSerializer(serializers.ModelSerializer):
    staff = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    client = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    staff_name = serializers.SerializerMethodField()
    client_name = serializers.SerializerMethodField()
    client_email = serializers.EmailField(source='client.email', read_only=True)

    class Meta:
        model = StaffClientAssignment
        fields = ['id', 'staff', 'client', 'staff_name', 'client_name', 'client_email']
        read_only_fields = ['id', 'staff_name', 'client_name', 'client_email']

    def get_staff_name(self, obj):
        prof = getattr(obj.staff, 'profile', None)
        if prof:
            name = f"{getattr(prof, 'first_name', '')} {getattr(prof, 'last_name', '')}".strip() or getattr(prof, 'nickname', '')
            if name:
                return name
        return obj.staff.email

    def get_client_name(self, obj):
        prof = getattr(obj.client, 'profile', None)
        if prof:
            name = f"{getattr(prof, 'first_name', '')} {getattr(prof, 'last_name', '')}".strip() or getattr(prof, 'nickname', '')
            if name:
                return name
        return obj.client.email

    def validate(self, data):
        staff = data['staff']
        client = data['client']
        if staff.tenant_id != client.tenant_id:
            raise serializers.ValidationError("Staff and Client must belong to the same gym.")
        if staff.role not in [UserRole.TRAINER, UserRole.GYM_OWNER, UserRole.GYM_MANAGER]:
            raise serializers.ValidationError({"staff": "Assigned coach must be a trainer, gym manager, or gym owner."})
        if client.role != UserRole.CLIENT:
            raise serializers.ValidationError({"client": "Target user must be a client."})
        return data

    def create(self, validated_data):
        from apps.users.models import UserProfile
        staff = validated_data['staff']
        client = validated_data['client']
        request = self.context.get('request')
        tenant = (
            validated_data.get('tenant')
            or getattr(request, 'tenant', None)
            or client.tenant
            or staff.tenant
        )
        assignment, _ = StaffClientAssignment.all_objects.get_or_create(
            staff=staff,
            client=client,
            defaults={'tenant': tenant},
        )
        profile, _ = UserProfile.objects.get_or_create(user=client)
        if profile.assigned_trainer_id != staff.id:
            profile.assigned_trainer = staff
            profile.save(update_fields=['assigned_trainer'])
        return assignment

class FacilityAccessLogSerializer(serializers.ModelSerializer):
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_name = serializers.SerializerMethodField()
    location_name = serializers.CharField(source='location.name', read_only=True)

    class Meta:
        model = FacilityAccessLog
        fields = ['id', 'client', 'client_name', 'client_email', 'location', 'location_name', 'checked_in_at', 'checked_out_at']
        read_only_fields = ['id', 'checked_in_at', 'checked_out_at']

    def get_client_name(self, obj):
        try:
            profile = obj.client.profile
            name = f"{profile.first_name} {profile.last_name}".strip()
            return name if name else obj.client.email
        except Exception:
            return obj.client.email


class ClientBookingPreferenceSerializer(serializers.ModelSerializer):
    remote_session = serializers.SerializerMethodField()
    client_email = serializers.EmailField(source='client.email', read_only=True)

    class Meta:
        model = ClientBookingPreference
        fields = [
            'id',
            'client',
            'client_email',
            'join_mode',
            'remote_session',
            'virtual_coach',
            'music_preference',
            'created_at',
            'updated_at',
        ]
        read_only_fields = ['id', 'client', 'client_email', 'remote_session', 'created_at', 'updated_at']

    def get_remote_session(self, obj):
        return obj.join_mode

    def to_internal_value(self, data):
        normalized = data.copy() if hasattr(data, 'copy') else dict(data)

        # 1. Map join_mode / remote_session / attendance_type
        for key in ['remote_session', 'remoteSession', 'Remote Session', 'attendance_type', 'attendanceType']:
            if key in normalized and 'join_mode' not in normalized:
                val = normalized.pop(key)
                if isinstance(val, bool):
                    normalized['join_mode'] = 'remote' if val else 'physical'
                else:
                    normalized['join_mode'] = str(val)

        # If join_mode itself is a boolean
        if 'join_mode' in normalized and isinstance(normalized['join_mode'], bool):
            normalized['join_mode'] = 'remote' if normalized['join_mode'] else 'physical'

        # 2. Map virtual_coach
        for key in ['virtualCoach', 'Virtual Coach', 'virtual_coaching']:
            if key in normalized and 'virtual_coach' not in normalized:
                val = normalized.pop(key)
                if isinstance(val, bool):
                    normalized['virtual_coach'] = 'virtual' if val else 'in_person'
                else:
                    normalized['virtual_coach'] = str(val)

        if 'virtual_coach' in normalized and isinstance(normalized['virtual_coach'], bool):
            normalized['virtual_coach'] = 'virtual' if normalized['virtual_coach'] else 'in_person'

        # 3. Map music_preference
        for key in ['musicPreference', 'Music Preference', 'music']:
            if key in normalized and 'music_preference' not in normalized:
                val = normalized.pop(key)
                if isinstance(val, bool):
                    normalized['music_preference'] = 'standard' if val else ''
                else:
                    normalized['music_preference'] = str(val)

        if 'music_preference' in normalized and isinstance(normalized['music_preference'], bool):
            normalized['music_preference'] = 'standard' if normalized['music_preference'] else ''

        return super().to_internal_value(normalized)


# ==============================================================================
# MINDBODY-STYLE EVENTS & WORKSHOPS SERIALIZERS
# ==============================================================================

def _format_user_name(user):
    if not user:
        return ""
    profile = getattr(user, 'profile', None)
    if profile:
        name = getattr(profile, 'nickname', '') or f"{getattr(profile, 'first_name', '')} {getattr(profile, 'last_name', '')}".strip()
        if name:
            return name
    return user.email


class EventSessionSerializer(serializers.ModelSerializer):
    room_name = serializers.CharField(source='room.name', read_only=True, default='')
    instructor_name = serializers.SerializerMethodField()
    instructor_image = serializers.SerializerMethodField()
    staff_name = serializers.SerializerMethodField()
    staff_image = serializers.SerializerMethodField()
    is_instructor_unavailable = serializers.SerializerMethodField()
    instructor_unavailability = serializers.SerializerMethodField()

    class Meta:
        model = EventSession
        fields = [
            'id', 'event', 'session_number', 'title', 'start_at', 'end_at',
            'room', 'room_name', 'instructor', 'instructor_name', 'instructor_image',
            'staff_name', 'staff_image', 'is_instructor_unavailable', 'instructor_unavailability',
            'status', 'created_at'
        ]
        read_only_fields = [
            'id', 'room_name', 'instructor_name', 'instructor_image',
            'staff_name', 'staff_image', 'is_instructor_unavailable', 'instructor_unavailability',
            'created_at'
        ]

    def _get_instructor_blackout(self, obj):
        cache_attr = '_cached_instructor_blackout'
        if not hasattr(obj, cache_attr):
            from .services import find_staff_blackout_overlap
            location = obj.event.location if getattr(obj, 'event', None) else None
            setattr(obj, cache_attr, find_staff_blackout_overlap(obj.instructor, obj.start_at, obj.end_at, location=location))
        return getattr(obj, cache_attr)

    def get_is_instructor_unavailable(self, obj):
        return self._get_instructor_blackout(obj) is not None

    def get_instructor_unavailability(self, obj):
        hit = self._get_instructor_blackout(obj)
        if not hit:
            return None
        b_obj, b_start, b_end = hit
        return {
            "id": str(b_obj.id),
            "weekday_or_date": b_obj.weekday_or_date,
            "start_time": b_obj.start_time.isoformat(),
            "end_time": b_obj.end_time.isoformat(),
            "start_at": b_start.isoformat(),
            "end_at": b_end.isoformat(),
        }

    def get_instructor_name(self, obj):
        return _format_user_name(obj.instructor)

    def get_instructor_image(self, obj):
        staff = obj.instructor
        if not staff:
            return None
        profile = getattr(staff, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_staff_name(self, obj):
        return self.get_instructor_name(obj)

    def get_staff_image(self, obj):
        return self.get_instructor_image(obj)


class EventListSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source='get_category_display', read_only=True)
    location_name = serializers.CharField(source='location.name', read_only=True)
    room_name = serializers.CharField(source='room.name', read_only=True, default='')
    primary_instructor_name = serializers.SerializerMethodField()
    primary_instructor_image = serializers.SerializerMethodField()
    staff_name = serializers.SerializerMethodField()
    staff_image = serializers.SerializerMethodField()
    provider_name = serializers.SerializerMethodField()
    provider_image = serializers.SerializerMethodField()
    my_enrollment = serializers.SerializerMethodField()

    class Meta:
        model = Event
        fields = [
            'id', 'title', 'category', 'category_display', 'description', 'image',
            'location', 'location_name', 'room', 'room_name',
            'primary_instructor', 'primary_instructor_name', 'primary_instructor_image',
            'staff_name', 'staff_image', 'provider_name', 'provider_image',
            'event_type', 'enrollment_type', 'start_at', 'end_at',
            'registration_opens_at', 'registration_closes_at',
            'capacity', 'waitlist_capacity', 'is_free', 'credits_required',
            'status', 'cancellation_cutoff_hours',
            'is_registration_open', 'enrolled_count', 'waitlist_count',
            'spots_remaining', 'is_full', 'is_waitlist_full',
            'my_enrollment', 'created_at'
        ]
        read_only_fields = [
            'id', 'category_display', 'location_name', 'room_name',
            'primary_instructor_name', 'primary_instructor_image',
            'staff_name', 'staff_image', 'provider_name', 'provider_image',
            'is_registration_open', 'enrolled_count',
            'waitlist_count', 'spots_remaining', 'is_full', 'is_waitlist_full',
            'my_enrollment', 'created_at'
        ]

    def get_primary_instructor_name(self, obj):
        return _format_user_name(obj.primary_instructor)

    def get_primary_instructor_image(self, obj):
        staff = obj.primary_instructor
        if not staff:
            return None
        profile = getattr(staff, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_staff_name(self, obj):
        return self.get_primary_instructor_name(obj)

    def get_staff_image(self, obj):
        return self.get_primary_instructor_image(obj)

    def get_provider_name(self, obj):
        return self.get_primary_instructor_name(obj)

    def get_provider_image(self, obj):
        return self.get_primary_instructor_image(obj)

    def get_my_enrollment(self, obj):
        request = self.context.get('request')
        if not request or not request.user or not request.user.is_authenticated:
            return None
        if hasattr(obj, 'my_enrollments_list'):
            enrollment = obj.my_enrollments_list[0] if obj.my_enrollments_list else None
        else:
            enrollment = obj.enrollments.filter(client=request.user).first()
        if not enrollment:
            return None
        return {
            "id": str(enrollment.id),
            "status": enrollment.status,
            "pricing_type": enrollment.pricing_type,
            "credits_deducted": enrollment.credits_deducted,
            "checked_in_at": enrollment.checked_in_at,
        }


class EventDetailSerializer(EventListSerializer):
    sessions = EventSessionSerializer(many=True, read_only=True)
    assistant_instructors_details = serializers.SerializerMethodField()

    class Meta(EventListSerializer.Meta):
        fields = EventListSerializer.Meta.fields + [
            'terms_and_conditions', 'assistant_instructors',
            'assistant_instructors_details', 'sessions'
        ]

    def get_assistant_instructors_details(self, obj):
        instructors = []
        for user in obj.assistant_instructors.all():
            image_url = None
            profile = getattr(user, 'profile', None)
            if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
                request = self.context.get('request')
                image_url = request.build_absolute_uri(profile.profile_image.url) if request else profile.profile_image.url
            instructors.append({
                "id": str(user.id),
                "name": _format_user_name(user),
                "email": user.email,
                "image": image_url,
                "staff_image": image_url,
            })
        return instructors


class EventCreateUpdateSerializer(serializers.ModelSerializer):
    location = serializers.PrimaryKeyRelatedField(queryset=Location.all_objects.all())
    room = serializers.PrimaryKeyRelatedField(queryset=Room.all_objects.all(), required=False, allow_null=True)
    primary_instructor = serializers.PrimaryKeyRelatedField(queryset=User.objects.all(), required=False, allow_null=True)
    assistant_instructors = serializers.PrimaryKeyRelatedField(many=True, queryset=User.objects.all(), required=False)

    sessions = serializers.ListField(
        child=serializers.DictField(),
        required=False,
        write_only=True
    )

    class Meta:
        model = Event
        fields = [
            'id', 'title', 'category', 'description', 'image',
            'location', 'room', 'primary_instructor', 'assistant_instructors',
            'event_type', 'enrollment_type', 'start_at', 'end_at',
            'registration_opens_at', 'registration_closes_at',
            'capacity', 'waitlist_capacity', 'is_free', 'credits_required',
            'status', 'cancellation_cutoff_hours', 'terms_and_conditions',
            'sessions'
        ]
        read_only_fields = ['id']

    def to_internal_value(self, data):
        import json
        normalized = data.copy() if hasattr(data, 'copy') else dict(data)

        if 'sessions' in normalized:
            raw_sessions = normalized['sessions']
            if isinstance(raw_sessions, str):
                raw_sessions = raw_sessions.strip()
                if not raw_sessions:
                    normalized.pop('sessions', None)
                else:
                    try:
                        normalized['sessions'] = json.loads(raw_sessions)
                    except Exception:
                        pass
            elif isinstance(raw_sessions, list):
                filtered = [s for s in raw_sessions if s not in (None, '', {})]
                if not filtered:
                    normalized.pop('sessions', None)
                else:
                    normalized['sessions'] = filtered

        if 'assistant_instructors' in normalized and isinstance(normalized['assistant_instructors'], str):
            try:
                normalized['assistant_instructors'] = json.loads(normalized['assistant_instructors'])
            except Exception:
                pass

        return super().to_internal_value(normalized)

    def validate(self, data):
        from zoneinfo import ZoneInfo
        start_at = data.get('start_at', getattr(self.instance, 'start_at', None))
        end_at = data.get('end_at', getattr(self.instance, 'end_at', None))
        if start_at and end_at and end_at <= start_at:
            raise serializers.ValidationError({"end_at": "Event end time must be after start time."})

        location = data.get('location') or getattr(self.instance, 'location', None)
        room = data.get('room') or getattr(self.instance, 'room', None)
        if location and room and room.location_id != location.id:
            raise serializers.ValidationError({"room": "Selected room does not belong to the selected location."})

        event_type = data.get('event_type', getattr(self.instance, 'event_type', 'single'))
        if event_type == 'single' and start_at and end_at:
            tz_name = getattr(location, 'timezone', 'UTC') or 'UTC'
            try:
                tz = ZoneInfo(tz_name)
            except Exception:
                tz = ZoneInfo('UTC')
            local_start = start_at.astimezone(tz) if timezone.is_aware(start_at) else start_at
            local_end = end_at.astimezone(tz) if timezone.is_aware(end_at) else end_at
            if local_start.date() != local_end.date():
                msg = "A single session event cannot span multiple days. Start and end dates must be on the same day."
                raise serializers.ValidationError({"end_at": msg, "detail": msg})
            sessions_data = data.get('sessions')
            if sessions_data and len(sessions_data) > 1:
                msg = "A single session event cannot have multiple sessions across different days."
                raise serializers.ValidationError({"sessions": msg, "detail": msg})

        reg_opens = data.get('registration_opens_at', getattr(self.instance, 'registration_opens_at', None))
        reg_closes = data.get('registration_closes_at', getattr(self.instance, 'registration_closes_at', None))
        if reg_opens and reg_closes and reg_closes <= reg_opens:
            raise serializers.ValidationError({"registration_closes_at": "Registration close time must be after open time."})

        is_free = data.get('is_free', getattr(self.instance, 'is_free', False))
        credits_required = data.get('credits_required', getattr(self.instance, 'credits_required', 1))
        if not is_free and credits_required < 1:
            raise serializers.ValidationError({"credits_required": "Paid events require at least 1 client pass credit."})

        capacity = data.get('capacity', getattr(self.instance, 'capacity', None))
        if capacity is not None and capacity <= 0:
            raise serializers.ValidationError({"capacity": "Capacity must be greater than zero."})

        return data

    def create(self, validated_data):
        from .event_services import create_event
        sessions_data = validated_data.pop('sessions', None)
        request = self.context.get('request')
        tenant = request.tenant if request and hasattr(request, 'tenant') else validated_data['location'].tenant
        return create_event(tenant=tenant, validated_data=validated_data, sessions_data=sessions_data)

    def update(self, instance, validated_data):
        assistant_instructors = validated_data.pop('assistant_instructors', None)
        sessions_data = validated_data.pop('sessions', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if assistant_instructors is not None:
            instance.assistant_instructors.set(assistant_instructors)

        if sessions_data is not None:
            instance.sessions.all().delete()
            request = self.context.get('request')
            tenant = request.tenant if request and hasattr(request, 'tenant') else instance.tenant
            from .event_services import create_event_session
            for idx, s in enumerate(sessions_data, start=1):
                create_event_session(tenant=tenant, event=instance, session_data=s, index=idx)
        return instance


class EventEnrollmentSerializer(serializers.ModelSerializer):
    client = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.all(),
        required=False,
        allow_null=True
    )
    client_name = serializers.SerializerMethodField()
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_image = serializers.SerializerMethodField()
    client_rx_level = serializers.SerializerMethodField()
    client_level = serializers.SerializerMethodField()
    provider = serializers.UUIDField(source='event.primary_instructor.id', read_only=True, allow_null=True)
    provider_name = serializers.SerializerMethodField()
    staff_name = serializers.SerializerMethodField()
    staff_image = serializers.SerializerMethodField()
    provider_image = serializers.SerializerMethodField()
    primary_instructor_name = serializers.SerializerMethodField()
    primary_instructor_image = serializers.SerializerMethodField()
    location = serializers.UUIDField(source='event.location.id', read_only=True)
    location_name = serializers.CharField(source='event.location.name', read_only=True)
    room = serializers.UUIDField(source='event.room.id', read_only=True, allow_null=True)
    room_name = serializers.CharField(source='event.room.name', read_only=True, default='')
    event_title = serializers.CharField(source='event.title', read_only=True)
    event_category = serializers.CharField(source='event.category', read_only=True)
    event_start_at = serializers.DateTimeField(source='event.start_at', read_only=True)
    event_end_at = serializers.DateTimeField(source='event.end_at', read_only=True)
    package_name = serializers.CharField(source='credit_source.package_type.name', read_only=True, default='')

    class Meta:
        model = EventEnrollment
        fields = [
            'id', 'event', 'event_title', 'event_category', 'event_start_at', 'event_end_at',
            'location', 'location_name', 'room', 'room_name',
            'client', 'client_name', 'client_email', 'client_image',
            'client_rx_level', 'client_level',
            'provider', 'provider_name', 'staff_name', 'staff_image', 'provider_image',
            'primary_instructor_name', 'primary_instructor_image',
            'status', 'pricing_type', 'credit_source', 'package_name',
            'credits_deducted', 'checked_in_at', 'cancelled_at',
            'cancellation_reason', 'notes', 'created_at'
        ]
        read_only_fields = [
            'id', 'event_title', 'event_category', 'event_start_at', 'event_end_at',
            'location', 'location_name', 'room', 'room_name',
            'client_name', 'client_email', 'client_image', 'client_rx_level', 'client_level',
            'provider', 'provider_name', 'staff_name', 'staff_image', 'provider_image',
            'primary_instructor_name', 'primary_instructor_image',
            'package_name', 'pricing_type', 'credits_deducted', 'checked_in_at',
            'cancelled_at', 'created_at'
        ]

    def get_client_name(self, obj):
        if not obj.client:
            return ""
        profile = getattr(obj.client, 'profile', None)
        if profile:
            full_name = f"{profile.first_name or ''} {profile.last_name or ''}".strip()
            if full_name:
                return full_name
            if profile.nickname:
                return profile.nickname
        user_name = f"{obj.client.first_name or ''} {obj.client.last_name or ''}".strip()
        if user_name:
            return user_name
        return obj.client.email.split('@')[0] if obj.client.email else ""

    def get_client_image(self, obj):
        if not obj.client:
            return None
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_client_rx_level(self, obj):
        if not obj.client:
            return "RX1"
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'level', None):
            return profile.level
        return "RX1"

    def get_client_level(self, obj):
        return self.get_client_rx_level(obj)

    def get_primary_instructor_name(self, obj):
        event = getattr(obj, 'event', None)
        staff = getattr(event, 'primary_instructor', None) if event else None
        if not staff:
            return ""
        profile = getattr(staff, 'profile', None)
        if profile:
            nickname = getattr(profile, 'nickname', None)
            if nickname:
                return nickname
            full_name = f"{getattr(profile, 'first_name', '')} {getattr(profile, 'last_name', '')}".strip()
            if full_name:
                return full_name
        return staff.email if staff else ""

    def get_staff_name(self, obj):
        return self.get_primary_instructor_name(obj)

    def get_provider_name(self, obj):
        return self.get_primary_instructor_name(obj)

    def get_primary_instructor_image(self, obj):
        event = getattr(obj, 'event', None)
        staff = getattr(event, 'primary_instructor', None) if event else None
        if not staff:
            return None
        profile = getattr(staff, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_staff_image(self, obj):
        return self.get_primary_instructor_image(obj)

    def get_provider_image(self, obj):
        return self.get_primary_instructor_image(obj)


class EventEnrollRequestSerializer(serializers.Serializer):
    client_id = serializers.UUIDField(required=False, help_text="Optional target client ID if staff is enrolling member")
    is_complimentary = serializers.BooleanField(default=False, help_text="Allow staff to grant complimentary entry")
    notes = serializers.CharField(required=False, allow_blank=True, default="")


class EventRosterSerializer(serializers.ModelSerializer):
    client_id = serializers.UUIDField(source='client.id', read_only=True)
    client_name = serializers.SerializerMethodField()
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_image = serializers.SerializerMethodField()
    client_rx_level = serializers.SerializerMethodField()
    client_level = serializers.SerializerMethodField()
    attended_sessions_ids = serializers.PrimaryKeyRelatedField(
        source='attended_sessions', many=True, read_only=True
    )

    class Meta:
        model = EventEnrollment
        fields = [
            'id', 'client_id', 'client_name', 'client_email',
            'client_image', 'client_rx_level', 'client_level',
            'status', 'pricing_type', 'credits_deducted',
            'checked_in_at', 'attended_sessions_ids', 'notes', 'created_at'
        ]

    def get_client_name(self, obj):
        return _format_user_name(obj.client)

    def get_client_image(self, obj):
        if not obj.client:
            return None
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'profile_image', None) and hasattr(profile.profile_image, 'url'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri(profile.profile_image.url)
            return profile.profile_image.url
        return None

    def get_client_rx_level(self, obj):
        if not obj.client:
            return "RX1"
        profile = getattr(obj.client, 'profile', None)
        if profile and getattr(profile, 'level', None):
            return profile.level
        return "RX1"

    def get_client_level(self, obj):
        return self.get_client_rx_level(obj)


class TenantBookingSettingsSerializer(serializers.ModelSerializer):
    session_late_cancellation = serializers.IntegerField(source='session_late_cancellation_hours', required=False, min_value=0)
    appointment_late_cancellation = serializers.IntegerField(source='appointment_late_cancellation_hours', required=False, min_value=0)
    cooldown_minutes = serializers.IntegerField(source='staff_cooldown_minutes', required=False, min_value=0)

    class Meta:
        model = TenantBookingSettings
        fields = [
            'id', 'tenant',
            'is_available_for_scheduling',
            'session_late_cancellation_hours', 'session_booking_credits',
            'appointment_late_cancellation_hours', 'appointment_booking_credits',
            'staff_cooldown_minutes', 'cooldown_minutes',
            'session_late_cancellation', 'appointment_late_cancellation',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'tenant', 'created_at', 'updated_at']

    def update(self, instance, validated_data):
        updated = super().update(instance, validated_data)
        if 'is_available_for_scheduling' in validated_data and updated.tenant_id:
            try:
                from apps.core.tenants.models import Tenant
                Tenant.objects.filter(id=updated.tenant_id).update(
                    is_available_for_scheduling=updated.is_available_for_scheduling
                )
            except Exception:
                pass
        return updated

    def to_internal_value(self, data):
        data = data.copy() if hasattr(data, 'copy') else dict(data)
        if 'session_late_cancellation' in data and 'session_late_cancellation_hours' not in data:
            data['session_late_cancellation_hours'] = data['session_late_cancellation']
        if 'appointment_late_cancellation' in data and 'appointment_late_cancellation_hours' not in data:
            data['appointment_late_cancellation_hours'] = data['appointment_late_cancellation']
        if 'session_credits' in data and 'session_booking_credits' not in data:
            data['session_booking_credits'] = data['session_credits']
        if 'appointment_credits' in data and 'appointment_booking_credits' not in data:
            data['appointment_booking_credits'] = data['appointment_credits']
        if 'cooldown_minutes' in data and 'staff_cooldown_minutes' not in data:
            data['staff_cooldown_minutes'] = data['cooldown_minutes']
        return super().to_internal_value(data)

    def validate_staff_cooldown_minutes(self, value):
        if value < 0:
            raise serializers.ValidationError("Staff cooldown minutes cannot be negative.")
        return value

    def validate_session_booking_credits(self, value):
        if value < 1:
            raise serializers.ValidationError("Session booking credits must be at least 1.")
        return value

    def validate_appointment_booking_credits(self, value):
        if value < 1:
            raise serializers.ValidationError("Appointment booking credits must be at least 1.")
        return value

    def validate_session_late_cancellation_hours(self, value):
        if value < 0:
            raise serializers.ValidationError("Session late cancellation period cannot be negative.")
        return value

    def validate_appointment_late_cancellation_hours(self, value):
        if value < 0:
            raise serializers.ValidationError("Appointment late cancellation period cannot be negative.")
        return value


class FreeCreditGrantSubtypeBalanceSerializer(serializers.ModelSerializer):
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True)

    class Meta:
        model = FreeCreditGrantSubtypeBalance
        fields = ['id', 'class_subtype', 'class_subtype_name', 'credits_granted', 'credits_remaining']
        read_only_fields = fields


class FreeCreditGrantSubtypeCreditInputSerializer(serializers.Serializer):
    class_subtype = serializers.PrimaryKeyRelatedField(queryset=ClassSubtype.all_objects.all())
    credits = serializers.IntegerField(min_value=1)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data_copy = dict(data)
            for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
                if alias in data_copy and 'class_subtype' not in data_copy:
                    data_copy['class_subtype'] = data_copy.get(alias)
            for alias in ('credit_count', 'quantity', 'credits_granted'):
                if alias in data_copy and 'credits' not in data_copy:
                    data_copy['credits'] = data_copy.get(alias)
            data = data_copy
        return super().to_internal_value(data)


class FreeCreditGrantSerializer(serializers.ModelSerializer):
    client_email = serializers.CharField(source='client.email', read_only=True)
    client_name = serializers.SerializerMethodField()
    location_name = serializers.CharField(source='location.name', read_only=True, default=None)
    granted_by_email = serializers.CharField(source='granted_by.email', read_only=True, default=None)
    class_subtype_name = serializers.CharField(source='class_subtype.name', read_only=True, default=None)
    all_subtypes = serializers.BooleanField(read_only=True)
    subtype_balances = FreeCreditGrantSubtypeBalanceSerializer(many=True, read_only=True)
    is_expired = serializers.BooleanField(read_only=True)

    class Meta:
        model = FreeCreditGrant
        fields = [
            'id', 'client', 'client_email', 'client_name',
            'location', 'location_name', 'granted_by', 'granted_by_email',
            'categories', 'all_subtypes', 'class_subtype', 'class_subtype_name', 'subtype_balances',
            'credits_granted', 'credits_remaining',
            'validity_days', 'expires_at', 'is_expired', 'limitations',
            'is_active', 'created_at',
        ]
        read_only_fields = fields

    def get_client_name(self, obj):
        return _format_user_name(obj.client)


class FreeCreditGrantItemSerializer(serializers.Serializer):
    categories = serializers.ListField(
        child=serializers.CharField(),
        required=False,
    )
    category = serializers.CharField(required=False)
    credits = serializers.IntegerField(min_value=1, required=False)
    validity_days = serializers.IntegerField(min_value=1, max_value=365, required=False)
    expires_at = serializers.DateTimeField(required=False)
    limitations = serializers.CharField(required=False, allow_blank=True, default='')
    location = serializers.PrimaryKeyRelatedField(
        queryset=Location.all_objects.all(), required=False, allow_null=True
    )
    all_subtypes = serializers.BooleanField(required=False, allow_null=True, default=None)
    class_subtype = serializers.PrimaryKeyRelatedField(
        queryset=ClassSubtype.all_objects.all(), required=False, allow_null=True
    )
    subtype_credits = FreeCreditGrantSubtypeCreditInputSerializer(many=True, required=False)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data_copy = dict(data)
            for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
                if alias in data_copy and 'class_subtype' not in data_copy:
                    data_copy['class_subtype'] = data_copy.get(alias)
            for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
                if alias in data_copy and 'subtype_credits' not in data_copy:
                    data_copy['subtype_credits'] = data_copy.get(alias)
            data = data_copy
        return super().to_internal_value(data)

    def validate(self, data):
        all_subtypes = data.get('all_subtypes')
        class_subtype = data.get('class_subtype')
        subtype_credits = data.get('subtype_credits') or []

        if all_subtypes is True:
            class_subtype = None
            subtype_credits = []
            data['class_subtype'] = None
            data['subtype_credits'] = []

        raw_cats = data.get('categories')
        if not raw_cats and data.get('category'):
            raw_cats = [data['category']]
        if not raw_cats and (class_subtype is not None or subtype_credits):
            raw_cats = ['sessions']
        if not raw_cats:
            raise serializers.ValidationError({"categories": "At least one category (sessions, appointments, events) is required."})

        alias_map = {
            'session': 'sessions', 'sessions': 'sessions', 'class': 'sessions', 'classes': 'sessions',
            'appointment': 'appointments', 'appointments': 'appointments',
            'event': 'events', 'events': 'events', 'workshop': 'events', 'workshops': 'events',
            'all': 'all',
        }
        normalized = []
        for c in raw_cats:
            key = alias_map.get(str(c).strip().lower())
            if not key:
                raise serializers.ValidationError({"categories": f"Invalid category '{c}'. Must be one of: sessions, appointments, events."})
            if key == 'all':
                normalized = list(FreeCreditGrant.VALID_CATEGORIES)
                break
            if key not in normalized:
                normalized.append(key)

        data['categories'] = normalized

        if (class_subtype is not None or subtype_credits) and 'sessions' not in normalized:
            raise serializers.ValidationError({
                "subtype_credits": "Session subtypes can only be configured when 'sessions' is included in categories."
            })

        if subtype_credits:
            seen_ids = set()
            total_credits = 0
            for entry in subtype_credits:
                st = entry['class_subtype']
                if st.id in seen_ids:
                    raise serializers.ValidationError({
                        "subtype_credits": f"Duplicate class subtype '{st.name}' in subtype_credits."
                    })
                seen_ids.add(st.id)
                total_credits += entry['credits']
            data['credits'] = total_credits
            data['class_subtype'] = subtype_credits[0]['class_subtype'] if len(subtype_credits) == 1 else None
            data['subtype_credits'] = subtype_credits
        elif class_subtype is not None:
            if not data.get('credits'):
                raise serializers.ValidationError({"credits": "This field is required."})
            data['class_subtype'] = class_subtype
            data['subtype_credits'] = [{'class_subtype': class_subtype, 'credits': data['credits']}]
        else:
            if not data.get('credits'):
                raise serializers.ValidationError({"credits": "This field is required."})
            data['class_subtype'] = None
            data['subtype_credits'] = []

        validity_days = data.get('validity_days')
        expires_at = data.get('expires_at')
        if not validity_days and not expires_at:
            raise serializers.ValidationError({"validity_days": "Either validity_days or expires_at is required for limited-period free credits."})
        now = timezone.now()
        if expires_at:
            if expires_at <= now:
                raise serializers.ValidationError({"expires_at": "Expiration date must be in the future."})
            if not validity_days:
                data['validity_days'] = max(1, (expires_at - now).days or 1)
        else:
            data['expires_at'] = now + timedelta(days=validity_days)

        return data


class FreeCreditGrantCreateSerializer(serializers.Serializer):
    client = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    location = serializers.PrimaryKeyRelatedField(
        queryset=Location.all_objects.all(), required=False, allow_null=True
    )
    grants = FreeCreditGrantItemSerializer(many=True, required=False)
    categories = serializers.ListField(child=serializers.CharField(), required=False)
    category = serializers.CharField(required=False)
    credits = serializers.IntegerField(min_value=1, required=False)
    validity_days = serializers.IntegerField(min_value=1, max_value=365, required=False)
    expires_at = serializers.DateTimeField(required=False)
    limitations = serializers.CharField(required=False, allow_blank=True, default='')
    all_subtypes = serializers.BooleanField(required=False, allow_null=True, default=None)
    class_subtype = serializers.PrimaryKeyRelatedField(
        queryset=ClassSubtype.all_objects.all(), required=False, allow_null=True
    )
    subtype_credits = FreeCreditGrantSubtypeCreditInputSerializer(many=True, required=False)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            data_copy = dict(data)
            for alias in ('class_subtype_id', 'subtype', 'subtype_id'):
                if alias in data_copy and 'class_subtype' not in data_copy:
                    data_copy['class_subtype'] = data_copy.get(alias)
            for alias in ('subtypes', 'class_subtypes', 'subtype_allocations'):
                if alias in data_copy and 'subtype_credits' not in data_copy:
                    data_copy['subtype_credits'] = data_copy.get(alias)
            data = data_copy
        return super().to_internal_value(data)

    def validate(self, data):
        client = data['client']
        request = self.context.get('request')
        tenant = (
            getattr(request, 'tenant', None)
            or getattr(getattr(request, 'user', None), 'tenant', None)
            or getattr(client, 'tenant', None)
        )
        if tenant and client.tenant_id != tenant.id:
            raise serializers.ValidationError({"client": "Target client does not belong to your gym."})
        if client.role != UserRole.CLIENT:
            raise serializers.ValidationError({"client": "Free credits can only be granted to clients."})
        if not client.is_active:
            raise serializers.ValidationError({"client": "Cannot grant free credits to an inactive client."})

        top_location = data.get('location')
        if top_location is not None and tenant and top_location.tenant_id != tenant.id:
            raise serializers.ValidationError({"location": "Selected location does not belong to your gym."})

        grants = data.get('grants')
        if not grants:
            single_item = {
                k: data[k] for k in ('categories', 'category', 'credits', 'validity_days', 'expires_at', 'limitations', 'all_subtypes')
                if k in data and data[k] is not None
            }
            if top_location is not None:
                single_item['location'] = top_location.pk
            top_subtype = data.get('class_subtype')
            if top_subtype is not None:
                single_item['class_subtype'] = top_subtype.pk
            top_subtype_credits = data.get('subtype_credits')
            if top_subtype_credits:
                single_item['subtype_credits'] = [
                    {'class_subtype': entry['class_subtype'].pk, 'credits': entry['credits']}
                    for entry in top_subtype_credits
                ]
            item_ser = FreeCreditGrantItemSerializer(data=single_item)
            item_ser.is_valid(raise_exception=True)
            validated_item = dict(item_ser.validated_data)
            validated_item['location'] = top_location
            data['grants'] = [validated_item]
        else:
            for item in grants:
                item_loc = item.get('location')
                if item_loc is not None and tenant and item_loc.tenant_id != tenant.id:
                    raise serializers.ValidationError({"location": "Selected location does not belong to your gym."})

        for item in data['grants']:
            item_st = item.get('class_subtype')
            if item_st is not None and tenant and item_st.tenant_id != tenant.id:
                raise serializers.ValidationError({"class_subtype": "Selected class subtype does not belong to your gym."})
            for sc in item.get('subtype_credits') or []:
                st = sc['class_subtype']
                if tenant and st.tenant_id != tenant.id:
                    raise serializers.ValidationError({"subtype_credits": f"Class subtype '{st.name}' does not belong to your gym."})

        return data

        