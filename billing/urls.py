from django.urls import path

from . import views

app_name = "billing"

urlpatterns = [
    path("", views.bills, name="list"),
    path("bills/<int:pk>/", views.bill_detail, name="detail"),
    path("bills/<int:pk>/remind/", views.remind, name="remind"),
]
