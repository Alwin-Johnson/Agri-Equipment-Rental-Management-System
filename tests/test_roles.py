from io import StringIO
from pathlib import Path

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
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
    assert b"Settings" in response.content
    assert b"All records" not in response.content
    assert b"Dharti Office" in response.content
    assert "· Owner</span>" in response.content.decode()

    client.force_login(admin)
    assert client.get("/business/").status_code == 403
    assert client.get("/admin/").url == "/admin/login/?next=/admin/"
    response = client.get("/")
    assert response.status_code == 200
    assert b'href="/business/"' not in response.content
    assert b"Settings" not in response.content
    assert b"All records" not in response.content
    assert "· Admin</span>" in response.content.decode()

    admin.is_staff = True
    admin.save(update_fields=["is_staff"])
    assert client.get("/admin/").url == "/admin/login/?next=/admin/"


@pytest.mark.parametrize("role", ["Mechanic", None])
def test_non_office_accounts_receive_403(client, login_user, role):
    user = login_user(role)
    response = client.post("/login/", {"username": user.username, "password": "test-password", "next": "/"})
    assert response.status_code == 403
    assert b"This page is for office staff." in response.content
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
def test_seed_demo_logins_and_financing(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    output = StringIO()
    call_command("seed_demo", stdout=output)
    assert "Demo logins: owner (Owner), office (Admin), operator (Operator). Password: demo1234" in output.getvalue()
    for name, role, staff in (("owner", "Owner", True), ("office", "Admin", False), ("operator", "Operator", False)):
        user = django_user_model.objects.get(username=name)
        assert user.is_staff == staff and not user.is_superuser
        assert list(user.groups.values_list("name", flat=True)) == [role]
        assert user.check_password("demo1234")
    assert not django_user_model.objects.filter(username="admin").exists()
    assert Loan.objects.count() == SubsidyClaim.objects.count() == 1
    assert LoanPayment.objects.count() == 2

    monkeypatch.setenv("DEMO_PASSWORD", "changed-demo-password")
    hashes = dict(django_user_model.objects.values_list("username", "password"))
    output = StringIO()
    call_command("seed_demo", stdout=output)
    assert dict(django_user_model.objects.values_list("username", "password")) == hashes
    assert "Demo logins: owner (Owner), office (Admin), operator (Operator). Password: changed-demo-password" in output.getvalue()

    call_command("seed_demo", reset_passwords=True, stdout=StringIO())
    assert all(user.check_password("changed-demo-password") for user in django_user_model.objects.all())


@pytest.mark.django_db
def test_seed_demo_default_password_logs_in(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    call_command("seed_demo", stdout=StringIO())
    client = Client()
    for username, destination in (("owner", "/business/"), ("office", "/"), ("operator", "/operator/")):
        response = client.post("/login/", {"username": username, "password": "demo1234"})
        assert response.status_code == 302
        assert response.url == destination
        client.logout()


@pytest.mark.django_db
def test_seed_demo_password_override(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.setenv("DEMO_PASSWORD", "overridden-demo-password")
    call_command("seed_demo", stdout=StringIO())
    for name in ("owner", "office"):
        user = django_user_model.objects.get(username=name)
        assert user.check_password("overridden-demo-password")
        assert not user.check_password("demo1234")


@pytest.mark.django_db
def test_seed_demo_non_debug_refuses_default_password(django_user_model, monkeypatch, settings):
    settings.DEBUG = False
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    with pytest.raises(CommandError, match="Set DEMO_PASSWORD to a strong value before seeding a non-debug site."):
        call_command("seed_demo", stdout=StringIO())
    assert not django_user_model.objects.exists()


@pytest.mark.django_db
def test_seed_demo_skips_superuser_named_owner(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    owner = django_user_model.objects.create_superuser(username="owner", password="superuser-password")
    original_hash = owner.password
    output = StringIO()
    call_command("seed_demo", stdout=output)
    assert "Skipped owner: it is a superuser." in output.getvalue()
    owner.refresh_from_db()
    assert owner.is_superuser and owner.is_staff
    assert owner.password == original_hash
    assert not owner.groups.exists()
    office = django_user_model.objects.get(username="office")
    assert office.check_password("demo1234")


@pytest.mark.django_db
def test_seed_demo_rerun_without_reset_keeps_password(django_user_model, monkeypatch, settings):
    settings.DEBUG = True
    monkeypatch.delenv("DEMO_PASSWORD", raising=False)
    call_command("seed_demo", stdout=StringIO())
    owner = django_user_model.objects.get(username="owner")
    owner.set_password("manually-changed-password")
    owner.save(update_fields=["password"])
    original_hash = owner.password
    call_command("seed_demo", stdout=StringIO())
    owner.refresh_from_db()
    assert owner.password == original_hash
    assert owner.check_password("manually-changed-password")
    assert not owner.check_password("demo1234")


@pytest.mark.previews
@pytest.mark.django_db
def test_render_role_previews(django_user_model, settings, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "preview-password")
    call_command("seed_demo", stdout=StringIO())
    owner, office, anonymous = Client(), Client(), Client()
    owner.force_login(django_user_model.objects.get(username="owner"))
    office.force_login(django_user_model.objects.get(username="office"))
    responses = {
        "business-owner": (owner.get("/business/"), 200),
        "today-admin": (office.get("/"), 200),
        "today-owner": (owner.get("/"), 200),
        "forbidden": (office.get("/business/"), 403),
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
