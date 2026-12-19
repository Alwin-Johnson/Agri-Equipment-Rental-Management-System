from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from asgiref.sync import async_to_sync
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone
from PIL import Image
from telegram import CallbackQuery, Chat, Message, PhotoSize, Update, User

from ai import ai
from billing.models import Bill, BillLine
from bookings.models import Assignment, Booking
from bot.app import build_application
from bot.handlers import operator as operator_handlers
from core.models import Farmer, Machine, MachineType, Operator
from notifications.models import NotificationLog
from operations.models import Breakdown, Job
from test_bot import dispatch_update, make_callback_update, make_context, make_update


def _tiny_jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (2, 2), color="blue").save(buf, format="JPEG")
    return buf.getvalue()


def make_photo_update(chat_id: int = 222, language_code: str = "hi") -> Update:
    chat = Chat(id=chat_id, type="private")
    user = User(id=555, is_bot=False, first_name="Op", language_code=language_code)
    photo = PhotoSize(file_id="ph-1", file_unique_id="phu-1", width=10, height=10)
    msg = Message(
        message_id=30, date=timezone.now(), chat=chat, from_user=user, photo=[photo],
    )
    return Update(update_id=30, message=msg)


def make_text_update(text: str, chat_id: int = 222, update_id: int = 50) -> Update:
    chat = Chat(id=chat_id, type="private")
    user = User(id=555, is_bot=False, first_name="Op", language_code="hi")
    msg = Message(
        message_id=update_id, date=timezone.now(), chat=chat, from_user=user, text=text,
    )
    return Update(update_id=update_id, message=msg)


@pytest.fixture
def operator_setup(farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])

    op1 = Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222,
    )
    op2 = Operator.objects.create(
        name="Mohan", phone="9222222222", hourly_pay=Decimal("260"), telegram_chat_id=333,
    )
    m1 = Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    m2 = Machine.objects.create(name="Seed drill 2", machine_type=machine_type)

    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start1 = datetime.combine(today, time(9, 0), tzinfo=tz)
    start2 = datetime.combine(today, time(14, 0), tzinfo=tz)

    b1 = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("4"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today, status=Booking.Status.SCHEDULED,
    )
    b2 = Booking.objects.create(
        farmer=farmer, machine_type=machine_type, village=farmer.village,
        area_value=Decimal("3"), area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today, preferred_to=today, status=Booking.Status.SCHEDULED,
    )
    a1 = Assignment.objects.create(
        booking=b1, machine=m1, operator=op1, slot=DateTimeTZRange(start1, start1 + timedelta(hours=2)),
    )
    a2 = Assignment.objects.create(
        booking=b2, machine=m2, operator=op2, slot=DateTimeTZRange(start2, start2 + timedelta(hours=2)),
    )
    return farmer, op1, op2, m1, m2, a1, a2


@pytest.mark.django_db(transaction=True)
def test_todays_jobs_lists_only_own_active_assignments_and_handles_empty(monkeypatch, operator_setup):
    farmer, op1, op2, m1, m2, a1, a2 = operator_setup
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")

    ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:jobs", 1, chat_id=222), ctx)
    text = ctx.bot.send_message.call_args.kwargs["text"]
    assert m1.name in text
    assert farmer.phone in text
    assert m2.name not in text

    # Deactivate a1 -> shows empty state message
    a1.is_active = False
    a1.save(update_fields=["is_active"])
    async_to_sync(dispatch_update)(application, make_callback_update("menu:jobs", 2, chat_id=222), ctx)
    assert "आज कोई काम नहीं" == ctx.bot.send_message.call_args.kwargs["text"]

    # Farmer cannot access operator jobs
    farmer_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update("menu:jobs", 3, chat_id=111), farmer_ctx)
    assert "ऑपरेटर" in farmer_ctx.bot.send_message.call_args.kwargs["text"]


@pytest.mark.django_db(transaction=True)
def test_start_job_typed_and_forged_other_operator_assignment(monkeypatch, operator_setup):
    _, op1, op2, m1, _, a1, a2 = operator_setup
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    # Start job flow
    async_to_sync(dispatch_update)(application, make_callback_update("menu:start_job", 1, chat_id=222), ctx)
    callbacks = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert f"op:start:{a1.pk}" in callbacks
    assert f"op:start:{a2.pk}" not in callbacks

    # Forged callback with another operator's assignment is refused
    async_to_sync(dispatch_update)(application, make_callback_update(f"op:start:{a2.pk}", 2, chat_id=222), ctx)
    a2.booking.refresh_from_db()
    assert a2.booking.status == Booking.Status.SCHEDULED
    assert not Job.objects.filter(assignment=a2).exists()

    # Restart flow and pick own assignment with Devanagari reading
    async_to_sync(dispatch_update)(application, make_callback_update("menu:start_job", 3, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"op:start:{a1.pk}", 4, chat_id=222), ctx)
    msg = make_update(text="४५७.३").message
    msg = Message(message_id=5, date=timezone.now(), chat=Chat(id=222, type="private"), from_user=msg.from_user, text="४५७.३")
    async_to_sync(dispatch_update)(application, Update(update_id=5, message=msg), ctx)

    a1.booking.refresh_from_db()
    job = Job.objects.get(assignment=a1)
    assert a1.booking.status == Booking.Status.IN_PROGRESS
    assert job.start_hour_meter == Decimal("457.30")

    # "Job started!" carries a Complete Job button that enters the complete flow directly.
    started_buttons = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert started_buttons == ["menu:complete_job"]
    async_to_sync(dispatch_update)(application, make_callback_update("menu:complete_job", 6, chat_id=222), ctx)
    complete_buttons = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert f"op:comp:{job.pk}" in complete_buttons


