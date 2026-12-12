from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    LocationViewSet, RoomViewSet, SpotTypeViewSet, RoomLayoutViewSet,
    StaffLocationViewSet, StaffAvailabilityViewSet,
    ClassTemplateViewSet, RecurrenceRuleViewSet, ClassSessionViewSet, BookingViewSet,
    AppointmentViewSet, WaitlistViewSet, SubstituteRequestViewSet, PackageTypeViewSet,
    PackageViewSet, ReportsView, StaffAssignmentViewSet, ViewAllClientsAPIView,
    FacilityAccessViewSet, UpdateBookingAttributesAPIView,
    ClientBookingPreferenceView, EventViewSet, EventEnrollmentViewSet,
    TenantBookingSettingsView, FreeCreditGrantViewSet, ZoomClassViewSet
)
from .modality_views import (
    ModalityViewSet,
    PublicModalityDetailView,
    PublicModalityListView,
)
from .staff_attendance_views import StaffAttendanceViewSet
from .membership_views import MembershipPlanViewSet, ClientMembershipViewSet
from .class_subtype_views import ClassSubtypeViewSet

router = DefaultRouter()
router.register(r'locations', LocationViewSet, basename='location')
router.register(r'rooms', RoomViewSet, basename='room')
router.register(r'spot-types', SpotTypeViewSet, basename='spot-type')
router.register(r'layouts', RoomLayoutViewSet, basename='layout')
router.register(r'staff-locations', StaffLocationViewSet, basename='staff-location')
router.register(r'staff-availability', StaffAvailabilityViewSet, basename='staff-availability')
router.register(r'class-templates', ClassTemplateViewSet, basename='class-template')
router.register(r'class-subtypes', ClassSubtypeViewSet, basename='class-subtype')
router.register(r'recurrence-rules', RecurrenceRuleViewSet, basename='recurrence-rule')
router.register(r'sessions', ClassSessionViewSet, basename='session')
router.register(r'zoom', ZoomClassViewSet, basename='zoom-class')
router.register(r'events', ClassSessionViewSet, basename='event')
router.register(r'workshops', EventViewSet, basename='workshop')
router.register(r'mindbody-events', EventViewSet, basename='mindbody-event')
router.register(r'event-enrollments', EventEnrollmentViewSet, basename='event-enrollment')
router.register(r'bookings', BookingViewSet, basename='booking')
router.register(r'appointments', AppointmentViewSet, basename='appointment')
router.register(r'waitlist', WaitlistViewSet, basename='waitlist')
router.register(r'substitute-requests', SubstituteRequestViewSet, basename='substitute-request')
router.register(r'package-types', PackageTypeViewSet, basename='package-type')
router.register(r'packages', PackageViewSet, basename='package')
router.register(r'memberships', MembershipPlanViewSet, basename='membership-plan')
router.register(r'client-memberships', ClientMembershipViewSet, basename='client-membership')
router.register(r'free-credits', FreeCreditGrantViewSet, basename='free-credit')
router.register(r'staff-assignments', StaffAssignmentViewSet, basename='staff-assignment')
router.register(r'facility-access', FacilityAccessViewSet, basename='facility-access')
router.register(r'staff-attendance', StaffAttendanceViewSet, basename='staff-attendance')
router.register(r'modalities', ModalityViewSet, basename='modality')

urlpatterns = [
    # Nested Glofox endpoints
    path('locations/<uuid:location_pk>/rooms/', RoomViewSet.as_view({'get': 'list', 'post': 'create'}), name='location-rooms'),
    path('locations/<uuid:location_pk>/spot-types/', SpotTypeViewSet.as_view({'get': 'list', 'post': 'create'}), name='location-spot-types'),
    path('locations/<uuid:location_pk>/spot-types/<uuid:pk>/', SpotTypeViewSet.as_view({
        'get': 'retrieve', 'put': 'update', 'patch': 'partial_update', 'delete': 'destroy'
    }), name='location-spot-type-detail'),
    path('rooms/<uuid:room_pk>/layouts/', RoomLayoutViewSet.as_view({'get': 'list', 'post': 'create'}), name='room-layouts'),

    path('api/view-all-clients/', ViewAllClientsAPIView.as_view(), name='view-all-clients'),
    path('update-booking-attributes/', UpdateBookingAttributesAPIView.as_view(), name='update-booking-attributes'),
    path('booking-settings/', TenantBookingSettingsView.as_view(), name='tenant-booking-settings'),
    path('settings/', TenantBookingSettingsView.as_view(), name='scheduling-settings'),
    path('booking-preferences/', ClientBookingPreferenceView.as_view(), name='client-booking-preferences'),
    path('client/booking-preferences/', ClientBookingPreferenceView.as_view(), name='client-booking-preferences-alt'),
    path('preferences/', ClientBookingPreferenceView.as_view(), name='client-preferences'),
    path('public/gym/<str:tenant_identifier>/modalities/', PublicModalityListView.as_view(), name='public-modality-list'),
    path('public/gym/<str:tenant_identifier>/modalities/<str:modality_identifier>/', PublicModalityDetailView.as_view(), name='public-modality-detail'),
    path('', include(router.urls)),
    path('reports/', ReportsView.as_view(), name='reports'),
]