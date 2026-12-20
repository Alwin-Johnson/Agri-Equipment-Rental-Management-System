from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth.views import LogoutView
from django.urls import include, path

from config.page_views import StaffLoginView
from core.roles import all_records_allowed

from bookings.missed_call_views import missed_call_webhook
from bookings.public_queue import public_queue
from dashboard.business_actions import advance_subsidy_claim, business_export, record_loan_payment
from dashboard.views import attention_center, business, home

admin.site.site_header = "Dharti Agri Rentals"
admin.site.site_title = "KhetSaathi"
admin.site.index_title = "All records"
admin.site.site_url = "/"
admin.site.has_permission = lambda request: all_records_allowed(request.user)
admin.site.login_template = "admin/khetsaathi_login.html"

urlpatterns = [
    path("", home, name="home"),
    path("business/", business, name="business"),
    path("business/attention.json", attention_center, name="attention-center"),
    path("business/export.csv", business_export, name="business-export"),
    path("business/loans/<int:pk>/payment/", record_loan_payment, name="loan-payment"),
    path("business/claims/<int:pk>/status/", advance_subsidy_claim, name="claim-status"),
    path("queue/", public_queue, name="public-queue"),
    path("calls/missed/", missed_call_webhook, name="missed-call-webhook"),
    path("login/", StaffLoginView.as_view(), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("bookings/", include("bookings.urls")),
    path("schedule/", include("bookings.schedule_urls")),
    path("money/", include("billing.urls")),
    path("machines/", include("operations.urls")),
    path("tools/", include("operations.tool_urls")),
    path("operator/api/", include("operations.operator_urls")),
    path("operator/", include("operations.portal_urls")),
    path("settings/", include("core.settings_urls")),
    path("", include("core.urls")),
    path("admin/", admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
