from django.conf import settings
from django.test import Client, override_settings


def test_csrf_trusted_origins_is_a_list():
    assert isinstance(settings.CSRF_TRUSTED_ORIGINS, list)


@override_settings(ALLOWED_HOSTS=["demo.example"])
def test_login_page_serves_host_from_allowed_hosts():
    response = Client(HTTP_HOST="demo.example").get("/login/")
    assert response.status_code == 200
