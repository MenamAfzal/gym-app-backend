from django.urls import path
from apps.payments.reports.views import (
    ActiveDirectDebitsReportView,
    BirthdayListReportView,
    CancelledMembersReportView,
    ClassBookingNumbersReportView,
    ExpiringMembersReportView,
    FrozenMembersReportView,
    MemberValueReportView,
    MembershipBreakdownReportView,
    MembershipCollectionsReportView,
    MembershipForecastReportView,
    MissedAttendanceReportView,
    NewMembersReportView,
    NoParqReportView,
    NonAttendersReportView,
    OperatingPerformanceReportView,
    OutstandingCreditsReportView,
    PayrollReportView,
    ProductSalesReportView,
    ReportsIndexView,
    SalesReportView,
    StockLevelsReportView,
    TillHistoryReportView,
)

urlpatterns = [
    path('', ReportsIndexView.as_view(), name='reports-index'),

    # Membership & Finance
    path('membership-breakdown/', MembershipBreakdownReportView.as_view(), name='report-membership-breakdown'),
    path('operating-performance/', OperatingPerformanceReportView.as_view(), name='report-operating-performance'),
    path('membership-collections/', MembershipCollectionsReportView.as_view(), name='report-membership-collections'),
    path('till-history/', TillHistoryReportView.as_view(), name='report-till-history'),
    path('cancelled-members/', CancelledMembersReportView.as_view(), name='report-cancelled-members'),
    path('new-members/', NewMembersReportView.as_view(), name='report-new-members'),
    path('frozen-members/', FrozenMembersReportView.as_view(), name='report-frozen-members'),
    path('active-direct-debits/', ActiveDirectDebitsReportView.as_view(), name='report-active-direct-debits'),
    path('membership-forecast/', MembershipForecastReportView.as_view(), name='report-membership-forecast'),
    path('member-value/', MemberValueReportView.as_view(), name='report-member-value'),
    path('expiring-members/', ExpiringMembersReportView.as_view(), name='report-expiring-members'),
    path('outstanding-credits/', OutstandingCreditsReportView.as_view(), name='report-outstanding-credits'),

    # Sales, Products & Staff
    path('sales/', SalesReportView.as_view(), name='report-sales'),
    path('product-sales/', ProductSalesReportView.as_view(), name='report-product-sales'),
    path('stock-levels/', StockLevelsReportView.as_view(), name='report-stock-levels'),
    path('payroll/', PayrollReportView.as_view(), name='report-payroll'),

    # Attendance & Member Care
    path('class-booking-numbers/', ClassBookingNumbersReportView.as_view(), name='report-class-booking-numbers'),
    path('non-attenders/', NonAttendersReportView.as_view(), name='report-non-attenders'),
    path('missed-attendance/', MissedAttendanceReportView.as_view(), name='report-missed-attendance'),
    path('no-parq/', NoParqReportView.as_view(), name='report-no-parq'),
    path('birthday-list/', BirthdayListReportView.as_view(), name='report-birthday-list'),
]
