"""End-to-end routing tests through the real PTB Application with a fake Bot API."""

import json
from datetime import datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.utils import timezone
from telegram import Update
from telegram.request import BaseRequest, RequestData

from billing.models import Bill, BillLine
from bookings.models import Assignment, Booking
from bot.app import build_application
from bot.handlers import operator as operator_handlers
from bot.services import voice as voice_service
from core.models import Farmer, Machine, Operator
from operations.models import Breakdown, DieselFill, Job, Tool, ToolCheckout


class FakeTelegramRequest(BaseRequest):
    """In-memory Telegram Bot API transport that records every call and never touches the network."""

    def __init__(self, file_bytes: bytes = b"fake-telegram-file"):
        self.calls: list[tuple[str, dict]] = []
        self.file_bytes = file_bytes
        self._next_message_id = 1000

    @property
    def read_timeout(self) -> float:
        return 5.0

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_request(
        self,
        url: str,
        method: str,
        request_data: RequestData | None = None,
        read_timeout=BaseRequest.DEFAULT_NONE,
        write_timeout=BaseRequest.DEFAULT_NONE,
        connect_timeout=BaseRequest.DEFAULT_NONE,
        pool_timeout=BaseRequest.DEFAULT_NONE,
    ) -> tuple[int, bytes]:
        if method == "GET" and "/file/bot" in url:
            self.calls.append(("downloadFile", {"url": url}))
            return 200, self.file_bytes

        api_method = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((api_method, params))

        if api_method == "getMe":
            result: dict | bool = {
                "id": 999000,
                "is_bot": True,
                "first_name": "KhetSaathi",
                "username": "khetsaathi_test_bot",
            }
        elif api_method == "sendMessage":
            self._next_message_id += 1
            result = {
                "message_id": self._next_message_id,
                "date": int(datetime.now(dt_timezone.utc).timestamp()),
                "chat": {"id": params["chat_id"], "type": "private"},
                "text": params.get("text", ""),
            }
        elif api_method == "answerCallbackQuery":
            result = True
        elif api_method == "getFile":
            result = {
                "file_id": params.get("file_id", "file-1"),
                "file_unique_id": "unique-1",
                "file_size": len(self.file_bytes),
                "file_path": "voice/sample.ogg",
            }
        else:
            result = True

        return 200, json.dumps({"ok": True, "result": result}).encode("utf-8")

    def fake_notify_post(self, url: str, payload: dict, *, headers=None) -> dict:
        api_method = url.rsplit("/", 1)[-1]
        self.calls.append((api_method, dict(payload)))
        if api_method == "sendMessage":
            self._next_message_id += 1
            return {
                "ok": True,
                "result": {
                    "message_id": self._next_message_id,
                    "date": int(datetime.now(dt_timezone.utc).timestamp()),
                    "chat": {"id": payload["chat_id"], "type": "private"},
                    "text": payload.get("text", ""),
                },
            }
        return {"ok": True, "result": True}

    def sent_messages(self, chat_id: int | None = None) -> list[dict]:
        return [
            params
            for method, params in self.calls
            if method == "sendMessage" and (chat_id is None or params.get("chat_id") == chat_id)
        ]


def _inline_callbacks(message_params: dict) -> list[str]:
    markup = message_params.get("reply_markup") or {}
    return [
        btn["callback_data"]
        for row in markup.get("inline_keyboard", [])
        for btn in row
        if "callback_data" in btn
    ]


def _inline_labels(message_params: dict) -> list[str]:
    markup = message_params.get("reply_markup") or {}
    return [
        btn["text"]
        for row in markup.get("inline_keyboard", [])
        for btn in row
    ]


