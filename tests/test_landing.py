import re
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.models import Group
from django.test import Client

from core.models import MachineType, Operator


@pytest.fixture
def phones(settings):
    settings.BUSINESS_PHONE = "+91 98765 43210"
    settings.TELEGRAM_BOT_USERNAME = "KhetSaathi_bot"
    settings.BUSINESS_NAME = "Dharti Agri Rentals"
    settings.BUSINESS_ADDRESS = "Village Road\nTehsil, Indore"


@pytest.fixture
def signed_in(django_user_model):
    def create(role=None, username=None):
        user = django_user_model.objects.create_user(
            username=username or role or "no-group", password="test-password",
            first_name="Dharti", last_name="Office", is_staff=role == "Owner",
        )
        if role:
            user.groups.add(Group.objects.get(name=role))
        client = Client()
        client.force_login(user)
        return client

    return create


def test_anonymous_root_is_the_farmer_landing_page(client, phones, db):
    response = client.get("/")
    html = response.content.decode()
    assert response.status_code == 200
    assert 'lang="hi"' in html
    assert "खेत के लिए मशीन, एक कॉल पर" in html
    assert 'href="tel:+919876543210"' in html
    assert "+91 98765 43210" in html
    assert 'href="https://t.me/KhetSaathi_bot"' in html
    assert "टेलीग्राम पर मेरी मशीन बुक करें" in html
    assert 'href="/queue/"' in html
    assert 'href="/login/"' in html
    assert "Village Road" in html and "Tehsil, Indore" in html
    assert 'href="/bookings/"' not in html


def test_call_is_the_primary_action_and_comes_first(client, phones, db):
    html = client.get("/").content.decode()
    assert html.index('href="tel:+919876543210"') < html.index('href="https://t.me/KhetSaathi_bot"')
    assert html.count('class="lp-btn lp-btn--call"') == 1
    assert "Call now or give a missed call" in html
    assert "Give a missed call and we will call you back." in html


def test_telegram_button_hidden_without_bot_username(client, phones, settings, db):
    settings.TELEGRAM_BOT_USERNAME = ""
    html = client.get("/").content.decode()
    assert "t.me/" not in html
    assert "टेलीग्राम पर मेरी मशीन बुक करें" not in html
    assert 'href="tel:+919876543210"' in html


def test_call_hidden_and_address_shown_without_phone(client, phones, settings, db):
    settings.BUSINESS_PHONE = ""
    html = client.get("/").content.decode()
    assert 'href="tel:' not in html and "lp-btn--call" not in html
    assert "ऑफ़िस का पता" in html
    assert "Village Road" in html
    assert "t.me/KhetSaathi_bot" in html


def test_rates_come_from_machine_types(client, phones, db):
    MachineType.objects.create(name="Seed drill", code="seed-drill", billing_unit=MachineType.BillingUnit.ACRE,
                               rate=Decimal("1250.00"))
    MachineType.objects.create(name="Tractor", code="tractor", billing_unit=MachineType.BillingUnit.HOUR,
                               rate=Decimal("1234.5"))
    MachineType.objects.create(name="Straw reaper", code="straw-reaper", billing_unit=MachineType.BillingUnit.DAY,
                               rate=Decimal("120000"))
    html = client.get("/").content.decode()
    assert "दरें" in html
    rates = html.split('<ul class="lp-rates">')[1].split("</ul>")[0]
    assert rates.index("Seed drill") < rates.index("Straw reaper") < rates.index("Tractor")
    assert "₹1,250 " in html and "/ एकड़" in html and "/ acre" in html
    assert "₹1,234.50" in html and "/ घंटा" in html
    assert "₹1,20,000" in html and "/ दिन" in html


def test_rates_section_is_skipped_without_machine_types(client, phones, db):
    assert "दरें" not in client.get("/").content.decode()


def test_landing_shows_no_personal_data(client, phones, farmer, db):
    farmer.name = "Meera Kumari Patel"
    farmer.save(update_fields=["name"])
    Operator.objects.create(name="Ravi Solanki", phone="9000000011", hourly_pay=200)
    html = client.get("/").content.decode()
    assert farmer.phone not in html
    assert "Meera" not in html and "Patel" not in html
    assert "Ravi Solanki" not in html and "9000000011" not in html


def test_landing_loads_no_external_scripts_or_styles(client, phones, db):
    html = client.get("/").content.decode()
    for tag in re.findall(r"<(?:script|link|img)\b[^>]*>", html):
        for url in re.findall(r'(?:src|href)="([^"]*)"', tag):
            assert not url.startswith(("http:", "https:", "//")), tag
    assert "<script" in html and html.count("<script") == 1
    assert "<iframe" not in html and "<img" not in html


def test_signed_in_users_keep_today_behaviour(signed_in, phones, db):
    owner = signed_in("Owner")
    admin = signed_in("Admin")
    operator = signed_in("Operator")
    other = signed_in(None)

    response = owner.get("/")
    assert response.status_code == 200
    assert "· Owner</span>" in response.content.decode()
    assert "खेत के लिए मशीन" not in response.content.decode()

    response = admin.get("/")
    html = response.content.decode()
    assert response.status_code == 200
    assert 'href="/business/"' not in html
    assert "· Admin</span>" in html
    assert "खेत के लिए मशीन" not in html

    assert operator.get("/").status_code == 403
    assert other.get("/").status_code == 403


def test_owner_login_next_root_still_lands_on_home(client, django_user_model, phones, db):
    user = django_user_model.objects.create_user(username="owner", password="test-password", is_staff=True)
    user.groups.add(Group.objects.get(name="Owner"))
    response = client.post("/login/", {"username": "owner", "password": "test-password", "next": "/"})
    assert response.status_code == 302
    assert response.url == "/"



def landing_css():
    return (Path(django_settings.BASE_DIR) / "static/css/landing.css").read_text(encoding="utf-8")


def test_landing_stylesheet_is_flat_with_no_gradients_or_shadows():
    css = landing_css().lower()
    assert "gradient" not in css
    assert "box-shadow" not in css and "text-shadow" not in css


def test_landing_page_uses_the_scoped_palette(client, phones, db):
    assert '<body class="landing">' in client.get("/").content.decode()
    assert "#478049" in landing_css()
