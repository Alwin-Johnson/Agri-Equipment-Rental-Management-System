from django.urls import path

from . import views

app_name = "bookings"

urlpatterns = [
    path("", views.booking_list, name="list"),
    path("new/", views.booking_edit, name="new"),
    path("acres-preview/", views.acres_preview, name="acres-preview"),
    path("farmer-options/", views.farmer_options, name="farmer-options"),
    path("<int:pk>/", views.booking_detail, name="detail"),
    path("<int:pk>/edit/", views.booking_edit, name="edit"),
    path("<int:pk>/assign/", views.assign, name="assign"),
    path("<int:pk>/re-plan/", views.replan, name="replan"),
    path("<int:pk>/cancel/", views.cancel, name="cancel"),
]
