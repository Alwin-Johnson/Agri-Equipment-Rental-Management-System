import hmac
import json

from django import forms
from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from config.page_views import list_page
from core.roles import staff_required

from .missed_calls import OPEN_STATUSES, record_missed_call
from .models import MissedCall


# Caller number parameter names, in the order they are tried. Exotel, Knowlarity and similar send one of these.
CALLER_PARAMS = ("From", "CallFrom", "caller", "phone")


def caller_number(request):
    values = {}
    values.update(request.GET.dict())
    values.update(request.POST.dict())
    if request.content_type == "application/json":
        try:
            body = json.loads(request.body or b"{}")
        except ValueError:
            body = {}
        if isinstance(body, dict):
            values.update({key: value for key, value in body.items() if value is not None})
    for name in CALLER_PARAMS:
        value = str(values.get(name, "")).strip()
        if value:
            return value
    return ""


@csrf_exempt
@require_http_methods(["GET", "POST"])
def missed_call_webhook(request):
    expected = settings.MISSED_CALL_TOKEN
    if not expected:
        return JsonResponse({"ok": False, "error": "Missed-call capture is not configured."}, status=503)
    given = request.headers.get("X-KhetSaathi-Token") or request.GET.get("token", "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return JsonResponse({"ok": False, "error": "Wrong or missing token."}, status=403)
    raw = caller_number(request)
    if not raw:
        return JsonResponse({"ok": False, "error": "No caller number was sent."}, status=400)
    try:
        call = record_missed_call(raw, provider="webhook")
    except ValueError as error:
        return JsonResponse({"ok": False, "error": str(error)}, status=400)
    return JsonResponse({"ok": True, "id": call.pk, "count": call.count})


def back_url(request):
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return target
    return reverse("home")


class MissedCallFilters(forms.Form):
    status = forms.ChoiceField(choices=[("", "All"), *MissedCall.Status.choices], required=False, widget=forms.RadioSelect)


@staff_required
@require_safe
def missed_call_list(request):
    form = MissedCallFilters(request.GET, label_suffix="")
    form.is_valid()
    calls = MissedCall.objects.select_related("farmer__village", "booking").order_by("-last_at", "-pk")
    if status := form.cleaned_data.get("status"):
        calls = calls.filter(status=status)
    return list_page(request, "bookings/missed_calls", calls, form, heading="Missed calls",
                     eyebrow="Call back, then book", crumb_url=reverse("bookings:list"), crumb_label="Bookings",
                     empty_message="Missed calls to the capture number show up here.")


@staff_required
@require_POST
def missed_call_no_answer(request, pk):
    with transaction.atomic():
        call = get_object_or_404(MissedCall.objects.select_for_update(), pk=pk)
        if call.status in OPEN_STATUSES:
            call.attempts += 1
            call.status = MissedCall.Status.NO_ANSWER
            call.handled_by = request.user
            call.save(update_fields=["attempts", "status", "handled_by", "updated_at"])
    return redirect(back_url(request))


@staff_required
@require_POST
def missed_call_close(request, pk):
    note = request.POST.get("note", "").strip()
    with transaction.atomic():
        call = get_object_or_404(MissedCall.objects.select_for_update(), pk=pk)
        if call.status in OPEN_STATUSES:
            call.status = MissedCall.Status.CLOSED
            call.handled_by = request.user
            if note:
                stamp = timezone.localtime().strftime("%d/%m %H:%M")
                call.notes = f"{call.notes}\n{stamp}: {note}".strip()
            call.save(update_fields=["status", "handled_by", "notes", "updated_at"])
    return redirect(back_url(request))

