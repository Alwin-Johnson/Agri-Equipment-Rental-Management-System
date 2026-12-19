from django.urls import path

from . import schedule_views

app_name = "schedule"

urlpatterns = [
    path("", schedule_views.board, name="board"),
    path("assign/", schedule_views.pick_booking, name="assign"),
]
