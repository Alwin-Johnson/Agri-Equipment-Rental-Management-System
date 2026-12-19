from django.urls import path

from . import operator_api as api

app_name = "operator_api"

urlpatterns = [
    path("session/", api.session),
    path("login/", api.login),
    path("logout/", api.logout),
    path("profile/", api.profile),
    path("jobs/", api.jobs),
    path("jobs/<int:pk>/", api.job_detail),
    path("assignments/<int:pk>/start/", api.start),
    path("jobs/<int:pk>/complete/", api.complete),
    path("jobs/<int:pk>/farmer-confirm/", api.farmer_confirm),
    path("jobs/<int:pk>/location/", api.location),
    path("meter-read/", api.meter_read),
    path("diesel/", api.diesel),
    path("machines/", api.machines),
    path("farmers/", api.farmers),
    path("breakdowns/", api.breakdown),
    path("tools/", api.tools),
    path("checkouts/", api.checkouts),
    path("checkouts/new/", api.checkout),
    path("checkouts/<int:pk>/preview/", api.return_summary),
    path("checkouts/<int:pk>/return/", api.return_checkout),
    path("checkouts/<int:pk>/remind/", api.remind),
]
