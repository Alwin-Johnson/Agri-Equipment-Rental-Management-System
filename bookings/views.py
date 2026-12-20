from datetime import timedelta
from functools import partial

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from billing.models import Bill
from config.page_views import list_page
from core.models import Farmer, Machine
from core.roles import staff_required
from notifications.messages import booking_cancelled, booking_message
from notifications.models import NotificationLog
from notifications.presentation import HANDOFF_PREFIX
from notifications.service import notify
from operations.models import Job
from operations.proof import job_proof
from .estimates import estimate_price
from .groups import slot_length
from .missed_calls import mark_booked
from .notices import booking_snapshot, notify_back_in_queue, notify_booking_saved, scheduled_replacement_text
from .forms import (
    AcresPreview, AssignmentForm, AssignmentPrefill, BookingFilters, BookingForm, calculate_acres, saved_field_choices,
)
from .models import COMMON_CROPS, Assignment, Booking, deactivate_assignments
from .queue import queue_position
from .rain import RAIN_THRESHOLD_MM, apply_override, rain_line, rain_status, rain_totals, waiting_message
from .scheduling import day_label, short_time, time_label
from .schedule_views import assignment_url, assignments_in_window
from .scheduling import (
    clash_suggestions, day_window, operator_busy_clash, operator_unavailabilities_in_window, unavailability_message,
)
from .status import InvalidTransition, can_transition, transition, transition_error
from .travel import Clash, describe_machine_clash, machine_busy_clash, travel_for, travel_note


PREVIEW_FIELDS = ("area_value", "area_unit", "village", "machine_type", "group", "preferred_from", "preferred_to")


@staff_required
@require_safe
def booking_list(request):
    form = BookingFilters(request.GET, label_suffix="")
    form.is_valid()
    data = form.cleaned_data
    bookings = Booking.objects.select_related("farmer", "village", "machine_type")
    if term := data.get("q"):
        bookings = bookings.filter(Q(farmer__name__icontains=term) | Q(farmer__phone__icontains=term))
    for field, lookup in [
        ("machine_type", "machine_type"), ("village", "village"),
        ("date_from", "preferred_from__gte"), ("date_to", "preferred_from__lte"),
    ]:
        if value := data.get(field):
            bookings = bookings.filter(**{lookup: value})
    if data.get("waiting_rain"):
        needing_rain = bookings.filter(requires_rain=True).order_by().values_list("village_id", flat=True).distinct()
        short = [village_id for village_id, mm in rain_totals(list(needing_rain)).items() if mm < RAIN_THRESHOLD_MM]
        bookings = bookings.filter(requires_rain=True, village_id__in=short)
    if status := data.get("status"):
        bookings = bookings.filter(status=status)
    village_ids = bookings.order_by().values_list("village_id", flat=True).distinct()
    return list_page(request, "bookings/list", bookings, form, heading="Bookings",
                     action_url=reverse("bookings:new"), action_label="New booking",
                     eyebrow="Oldest request first",
                     rain_by_village=rain_totals(list(village_ids)),
                     empty_message="Try another name or phone, or clear the filters." if request.GET else "New bookings from the bot and the office show up here.")


def preview_context(params, *, locked_machine_type=None):
    if locked_machine_type is not None:
        params = params.copy()
        params["machine_type"] = locked_machine_type
    preview = AcresPreview(params)
    preview.is_valid()
    data = preview.cleaned_data
    acres = None
    if data.get("area_value") and data.get("area_unit") and (data.get("village") or data["area_unit"] == "ACRE"):
        acres = calculate_acres(data)
    machine_type = data.get("machine_type")
    return {
        "acres": acres, "needs_rain": bool(machine_type and machine_type.needs_rain_to_open),
        "estimate": estimate_price(machine_type, acres, data.get("preferred_from"), data.get("preferred_to"), data.get("group")),
    }


def booking_estimate(booking):
    return estimate_price(booking.machine_type, booking.area_acres, booking.preferred_from, booking.preferred_to, booking.group)


@staff_required
@require_safe
def acres_preview(request):
    return render(request, "bookings/acres_preview.html", preview_context(request.GET))


@staff_required
@require_safe
def farmer_options(request):
    query = request.GET.get("farmer_search", "").strip()[:150]
    selected = request.GET.get("farmer", "")
    farmers = Farmer.objects.all()
    if query:
        match = Q(name__icontains=query) | Q(phone__icontains=query)
        if selected.isascii() and selected.isdigit() and len(selected) <= 18:
            match |= Q(pk=selected)
        farmers = farmers.filter(match)
    return render(request, "bookings/farmer_options.html", {"farmers": farmers, "selected": selected})