class _UpdateFactory:
    def __init__(self):
        self._seq = 0

    def _next_id(self) -> int:
        self._seq += 1
        return self._seq

    def text(self, chat_id: int, text: str, *, user_id: int | None = None, language_code: str = "hi") -> dict:
        uid = self._next_id()
        msg: dict = {
            "message_id": uid,
            "date": 1734600000 + uid,
            "chat": {"id": chat_id, "type": "private"},
            "from": {
                "id": user_id or chat_id,
                "is_bot": False,
                "first_name": "Test",
                "language_code": language_code,
            },
            "text": text,
        }
        if text.startswith("/"):
            cmd_len = len(text.split()[0])
            msg["entities"] = [{"type": "bot_command", "offset": 0, "length": cmd_len}]
        return {"update_id": uid, "message": msg}

    def contact(
        self, chat_id: int, phone_number: str, *, user_id: int | None = None, language_code: str = "hi"
    ) -> dict:
        uid = self._next_id()
        sender_id = user_id or chat_id
        return {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": 1734600000 + uid,
                "chat": {"id": chat_id, "type": "private"},
                "from": {
                    "id": sender_id,
                    "is_bot": False,
                    "first_name": "Test",
                    "language_code": language_code,
                },
                "contact": {
                    "phone_number": phone_number,
                    "first_name": "Test",
                    "user_id": sender_id,
                },
            },
        }

    def voice(self, chat_id: int, *, user_id: int | None = None, language_code: str = "hi") -> dict:
        uid = self._next_id()
        return {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": 1734600000 + uid,
                "chat": {"id": chat_id, "type": "private"},
                "from": {
                    "id": user_id or chat_id,
                    "is_bot": False,
                    "first_name": "Test",
                    "language_code": language_code,
                },
                "voice": {
                    "file_id": f"voice-{uid}",
                    "file_unique_id": f"vu-{uid}",
                    "duration": 3,
                },
            },
        }

    def photo(self, chat_id: int, *, user_id: int | None = None, language_code: str = "hi") -> dict:
        uid = self._next_id()
        return {
            "update_id": uid,
            "message": {
                "message_id": uid,
                "date": 1734600000 + uid,
                "chat": {"id": chat_id, "type": "private"},
                "from": {
                    "id": user_id or chat_id,
                    "is_bot": False,
                    "first_name": "Test",
                    "language_code": language_code,
                },
                "photo": [
                    {
                        "file_id": f"photo-{uid}",
                        "file_unique_id": f"pu-{uid}",
                        "width": 64,
                        "height": 64,
                    }
                ],
            },
        }

    def callback(self, chat_id: int, data: str, *, user_id: int | None = None, language_code: str = "hi") -> dict:
        uid = self._next_id()
        return {
            "update_id": uid,
            "callback_query": {
                "id": f"cb-{uid}",
                "from": {
                    "id": user_id or chat_id,
                    "is_bot": False,
                    "first_name": "Test",
                    "language_code": language_code,
                },
                "chat_instance": f"ci-{chat_id}",
                "message": {
                    "message_id": 500 + uid,
                    "date": 1734600000 + uid,
                    "chat": {"id": chat_id, "type": "private"},
                    "from": {"id": 999000, "is_bot": True, "first_name": "KhetSaathi"},
                    "text": "prompt",
                },
                "data": data,
            },
        }


async def _run_with_app(fake_request: FakeTelegramRequest, payloads: list[dict]):
    app = build_application("123456:TEST", request=fake_request)
    await app.initialize()
    try:
        for payload in payloads:
            await app.process_update(Update.de_json(payload, app.bot))
    finally:
        await app.shutdown()


async def _drive_app(fake_request: FakeTelegramRequest, coro):
    app = build_application("123456:TEST", request=fake_request)
    await app.initialize()
    try:
        async def feed(payload: dict):
            await app.process_update(Update.de_json(payload, app.bot))

        await coro(feed)
    finally:
        await app.shutdown()


@pytest.mark.django_db(transaction=True)
def test_e2e_unlinked_chat_links_farmer_and_shows_menu(farmer):
    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.text(111, "/start"))
        first_msg = fake.sent_messages(111)[-1]
        assert first_msg["reply_markup"]["keyboard"][0][0]["request_contact"] is True

        await feed(updates.contact(111, farmer.phone))

    async_to_sync(_drive_app)(fake, scenario)

    farmer.refresh_from_db()
    assert farmer.telegram_chat_id == 111
    menu_msg = fake.sent_messages(111)[-1]
    assert set(_inline_callbacks(menu_msg)) >= {
        "menu:book",
        "menu:bookings",
        "menu:bills",
        "menu:language",
        "menu:help",
    }