@pytest.mark.django_db(transaction=True)
def test_start_job_photo_ocr_yes_and_ai_fallback_to_typing(monkeypatch, operator_setup):
    _, op1, _, _, _, a1, a2 = operator_setup
    a2.operator = op1
    a2.save(update_fields=["operator"])

    fake_file = MagicMock()
    fake_file.download_as_bytearray = AsyncMock(return_value=bytearray(_tiny_jpeg()))
    monkeypatch.setattr(PhotoSize, "get_file", AsyncMock(return_value=fake_file))
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())

    application = build_application("123:dummy")
    ctx = make_context()

    # 1) Photo with mocked OCR + Yes
    monkeypatch.setattr(operator_handlers, "read_hour_meter", lambda _photo: Decimal("123.4"))
    async_to_sync(dispatch_update)(application, make_callback_update("menu:start_job", 1, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"op:start:{a1.pk}", 2, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_photo_update(chat_id=222), ctx)
    assert ctx.bot.send_message.call_args.kwargs["text"] == "123.4 सही है?"
    async_to_sync(dispatch_update)(application, make_callback_update("op:start_ok:yes", 3, chat_id=222), ctx)
    job1 = Job.objects.get(assignment=a1)
    assert job1.start_hour_meter == Decimal("123.40")
    assert job1.start_photo.name

    # 2) AIUnavailable falls back to typing
    def fail_ocr(_photo):
        raise ai.AIUnavailable("down")

    monkeypatch.setattr(operator_handlers, "read_hour_meter", fail_ocr)
    async_to_sync(dispatch_update)(application, make_callback_update("menu:start_job", 4, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"op:start:{a2.pk}", 5, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_photo_update(chat_id=222), ctx)
    assert "पढ़ा जा सका" in ctx.bot.send_message.call_args.kwargs["text"]

    msg = make_text_update("200", chat_id=222, update_id=6)
    async_to_sync(dispatch_update)(application, msg, ctx)
    job2 = Job.objects.get(assignment=a2)
    assert job2.start_hour_meter == Decimal("200.00")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("billing_unit", "expected_qty", "expected_unit"),
    [
        (MachineType.BillingUnit.HOUR, Decimal("3.00"), BillLine.Unit.HOUR),
        (MachineType.BillingUnit.ACRE, Decimal("4.00"), BillLine.Unit.ACRE),
        (MachineType.BillingUnit.DAY, Decimal("1.00"), BillLine.Unit.DAY),
    ],
)
def test_complete_job_validates_end_reading_creates_bill_and_notifies_farmer(
    monkeypatch, operator_setup, settings, billing_unit, expected_qty, expected_unit
):
    farmer, op1, _, m1, _, a1, _ = operator_setup
    settings.UPI_VPA = "dharti@upi"
    MachineType.objects.filter(pk=m1.machine_type_id).update(billing_unit=billing_unit)
    a1.booking.status = Booking.Status.IN_PROGRESS
    a1.booking.save(update_fields=["status"])
    job = Job.objects.create(
        assignment=a1,
        # Started just now, so a run between 00:00 and 02:00 IST is not billed as two days.
        started_at=timezone.now(),
        start_hour_meter=Decimal("500.00"),
    )

    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "test:telegram-token"
    sent_payloads = []

    def fake_post(url, payload, *, headers=None):
        sent_payloads.append((url, payload))
        return {"ok": True, "result": {"message_id": 99}}

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    monkeypatch.setattr("notifications.channels._post", fake_post)

    application = build_application("123:dummy")
    ctx = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("menu:complete_job", 1, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update(f"op:comp:{job.pk}", 2, chat_id=222), ctx)

    # End < start re-asks
    async_to_sync(dispatch_update)(application, make_text_update("499", chat_id=222, update_id=3), ctx)
    assert "कम नहीं हो सकती" in ctx.bot.send_message.call_args.kwargs["text"]

    # Valid end reading -> acres prompt with booked button
    async_to_sync(dispatch_update)(application, make_text_update("503", chat_id=222, update_id=4), ctx)
    acres_btns = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    assert "op:comp_acres:booked" in acres_btns

    async_to_sync(dispatch_update)(application, make_callback_update("op:comp_acres:booked", 5, chat_id=222), ctx)
    ctx.bot.send_message.reset_mock()
    async_to_sync(dispatch_update)(application, make_callback_update("op:comp_confirm", 6, chat_id=222), ctx)

    a1.booking.refresh_from_db()
    assert a1.booking.status == Booking.Status.COMPLETED
    bill = Bill.objects.get()
    assert bill.status == Bill.Status.ISSUED
    line = bill.lines.get()
    assert line.quantity == expected_qty
    assert line.unit == expected_unit

    log = NotificationLog.objects.get(template_key=f"job_completed:{job.pk}")
    assert bill.number in log.text
    assert "dharti@upi" in log.text

    # Farmer got exactly one message (via notify) with inline buttons, not a second bot.send_message
    farmer_bot_calls = [c.kwargs for c in ctx.bot.send_message.call_args_list if c.kwargs["chat_id"] == 111]
    assert farmer_bot_calls == []
    assert len(sent_payloads) == 1
    _, farmer_payload = sent_payloads[0]
    assert farmer_payload["chat_id"] == 111
    assert bill.number in farmer_payload["text"]
    farmer_btns = [
        btn["callback_data"]
        for row in farmer_payload["reply_markup"]["inline_keyboard"]
        for btn in row
    ]
    assert farmer_btns == [f"job:ok:{job.pk}", f"job:bad:{job.pk}"]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("action", ["ok", "bad"])
def test_farmer_job_confirm_dispute_ownership_and_single_use(monkeypatch, operator_setup, action):
    farmer, _, _, _, _, a1, _ = operator_setup
    other = Farmer.objects.create(name="Other", phone="9333333333", village=farmer.village, telegram_chat_id=444)
    job = Job.objects.create(
        assignment=a1,
        started_at=timezone.now() - timedelta(hours=2),
        ended_at=timezone.now(),
        start_hour_meter=Decimal("10"),
        end_hour_meter=Decimal("12"),
        acres_covered=Decimal("4"),
    )

    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")

    # Another farmer cannot confirm/dispute
    other_ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update(f"job:{action}:{job.pk}", 1, chat_id=444), other_ctx)
    job.refresh_from_db()
    assert job.farmer_confirmation == Job.FarmerConfirmation.PENDING

    # Owner farmer confirms/disputes
    ctx = make_context()
    async_to_sync(dispatch_update)(application, make_callback_update(f"job:{action}:{job.pk}", 2, chat_id=111), ctx)
    job.refresh_from_db()
    expected = Job.FarmerConfirmation.CONFIRMED if action == "ok" else Job.FarmerConfirmation.DISPUTED
    assert job.farmer_confirmation == expected
    assert job.confirmed_at is not None
    if action == "bad":
        assert "ऑफिस आपसे संपर्क करेगा" == ctx.bot.send_message.call_args.kwargs["text"]

    # Second press is refused
    async_to_sync(dispatch_update)(application, make_callback_update(f"job:ok:{job.pk}", 3, chat_id=111), ctx)
    job.refresh_from_db()
    assert job.farmer_confirmation == expected
    assert "पहले ही" in ctx.bot.send_message.call_args.kwargs["text"]


