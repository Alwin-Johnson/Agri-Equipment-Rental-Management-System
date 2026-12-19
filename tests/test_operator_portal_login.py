from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.test import Client
from django.urls import reverse

from core.models import Operator
from core.roles import is_operator

GOOD_PASSWORD = "KhetSaathi!92"
NEW_PASSWORD = "Harvest!2026"


@pytest.fixture
def make_user(django_user_model, db):
    def create(username, role=None, *, is_staff=None, is_superuser=False, first_name="", last_name=""):
        if is_staff is None:
            is_staff = role == "Owner" or is_superuser
        user = django_user_model.objects.create_user(
            username=username,
            password="test-password",
            first_name=first_name,
            last_name=last_name,
            is_staff=is_staff,
            is_superuser=is_superuser,
        )
        if role:
            user.groups.add(Group.objects.get(name=role))
        return user

    return create


@pytest.fixture
def owner_client(make_user):
    c = Client()
    c.force_login(make_user("owner-user", "Owner"))
    return c


@pytest.fixture
def admin_client(make_user):
    c = Client()
    c.force_login(make_user("admin-user", "Admin"))
    return c


def _operator_form(**overrides):
    data = {
        "name": "Alwin Johnson",
        "phone": "9000011111",
        "hourly_pay": "240.00",
        "is_active": "on",
        "link_user": "",
        "username": "",
        "password1": "",
        "password2": "",
    }
    data.update(overrides)
    return data


def test_create_operator_with_new_portal_login(owner_client, django_user_model, machine_type):
    url = reverse("settings:operator-new")
    response = owner_client.post(url, _operator_form(
        username="alwin", password1=GOOD_PASSWORD, password2=GOOD_PASSWORD, can_operate=[machine_type.pk],
    ))
    assert response.status_code == 302
    operator = Operator.objects.get(name="Alwin Johnson")
    user = django_user_model.objects.get(username="alwin")
    assert operator.user == user
    assert (user.first_name, user.last_name) == ("Alwin", "Johnson")
    assert not user.is_staff and not user.is_superuser
    assert list(user.groups.values_list("name", flat=True)) == ["Operator"]
    assert user.check_password(GOOD_PASSWORD)
    assert list(operator.can_operate.all()) == [machine_type]

    portal = Client()
    assert portal.login(username="alwin", password=GOOD_PASSWORD)
    assert is_operator(user)


def test_create_operator_without_login_creates_no_user(owner_client, django_user_model):
    response = owner_client.post(reverse("settings:operator-new"), _operator_form())
    assert response.status_code == 302
    operator = Operator.objects.get(name="Alwin Johnson")
    assert operator.user is None
    assert not django_user_model.objects.filter(username="alwin").exists()


@pytest.mark.parametrize("overrides, field", [
    ({"username": "sunil", "password1": GOOD_PASSWORD, "password2": "Different!92"}, "password2"),
    ({"username": "sunil", "password1": "12345", "password2": "12345"}, "password1"),
    ({"password1": GOOD_PASSWORD, "password2": GOOD_PASSWORD}, "username"),
    ({"username": "sunil", "password2": GOOD_PASSWORD}, "password1"),
])
def test_portal_login_errors_save_nothing(owner_client, django_user_model, overrides, field, make_user):
    make_user("sunil", "Admin")
    before_users = django_user_model.objects.count()
    response = owner_client.post(reverse("settings:operator-new"), _operator_form(**overrides))
    assert response.status_code == 200
    assert field in response.context["form"].errors
    assert not Operator.objects.filter(name="Alwin Johnson").exists()
    assert django_user_model.objects.count() == before_users


def test_taken_username_suggests_next_free_name(owner_client, make_user):
    make_user("alwin", "Admin")
    response = owner_client.post(reverse("settings:operator-new"), _operator_form(
        username="alwin", password1=GOOD_PASSWORD, password2=GOOD_PASSWORD,
    ))
    assert response.status_code == 200
    assert "Try alwin2." in str(response.context["form"].errors["username"])
    assert not Operator.objects.exists()


def test_new_form_prefills_username_suggestion_when_name_known(owner_client, make_user):
    make_user("alwin", "Admin")
    make_user("alwin2", "Admin")
    operator = Operator.objects.create(name="Alwin Johnson", phone="9000022222", hourly_pay=Decimal("100.00"))
    html = owner_client.get(reverse("settings:operator-edit", args=[operator.pk])).content.decode()
    assert 'value="alwin3"' in html


def test_link_existing_unlinked_operator_login(owner_client, make_user):
    login = make_user("gopal", "Operator", first_name="Gopal")
    response = owner_client.post(reverse("settings:operator-new"), _operator_form(link_user=login.pk))
    assert response.status_code == 302
    assert Operator.objects.get(name="Alwin Johnson").user == login


def test_link_and_create_together_is_refused(owner_client, make_user, django_user_model):
    login = make_user("gopal", "Operator")
    response = owner_client.post(reverse("settings:operator-new"), _operator_form(
        link_user=login.pk, username="alwin", password1=GOOD_PASSWORD, password2=GOOD_PASSWORD,
    ))
    assert response.status_code == 200
    assert "not both" in str(response.context["form"].errors)
    assert not Operator.objects.exists()
    assert not django_user_model.objects.filter(username="alwin").exists()


