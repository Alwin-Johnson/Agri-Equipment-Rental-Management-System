"""Mechanic breakdown alerts: linking, alerting after commit, the On my way tap, and the office view."""

from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

import pytest
from asgiref.sync import async_to_sync
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bookings.models import Assignment, Booking
from bot.services import identity
from core.models import Farmer, Machine, Mechanic, Operator
from notifications.channels import TelegramChannel
from notifications.models import NotificationLog
from operations.mechanic_alerts import acknowledge_breakdown, alert_mechanics, mechanic_alert_text
from operations.models import Breakdown
from operations.services import report_breakdown
from test_bot_e2e import FakeTelegramRequest, _drive_app, _UpdateFactory

from asgiref.sync import sync_to_async


@pytest.fixture
def sent(monkeypatch, settings):
    """Record every Telegram send (chat, text, reply_markup) without touching the network."""
    settings.TELEGRAM_BOT_TOKEN = "123:test-token"
    calls = []

    def fake_send(self, chat_id, text, reply_markup=None):
        calls.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return True

    monkeypatch.setattr(TelegramChannel, "send", fake_send)
    return calls


@pytest.fixture
def machine(machine_type, village):
    return Machine.objects.create(
        name="Seed drill 1", registration_no="MP09 AB 1234", machine_type=machine_type,
        engine_hours=Decimal("120.50"), last_service_engine_hours=Decimal("100"), base_village=village,
    )


@pytest.fixture
def operator():
    return Operator.objects.create(name="Ravi Yadav", phone="9000000077", hourly_pay=Decimal("250"))


@pytest.fixture
def mechanic_a():
    return Mechanic.objects.create(name="Asha Mistri", phone="9000000088", telegram_chat_id=5001)


@pytest.fixture
def mechanic_b():
    return Mechanic.objects.create(name="Dinesh Lohar", phone="9000000099", telegram_chat_id=5002)


def _report(machine, operator, django_capture_on_commit_callbacks, text="Clutch cable snapped"):
    with django_capture_on_commit_callbacks(execute=True):
        return report_breakdown(machine, text, reported_by=operator)


# Settings ------------------------------------------------------------------------------------------

@pytest.fixture
def make_user(django_user_model, db):
    from django.contrib.auth.models import Group

    def create(username, role):
        user = django_user_model.objects.create_user(
            username=username, password="test-password", is_staff=role == "Owner",
        )
        user.groups.add(Group.objects.get(name=role))
        return user

    return create


@pytest.fixture
def owner_client(make_user):
    c = Client()
    c.force_login(make_user("owner-mech", "Owner"))
    return c


@pytest.fixture
def admin_client(make_user):
    c = Client()
    c.force_login(make_user("admin-mech", "Admin"))
    return c


def test_owner_adds_mechanic_with_normalised_phone_and_sees_link_state(owner_client):
    response = owner_client.post(reverse("settings:mechanic-new"), {
        "name": "Asha Mistri", "phone": "+91 90000-00088", "is_active": "on",
    })
    assert response.status_code == 302
    mechanic = Mechanic.objects.get()
    assert mechanic.phone == "9000000088"
    page = owner_client.get(reverse("settings:mechanics")).content.decode()
    assert "Asha Mistri" in page
    assert "Telegram not linked" in page

    mechanic.telegram_chat_id = 5001
    mechanic.save()
    page = owner_client.get(reverse("settings:mechanics")).content.decode()
    assert "Telegram linked ✓" in page


def test_duplicate_mechanic_phone_is_refused(owner_client, mechanic_a):
    response = owner_client.post(reverse("settings:mechanic-new"), {
        "name": "Other", "phone": "9000000088", "is_active": "on",
    })
    assert response.status_code == 200
    assert "already uses this phone number" in response.content.decode()
    assert Mechanic.objects.count() == 1


