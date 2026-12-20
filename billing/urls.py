from django.urls import path

from . import views

app_name = "billing"

urlpatterns = [
    path("", views.bills, name="list"),
    path("remind-due/", views.remind_due, name="remind-due"),
    path("bills/<int:pk>/", views.bill_detail, name="detail"),
    path("bills/<int:pk>/pdf/", views.bill_pdf_view, name="pdf"),
    path("farmers/<int:pk>/statement/", views.farmer_statement, name="statement"),
    path("bills/<int:pk>/remind/whatsapp/", views.remind_whatsapp, name="remind-whatsapp"),
    path("bills/<int:pk>/remind/", views.remind, name="remind"),
    path("bills/<int:pk>/dispute/", views.resolve_dispute, name="resolve-dispute"),
]
