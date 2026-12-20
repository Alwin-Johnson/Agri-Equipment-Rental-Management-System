from decimal import Decimal
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path

import django.contrib.admin as django_admin
import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import Bill, BillLine
from core.models import District, MachineType, Operator, TelegramBookingLimits, Village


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
    user = make_user("owner-user", "Owner", first_name="Dharti", last_name="Owner")
    c = Client()
    c.force_login(user)
    return c, user


@pytest.fixture
def admin_client(make_user):
    user = make_user("admin-user", "Admin", first_name="Office", last_name="Admin")
    c = Client()
    c.force_login(user)
    return c, user


@pytest.fixture
def operator_record(machine_type):
    op = Operator.objects.create(name="Ravi Solanki", phone="9000000011", hourly_pay=Decimal("220.00"))
    op.can_operate.add(machine_type)
    return op


def test_settings_urls_access_control(
    client, owner_client, admin_client, make_user, machine_type, village, operator_record,
):
    target_staff = make_user("sunil", "Admin", first_name="Sunil")
    urls = [
        reverse("settings:home"),
        reverse("settings:telegram-booking-limits"),
        reverse("settings:machine-types"),
        reverse("settings:machine-type-new"),
        reverse("settings:machine-type-edit", args=[machine_type.pk]),
        reverse("settings:places"),
        reverse("settings:district-new"),
        reverse("settings:district-edit", args=[village.district_id]),
        reverse("settings:village-new"),
        reverse("settings:village-edit", args=[village.pk]),
        reverse("settings:operators"),
        reverse("settings:operator-new"),
        reverse("settings:operator-edit", args=[operator_record.pk]),
        reverse("settings:staff"),
        reverse("settings:staff-new"),
        reverse("settings:staff-edit", args=[target_staff.pk]),
    ]

    anon = Client()
    for url in urls:
        response = anon.get(url)
        assert response.status_code == 302
        assert response.url == f"{reverse('login')}?next={url}"

    adm_client, _ = admin_client
    for url in urls:
        assert adm_client.get(url).status_code == 403

    own_client, _ = owner_client
    for url in urls:
        response = own_client.get(url)
        assert response.status_code == 200
        assert response.content.count(b'aria-current="page"') >= 1
        assert f'href="{reverse("settings:home")}" aria-current="page"'.encode() in response.content


def test_owner_can_update_telegram_booking_limits(owner_client, admin_client):
    own_client, _ = owner_client
    adm_client, _ = admin_client
    url = reverse("settings:telegram-booking-limits")
    data = {"max_area_acres": "15.5", "max_advance_days": "3", "max_range_days": "0"}
    assert adm_client.post(url, data).status_code == 403
    assert own_client.post(url, data).status_code == 302
    limits = TelegramBookingLimits.current()
    assert (limits.max_area_acres, limits.max_advance_days, limits.max_range_days) == (Decimal("15.5"), 3, 0)
    invalid = dict(data, max_area_acres="0")
    assert own_client.post(url, invalid).status_code == 200
    assert TelegramBookingLimits.current().max_area_acres == Decimal("15.5")


def test_settings_home_facts_and_no_advanced_link(owner_client, make_user, machine_type, village, operator_record):
    own_client, owner = owner_client
    response = own_client.get(reverse("settings:home"))
    html = response.content.decode()
    assert "Machine types and rates" in html
    assert "1 type" in html
    assert "1 district, 1 village" in html
    assert "1 active" in html
    assert "Advanced: raw records (Django admin)" not in html

    owner.is_staff = False
    owner.save(update_fields=["is_staff"])
    response = own_client.get(reverse("settings:home"))
    assert "Advanced: raw records (Django admin)" not in response.content.decode()


def test_machine_type_rate_edit_keeps_existing_bill_line_rate(owner_client, farmer, machine_type):
    own_client, _ = owner_client
    today = timezone.localdate()
    bill = Bill.objects.create(farmer=farmer, issued_on=today, due_date=today, status=Bill.Status.ISSUED)
    line = BillLine.objects.create(
        bill=bill,
        description="Seed drill hire",
        quantity=Decimal("2.00"),
        unit=BillLine.Unit.ACRE,
        rate=machine_type.rate,
    )
    assert line.rate == Decimal("500.00")
    assert line.amount == Decimal("1000.00")

    url = reverse("settings:machine-type-edit", args=[machine_type.pk])
    response = own_client.post(url, {
        "name": machine_type.name,
        "code": machine_type.code,
        "billing_unit": machine_type.billing_unit,
        "rate": "650.00",
        "needs_rain_to_open": "on",
        "service_interval_hours": "250.00",
        "voice_aliases": "बुवाई मशीन\nसीड ड्रिल",
    })
    assert response.status_code == 302
    assert response.url == reverse("settings:machine-types")

    machine_type.refresh_from_db()
    line.refresh_from_db()
    assert machine_type.rate == Decimal("650.00")
    assert machine_type.voice_aliases == "बुवाई मशीन\nसीड ड्रिल"
    assert line.rate == Decimal("500.00")
    assert line.amount == Decimal("1000.00")


