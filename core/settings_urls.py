from django.urls import path

from . import settings_views

app_name = "settings"

urlpatterns = [
    path("", settings_views.settings_home, name="home"),
    path("telegram-booking-limits/", settings_views.telegram_booking_limits, name="telegram-booking-limits"),
    path("machine-types/", settings_views.machine_types, name="machine-types"),
    path("machine-types/new/", settings_views.machine_type_edit, name="machine-type-new"),
    path("machine-types/<int:pk>/edit/", settings_views.machine_type_edit, name="machine-type-edit"),
    path("places/", settings_views.places, name="places"),
    path("places/districts/new/", settings_views.district_edit, name="district-new"),
    path("places/districts/<int:pk>/edit/", settings_views.district_edit, name="district-edit"),
    path("places/villages/new/", settings_views.village_edit, name="village-new"),
    path("places/villages/<int:pk>/edit/", settings_views.village_edit, name="village-edit"),
    path("operators/", settings_views.operators, name="operators"),
    path("operators/new/", settings_views.operator_edit, name="operator-new"),
    path("operators/<int:pk>/edit/", settings_views.operator_edit, name="operator-edit"),
    path("operators/<int:pk>/login/password/", settings_views.operator_login_password, name="operator-login-password"),
    path("operators/<int:pk>/login/access/", settings_views.operator_login_access, name="operator-login-access"),
    path("mechanics/", settings_views.mechanics, name="mechanics"),
    path("mechanics/new/", settings_views.mechanic_edit, name="mechanic-new"),
    path("mechanics/<int:pk>/edit/", settings_views.mechanic_edit, name="mechanic-edit"),
    path("operators/<int:pk>/leave/", settings_views.operator_leave_add, name="operator-leave-add"),
    path("operators/<int:pk>/leave/<int:leave_pk>/delete/", settings_views.operator_leave_delete, name="operator-leave-delete"),
    path("staff/", settings_views.staff_list, name="staff"),
    path("staff/new/", settings_views.staff_create, name="staff-new"),
    path("staff/<int:pk>/edit/", settings_views.staff_edit, name="staff-edit"),
]