@staff_required
@require_safe
def saved_field_options(request):
    choices = saved_field_choices(request.GET.get("farmer", ""), request.GET.get("machine_type", ""))
    return render(request, "bookings/saved_field_options.html", {"choices": choices})


@staff_required
@require_http_methods(["GET", "POST"])
def booking_edit(request, pk=None):
    # The form posts back to the same URL, so the missed-call id from a Start booking link is in the query string.
    missed_call_id = request.GET.get("missed_call", "")
    if request.method == "POST":
        with transaction.atomic():
            booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk) if pk is not None else Booking()
            previous_type = booking.machine_type_id
            before = booking_snapshot(booking) if booking.pk else None
            form = BookingForm(request.POST, instance=booking,
                               locked_type=bool(booking.pk and booking.active_assignment))
            if form.is_valid():
                if previous_type and previous_type != booking.machine_type_id:
                    booking.requires_rain = booking.machine_type.needs_rain_to_open
                form.save()
                mark_booked(missed_call_id, booking, request.user)
                notify_booking_saved(booking, before)
                messages.success(request, f"Booking saved for {booking.farmer}.")
                return redirect("bookings:detail", pk=booking.pk)
        preview = preview_context(request.POST, locked_machine_type=previous_type if form.fields["machine_type"].disabled else None)
    else:
        booking = get_object_or_404(Booking, pk=pk) if pk is not None else Booking()
        today = timezone.localdate()
        initial = {} if pk is not None else {"preferred_from": today, "preferred_to": today + timedelta(days=3)}
        farmer_id = request.GET.get("farmer", "")
        if pk is None and farmer_id.isascii() and farmer_id.isdigit() and len(farmer_id) <= 18:
            farmer = Farmer.objects.filter(pk=farmer_id).first()
            if farmer:
                initial.update(farmer=farmer.pk, village=farmer.village_id)
        if pk is None:
            initial.update({name: request.GET[name] for name in PREVIEW_FIELDS if name in request.GET})
        if pk is None and request.GET.get("source") in Booking.Source.values:
            initial["source"] = request.GET["source"]
        form = BookingForm(instance=booking, initial=initial, locked_type=bool(pk and booking.active_assignment))
        preview = preview_context({name: form[name].value() for name in PREVIEW_FIELDS})
    return render(request, "bookings/edit.html", {
        "form": form, "heading": "Edit booking" if pk else "New booking",
        "save_label": "Save booking", "common_crops": [crop for crop, _ in COMMON_CROPS],
        "cancel_url": reverse("bookings:detail", args=[pk]) if pk else reverse("bookings:list"),
        "missed_call": missed_call_id, **preview,
    })


def detail_response(request, booking, form=None, suggestions=()):
    assignment = booking.active_assignment
    job = Job.objects.filter(assignment__booking=booking).order_by("-assignment__is_active", "-created_at", "-pk").first()
    bills = Bill.objects.filter(lines__job=job).distinct() if job else Bill.objects.none()
    can_assign = not assignment and can_transition(booking, Booking.Status.SCHEDULED)
    can_replan = bool(assignment) and can_transition(booking, Booking.Status.QUEUED)
    can_cancel = can_transition(booking, Booking.Status.CANCELLED)
    rain = rain_status(booking) if booking.requires_rain else None
    travel = getattr(form, "travel_info", None)
    if form is None and can_assign:
        values = prefill_values(request.GET, booking)
        form = AssignmentForm(booking=booking, rain_waiting=bool(rain and rain["waiting"]), initial=values)
        if values.get("start"):
            form.offer_free(values["start"], values["end"])
        machine = Machine.objects.filter(pk=values["machine"]).first() if values.get("machine") else None
        if machine and values.get("start"):
            travel = travel_for(machine, booking, values["start"])
    elif form is not None and form.is_bound and form.cleaned_data.get("start"):
        form.offer_free(form.cleaned_data["start"], form.cleaned_data.get("end"))
    notice_keys = []
    if booking.status == Booking.Status.CANCELLED:
        notice_keys = [f"booking_cancelled:{booking.pk}"]
    elif assignment:
        notice_keys = [f"booking_confirmed:{assignment.pk}", f"booking_changed:{assignment.pk}"]
    notice_keys += [f"{HANDOFF_PREFIX}{key}" for key in notice_keys]
    notice = NotificationLog.objects.filter(farmer_id=booking.farmer_id, template_key__in=notice_keys).first()
    fallback = notice if notice and notice.status in (NotificationLog.Status.NO_CHANNEL, NotificationLog.Status.FAILED) else None
    return render(request, "bookings/detail.html", {
        "booking": booking, "message_fallback": fallback, "assignment": assignment, "job": job, "bills": bills, "form": form,
        "history": booking.assignments.select_related("machine", "operator").order_by("-pk"),
        "can_replan": can_replan, "can_cancel": can_cancel,
        "estimate": booking_estimate(booking), "suggestions": suggestions,
        "travel_line": travel_note(*travel) if travel and form is not None and not assignment else "",
        "queue_position": None if assignment else queue_position(booking),
        "rain": rain, "rain_line": rain_line(rain) if rain else "",
        "proof": job_proof(job),
    })