@pytest.mark.django_db(transaction=True)
def test_e2e_farmer_books_by_buttons(farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async_to_sync(_run_with_app)(
        fake,
        [
            updates.callback(111, "menu:book"),
            updates.callback(111, f"book:mt:{machine_type.pk}"),
            updates.callback(111, f"book:vil:{farmer.village_id}"),
            updates.callback(111, "book:unit:BIGHA"),
            updates.text(111, "२.५"),
            updates.callback(111, "book:crop:skip"),
            updates.callback(111, "book:when:tomorrow"),
            updates.callback(111, "book:confirm"),
        ],
    )

    booking = Booking.objects.get()
    assert booking.source == Booking.Source.TELEGRAM_BUTTONS
    assert booking.status == Booking.Status.REQUESTED
    assert booking.area_unit == Booking.AreaUnit.BIGHA
    assert booking.area_value == Decimal("2.50")
    assert booking.area_acres == Decimal("1.55")
    assert any(f"#{booking.pk}" in m["text"] for m in fake.sent_messages(111))


@pytest.mark.django_db(transaction=True)
def test_e2e_text_mid_flow_then_my_bookings_and_repeated_cancel(farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    today = timezone.localdate(timezone.now(), timezone.get_default_timezone())
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("2.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today,
        preferred_to=today,
        status=Booking.Status.REQUESTED,
    )

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(111, "menu:book", language_code="en"))
        # Type free text while MACHINE_TYPE is expecting a callback
        await feed(updates.text(111, "hello before picking machine", language_code="en"))
        await feed(updates.callback(111, f"book:mt:{machine_type.pk}", language_code="en"))
        await feed(updates.callback(111, f"book:vil:{farmer.village_id}", language_code="en"))
        assert set(_inline_labels(fake.sent_messages(111)[-1])) == {"Bigha", "Acre", "Cancel"}
        await feed(updates.callback(111, "book:unit:ACRE", language_code="en"))
        # Type invalid text mid-flow while AREA_VALUE is waiting
        await feed(updates.text(111, "random text mid flow", language_code="en"))

        # Press My Bookings while still in booking flow
        await feed(updates.callback(111, "menu:bookings", language_code="en"))
        list_msg = fake.sent_messages(111)[-1]
        assert f"#{booking.pk}" in list_msg["text"]
        assert f"bk:cancel:{booking.pk}" in _inline_callbacks(list_msg)

        await feed(updates.callback(111, f"bk:cancel:{booking.pk}", language_code="en"))
        assert set(_inline_labels(fake.sent_messages(111)[-1])) == {"Yes", "No"}
        await feed(updates.callback(111, f"bk:cancel_yes:{booking.pk}", language_code="en"))

        await sync_to_async(booking.refresh_from_db)()
        assert booking.status == Booking.Status.CANCELLED

        # Pressing the old Yes button again does not crash and replies "cannot be cancelled"
        await feed(updates.callback(111, f"bk:cancel_yes:{booking.pk}", language_code="en"))
        repeat_msg = fake.sent_messages(111)[-1]
        assert "cannot be cancelled" in repeat_msg["text"].lower()

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_language_command_persists_english_and_updates_menu(farmer):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.HINDI
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async_to_sync(_run_with_app)(
        fake,
        [
            updates.text(111, "/language"),
            updates.callback(111, "lang:en"),
        ],
    )

    farmer.refresh_from_db()
    assert farmer.preferred_language == Farmer.Language.ENGLISH
    menu_msg = fake.sent_messages(111)[-1]
    assert "What would you like to do?" in menu_msg["text"]
    assert "Book Equipment" in _inline_labels(menu_msg)


@pytest.mark.django_db(transaction=True)
def test_e2e_voice_booking_partial_lands_on_area_unit(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    def fake_voice_to_booking(audio_bytes):
        assert audio_bytes == b"fake-ogg-audio"
        return {
            "machine_type_code": "seed-drill",
            "village_name": "Simrol",
            "area_value": None,
            "area_unit": None,
            "preferred_from": None,
            "preferred_to": None,
            "raw_message": "सिमरोल के लिए सीड ड्रिल",
        }

    monkeypatch.setattr("ai.ai.voice_to_booking", fake_voice_to_booking)
    monkeypatch.setattr(voice_service, "voice_to_booking", fake_voice_to_booking)

    fake = FakeTelegramRequest(file_bytes=b"fake-ogg-audio")
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.text(111, "/start"))
        menu_msg = fake.sent_messages(111)[-1]
        assert "Voice Booking" in _inline_labels(menu_msg) or "आवाज़ से बुकिंग" in _inline_labels(
            menu_msg
        )
        await feed(updates.callback(111, "book:voice"))
        prompt = fake.sent_messages(111)[-1]["text"]
        assert "voice note" in prompt.lower() or "वॉइस नोट" in prompt
        await feed(updates.voice(111))
        unit_msg = fake.sent_messages(111)[-1]
        assert set(_inline_callbacks(unit_msg)) >= {"book:unit:BIGHA", "book:unit:ACRE"}

        await feed(updates.callback(111, "book:unit:ACRE"))
        await feed(updates.text(111, "3"))
        await feed(updates.callback(111, "book:when:tomorrow"))
        await feed(updates.callback(111, "book:confirm"))

    async_to_sync(_drive_app)(fake, scenario)

    booking = Booking.objects.get()
    assert booking.source == Booking.Source.TELEGRAM_VOICE
    assert booking.status == Booking.Status.REQUESTED
    assert booking.area_acres == Decimal("3.00")


@pytest.mark.django_db(transaction=True)
def test_e2e_operator_jobs_start_complete_and_single_farmer_notification(
    monkeypatch, settings, farmer, machine_type
):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])

    operator = Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222
    )
    machine = Machine.objects.create(
        name="Seed drill 1", machine_type=machine_type, engine_hours=Decimal("50.00")
    )

    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start_dt = datetime.combine(today, time(9, 0), tzinfo=tz)
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("4.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today,
        preferred_to=today,
        status=Booking.Status.SCHEDULED,
    )
    assignment = Assignment.objects.create(
        booking=booking,
        machine=machine,
        operator=operator,
        slot=DateTimeTZRange(start_dt, start_dt + timedelta(hours=2)),
    )

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()
    settings.NOTIFY_CHANNEL = "telegram"
    settings.TELEGRAM_BOT_TOKEN = "123456:TEST"
    settings.UPI_VPA = "dharti@upi"
    monkeypatch.setattr("notifications.channels._post", fake.fake_notify_post)
    monkeypatch.setattr("ai.ai.read_hour_meter", lambda _photo: Decimal("100.0"))
    monkeypatch.setattr(operator_handlers, "read_hour_meter", lambda _photo: Decimal("100.0"))

    async def scenario(feed):
        await feed(updates.callback(222, "lang:en"))
        await feed(updates.callback(222, "menu:jobs"))
        jobs_msg = fake.sent_messages(222)[-1]
        assert machine.name in jobs_msg["text"]
        assert farmer.phone in jobs_msg["text"]

        await feed(updates.callback(222, "menu:start_job"))
        await feed(updates.callback(222, f"op:start:{assignment.pk}"))
        await feed(updates.text(222, "100"))

        await sync_to_async(booking.refresh_from_db)()
        job = await sync_to_async(Job.objects.get)(assignment=assignment)
        assert booking.status == Booking.Status.IN_PROGRESS
        assert job.start_hour_meter == Decimal("100.00")

        await feed(updates.callback(222, "menu:location"))
        await feed(updates.callback(222, f"loc:pick:{job.pk}"))
        location = updates.text(222, "")
        location["message"].pop("text")
        location["message"]["location"] = {"latitude": 22.1234567, "longitude": 75.1234567}
        await feed(location)
        await sync_to_async(job.refresh_from_db)()
        assert job.lat == Decimal("22.123457")
        await feed(updates.callback(222, "menu:job_details"))
        assert "Location:" in fake.sent_messages(222)[-1]["text"]

        await feed(updates.callback(222, "menu:diesel"))
        await feed(updates.callback(222, f"dsl:m:{machine.pk}"))
        await feed(updates.callback(222, f"dsl:j:{job.pk}"))
        await feed(updates.text(222, "5"))
        await feed(updates.text(222, "100"))
        await feed(updates.callback(222, "dsl:when:now"))
        await feed(updates.callback(222, "dsl:confirm:yes"))
        fill = await sync_to_async(DieselFill.objects.get)()
        assert fill.job_id == job.pk and fill.litres == Decimal("5")

        farmer_msgs_before = len(fake.sent_messages(111))

        await feed(updates.callback(222, "menu:complete_job"))
        await feed(updates.callback(222, f"op:comp:{job.pk}"))
        assert _inline_labels(fake.sent_messages(222)[-1]) == ["Cancel"]
        await feed(updates.text(222, "103.5"))
        assert _inline_labels(fake.sent_messages(222)[-1]) == ["Same as booked (4 acres)", "Cancel"]
        await feed(updates.callback(222, "op:comp_acres:booked"))
        assert _inline_labels(fake.sent_messages(222)[-1]) == ["Add details", "Yes, complete", "Cancel"]
        await feed(updates.callback(222, "ev:add"))
        await feed(updates.text(222, "30"))
        await feed(updates.callback(222, "ev:done"))

        await sync_to_async(booking.refresh_from_db)()
        await sync_to_async(machine.refresh_from_db)()
        assert booking.status == Booking.Status.COMPLETED
        assert machine.engine_hours == Decimal("103.50")

        bill = await sync_to_async(Bill.objects.get)()
        assert bill.status == Bill.Status.ISSUED

        farmer_msgs_after = fake.sent_messages(111)[farmer_msgs_before:]
        assert len(farmer_msgs_after) == 1
        assert _inline_callbacks(farmer_msgs_after[0]) == [f"job:ok:{job.pk}", f"job:bad:{job.pk}"]
        assert _inline_labels(farmer_msgs_after[0]) == ["Confirm", "Dispute"]
        assert "Please confirm." in farmer_msgs_after[0]["text"]

        tool = await sync_to_async(Tool.objects.create)(name="Pump", kind=Tool.Kind.PUMP)
        await feed(updates.callback(222, "menu:tool_out"))
        await feed(updates.callback(222, f"tool:out:t:{tool.pk}"))
        await feed(updates.text(222, farmer.phone))
        await feed(updates.callback(222, f"tool:out:f:{farmer.pk}"))
        await feed(updates.callback(222, "tool:out:due:1"))
        await feed(updates.callback(222, "tool:out:cond:skip"))
        await feed(updates.callback(222, "tool:out:confirm"))
        checkout = await sync_to_async(ToolCheckout.objects.get)()
        assert checkout.tool_id == tool.pk
        await feed(updates.callback(222, "menu:tool_in"))
        await feed(updates.callback(222, f"tool:in:pick:{checkout.pk}"))
        await feed(updates.callback(222, "tool:in:cond:skip"))
        await feed(updates.callback(222, "tool:in:dam:none"))
        await feed(updates.callback(222, "tool:in:confirm"))
        await sync_to_async(checkout.refresh_from_db)()
        assert checkout.returned_at is not None and checkout.deposit_refunded == tool.deposit

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_farmer_confirms_job_and_operator_cannot(farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    operator = Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222
    )
    machine = Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start_dt = datetime.combine(today, time(9, 0), tzinfo=tz)
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("4.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today,
        preferred_to=today,
        status=Booking.Status.COMPLETED,
    )
    assignment = Assignment.objects.create(
        booking=booking,
        machine=machine,
        operator=operator,
        slot=DateTimeTZRange(start_dt, start_dt + timedelta(hours=2)),
    )
    job = Job.objects.create(
        assignment=assignment,
        started_at=start_dt,
        ended_at=start_dt + timedelta(hours=2),
        start_hour_meter=Decimal("100.00"),
        end_hour_meter=Decimal("102.00"),
        acres_covered=Decimal("4.00"),
    )

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        # Operator chat is refused
        await feed(updates.callback(222, f"job:ok:{job.pk}"))
        await sync_to_async(job.refresh_from_db)()
        assert job.farmer_confirmation == Job.FarmerConfirmation.PENDING
        assert fake.sent_messages(222)[-1]["reply_markup"]["keyboard"][0][0]["request_contact"] is True

        # Farmer chat confirms
        await feed(updates.callback(111, f"job:ok:{job.pk}"))
        await sync_to_async(job.refresh_from_db)()
        assert job.farmer_confirmation == Job.FarmerConfirmation.CONFIRMED
        assert job.confirmed_at is not None

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_operator_reports_breakdown(machine_type):
    operator = Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222
    )
    machine = Machine.objects.create(name="Tractor 1", machine_type=machine_type)

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async_to_sync(_run_with_app)(
        fake,
        [
            updates.callback(222, "menu:breakdown"),
            updates.callback(222, f"op:bd_m:{machine.pk}"),
            updates.text(222, "Hydraulic leak near rear hitch"),
            updates.callback(222, "op:bd_confirm"),
        ],
    )

    machine.refresh_from_db()
    assert machine.status == Machine.Status.BROKEN
    breakdown = Breakdown.objects.get()
    assert breakdown.machine == machine
    assert breakdown.reported_by == operator
    assert breakdown.description == "Hydraulic leak near rear hitch"


