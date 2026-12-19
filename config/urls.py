from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path

from dashboard.views import home

admin.site.site_header = "Dharti Agri Rentals · KhetSaathi"
admin.site.site_title = "KhetSaathi"
admin.site.index_title = "All records"
admin.site.site_url = "/"
admin.site.login_template = "admin/khetsaathi_login.html"

urlpatterns = [
    path("", home, name="home"),
    path("admin/", admin.site.urls),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
