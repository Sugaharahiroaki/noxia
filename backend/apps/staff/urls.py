from django.urls import path
from rest_framework.routers import SimpleRouter

from . import attendance_views, employee_setup_views, views

router = SimpleRouter(trailing_slash=False)
router.register("staff/back-rules", views.BackRuleViewSet, basename="back-rule")

urlpatterns = [
    # 従業員管理: 人・役割・時給・支払い方・個人のバックをまとめて登録・変更する
    path("staff/employee-setup", employee_setup_views.EmployeeSetupView.as_view()),
    path("staff/employee-setup/<int:employee_id>", employee_setup_views.EmployeeSetupDetailView.as_view()),
    path("staff/employees", views.EmployeesView.as_view()),
    path("staff/employees/<int:employee_id>", views.EmployeeDetailView.as_view()),
    path("staff/employees/<int:employee_id>/assignment", views.EmployeeAssignmentView.as_view()),
    path("staff/employees/<int:employee_id>/login-account", views.EmployeeLoginAccountView.as_view()),
    path("staff/employees/<int:employee_id>/wages", views.EmployeeWagesView.as_view()),
    path("staff/employees/<int:employee_id>/designation-backs", views.EmployeeDesignationBacksView.as_view()),
    path("staff/designation-backs", views.DesignationBacksView.as_view()),
    path("staff/product-backs", views.ProductBacksView.as_view()),
    path("staff/backs", views.BackEntriesView.as_view()),
    path("staff/backs/adjust", views.BackAdjustmentView.as_view()),
    path("staff/shifts", views.ShiftsView.as_view()),
    path("staff/shifts/clock-in", views.ClockInView.as_view()),
    path("staff/shifts/<int:shift_id>/clock-out", views.ClockOutView.as_view()),
    path("staff/shifts/<int:shift_id>/break", views.BreakView.as_view()),
    path("staff/shifts/<int:shift_id>/correct", views.ShiftCorrectView.as_view()),
    path("staff/payments", views.EmployeePaymentsView.as_view()),
    path("staff/daily-payouts", views.DailyPayoutsView.as_view()),
    path("staff/daily-payouts/pay", views.DailyPayoutPayView.as_view()),
    # その日に額を決める日払い（店舗設定 daily_pay_custom）
    path("staff/daily-payouts/custom", views.CustomPayoutView.as_view()),
    path("staff/statements", views.StatementsView.as_view()),
    path("staff/statements/days", views.StatementDaysView.as_view()),
    path("staff/settlements", views.SettlementView.as_view()),
    path("staff/settlements/pay", views.SettlementPayView.as_view()),
    path("staff/pay-periods", views.PayPeriodsView.as_view()),
    path("staff/pay-periods/<int:period_id>", views.PayPeriodDetailView.as_view()),
    path("staff/pay-periods/<int:period_id>/close", views.PayPeriodCloseView.as_view()),
    path("staff/me", views.MyStaffView.as_view()),
    # 出勤・退勤の画面（金額を返さない）
    path("staff/attendance-board", attendance_views.AttendanceBoardView.as_view()),
    path("staff/attendance-board/shifts", attendance_views.AttendanceShiftCreateView.as_view()),
    path("staff/attendance-board/shifts/<int:shift_id>", attendance_views.AttendanceShiftView.as_view()),
    path("staff/attendance-board/shifts/<int:shift_id>/times", attendance_views.AttendanceShiftTimesView.as_view()),
    path("staff/attendance-board/shifts/<int:shift_id>/void", attendance_views.AttendanceShiftVoidView.as_view()),
] + router.urls