@pytest.mark.django_db(transaction=True)
def test_e2e_isolation_bills_and_operator_guard_during_booking_and_operator_free_text(
    farmer, machine_type
):
    farmer.telegram_chat_id = 111
    farmer.preferred_language = Farmer.Language.ENGLISH
    farmer.save(update_fields=["telegram_chat_id", "preferred_language"])
    Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222
    )
    Machine.objects.create(name="Seed drill 1", machine_type=machine_type)

    today = timezone.localdate(timezone.now(), timezone.get_default_timezone())
    bill = Bill.objects.create(
        farmer=farmer,
        issued_on=today,
        due_date=today + timedelta(days=7),
        status=Bill.Status.ISSUED,
    )
    BillLine.objects.create(
        bill=bill,
        description="Seed drill hire",
        quantity=Decimal("2.00"),
        unit=BillLine.Unit.ACRE,
        rate=Decimal("500.00"),
    )

    fake = FakeTelegramRequest()
    updates = _UpdateFactory()

    async def scenario(feed):
        # Enter farmer booking flow and stop at AREA_VALUE
        await feed(updates.callback(111, "menu:book", language_code="en"))
        await feed(updates.callback(111, f"book:mt:{machine_type.pk}", language_code="en"))
        await feed(updates.callback(111, f"book:vil:{farmer.village_id}", language_code="en"))
        await feed(updates.callback(111, "book:unit:ACRE", language_code="en"))

        # Bills button still answers while booking waits for area
        await feed(updates.callback(111, "menu:bills", language_code="en"))
        bills_msg = fake.sent_messages(111)[-1]
        assert bill.number in bills_msg["text"]

        # Farmer pressing menu:start_job gets "only for operators"
        await feed(updates.callback(111, "menu:start_job", language_code="en"))
        guard_msg = fake.sent_messages(111)[-1]
        assert "only for operators" in guard_msg["text"].lower()

        # Booking conversation is still at AREA_VALUE and accepts the area now
        await feed(updates.text(111, "2.5", language_code="en"))
        crop_msg = fake.sent_messages(111)[-1]
        assert "book:crop:skip" in _inline_callbacks(crop_msg)

        # Operator's free text outside any conversation produces no crash
        op_count_before = len(fake.sent_messages(222))
        await feed(updates.text(222, "hello from field"))
        assert len(fake.sent_messages(222)) == op_count_before

    async_to_sync(_drive_app)(fake, scenario)


