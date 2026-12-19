from django.urls import path

from . import views

app_name = "operations"

urlpatterns = [
    path("<int:pk>/service/", views.record_service, name="service"),
    path("<int:pk>/breakdown/", views.report_breakdown, name="breakdown"),
    path("<int:pk>/mark-fixed/", views.mark_fixed, name="mark-fixed"),
    path("<int:pk>/diesel/", views.diesel_fill, name="diesel"),
    path("spares/", views.spares, name="spares"),
    path("spares/new/", views.spare_edit, name="spare-new"),
    path("spares/<int:pk>/edit/", views.spare_edit, name="spare-edit"),
    path("spares/<int:pk>/restock/", views.spare_restock, name="spare-restock"),
]