def prefill_values(params, booking):
    """Assign form values from the query string. A start without an end gets the default slot length."""
    prefill = AssignmentPrefill(params)
    prefill.is_valid()
    values = {name: value for name, value in prefill.cleaned_data.items() if value is not None}
    if values.get("start") and not values.get("end"):
        values["end"] = values["start"] + slot_length(booking)
    return values


@staff_required
@require_safe
def assign_options(request, pk):
    """The machine and operator fields for the slot in the query string, for the assign form to swap in."""
    booking = get_object_or_404(Booking.objects.select_related("village", "machine_type"), pk=pk)
    values = prefill_values(request.GET, booking)
    form = AssignmentForm(booking=booking, initial=values)
    if values.get("start"):
        form.offer_free(values["start"], values["end"])
    return render(request, "bookings/assign_choices.html", {"form": form})


@staff_required
@require_safe
def booking_detail(request, pk):
    return detail_response(request, get_object_or_404(Booking, pk=pk))


def add_clash_error(form, field, clash, kind="slot"):
    resource = form.cleaned_data[field]
    if kind != "slot":
        sentence = describe_machine_clash(resource, Clash(clash, kind), form.cleaned_data["start"], form.cleaned_data["travel_minutes"])
        form.add_error(field, f"{sentence} Pick another time or travel.")
        return
    period = "during that time"
    if clash and clash.slot.lower and clash.slot.upper:
        start = timezone.localtime(clash.slot.lower)
        end = timezone.localtime(clash.slot.upper)
        start_time = time_label(start) if start.date() != end.date() or start.strftime("%p") != end.strftime("%p") else short_time(start)
        if start.date() == end.date():
            period = f"from {start_time} to {time_label(end)} on {day_label(start)}"
        else:
            period = f"from {time_label(start)} on {day_label(start)} to {time_label(end)} on {day_label(end)}"
    form.add_error(field, f"{resource} is already booked {period}. Pick another time or {field}.")


def handle_assignment_integrity_error(form, error):
    constraint = getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
    field = {
        "no_machine_double_booking": "machine",
        "no_machine_reservation_overlap": "machine",
        "no_operator_double_booking": "operator",
    }.get(constraint)
    if not field:
        if constraint == "one_active_assignment_per_booking":
            form.add_error(None, "This booking already has an assignment. Re-plan it to choose a new slot.")
            return
        raise error
    if field == "machine":
        # The database also counts travel time, which a plain slot overlap lookup misses.
        for candidate_field in ("machine", "companion_machine"):
            resource = form.cleaned_data.get(candidate_field)
            if resource is None:
                continue
            busy = machine_busy_clash(
                resource, form.cleaned_data["start"], form.cleaned_data["end"], form.cleaned_data["travel_minutes"],
                exclude_booking=form.instance.booking,
            )
            if busy is not None:
                add_clash_error(form, candidate_field, busy.assignment, busy.kind)
                return candidate_field
    resource = form.cleaned_data[field]
    clash = Assignment.objects.filter(
        is_active=True, slot__overlap=form.instance.slot, **{field: resource},
    ).first()
    add_clash_error(form, field, clash)
    return field


def assignment_suggestions(booking, form, data):
    start, end = data["start"], data["end"]
    local_day = timezone.localtime(start).date()
    machines = list(form.fields["machine"].queryset.select_related("machine_type"))
    operators = list(form.fields["operator"].queryset)
    left, _ = day_window(local_day)
    _, right = day_window(local_day + timedelta(days=1))
    left = min(left, start - timedelta(minutes=data["travel_minutes"]))
    window_end = max(right, end)
    assignments = assignments_in_window(left, window_end).filter(
        Q(machine__in=machines) | Q(operator__in=operators),
    )
    unavailabilities = list(operator_unavailabilities_in_window(operators, left, window_end))
    alternatives = clash_suggestions(
        data["machine"], data["operator"], start, end, data["travel_minutes"], machines, operators,
        list(assignments), unavailabilities=unavailabilities,
    )
    return [
        (option.label, assignment_url(
            booking, option.machine, option.start, option.end,
            operator=option.operator.pk, travel_minutes=data["travel_minutes"],
        ))
        for option in alternatives
    ]