def test_district_factor_validation_and_village_coords_hint(owner_client, village):
    own_client, _ = owner_client
    new_district = reverse("settings:district-new")
    bad = own_client.post(new_district, {"name": "Ujjain", "bigha_to_acre": "0"})
    assert bad.status_code == 200
    assert "bigha_to_acre" in bad.context["form"].errors
    assert not District.objects.filter(name="Ujjain").exists()

    too_big = own_client.post(new_district, {"name": "Ujjain", "bigha_to_acre": "5"})
    assert too_big.status_code == 200
    assert "bigha_to_acre" in too_big.context["form"].errors

    good = own_client.post(new_district, {"name": "Ujjain", "bigha_to_acre": "1.6"})
    assert good.status_code == 302
    ujjain = District.objects.get(name="Ujjain")
    assert ujjain.bigha_to_acre == Decimal("1.6000")

    # Coordinates outside 21-24 / 74-78 are a hint, not a hard block.
    village_res = own_client.post(reverse("settings:village-new"), {
        "name": "Outer Village",
        "district": ujjain.pk,
        "lat": "26.500000",
        "lng": "80.200000",
        "voice_aliases": "बाहरी गाँव",
    })
    assert village_res.status_code == 302
    assert Village.objects.get(name="Outer Village", district=ujjain).voice_aliases == "बाहरी गाँव"


def test_operator_phone_validation_and_can_operate_checkboxes(owner_client, make_user, machine_type):
    own_client, _ = owner_client
    other_type = MachineType.objects.create(
        name="Combine", code="combine", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("2000.00"),
    )
    op_login = make_user("op1", "Operator", first_name="Gopal")
    new_url = reverse("settings:operator-new")

    bad = own_client.post(new_url, {
        "name": "Gopal Chouhan",
        "phone": "12345",
        "hourly_pay": "240.00",
        "can_operate": [machine_type.pk],
        "is_active": "on",
    })
    assert bad.status_code == 200
    assert "phone" in bad.context["form"].errors
    assert not Operator.objects.filter(name="Gopal Chouhan").exists()

    good = own_client.post(new_url, {
        "name": "Gopal Chouhan",
        "phone": "+91 98765 43210",
        "hourly_pay": "240.00",
        "can_operate": [machine_type.pk, other_type.pk],
        "is_active": "on",
        "link_user": op_login.pk,
    })
    assert good.status_code == 302
    op = Operator.objects.get(name="Gopal Chouhan")
    assert op.phone == "9876543210"
    assert op.user == op_login
    assert set(op.can_operate.all()) == {machine_type, other_type}


def test_staff_create_roles_staff_flag_and_password_validation(owner_client, django_user_model):
    own_client, _ = owner_client
    new_url = reverse("settings:staff-new")

    weak = own_client.post(new_url, {
        "username": "sunil",
        "first_name": "Sunil",
        "last_name": "",
        "role": "Admin",
        "password1": "12345",
        "password2": "12345",
    })
    assert weak.status_code == 200
    assert "password2" in weak.context["form"].errors
    assert not django_user_model.objects.filter(username="sunil").exists()

    created_admin = own_client.post(new_url, {
        "username": "sunil",
        "first_name": "Sunil",
        "last_name": "",
        "role": "Admin",
        "password1": "KhetSaathi!92",
        "password2": "KhetSaathi!92",
    }, follow=True)
    assert created_admin.status_code == 200
    assert b"Login created for Sunil (Admin)." in created_admin.content
    sunil = django_user_model.objects.get(username="sunil")
    assert not sunil.is_staff
    assert not sunil.is_superuser
    assert list(sunil.groups.values_list("name", flat=True)) == ["Admin"]

    created_owner = own_client.post(new_url, {
        "username": "partner",
        "first_name": "Anita",
        "last_name": "Patel",
        "role": "Owner",
        "password1": "KhetSaathi!92",
        "password2": "KhetSaathi!92",
    })
    assert created_owner.status_code == 302
    partner = django_user_model.objects.get(username="partner")
    assert partner.is_staff
    assert not partner.is_superuser
    assert list(partner.groups.values_list("name", flat=True)) == ["Owner"]


