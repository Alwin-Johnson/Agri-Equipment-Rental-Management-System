import importlib
from types import SimpleNamespace
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.apps import apps
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone

from bookings.models import Assignment, Booking
from bookings.services import booking_today
from core.models import Farmer, Machine, MachineType, Operator
from core.settings_forms import MachineTypeForm
from notifications.messages import job_confirmation_markup
from operations import services as operations_services
from operations.models import Job
from test_bot_e2e import FakeTelegramRequest, _UpdateFactory, _drive_app, _inline_callbacks, _inline_labels


@pytest.fixture
def reaper(db):
    kind = MachineType.objects.create(
        name="Straw reaper", code="straw-reaper", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("1200.00"),
    )
    Machine.objects.create(name="Reaper 1", machine_type=kind)
    return kind


@pytest.fixture
def combine(db, reaper):
    return MachineType.objects.create(
        name="Combine", code="combine", billing_unit=MachineType.BillingUnit.ACRE, rate=Decimal("2000.00"),
        follow_up_type=reaper,
    )


def finished_job(farmer, machine_type, acres="4.50", booking_acres="4.00"):
    machine = Machine.objects.create(name=f"{machine_type.code}-1", machine_type=machine_type)
    operator = Operator.objects.create(name="Ravi", phone="9111111111", hourly_pay=Decimal("250"))
    tz = timezone.get_default_timezone()
    start = datetime.combine(timezone.localdate(), time(9, 0), tzinfo=tz)
    booking = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village, area_value=Decimal(booking_acres),
        area_unit=Booking.AreaUnit.ACRE, preferred_from=timezone.localdate(), preferred_to=timezone.localdate(),
        status=Booking.Status.COMPLETED,
    )
    assignment = Assignment.objects.create(
        booking=booking, machine=machine, operator=operator, slot=DateTimeTZRange(start, start + timedelta(hours=2)),
    )
    return Job.objects.create(
        assignment=assignment, started_at=start, ended_at=start + timedelta(hours=2), start_hour_meter=Decimal("100"),
        end_hour_meter=Decimal("102"), acres_covered=Decimal(acres) if acres else None,
    )


@pytest.fixture
def linked(farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save()
    return farmer


# The completion message

def test_markup_has_a_follow_up_button_only_when_asked():
    plain = job_confirmation_markup(7, "hi")
    assert len(plain["inline_keyboard"]) == 1
    offered = job_confirmation_markup(7, "hi", ("Straw reaper", Decimal("4.50"), True))
    button = offered["inline_keyboard"][1][0]
    assert button["callback_data"] == "job:follow:7"
    assert button["text"] == "पराली न जलाएं — Straw reaper बुक करें (4.5 एकड़)"
    english = job_confirmation_markup(7, "en", ("Straw reaper", Decimal("4.50"), True))["inline_keyboard"][1][0]["text"]
    assert english == "Don't burn the stubble: book Straw reaper (4.5 acres)"
    generic = job_confirmation_markup(7, "en", ("Rotavator", Decimal("2"), False))["inline_keyboard"][1][0]["text"]
    assert generic == "Book Rotavator (2 acres)"


def capture_notify(monkeypatch):
    sent = []
    monkeypatch.setattr(operations_services, "notify", lambda **kwargs: sent.append(kwargs))
    return sent


def completed_bill(job):
    return SimpleNamespace(number="KS-2026-00001", total=Decimal("100.00"))


def test_completion_message_offers_the_follow_up_for_a_combine(monkeypatch, linked, combine):
    sent = capture_notify(monkeypatch)
    job = finished_job(linked, combine)
    operations_services.notify_completed_job(job, completed_bill(job))
    rows = sent[0]["reply_markup"]["inline_keyboard"]
    assert [row[0]["callback_data"] for row in rows][-1] == f"job:follow:{job.pk}"
    assert "4.5" in rows[1][0]["text"]  # the acres actually covered, not the booked area


def test_no_follow_up_button_for_other_machine_types(monkeypatch, linked, reaper):
    sent = capture_notify(monkeypatch)
    job = finished_job(linked, reaper)
    operations_services.notify_completed_job(job, completed_bill(job))
    assert len(sent[0]["reply_markup"]["inline_keyboard"]) == 1


def test_no_follow_up_button_over_whatsapp_or_once_booked(monkeypatch, settings, linked, combine):
    sent = capture_notify(monkeypatch)
    job = finished_job(linked, combine)
    settings.NOTIFY_CHANNEL = "whatsapp"
    operations_services.notify_completed_job(job, completed_bill(job))
    assert len(sent[0]["reply_markup"]["inline_keyboard"]) == 1
    settings.NOTIFY_CHANNEL = "telegram"
    from bookings.follow_up import book_follow_up
    assert book_follow_up(job.pk, linked.pk)[0] == "created"
    operations_services.notify_completed_job(job, completed_bill(job))
    assert len(sent[1]["reply_markup"]["inline_keyboard"]) == 1


def test_fallback_to_the_booked_area_when_acres_were_not_recorded(monkeypatch, linked, combine):
    sent = capture_notify(monkeypatch)
    job = finished_job(linked, combine, acres=None, booking_acres="3.00")
    operations_services.notify_completed_job(job, completed_bill(job))
    assert "3 acres" in sent[0]["reply_markup"]["inline_keyboard"][1][0]["text"]


# Through the bot

@pytest.mark.django_db(transaction=True)
def test_e2e_tap_shows_confirm_screen_and_yes_books_once(linked, combine, reaper):
    job = finished_job(linked, combine)
    original = linked.village
    fake, updates = FakeTelegramRequest(), _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, f"job:follow:{job.pk}"))
        screen = fake.screens(111)[-1]
        assert "Straw reaper" in screen["text"] and "4.5 acres" in screen["text"] and original.name in screen["text"]
        assert "Estimated price: ₹5,400 (₹1,200/acre)" in screen["text"]
        callbacks = _inline_callbacks(screen)
        assert callbacks == [f"job:follow_yes:{job.pk}", "menu:home"]
        assert "◀ Back" in _inline_labels(screen)
        assert await sync_to_async(Booking.objects.filter(machine_type=reaper).count)() == 0  # nothing yet

        await feed(updates.callback(111, f"job:follow_yes:{job.pk}"))
        booking = await sync_to_async(Booking.objects.get)(machine_type=reaper)
        assert f"#{booking.pk}" in fake.screens(111)[-1]["text"]
        assert booking.status == Booking.Status.REQUESTED
        assert booking.area_acres == Decimal("4.50") and booking.area_unit == Booking.AreaUnit.ACRE
        assert booking.crop == "Straw management after combine harvest"
        assert booking.source == Booking.Source.TELEGRAM_BUTTONS
        assert booking.farmer_id == linked.pk and booking.village_id == linked.village_id
        today = booking_today()
        assert (booking.preferred_from, booking.preferred_to) == (today + timedelta(days=1), today + timedelta(days=7))
        assert (await sync_to_async(lambda: booking.follow_up_of_id)()) == job.assignment.booking_id

        # A second tap, on the old button or the confirm button, books nothing more.
        await feed(updates.callback(111, f"job:follow_yes:{job.pk}"))
        assert "already been booked" in fake.screens(111)[-1]["text"]
        await feed(updates.callback(111, f"job:follow:{job.pk}"))
        assert "already been booked" in fake.screens(111)[-1]["text"]
        assert await sync_to_async(Booking.objects.filter(machine_type=reaper).count)() == 1

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_hindi_farmer_sees_hindi_screen(farmer, combine):
    farmer.telegram_chat_id = 111
    farmer.save()
    job = finished_job(farmer, combine)
    fake, updates = FakeTelegramRequest(), _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, f"job:follow:{job.pk}"))
        text = fake.screens(111)[-1]["text"]
        assert "पराली न जलाएं" in text and "4.5 एकड़" in text

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_another_farmer_cannot_take_the_offer(linked, combine, reaper, village):
    job = finished_job(linked, combine)
    stranger = Farmer.objects.create(
        name="Asha Singh", phone="9000000009", village=village, telegram_chat_id=222,
        preferred_language=Farmer.Language.ENGLISH,
    )
    fake, updates = FakeTelegramRequest(), _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(222, f"job:follow:{job.pk}"))
        assert "only book for your own job" in fake.screens(222)[-1]["text"]
        await feed(updates.callback(222, f"job:follow_yes:{job.pk}"))
        assert "only book for your own job" in fake.screens(222)[-1]["text"]
        assert await sync_to_async(Booking.objects.filter(machine_type=reaper).count)() == 0

    async_to_sync(_drive_app)(fake, scenario)
    assert stranger.pk


