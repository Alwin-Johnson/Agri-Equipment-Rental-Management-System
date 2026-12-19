from django.urls import path

from . import portal_views as views

app_name = "operator"

urlpatterns = [
    path("", views.portal, name="portal"),
    path("sw.js", views.service_worker, name="sw"),
    path("manifest.webmanifest", views.manifest, name="manifest"),
]
