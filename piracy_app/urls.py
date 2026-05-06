# piracy_app/urls.py
from django.contrib.auth.views import LogoutView
from django.urls import path

from .views import (
    ProjectLoginView,
    dashboard,
    export_report_csv,
    home,
    register_view,
    scan_detail_api,
    scan_upload_api,
    upload_original_api,
)

urlpatterns = [
    path("", home, name="home"),
    path("register/", register_view, name="register"),
    path("login/", ProjectLoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("dashboard/", dashboard, name="dashboard"),

    path("api/originals/upload/", upload_original_api, name="upload_original_api"),
    path("api/scans/upload/", scan_upload_api, name="scan_upload_api"),
    path("api/scans/<int:scan_id>/", scan_detail_api, name="scan_detail_api"),
    path("api/reports/csv/", export_report_csv, name="export_report_csv"),
]