@pytest.mark.django_db(transaction=True)
def test_e2e_operator_photo_hour_meter_flow(monkeypatch, farmer, machine_type):
    farmer.telegram_chat_id = 111
    farmer.save(update_fields=["telegram_chat_id"])
    operator = Operator.objects.create(
        name="Ravi", phone="9111111111", hourly_pay=Decimal("250"), telegram_chat_id=222
    )
    machine = Machine.objects.create(name="Seed drill 1", machine_type=machine_type)
    tz = timezone.get_default_timezone()
    today = timezone.localdate(timezone.now(), tz)
    start_dt = datetime.combine(today, time(9, 0), tzinfo=tz)
    booking = Booking.objects.create(
        farmer=farmer,
        machine_type=machine_type,
        village=farmer.village,
        area_value=Decimal("4.00"),
        area_unit=Booking.AreaUnit.ACRE,
        preferred_from=today,
        preferred_to=today,
        status=Booking.Status.SCHEDULED,
    )
    assignment = Assignment.objects.create(
        booking=booking,
        machine=machine,
        operator=operator,
        slot=DateTimeTZRange(start_dt, start_dt + timedelta(hours=2)),
    )

    def fake_read_hour_meter(photo_bytes):
        assert photo_bytes == b"fake-meter-jpg"
        return Decimal("210.5")

    monkeypatch.setattr("ai.ai.read_hour_meter", fake_read_hour_meter)
    monkeypatch.setattr(operator_handlers, "read_hour_meter", fake_read_hour_meter)

    fake = FakeTelegramRequest(file_bytes=b"fake-meter-jpg")
    updates = _UpdateFactory()

    async def scenario(feed):
        await feed(updates.callback(222, "menu:start_job"))
        await feed(updates.callback(222, f"op:start:{assignment.pk}"))
        await feed(updates.photo(222))
        prompt = fake.sent_messages(222)[-1]
        assert "210.5" in prompt["text"]
        assert "op:start_ok:yes" in _inline_callbacks(prompt)

        await feed(updates.callback(222, "op:start_ok:yes"))
        await sync_to_async(booking.refresh_from_db)()
        job = await sync_to_async(Job.objects.get)(assignment=assignment)
        assert booking.status == Booking.Status.IN_PROGRESS
        assert job.start_hour_meter == Decimal("210.50")

    async_to_sync(_drive_app)(fake, scenario)
