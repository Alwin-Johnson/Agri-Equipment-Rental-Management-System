import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from bookings.missed_calls import record_missed_call
from bookings.models import Booking, MissedCall
from core.models import Farmer


pytestmark = pytest.mark.django_db

WEBHOOK = "/calls/missed/"
TOKEN = "test-missed-call-token"


@pytest.fixture
def token(settings):
    settings.MISSED_CALL_TOKEN = TOKEN
    return TOKEN


@pytest.fixture
def with_telegram(farmer):
    farmer.telegram_chat_id = 4242
    farmer.save(update_fields=["telegram_chat_id"])
    return farmer


@pytest.fixture
def staff_client(client, django_user_model, db):
    user = django_user_model.objects.create_user(username="office", password="test-password")
    user.groups.add(Group.objects.get(name="Admin"))
    client.force_login(user)
    return client


@pytest.fixture
def operator_client(client, django_user_model, db):
    user = django_user_model.objects.create_user(username="operator-login", password="test-password")
    user.groups.add(Group.objects.get(name="Operator"))
    client.force_login(user)
    return client


def webhook(client, **params):
    return client.post(WEBHOOK, params, HTTP_X_KHETSAATHI_TOKEN=TOKEN)


def test_webhook_is_503_until_a_token_is_configured(client, settings):
    settings.MISSED_CALL_TOKEN = ""
    response = client.get(WEBHOOK, {"From": "9000000002"})
    assert response.status_code == 503
    assert not MissedCall.objects.exists()


@pytest.mark.parametrize("headers, query", [
    ({}, {"From": "9000000002"}),
    ({"HTTP_X_KHETSAATHI_TOKEN": "wrong"}, {"From": "9000000002"}),
    ({"HTTP_X_KHETSAATHI_TOKEN": ""}, {"From": "9000000002"}),
    ({}, {"From": "9000000002", "token": "wrong"}),
])
def test_webhook_rejects_missing_or_wrong_token(client, token, headers, query):
    response = client.get(WEBHOOK, query, **headers)
    assert response.status_code == 403
    assert not MissedCall.objects.exists()


def test_webhook_accepts_header_or_query_token(client, token):
    assert client.get(WEBHOOK, {"From": "9000000002"}, HTTP_X_KHETSAATHI_TOKEN=TOKEN).status_code == 200
    assert client.get(WEBHOOK, {"From": "9000000003", "token": TOKEN}).status_code == 200
    assert MissedCall.objects.count() == 2


@pytest.mark.parametrize("name", ["From", "CallFrom", "caller", "phone"])
def test_webhook_reads_the_caller_from_any_parameter_name(client, token, name):
    response = webhook(client, **{name: "+91 90000 00002"})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert MissedCall.objects.get().phone == "9000000002"


def test_webhook_reads_the_caller_from_a_json_body(client, token):
    response = client.post(
        WEBHOOK, json.dumps({"CallFrom": "09000000002"}), content_type="application/json",
        HTTP_X_KHETSAATHI_TOKEN=TOKEN,
    )
    assert response.status_code == 200
    assert MissedCall.objects.get().phone == "9000000002"


def test_webhook_json_response_has_id_and_count(client, token):
    first = webhook(client, From="9000000002").json()
    second = webhook(client, From="9000000002").json()
    assert first == {"ok": True, "id": first["id"], "count": 1}
    assert second == {"ok": True, "id": first["id"], "count": 2}


@pytest.mark.parametrize("params", [{"From": "12345"}, {"From": "5000000000"}, {"From": "abc"}])
def test_webhook_rejects_an_invalid_number(client, token, params):
    response = webhook(client, **params)
    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert not MissedCall.objects.exists()


def test_webhook_rejects_a_request_without_a_number(client, token):
    response = webhook(client, Other="x")
    assert response.status_code == 400
    assert "No caller number" in response.json()["error"]


def test_repeat_calls_fold_into_one_open_record(token):
    first = record_missed_call("9000000002", provider="webhook")
    again = record_missed_call("+919000000002")
    assert first.pk == again.pk
    assert MissedCall.objects.count() == 1
    assert MissedCall.objects.get().count == 2


def test_a_new_record_opens_once_the_old_one_is_closed(token):
    first = record_missed_call("9000000002")
    first.status = MissedCall.Status.CLOSED
    first.save()
    second = record_missed_call("9000000002")
    assert second.pk != first.pk
    assert second.count == 1


def test_matches_the_farmer_by_phone(farmer):
    call = record_missed_call("+91 90000-00001")
    assert call.farmer == farmer


def test_unknown_numbers_are_recorded_without_a_farmer(token):
    call = record_missed_call("9111111111")
    assert call.farmer is None
    assert call.status == MissedCall.Status.OPEN