def test_staff_safety_rules_and_set_password(client, make_user):
    owner1 = make_user("owner1", "Owner", first_name="Owner", last_name="One")
    superuser = make_user("root", is_superuser=True, first_name="Root")

    client.force_login(owner1)
    self_edit = reverse("settings:staff-edit", args=[owner1.pk])

    demote_self = client.post(self_edit, {
        "action": "details",
        "first_name": "Owner",
        "last_name": "One",
        "role": "Admin",
        "is_active": "on",
    })
    assert demote_self.status_code == 200
    assert "role" in demote_self.context["form"].errors
    owner1.refresh_from_db()
    assert owner1.groups.filter(name="Owner").exists()

    deactivate_self = client.post(self_edit, {
        "action": "details",
        "first_name": "Owner",
        "last_name": "One",
        "role": "Owner",
    })
    assert deactivate_self.status_code == 200
    assert "is_active" in deactivate_self.context["form"].errors
    owner1.refresh_from_db()
    assert owner1.is_active

    # Last active Owner cannot be demoted even by another actor (superuser).
    client.force_login(superuser)
    demote_last = client.post(self_edit, {
        "action": "details",
        "first_name": "Owner",
        "last_name": "One",
        "role": "Admin",
        "is_active": "on",
    })
    assert demote_last.status_code == 200
    assert "There must be at least one active Owner." in demote_last.content.decode()
    owner1.refresh_from_db()
    assert owner1.groups.filter(name="Owner").exists()

    # Superusers are read-only in Settings.
    su_edit = reverse("settings:staff-edit", args=[superuser.pk])
    su_get = client.get(su_edit)
    assert su_get.status_code == 200
    assert b"Superuser: can" in su_get.content
    assert b"raw records" not in su_get.content
    assert b"Save login" not in su_get.content
    assert b"Set password" not in su_get.content
    su_post = client.post(su_edit, {"role": "Admin", "is_active": ""})
    assert su_post.status_code == 200
    superuser.refresh_from_db()
    assert superuser.is_superuser and superuser.is_active

    # Set password works on non-superuser accounts.
    admin_user = make_user("sunil", "Admin", first_name="Sunil")
    pw_url = reverse("settings:staff-edit", args=[admin_user.pk])
    pw_resp = client.post(pw_url, {
        "action": "password",
        "new_password1": "NewValidPass!99",
        "new_password2": "NewValidPass!99",
    })
    assert pw_resp.status_code == 302
    admin_user.refresh_from_db()
    assert admin_user.check_password("NewValidPass!99")


def test_navigation_shows_settings_for_owner_and_neither_for_admin(owner_client, admin_client):
    own_client, _ = owner_client
    owner_html = own_client.get("/business/").content.decode()
    assert "Settings" in owner_html
    assert "All records" not in owner_html

    adm_client, _ = admin_client
    admin_html = adm_client.get("/").content.decode()
    assert "Settings" not in admin_html
    assert "All records" not in admin_html


def test_admin_header_has_back_link(owner_client):
    own_client, _ = owner_client
    response = own_client.get("/admin/")
    assert response.status_code == 200
    html = response.content.decode()
    assert "Back to KhetSaathi" in html
    assert 'href="/"' in html
    assert "Dharti Agri Rentals · KhetSaathi" not in html
    assert "Dharti Agri Rentals" in html
    assert '<span class="admin-brand__subtitle">KhetSaathi</span>' in html