@pytest.mark.django_db(transaction=True)
def test_e2e_follow_up_button_does_not_hijack_the_confirm_buttons(linked, combine):
    job = finished_job(linked, combine)
    fake, updates = FakeTelegramRequest(), _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, f"job:follow:{job.pk}"))
        # The offer arrives as a new message, so the job message with Confirm and Dispute is never edited away.
        assert fake.edited_messages(111) == []
        await feed(updates.callback(111, f"job:ok:{job.pk}"))
        await sync_to_async(job.refresh_from_db)()
        assert job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_offer_for_a_type_without_follow_up_is_refused(linked, reaper):
    job = finished_job(linked, reaper)
    fake, updates = FakeTelegramRequest(), _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, f"job:follow_yes:{job.pk}"))
        assert "no longer available" in fake.screens(111)[-1]["text"]
        assert await sync_to_async(Booking.objects.filter(follow_up_of__isnull=False).count)() == 0

    async_to_sync(_drive_app)(fake, scenario)


# Data

def test_data_migration_links_a_combine_to_the_straw_reaper(db, reaper):
    combine = MachineType.objects.create(name="Combine Harvester", code="ch", billing_unit="ACRE", rate=Decimal("1"))
    migration = importlib.import_module("core.migrations.0007_link_combine_to_straw_reaper")
    migration.link(apps, None)
    combine.refresh_from_db()
    assert combine.follow_up_type == reaper


def test_data_migration_does_nothing_without_a_straw_reaper(db):
    combine = MachineType.objects.create(name="Combine", code="c", billing_unit="ACRE", rate=Decimal("1"))
    importlib.import_module("core.migrations.0007_link_combine_to_straw_reaper").link(apps, None)
    combine.refresh_from_db()
    assert combine.follow_up_type is None


def test_settings_form_offers_follow_up_but_not_itself(combine, reaper):
    form = MachineTypeForm(instance=combine)
    assert "follow_up_type" in form.fields
    assert combine not in form.fields["follow_up_type"].queryset and reaper in form.fields["follow_up_type"].queryset


def test_seed_demo_links_combine_to_straw_reaper(db, monkeypatch):
    from django.core.management import call_command
    monkeypatch.setenv("DEMO_PASSWORD", "test-demo-password")
    call_command("seed_demo")
    assert MachineType.objects.get(code="combine").follow_up_type.code == "straw-reaper"
