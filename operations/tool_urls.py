from django.urls import path

from . import tool_views

app_name = "tools"

urlpatterns = [
    path("", tool_views.tool_list, name="list"),
    path("new/", tool_views.tool_edit, name="new"),
    path("<int:pk>/edit/", tool_views.tool_edit, name="edit"),
    path("<int:pk>/repaired/", tool_views.tool_repaired, name="repaired"),
    path("check-out/", tool_views.tool_checkout, name="checkout"),
    path("checkouts/<int:pk>/return/", tool_views.tool_return, name="return"),
    path("checkouts/<int:pk>/return-preview/", tool_views.tool_return_preview, name="return-preview"),
    path("checkouts/<int:pk>/refund/", tool_views.tool_refund, name="refund"),
    path("checkouts/<int:pk>/remind/", tool_views.tool_remind, name="remind"),
    path("requests/<int:pk>/cancel/", tool_views.tool_request_cancel, name="request-cancel"),
]