@staff_required
@require_POST
def assign(request, pk):
    suggestions = []
    with transaction.atomic():
        booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
        if booking.active_assignment:
            messages.error(request, "This booking already has an assignment. Re-plan it to choose a new slot.")
            return redirect("bookings:detail", pk=pk)
        if not can_transition(booking, Booking.Status.SCHEDULED):
            messages.error(request, transition_error(booking.status, Booking.Status.SCHEDULED))
            return redirect("bookings:detail", pk=pk)
        rain = rain_status(booking)
        form = AssignmentForm(request.POST, booking=booking, instance=Assignment(booking=booking), rain_waiting=rain["waiting"])
        if form.is_valid():
            data = form.cleaned_data.copy()
            rain_blocked = rain["waiting"] and not data.get("rain_override")
            if rain_blocked:
                form.add_error(None, waiting_message(booking, rain))
            else:
                # The machine is busy for its travel before the job and until each earlier job's travel ends.
                for res_field in ("machine", "companion_machine"):
                    resource = data.get(res_field)
                    if resource is None:
                        continue
                    machine_clash = machine_busy_clash(resource, data["start"], data["end"], data["travel_minutes"])
                    if machine_clash:
                        add_clash_error(form, res_field, machine_clash.assignment, machine_clash.kind)
                operator_clash = operator_busy_clash(data["operator"], data["start"], data["end"])
                if operator_clash:
                    if operator_clash.unavailability is not None:
                        form.add_error(
                            "operator",
                            f"{unavailability_message(data['operator'], operator_clash.unavailability)}. Pick another time or operator.",
                        )
                    else:
                        add_clash_error(form, "operator", operator_clash.assignment)
            if form.errors:
                if not rain_blocked:
                    suggestions = assignment_suggestions(booking, form, data)
            else:
                replacing = booking.assignments.exists()
                try:
                    with transaction.atomic():
                        assignment = form.save()
                except IntegrityError as error:
                    if handle_assignment_integrity_error(form, error):
                        suggestions = assignment_suggestions(booking, form, data)
                else:
                    if rain["waiting"]:
                        apply_override(booking, request.user.get_username(), rain)
                    transition(booking, Booking.Status.SCHEDULED)
                    if replacing:
                        kind, text = "booking_changed", scheduled_replacement_text(booking, assignment)
                    else:
                        kind, text = "booking_confirmed", booking_message(booking, assignment)
                    transaction.on_commit(partial(
                        notify, farmer=booking.farmer, template_key=f"{kind}:{assignment.pk}", text=text,
                    ))
                    messages.success(request, f"Machine and operator assigned for {booking.farmer}.")
                    return redirect("bookings:detail", pk=pk)
    return detail_response(request, booking, form, suggestions)


@staff_required
@require_POST
def replan(request, pk):
    with transaction.atomic():
        booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
        try:
            transition(booking, Booking.Status.QUEUED)
        except InvalidTransition as exc:
            messages.error(request, str(exc))
            return redirect("bookings:detail", pk=pk)
        if assignment := booking.active_assignment:
            assignment.is_active = False
            assignment.save(update_fields=["is_active"])
            messages.success(request, f"Previous assignment kept. Choose a new slot for {booking.farmer}.")
        else:
            messages.success(request, f"Booking moved to queue for {booking.farmer}.")
        notify_back_in_queue(booking)
    return redirect("bookings:detail", pk=pk)


@staff_required
@require_http_methods(["GET", "POST"])
def cancel(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
            try:
                transition(booking, Booking.Status.CANCELLED)
            except InvalidTransition as exc:
                messages.error(request, str(exc))
                return redirect("bookings:detail", pk=pk)
            deactivate_assignments(booking.assignments.filter(is_active=True))
            transaction.on_commit(partial(
                notify, farmer=booking.farmer, template_key=f"booking_cancelled:{booking.pk}",
                text=booking_cancelled(booking),
            ))
            messages.success(request, f"Booking cancelled for {booking.farmer}.")
        return redirect("bookings:detail", pk=pk)
    booking = get_object_or_404(Booking, pk=pk)
    if not can_transition(booking, Booking.Status.CANCELLED):
        messages.error(request, transition_error(booking.status, Booking.Status.CANCELLED))
        return redirect("bookings:detail", pk=pk)
    return render(request, "bookings/cancel.html", {"booking": booking})
