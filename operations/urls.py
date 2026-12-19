from django.urls import path

from . import views

app_name = "operations"

urlpatterns = [
    path("<int:pk>/service/", views.record_service, name="service"),
    path("<int:pk>/breakdown/", views.report_breakdown, name="breakdown"),
    path("<int:pk>/mark-fixed/", views.mark_fixed, name="mark-fixed"),
]
