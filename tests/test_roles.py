from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client

from billing.models import Loan, LoanPayment, SubsidyClaim


@pytest.fixture
def login_user(django_user_model, db):
    def create(role=None):
        user = django_user_model.objects.create_user(
            username=role or "no-group", first_name="Dharti", last_name="Office",
            password="test-password", is_staff=role == "Owner",
        )
        if role:
            user.groups.add(Group.objects.get(name=role))
        return user

    return create


@pytest.mark.parametrize(("role", "target", "destination"), [
    ("Owner", "", "/business/"),
    ("Admin", "", "/"),
    ("Admin", "/bookings/?status=all", "/bookings/?status=all"),
    ("Owner", "/admin/", "/admin/"),
    ("Admin", "https://example.invalid/bookings/", "/"),
    ("Owner", "//example.invalid/bookings/", "/business/"),
    ("Admin", "/business/?period=today", "/"),
    ("Admin", "/admin/", "/"),
])
def test_login_redirect(client, login_user, role, target, destination):
    user = login_user(role)
    response = client.post("/login/", {"username": user.username, "password": "test-password", "next": target})
    assert response.status_code == 302
    assert response.url == destination


def test_owner_and_admin_access_and_navigation(client, login_user):
    owner = login_user("Owner")
    admin = login_user("Admin")
    client.force_login(owner)
    assert client.get("/admin/").status_code == 200
    assert client.get("/admin/auth/user/add/").status_code == 200
    assert client.get("/admin/core/machinetype/").status_code == 200
    response = client.get("/business/")
    assert response.status_code == 200
    assert b'href="/business/"' in response.content
    assert b"All records" in response.content
    assert b"Dharti Office" in response.content
    assert b">Owner</span>" in response.content

    client.force_login(admin)
    assert client.get("/business/").status_code == 403
    assert client.get("/admin/").url == "/admin/login/?next=/admin/"
    response = client.get("/")
    assert response.status_code == 200
    assert b'href="/business/"' not in response.content
    assert b"All records" not in response.content
    assert b">Admin</span>" in response.content

    admin.is_staff = True
    admin.save(update_fields=["is_staff"])
    assert client.get("/admin/").url == "/admin/login/?next=/admin/"


@pytest.mark.parametrize("role", ["Operator", "Mechanic", None])
def test_non_office_accounts_receive_403(client, login_user, role):
    user = login_user(role)
    response = client.post("/login/", {"username": user.username, "password": "test-password", "next": "/"})
    assert response.status_code == 403
    assert b"This page is for office staff. Operators use the KhetSaathi Telegram bot." in response.content
    for url in ("/", "/bookings/", "/business/"):
        assert client.get(url).status_code == 403
    assert client.post("/machines/1/mark-fixed/").status_code == 403


@pytest.mark.django_db
def test_anonymous_office_urls_redirect_to_sign_in(client):
    for url in ("/", "/bookings/", "/business/"):
        assert client.get(url).url == f"/login/?next={url}"


@pytest.mark.django_db
def test_migrated_roles_and_permissions():
    assert not Group.objects.filter(name="Manager").exists()
    assert not Group.objects.get(name="Admin").permissions.exists()
    owner_permissions = Group.objects.get(name="Owner").permissions
    assert set(owner_permissions.values_list("content_type__app_label", flat=True)) == {
        "auth", "core", "bookings", "operations", "billing", "notifications",
    }
    assert set(owner_permissions.filter(content_type__app_label="auth").values_list("codename", flat=True)) == {
        "add_user", "change_user", "delete_user", "view_user",
    }


@pytest.mark.django_db
def test_seed_demo_logins_and_financing(django_user_model, monkeypatch):
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    output = StringIO()
    call_command("seed_demo", stdout=output)
    password = output.getvalue().split("Demo logins: owner / admin, password: ")[1].strip()
    assert len(password) == 12
    for name, role, staff in (("owner", "Owner", True), ("admin", "Admin", False)):
        user = django_user_model.objects.get(username=name)
        assert user.is_staff == staff and not user.is_superuser
        assert list(user.groups.values_list("name", flat=True)) == [role]
        assert user.check_password(password)

    monkeypatch.setenv("DEMO_PASSWORD", "changed-demo-password")
    hashes = dict(django_user_model.objects.values_list("username", "password"))
    output = StringIO()
    call_command("seed_demo", stdout=output)
    assert dict(django_user_model.objects.values_list("username", "password")) == hashes
    assert "password:" not in output.getvalue()
    assert Loan.objects.count() == SubsidyClaim.objects.count() == 1
    assert LoanPayment.objects.count() == 2

    call_command("seed_demo", reset_passwords=True, stdout=StringIO())
    assert all(user.check_password("changed-demo-password") for user in django_user_model.objects.all())


@pytest.mark.previews
@pytest.mark.django_db
def test_render_role_previews(django_user_model, settings, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "preview-password")
    call_command("seed_demo", stdout=StringIO())
    owner, admin, anonymous = Client(), Client(), Client()
    owner.force_login(django_user_model.objects.get(username="owner"))
    admin.force_login(django_user_model.objects.get(username="admin"))
    responses = {
        "business-owner": (owner.get("/business/"), 200),
        "today-admin": (admin.get("/"), 200),
        "today-owner": (owner.get("/"), 200),
        "forbidden": (admin.get("/business/"), 403),
        "login": (anonymous.get("/login/"), 200),
    }
    static = Path(settings.BASE_DIR) / "static"
    css = (static / "css/app.css").read_text(encoding="utf-8").replace(
        "../fonts/", f"{(static / 'fonts').as_uri()}/",
    )
    htmx = (static / "js/htmx.min.js").as_uri()
    target = Path(settings.BASE_DIR) / ".preview/roles"
    target.mkdir(parents=True, exist_ok=True)
    for name, (response, status) in responses.items():
        assert response.status_code == status
        html = response.content.decode().replace(
            '<link rel="stylesheet" href="/static/css/app.css">', f"<style>\n{css}</style>",
        ).replace('src="/static/js/htmx.min.js"', f'src="{htmx}"')
        (target / f"{name}.html").write_text(html, encoding="utf-8")