def test_admin_cannot_manage_mechanics(admin_client, mechanic_a):
    assert admin_client.get(reverse("settings:mechanics")).status_code == 403
    assert admin_client.get(reverse("settings:mechanic-new")).status_code == 403
    assert admin_client.post(reverse("settings:mechanic-new"), {"name": "X", "phone": "9000000011", "is_active": "on"}).status_code == 403
    assert not Mechanic.objects.filter(name="X").exists()


# Linking by phone ---------------------------------------------------------------------------------

@pytest.mark.django_db
def test_link_mechanic_by_phone_outcomes(mechanic_a):
    mechanic_a.telegram_chat_id = None
    mechanic_a.save()
    assert async_to_sync(identity.link_mechanic_by_phone)(777, "+91 90000 00088")[0] == identity.LINKED
    mechanic_a.refresh_from_db()
    assert mechanic_a.telegram_chat_id == 777
    assert async_to_sync(identity.link_mechanic_by_phone)(777, "9000000088")[0] == identity.ALREADY_LINKED
    assert async_to_sync(identity.link_mechanic_by_phone)(888, "9000000088")[0] == identity.IN_USE
    assert async_to_sync(identity.link_mechanic_by_phone)(999, "9123456789")[0] == identity.NOT_FOUND


@pytest.mark.django_db
def test_inactive_mechanic_is_not_linked(mechanic_a):
    mechanic_a.telegram_chat_id = None
    mechanic_a.is_active = False
    mechanic_a.save()
    assert async_to_sync(identity.link_mechanic_by_phone)(777, "9000000088")[0] == identity.NOT_FOUND
    mechanic_a.refresh_from_db()
    assert mechanic_a.telegram_chat_id is None


@pytest.mark.django_db(transaction=True)
def test_mechanic_links_from_shared_contact_and_farmer_link_is_unchanged(farmer, mechanic_a):
    mechanic_a.telegram_chat_id = None
    mechanic_a.save()
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.contact(5001, "9000000088", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    mechanic_a.refresh_from_db()
    assert mechanic_a.telegram_chat_id == 5001
    farmer.refresh_from_db()
    assert farmer.telegram_chat_id is None  # this number is not a farmer
    texts = [m["text"] for m in fake.sent_messages(5001)]
    assert "You are linked as the KhetSaathi mechanic. Breakdown alerts will come here." in texts
    assert "Farmer" not in " ".join(texts)


@pytest.mark.django_db(transaction=True)
def test_number_that_is_both_farmer_and_mechanic_links_both(farmer, mechanic_a):
    farmer.phone = "9000000088"
    farmer.save(update_fields=["phone"])
    mechanic_a.telegram_chat_id = None
    mechanic_a.save()
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.contact(5001, "9000000088", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)
    farmer.refresh_from_db()
    mechanic_a.refresh_from_db()
    assert farmer.telegram_chat_id == 5001
    assert mechanic_a.telegram_chat_id == 5001
    menu = fake.screens(5001)[-1]
    assert "menu:book" in str(menu.get("reply_markup"))


# Alert contents and idempotency --------------------------------------------------------------------

@pytest.mark.django_db
def test_alert_goes_to_every_linked_mechanic_once_with_contents(
    machine, operator, mechanic_a, mechanic_b, sent, django_capture_on_commit_callbacks, farmer, machine_type,
):
    now = timezone.now()
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal("4"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=now.date(), preferred_to=now.date(),
        status=Booking.Status.SCHEDULED,
    )
    Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=DateTimeTZRange(now + timedelta(hours=1), now + timedelta(hours=3)),
    )
    breakdown = _report(machine, operator, django_capture_on_commit_callbacks)

    assert sorted(call["chat_id"] for call in sent) == [5001, 5002]
    call = sent[0]
    text = call["text"]
    assert f"Breakdown #{breakdown.pk}: Seed drill 1 (MP09 AB 1234)" in text
    assert "Where: Simrol, Indore (base village)" in text
    assert "Problem: Clutch cable snapped" in text
    assert "Reported by: Ravi Yadav (9000000077)" in text
    assert "Waiting or affected bookings: 1" in text
    assert "Engine hours: 120.5" in text
    assert call["reply_markup"] == {
        "inline_keyboard": [[{"text": "🔧 On my way", "callback_data": f"brk:ack:{breakdown.pk}"}]]
    }
    assert NotificationLog.objects.filter(
        template_key=f"breakdown_mechanic:{breakdown.pk}:{mechanic_a.pk}", status=NotificationLog.Status.SENT,
    ).exists()

    # A second run (a retry) does not alert the same mechanics again.
    alert_mechanics(breakdown.pk)
    assert len(sent) == 2


