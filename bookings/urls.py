from django.urls import path

from . import group_views, missed_call_views, rain_views, replan_views, scheduler_views, views

app_name = "bookings"

urlpatterns = [
    path("", views.booking_list, name="list"),
    path("new/", views.booking_edit, name="new"),
    path("acres-preview/", views.acres_preview, name="acres-preview"),
    path("farmer-options/", views.farmer_options, name="farmer-options"),
    path("saved-field-options/", views.saved_field_options, name="saved-field-options"),
    path("rain/", rain_views.rainfall, name="rain"),
    path("missed-calls/", missed_call_views.missed_call_list, name="missed-calls"),
    path("missed-calls/<int:pk>/no-answer/", missed_call_views.missed_call_no_answer, name="missed-call-no-answer"),
    path("missed-calls/<int:pk>/close/", missed_call_views.missed_call_close, name="missed-call-close"),
    path("rain/fetch/", rain_views.fetch_latest_rain, name="rain-fetch"),
    path("machines/<int:pk>/re-plan/", replan_views.machine_replan, name="machine-replan"),
    path("schedule-next/", scheduler_views.schedule_next, name="schedule-next"),
    path("groups/", group_views.group_list, name="group-list"),
    path("groups/new/", group_views.group_edit, name="group-new"),
    path("groups/<int:pk>/", group_views.group_detail, name="group-detail"),
    path("groups/<int:pk>/edit/", group_views.group_edit, name="group-edit"),
    path("groups/<int:pk>/members/", group_views.group_add_member, name="group-add-member"),
    path("groups/<int:pk>/assign/", group_views.group_assign, name="group-assign"),
    path("<int:pk>/", views.booking_detail, name="detail"),
    path("<int:pk>/edit/", views.booking_edit, name="edit"),
    path("<int:pk>/assign/", views.assign, name="assign"),
    path("<int:pk>/assign-options/", views.assign_options, name="assign-options"),
    path("<int:pk>/suggest/", scheduler_views.suggest_slot, name="suggest"),
    path("<int:pk>/re-plan/", views.replan, name="replan"),
    path("<int:pk>/cancel/", views.cancel, name="cancel"),
]