@pytest.mark.django_db(transaction=True)
def test_operator_report_breakdown_orders_today_machines_first_and_marks_broken(monkeypatch, operator_setup):
    _, op1, _, m1, m2, _, _ = operator_setup
    extra_machines = Machine.objects.bulk_create([
        Machine(name=f"Extra machine {i}", machine_type=m1.machine_type) for i in range(16)
    ])
    monkeypatch.setattr(CallbackQuery, "answer", AsyncMock())
    application = build_application("123:dummy")
    ctx = make_context()

    async_to_sync(dispatch_update)(application, make_callback_update("menu:breakdown", 1, chat_id=222), ctx)
    machine_callbacks = [
        btn.callback_data
        for row in ctx.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        for btn in row
    ]
    # Operator 1's assigned machine today (m1) appears first
    assert machine_callbacks[0] == f"op:bd_m:{m1.pk}"
    assert all(f"op:bd_m:{machine.pk}" in machine_callbacks for machine in extra_machines)

    async_to_sync(dispatch_update)(application, make_callback_update(f"op:bd_m:{m1.pk}", 2, chat_id=222), ctx)
    async_to_sync(dispatch_update)(application, make_text_update("Hydraulic pipe burst", chat_id=222, update_id=3), ctx)
    async_to_sync(dispatch_update)(application, make_callback_update("op:bd_confirm", 4, chat_id=222), ctx)

    m1.refresh_from_db()
    assert m1.status == Machine.Status.BROKEN
    bd = Breakdown.objects.get()
    assert bd.machine == m1
    assert bd.reported_by == op1
    assert bd.description == "Hydraulic pipe burst"