class _NavParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nav_kind = None
        self.nav_depth = 0
        self.sidebar_current = []
        self.bottom_top_items = []
        self.bottom_more_items = []
        self._in_more_menu = False
        self._capture_target = None
        self._text_parts = []
        self._is_current = False

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        classes = set(attr_map.get("class", "").split())
        if tag == "nav":
            if "nav" in classes:
                self.nav_kind = "sidebar"
                self.nav_depth = 1
            elif "bottom-nav" in classes:
                self.nav_kind = "bottom"
                self.nav_depth = 1
            return
        if self.nav_kind is None:
            return
        self.nav_depth += 1
        if self.nav_kind == "sidebar" and tag == "a":
            self._capture_target = "sidebar"
            self._is_current = "aria-current" in attr_map
            self._text_parts = []
        elif self.nav_kind == "bottom":
            if "more-menu" in classes:
                self._in_more_menu = True
            if tag in {"a", "button", "summary"}:
                if self._in_more_menu:
                    self._capture_target = "bottom_more"
                else:
                    self._capture_target = "bottom_top"
                self._is_current = "aria-current" in attr_map
                self._text_parts = []

    def handle_endtag(self, tag):
        if self.nav_kind is None:
            return
        if self._capture_target and tag in {"a", "button", "summary"}:
            label = " ".join("".join(self._text_parts).split())
            if self._capture_target == "sidebar" and self._is_current:
                self.sidebar_current.append(label)
            elif self._capture_target == "bottom_top":
                self.bottom_top_items.append(label)
            elif self._capture_target == "bottom_more":
                self.bottom_more_items.append(label)
            self._capture_target = None
        if self.nav_kind == "bottom" and tag == "div" and self._in_more_menu:
            self._in_more_menu = False
        self.nav_depth -= 1
        if self.nav_depth == 0:
            self.nav_kind = None

    def handle_data(self, data):
        if self._capture_target:
            self._text_parts.append(data)


def _parse_nav(html):
    parser = _NavParser()
    parser.feed(html)
    return parser


def test_exactly_one_nav_link_active_on_settings_and_home(owner_client):
    own_client, _ = owner_client
    for url, expected in (
        (reverse("settings:home"), ["Settings"]),
        (reverse("settings:machine-types"), ["Settings"]),
        (reverse("home"), ["Today"]),
    ):
        nav = _parse_nav(own_client.get(url).content.decode())
        assert nav.sidebar_current == expected


def test_bottom_nav_has_at_most_five_items_for_each_role(owner_client, admin_client):
    own_client, _ = owner_client
    owner_nav = _parse_nav(own_client.get("/").content.decode())
    assert len(owner_nav.bottom_top_items) <= 5
    assert owner_nav.bottom_top_items == ["Today", "Bookings", "Schedule", "Money", "More"]
    assert owner_nav.bottom_more_items == ["Business", "Machines", "Farmers", "Settings", "Log out"]

    adm_client, _ = admin_client
    admin_nav = _parse_nav(adm_client.get("/").content.decode())
    assert len(admin_nav.bottom_top_items) <= 5
    assert admin_nav.bottom_top_items == ["Today", "Bookings", "Schedule", "Money", "More"]
    assert admin_nav.bottom_more_items == ["Machines", "Farmers", "Log out"]


def test_checkboxes_do_not_show_optional_label(owner_client):
    own_client, _ = owner_client
    operator = Operator.objects.create(name="Ramesh", phone="9876543210", hourly_pay=Decimal("150.00"))
    html = own_client.get(reverse("settings:operator-edit", args=[operator.pk])).content.decode()
    assert 'Active <span class="optional">(optional)</span>' not in html
    assert 'Can operate <span class="optional">(optional)</span>' not in html
    assert 'Or link an existing login <span class="optional">(optional)</span>' in html
    assert "Portal login" in html
    assert "Telegram linked" in html


@pytest.mark.previews
@pytest.mark.django_db
def test_render_settings_previews(django_user_model, settings, monkeypatch):
    monkeypatch.setenv("DEMO_PASSWORD", "preview-password")
    call_command("seed_demo", stdout=StringIO())
    owner_user = django_user_model.objects.get(username="owner")
    owner = Client()
    owner.force_login(owner_user)

    machine_type = MachineType.objects.first()
    operator = Operator.objects.first()

    responses = {
        "settings-home": owner.get(reverse("settings:home")),
        "machine-types": owner.get(reverse("settings:machine-types")),
        "machine-type-edit": owner.get(reverse("settings:machine-type-edit", args=[machine_type.pk])),
        "places": owner.get(reverse("settings:places")),
        "operators": owner.get(reverse("settings:operators")),
        "operator-edit": owner.get(reverse("settings:operator-edit", args=[operator.pk])),
        "staff": owner.get(reverse("settings:staff")),
        "staff-add-errors": owner.post(reverse("settings:staff-new"), {
            "username": "sunil",
            "first_name": "Sunil",
            "last_name": "",
            "role": "Admin",
            "password1": "1234",
            "password2": "5678",
        }),
        "today-owner-mobile": owner.get(reverse("home")),
    }

    static = Path(settings.BASE_DIR) / "static"
    app_css = (static / "css/app.css").read_text(encoding="utf-8").replace(
        "../fonts/", f"{(static / 'fonts').as_uri()}/",
    )
    htmx = (static / "js/htmx.min.js").as_uri()
    target = Path(settings.BASE_DIR) / ".preview/settings"
    target.mkdir(parents=True, exist_ok=True)

    for name, response in responses.items():
        assert response.status_code == 200, name
        html = response.content.decode().replace(
            '<link rel="stylesheet" href="/static/css/app.css">', f"<style>\n{app_css}</style>",
        ).replace('src="/static/js/htmx.min.js"', f'src="{htmx}"')
        (target / f"{name}.html").write_text(html, encoding="utf-8")
        if name == "today-owner-mobile":
            more_open = html.replace('<details class="bottom-nav__more">', '<details class="bottom-nav__more" open>')
            (target / "more-menu-owner.html").write_text(more_open, encoding="utf-8")

    admin_response = owner.get("/admin/")
    assert admin_response.status_code == 200
    admin_css = (static / "css/admin.css").read_text(encoding="utf-8").replace(
        "../fonts/", f"{(static / 'fonts').as_uri()}/",
    )
    admin_static_uri = (Path(django_admin.__file__).resolve().parent / "static/admin").as_uri()
    admin_html = admin_response.content.decode().replace(
        '<link rel="stylesheet" href="/static/css/admin.css">', f"<style>\n{admin_css}</style>",
    ).replace('"/static/admin/', f'"{admin_static_uri}/')
    (target / "admin-header.html").write_text(admin_html, encoding="utf-8")