def test_telegram_ack_is_sent_once_on_the_first_call(with_telegram, monkeypatch, django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr("bookings.missed_calls.notify", lambda **kwargs: sent.append(kwargs))
    with django_capture_on_commit_callbacks(execute=True):
        record_missed_call("9000000001")
    with django_capture_on_commit_callbacks(execute=True):
        record_missed_call("9000000001")
    assert len(sent) == 1
    assert sent[0]["farmer"] == with_telegram
    assert sent[0]["template_key"] == "missed_call_ack"
    assert sent[0]["channel"] == "telegram"
    assert "मिस्ड कॉल" in sent[0]["text"]


def test_no_ack_for_a_farmer_without_telegram(farmer, monkeypatch, django_capture_on_commit_callbacks):
    sent = []
    monkeypatch.setattr("bookings.missed_calls.notify", lambda **kwargs: sent.append(kwargs))
    with django_capture_on_commit_callbacks(execute=True):
        record_missed_call("9000000001")
    assert sent == []


def test_simulate_command_records_a_call(farmer, capsys):
    call_command("simulate_missed_call", "+91 9000000001")
    call = MissedCall.objects.get()
    assert call.farmer == farmer
    assert call.provider == "simulate"
    assert "Missed call #" in capsys.readouterr().out


def test_simulate_command_rejects_a_bad_number(db):
    from django.core.management.base import CommandError

    with pytest.raises(CommandError):
        call_command("simulate_missed_call", "123")
    assert not MissedCall.objects.exists()


def test_today_lists_open_calls_oldest_first(staff_client, farmer):
    now = timezone.now()
    record_missed_call("9111111111", at=now - timedelta(hours=2))
    record_missed_call("9000000001", at=now - timedelta(hours=5))
    html = staff_client.get("/").content.decode()
    assert "Missed calls to call back (2)" in html
    assert html.index("Meera Patel") < html.index("New caller")
    assert "tel:+919111111111" in html


def test_start_booking_links_back_and_marks_booked(staff_client, farmer, village, machine_type):
    call = record_missed_call("9000000001")
    start = staff_client.get(reverse("home")).content.decode()
    assert f"missed_call={call.pk}" in start
    response = staff_client.post(
        f"{reverse('bookings:new')}?farmer={farmer.pk}&source=MISSED_CALL&missed_call={call.pk}",
        {
            "farmer": farmer.pk, "machine_type": machine_type.pk, "village": village.pk,
            "area_value": "3", "area_unit": "ACRE", "preferred_from": date.today().isoformat(),
            "preferred_to": (date.today() + timedelta(days=3)).isoformat(), "source": "MISSED_CALL",
            "missed_call": str(call.pk), "notes": "",
        },
    )
    assert response.status_code == 302
    booking = Booking.objects.get()
    assert booking.source == Booking.Source.MISSED_CALL
    call.refresh_from_db()
    assert call.status == MissedCall.Status.BOOKED
    assert call.booking == booking
    assert call.handled_by.username == "office"


def test_start_booking_form_is_prefilled_for_a_known_farmer(staff_client, farmer, village):
    call = record_missed_call("9000000001")
    response = staff_client.get(f"{reverse('bookings:new')}?farmer={farmer.pk}&village={village.pk}&source=MISSED_CALL&missed_call={call.pk}")
    assert response.status_code == 200
    assert f'value="{farmer.pk}" selected' in response.content.decode()
    assert 'name="missed_call"' in response.content.decode()


def test_unknown_caller_goes_through_the_farmer_form_then_the_booking(staff_client, village, machine_type):
    call = record_missed_call("9222222222")
    start = staff_client.get(f"{reverse('core:farmer-new')}?phone=9222222222&missed_call={call.pk}")
    assert start.status_code == 200
    assert 'value="9222222222"' in start.content.decode()
    response = staff_client.post(
        f"{reverse('core:farmer-new')}?missed_call={call.pk}",
        {"name": "Ravi", "phone": "9222222222", "village": village.pk, "preferred_language": "hi"},
    )
    assert response.status_code == 302
    new_farmer = Farmer.objects.get(phone="9222222222")
    assert response.url.startswith(reverse("bookings:new"))
    assert f"farmer={new_farmer.pk}" in response.url
    assert "source=MISSED_CALL" in response.url


def test_no_answer_counts_attempts_and_keeps_the_call_open(staff_client):
    call = record_missed_call("9000000002")
    response = staff_client.post(reverse("bookings:missed-call-no-answer", args=[call.pk]), {"next": "/"})
    assert response.status_code == 302
    call.refresh_from_db()
    assert call.status == MissedCall.Status.NO_ANSWER
    assert call.attempts == 1
    assert "Missed calls to call back (1)" in staff_client.get("/").content.decode()
    # A second ring from a no-answer record folds in, with no new record.
    assert record_missed_call("9000000002").pk == call.pk


def test_close_with_a_note(staff_client):
    call = record_missed_call("9000000002")
    staff_client.post(reverse("bookings:missed-call-close", args=[call.pk]), {"note": "not a booking"})
    call.refresh_from_db()
    assert call.status == MissedCall.Status.CLOSED
    assert "not a booking" in call.notes
    assert "Missed calls to call back" not in staff_client.get("/").content.decode()


def test_actions_ignore_calls_that_are_already_closed(staff_client):
    call = record_missed_call("9000000002")
    call.status = MissedCall.Status.BOOKED
    call.save()
    staff_client.post(reverse("bookings:missed-call-no-answer", args=[call.pk]))
    call.refresh_from_db()
    assert call.status == MissedCall.Status.BOOKED
    assert call.attempts == 0


def test_history_page_filters_by_status(staff_client):
    record_missed_call("9000000002")
    closed = record_missed_call("9111111111")
    closed.status = MissedCall.Status.CLOSED
    closed.save()
    response = staff_client.get(reverse("bookings:missed-calls"), {"status": "CLOSED"})
    assert response.status_code == 200
    html = response.content.decode()
    assert "9111111111" in html
    assert "9000000002" not in html


def test_owner_and_admin_can_open_the_history_page(client, django_user_model, db):
    owner = django_user_model.objects.create_superuser(username="owner", password="test-password")
    client.force_login(owner)
    assert client.get(reverse("bookings:missed-calls")).status_code == 200


def test_operator_login_is_forbidden(operator_client):
    assert operator_client.get(reverse("bookings:missed-calls")).status_code == 403
    assert operator_client.get("/").status_code == 403
    call = record_missed_call("9000000002")
    assert operator_client.post(reverse("bookings:missed-call-no-answer", args=[call.pk])).status_code == 403


def test_anonymous_is_sent_to_sign_in(client, db):
    response = client.get(reverse("bookings:missed-calls"))
    assert response.status_code == 302
    assert "/login/" in response.url
