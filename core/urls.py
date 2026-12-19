from django.urls import path

from . import views

app_name = "core"

urlpatterns = [
    path("machines/", views.machines, name="machines"),
    path("machines/new/", views.machine_edit, name="machine-new"),
    path("machines/<int:pk>/", views.machine_detail, name="machine-detail"),
    path("machines/<int:pk>/edit/", views.machine_edit, name="machine-edit"),
    path("farmers/", views.farmers, name="farmers"),
    path("farmers/new/", views.farmer_edit, name="farmer-new"),
    path("farmers/<int:pk>/", views.farmer_detail, name="farmer-detail"),
    path("farmers/<int:pk>/messages/<int:log_pk>/whatsapp/", views.message_whatsapp, name="message-whatsapp"),
    path("farmers/<int:pk>/edit/", views.farmer_edit, name="farmer-edit"),
]