TAB_LABELS = [
    "Overview", "Machine types and rates", "Districts and villages",
    "Operators", "Mechanics", "Staff logins", "Telegram booking limits",
]


def _settings_tabs(html):
    import re
    nav = re.search(r'<nav class="tabs" aria-label="Settings areas">(.*?)</nav>', html, re.S)
    assert nav, "settings tabs missing"
    return re.findall(r'<a href="[^"]+"( aria-current="page")?>([^<]+)</a>', nav.group(1))


@pytest.mark.parametrize("url_name, args, active", [
    ("settings:home", [], "Overview"),
    ("settings:machine-types", [], "Machine types and rates"),
    ("settings:machine-type-new", [], "Machine types and rates"),
    ("settings:places", [], "Districts and villages"),
    ("settings:district-new", [], "Districts and villages"),
    ("settings:village-new", [], "Districts and villages"),
    ("settings:operators", [], "Operators"),
    ("settings:operator-new", [], "Operators"),
    ("settings:mechanics", [], "Mechanics"),
    ("settings:mechanic-new", [], "Mechanics"),
    ("settings:staff", [], "Staff logins"),
    ("settings:staff-new", [], "Staff logins"),
    ("settings:telegram-booking-limits", [], "Telegram booking limits"),
])
def test_settings_pages_show_tabs_with_active_area(owner_client, url_name, args, active):
    own_client, _ = owner_client
    html = own_client.get(reverse(url_name, args=args)).content.decode()
    tabs = _settings_tabs(html)
    assert [label for _, label in tabs] == TAB_LABELS
    assert [label for current, label in tabs if current] == [active]
    assert "settings-nav" not in html and "settings-layout" not in html and "settings-pane" not in html


def test_settings_edit_pages_mark_parent_tab(owner_client, machine_type, operator_record, make_user):
    own_client, owner = owner_client
    for url_name, pk, active in (
        ("settings:machine-type-edit", machine_type.pk, "Machine types and rates"),
        ("settings:operator-edit", operator_record.pk, "Operators"),
        ("settings:staff-edit", owner.pk, "Staff logins"),
    ):
        html = own_client.get(reverse(url_name, args=[pk])).content.decode()
        assert [label for current, label in _settings_tabs(html) if current] == [active]


def test_settings_home_keeps_overview_rows_and_machines_link(owner_client):
    own_client, _ = owner_client
    html = own_client.get(reverse("settings:home")).content.decode()
    assert '<ul class="rows" aria-label="Settings areas">' in html
    assert f'href="{reverse("core:machines")}"' in html
    assert "<h1 class=\"h1\">Settings</h1>" in html


def test_staff_edit_has_no_raw_records_button(owner_client, make_user):
    own_client, owner = owner_client
    html = own_client.get(reverse("settings:staff-edit", args=[owner.pk])).content.decode()
    assert "raw records" not in html.lower()


def test_machine_type_rate_label_is_not_doubled(owner_client, machine_type):
    own_client, _ = owner_client
    html = own_client.get(reverse("settings:machine-types")).content.decode()
    assert "per per" not in html
    assert f"per {machine_type.get_billing_unit_display().removeprefix('per ')}" in html