@pytest.mark.django_db
def test_active_job_village_is_used_as_location(machine, operator, mechanic_a, farmer, machine_type, village, django_capture_on_commit_callbacks):
    from operations.models import Job

    other = type(village).objects.create(name="Depalpur", district=village.district)
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=other, area_value=Decimal("4"),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=timezone.localdate(), preferred_to=timezone.localdate(),
        status=Booking.Status.IN_PROGRESS,
    )
    start = timezone.now() - timedelta(hours=1)
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator,
        slot=DateTimeTZRange(start, start + timedelta(hours=3)),
    )
    Job.objects.create(assignment=assignment, started_at=start, start_hour_meter=Decimal("100"))
    breakdown = Breakdown.objects.create(machine=machine, reported_by=operator, description="Belt off")
    assert "Where: Depalpur" in mechanic_alert_text(breakdown)


@pytest.mark.django_db
def test_no_mechanic_linked_keeps_no_channel_log_with_follow_up_message(
    machine, operator, sent, django_capture_on_commit_callbacks,
):
    Mechanic.objects.create(name="Unlinked", phone="9000000066")  # no chat id
    breakdown = _report(machine, operator, django_capture_on_commit_callbacks)
    assert sent == []
    # The staff email log shares this key on the EMAIL channel; only the Telegram one is checked here.
    log = NotificationLog.objects.get(
        template_key=f"breakdown_reported:{breakdown.pk}", channel=NotificationLog.Channel.TELEGRAM,
    )
    assert log.status == NotificationLog.Status.NO_CHANNEL
    assert "Settings → Mechanics" in log.error
    assert breakdown.mechanic_status_label() == "No mechanic linked"


@pytest.mark.django_db
def test_telegram_failure_does_not_break_the_breakdown_report(
    machine, operator, mechanic_a, settings, monkeypatch, django_capture_on_commit_callbacks,
):
    settings.TELEGRAM_BOT_TOKEN = "123:test-token"

    def boom(self, chat_id, text, reply_markup=None):
        raise RuntimeError("network down 123:test-token")

    monkeypatch.setattr(TelegramChannel, "send", boom)
    breakdown = _report(machine, operator, django_capture_on_commit_callbacks)

    machine.refresh_from_db()
    assert machine.status == Machine.Status.BROKEN
    assert Breakdown.objects.filter(pk=breakdown.pk).exists()
    log = NotificationLog.objects.get(template_key=f"breakdown_mechanic:{breakdown.pk}:{mechanic_a.pk}")
    assert log.status == NotificationLog.Status.FAILED
    assert "123:test-token" not in log.error
    assert breakdown.mechanic_status_label() == "Mechanic alert failed"


@pytest.mark.django_db
def test_alert_is_not_sent_when_the_report_rolls_back(machine, operator, mechanic_a, sent):
    from django.db import transaction

    with pytest.raises(RuntimeError):
        with transaction.atomic():
            report_breakdown(machine, "Gearbox noise", reported_by=operator)
            raise RuntimeError("rollback")
    assert sent == []


# Acknowledgement -----------------------------------------------------------------------------------