def test_already_linked_or_staff_logins_are_not_offered(owner_client, make_user):
    taken = make_user("taken", "Operator")
    Operator.objects.create(name="Ravi", phone="9000033333", hourly_pay=Decimal("1"), user=taken)
    staff_operator = make_user("ops-admin", "Operator", is_staff=True)
    admin_operator = make_user("ops-admin2", "Operator")
    admin_operator.groups.add(Group.objects.get(name="Admin"))
    owner_login = make_user("owner-op", "Operator", is_staff=True)
    superuser_operator = make_user("root-op", "Operator", is_superuser=True)

    for login in (taken, staff_operator, admin_operator, owner_login, superuser_operator):
        response = owner_client.post(reverse("settings:operator-new"), _operator_form(link_user=login.pk))
        assert response.status_code == 200
        assert "link_user" in response.context["form"].errors
    assert not Operator.objects.filter(name="Alwin Johnson").exists()

    page = owner_client.get(reverse("settings:operator-new")).content.decode()
    for name in ("gopal", "ops-admin", "ops-admin2", "owner-op", "root-op"):
        assert f">{name}<" not in page
    assert ">taken<" not in page


def test_edit_linked_operator_shows_login_box_not_create_fields(owner_client, make_user):
    login = make_user("alwin", "Operator", first_name="Alwin")
    operator = Operator.objects.create(name="Alwin Johnson", phone="9000044444", hourly_pay=Decimal("1"), user=login)
    html = owner_client.get(reverse("settings:operator-edit", args=[operator.pk])).content.decode()
    assert "Reset password" in html and "Remove access" in html
    assert 'name="password1"' not in html and 'name="link_user"' not in html
    assert "alwin" in html and "Active" in html


def test_reset_password_owner_only_and_validated(owner_client, admin_client, make_user):
    login = make_user("alwin", "Operator")
    operator = Operator.objects.create(name="Alwin Johnson", phone="9000055555", hourly_pay=Decimal("1"), user=login)
    url = reverse("settings:operator-login-password", args=[operator.pk])

    assert admin_client.post(url, {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD}).status_code == 403

    weak = owner_client.post(url, {"new_password1": "123", "new_password2": "123"})
    assert weak.status_code == 200
    login.refresh_from_db()
    assert login.check_password("test-password")

    ok = owner_client.post(url, {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD})
    assert ok.status_code == 302
    login.refresh_from_db()
    assert login.check_password(NEW_PASSWORD)


def test_reset_password_refused_for_non_operator_login(owner_client, make_user):
    staff = make_user("sunil", "Admin")
    operator = Operator.objects.create(name="Sunil", phone="9000066666", hourly_pay=Decimal("1"), user=staff)
    url = reverse("settings:operator-login-password", args=[operator.pk])
    response = owner_client.post(url, {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD}, follow=True)
    assert b"no portal login to reset" in response.content
    staff.refresh_from_db()
    assert staff.check_password("test-password")


def test_remove_and_restore_access(owner_client, admin_client, make_user, django_user_model):
    login = make_user("alwin", "Operator")
    operator = Operator.objects.create(name="Alwin Johnson", phone="9000077777", hourly_pay=Decimal("1"), user=login)
    url = reverse("settings:operator-login-access", args=[operator.pk])

    assert admin_client.post(url, {"action": "remove"}).status_code == 403

    owner_client.post(url, {"action": "remove"})
    login.refresh_from_db()
    assert login.is_active is False
    operator.refresh_from_db()
    assert operator.user == login
    assert django_user_model.objects.filter(pk=login.pk).exists()
    assert not Client().login(username="alwin", password="test-password")

    owner_client.post(url, {"action": "restore"})
    login.refresh_from_db()
    assert login.is_active is True
    assert Client().login(username="alwin", password="test-password")


def test_remove_access_refused_for_staff_login(owner_client, make_user):
    staff = make_user("sunil", "Admin")
    operator = Operator.objects.create(name="Sunil", phone="9000088888", hourly_pay=Decimal("1"), user=staff)
    owner_client.post(reverse("settings:operator-login-access", args=[operator.pk]), {"action": "remove"})
    staff.refresh_from_db()
    assert staff.is_active is True


def test_staff_list_shows_linked_operator(owner_client, make_user):
    login = make_user("alwin", "Operator", first_name="Alwin")
    make_user("gopal", "Operator", first_name="Gopal")
    Operator.objects.create(name="Alwin Johnson", phone="9000099999", hourly_pay=Decimal("1"), user=login)
    html = owner_client.get(reverse("settings:staff")).content.decode()
    assert "Linked to: Alwin Johnson" in html
    assert "Not linked" in html


def test_new_endpoints_are_owner_only(client, owner_client, make_user):
    login = make_user("alwin", "Operator")
    operator = Operator.objects.create(name="Alwin Johnson", phone="9000012121", hourly_pay=Decimal("1"), user=login)
    for name in ("settings:operator-login-password", "settings:operator-login-access"):
        url = reverse(name, args=[operator.pk])
        response = client.post(url, {})
        assert response.status_code == 302
        assert response.url.startswith(reverse("login"))
