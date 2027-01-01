"""The website's pages, mounted at /app/ by campus/config/urls.py (REQ-GEN-14).

A new screen is one line here: `views.page` with the screen's template (campus/web/CLAUDE.md).
The page table, with the PRD screen of each page, is in tests/integration/web/test_scaffold.py.
"""

from django.urls import path

from campus.web import views

app_name = "web"

urlpatterns = [
    path("", views.page, {"template": "web/home.html"}, name="home"),
    path("login", views.login, name="login"),
    path(
        "teacher/timetable",
        views.page,
        {"template": "web/teacher_timetable.html"},
        name="teacher-timetable",
    ),
    path(
        "registrar/overview",
        views.page,
        {"template": "web/registrar_overview.html"},
        name="registrar-overview",
    ),
    path(
        "admissions-officer/board",
        views.page,
        {"template": "web/admissions_officer_board.html"},
        name="admissions-officer-board",
    ),
    path(
        "admissions-officer/application",
        views.page,
        {"template": "web/admissions_officer_application.html"},
        name="admissions-officer-application",
    ),
    path(
        "applicant/application",
        views.page,
        {"template": "web/applicant_application.html"},
        name="applicant-application",
    ),
    path(
        "accounts-officer/payment-matching",
        views.page,
        {"template": "web/accounts_officer_payment_matching.html"},
        name="accounts-officer-payment-matching",
    ),
    path(
        "accounts-officer/fee-ledger",
        views.page,
        {"template": "web/accounts_officer_fee_ledger.html"},
        name="accounts-officer-fee-ledger",
    ),
    path(
        "finance-head/approvals",
        views.page,
        {"template": "web/finance_head_approvals.html"},
        name="finance-head-approvals",
    ),
    path(
        "timetable-coordinator/studio",
        views.page,
        {"template": "web/timetable_coordinator_studio.html"},
        name="timetable-coordinator-studio",
    ),
    path(
        "head-of-department/workload",
        views.page,
        {"template": "web/head_of_department_workload.html"},
        name="head-of-department-workload",
    ),
    path(
        "guardian/portal",
        views.page,
        {"template": "web/guardian_portal.html"},
        name="guardian-portal",
    ),
    path(
        "student/portal",
        views.page,
        {"template": "web/student_portal.html"},
        name="student-portal",
    ),
    path(
        "staff/notices",
        views.page,
        {"template": "web/staff_notices.html"},
        name="staff-notices",
    ),
    path(
        "system-admin/administration",
        views.page,
        {"template": "web/system_admin_administration.html"},
        name="system-admin-administration",
    ),
    path("not-in-build/<slug:screen>", views.not_in_build, name="not-in-build"),
]