@pytest.mark.django_db
def test_first_tap_wins_and_later_taps_see_who_took_it(
    machine, operator, mechanic_a, mechanic_b, sent, django_capture_on_commit_callbacks,
):
    breakdown = _report(machine, operator, django_capture_on_commit_callbacks)

    first = acknowledge_breakdown(breakdown.pk, 5001)
    assert first.outcome == "acknowledged"
    assert first.mechanic == mechanic_a

    second = acknowledge_breakdown(breakdown.pk, 5002)
    assert second.outcome == "taken"
    assert second.mechanic == mechanic_a

    again = acknowledge_breakdown(breakdown.pk, 5001)
    assert again.outcome == "already_yours"

    breakdown.refresh_from_db()
    assert breakdown.acknowledged_by == mechanic_a
    assert breakdown.acknowledged_at is not None
    assert breakdown.mechanic_status_label().startswith("Acknowledged by Asha Mistri ")
    assert "Acknowledged by Asha Mistri at" in mechanic_alert_text(breakdown)


@pytest.mark.django_db
def test_unlinked_or_inactive_chat_cannot_acknowledge(
    machine, operator, mechanic_a, django_capture_on_commit_callbacks,
):
    breakdown = _report(machine, operator, django_capture_on_commit_callbacks)
    assert acknowledge_breakdown(breakdown.pk, 4242).outcome == "not_mechanic"
    mechanic_a.is_active = False
    mechanic_a.save()
    assert acknowledge_breakdown(breakdown.pk, 5001).outcome == "not_mechanic"
    breakdown.refresh_from_db()
    assert breakdown.acknowledged_by is None


@pytest.mark.django_db(transaction=True)
def test_on_my_way_tap_in_the_bot_records_the_ack_and_edits_the_alert(
    machine, operator, mechanic_a, mechanic_b, sent, django_capture_on_commit_callbacks,
):
    # Create the breakdown with the sender stubbed, then drive the real taps through the bot.
    with mock.patch.object(TelegramChannel, "send", lambda self, chat_id, text, reply_markup=None: True):
        breakdown = _report(machine, operator, django_capture_on_commit_callbacks)

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(5002, f"brk:ack:{breakdown.pk}", language_code="en"))
        await feed(updates.callback(5001, f"brk:ack:{breakdown.pk}", language_code="en"))
        await feed(updates.callback(4242, f"brk:ack:{breakdown.pk}", language_code="en"))

    async_to_sync(_drive_app)(fake, scenario)

    breakdown.refresh_from_db()
    assert breakdown.acknowledged_by == mechanic_b
    edits_b = fake.edited_messages(5002)
    assert edits_b and "Acknowledged by Dinesh Lohar at" in edits_b[-1]["text"]
    assert not edits_b[-1].get("reply_markup")  # button removed from the tapped alert
    # The later tap by Asha is refused and shows who took it.
    answers = [params for method, params in fake.calls if method == "answerCallbackQuery"]
    assert any("Already taken by Dinesh Lohar." in str(a.get("text", "")) for a in answers)
    assert any("Only linked KhetSaathi mechanics" in str(a.get("text", "")) for a in answers)


# Office view ---------------------------------------------------------------------------------------

@pytest.mark.django_db
def test_machine_page_shows_mechanic_status(
    owner_client, machine, operator, mechanic_a, sent, django_capture_on_commit_callbacks,
):
    _report(machine, operator, django_capture_on_commit_callbacks)
    page = owner_client.get(reverse("core:machine-detail", args=[machine.pk])).content.decode()
    assert "Mechanic alerted " in page
    assert "Dinesh" not in page


@pytest.mark.django_db
def test_seed_demo_creates_one_unlinked_mechanic_idempotently(owner_client, settings):
    from django.core.management import call_command

    settings.DEBUG = True
    call_command("seed_demo", verbosity=0)
    call_command("seed_demo", verbosity=0)
    seeded = Mechanic.objects.get(phone="9810000001")
    assert seeded.telegram_chat_id is None
    assert Mechanic.objects.count() == 1
