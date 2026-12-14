from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.permissions import IsGymOwnerOnly
from apps.payments.reports.service import GymReportsService
from apps.scheduling.permissions import IsGymStaffOrOwner, IsOwnerOrManager


def _get_tenant(request):
    return getattr(request, 'tenant', None) or getattr(request.user, 'tenant', None)


class ReportsIndexView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response({
            'membership_and_finance': [
                'membership-breakdown',
                'operating-performance',
                'membership-collections',
                'till-history',
                'cancelled-members',
                'new-members',
                'frozen-members',
                'active-direct-debits',
                'membership-forecast',
                'member-value',
                'expiring-members',
                'outstanding-credits',
            ],
            'sales_products_and_staff': [
                'sales',
                'product-sales',
                'stock-levels',
                'payroll',
            ],
            'attendance_and_member_care': [
                'class-booking-numbers',
                'non-attenders',
                'missed-attendance',
                'no-parq',
                'birthday-list',
            ],
        }, status=status.HTTP_200_OK)


class MembershipBreakdownReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.membership_breakdown(_get_tenant(request)))


class OperatingPerformanceReportView(APIView):
    """Owner and manager logins only."""
    permission_app = 'scheduling'
    permission_resource = 'reports'
    permission_classes = [IsAuthenticated, IsOwnerOrManager]

    def get(self, request):
        return Response(GymReportsService.operating_performance(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class MembershipCollectionsReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.membership_collections(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class TillHistoryReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.till_history(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class CancelledMembersReportView(APIView):
    """Owner and manager logins only."""
    permission_app = 'scheduling'
    permission_resource = 'reports'
    permission_classes = [IsAuthenticated, IsOwnerOrManager]

    def get(self, request):
        return Response(GymReportsService.cancelled_members(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class NewMembersReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.new_members(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class FrozenMembersReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.frozen_members(_get_tenant(request)))


class ActiveDirectDebitsReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.active_direct_debits(_get_tenant(request)))


class MembershipForecastReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        months = request.query_params.get('months', 6)
        return Response(GymReportsService.membership_forecast(_get_tenant(request), months=months))


class MemberValueReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.member_value(_get_tenant(request)))


class ExpiringMembersReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        days = request.query_params.get('days', 30)
        return Response(GymReportsService.expiring_members(_get_tenant(request), days=days))


class OutstandingCreditsReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.outstanding_credits(_get_tenant(request)))


class SalesReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.sales_report(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class ProductSalesReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.product_sales(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class StockLevelsReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.stock_levels(_get_tenant(request)))


class PayrollReportView(APIView):
    permission_app = 'scheduling'
    permission_resource = 'reports'
    permission_classes = [IsAuthenticated, IsOwnerOrManager]

    def get(self, request):
        return Response(GymReportsService.payroll_by_attendance(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class ClassBookingNumbersReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.class_booking_numbers(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class NonAttendersReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        days = request.query_params.get('days', 14)
        return Response(GymReportsService.non_attenders(_get_tenant(request), days=days))


class MissedAttendanceReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.missed_attendance(
            _get_tenant(request),
            start_raw=request.query_params.get('start_date'),
            end_raw=request.query_params.get('end_date'),
        ))


class NoParqReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        return Response(GymReportsService.no_parq(_get_tenant(request)))


class BirthdayListReportView(APIView):
    permission_classes = [IsAuthenticated, IsGymStaffOrOwner]

    def get(self, request):
        days = request.query_params.get('days', 30)
        return Response(GymReportsService.birthday_list(_get_tenant(request), days=days))
