from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from billing.models import Bill
from config.page_views import list_page
from core.models import Farmer
from operations.models import Job
from .forms import AcresPreview, AssignmentForm, BookingFilters, BookingForm, calculate_acres
from .models import Assignment, Booking


@login_required
@require_safe
def booking_list(request):
    form = BookingFilters(request.GET, label_suffix="")
    form.is_valid()
    data = form.cleaned_data
    bookings = Booking.objects.select_related("farmer", "village", "machine_type")
    if term := data.get("q"):
        bookings = bookings.filter(Q(farmer__name__icontains=term) | Q(farmer__phone__icontains=term))
    status = data.get("status")
    if not status:
        bookings = bookings.exclude(status__in=(Booking.Status.COMPLETED, Booking.Status.CANCELLED))
    elif status != "all":
        bookings = bookings.filter(status=status)
    for field, lookup in [
        ("machine_type", "machine_type"), ("village", "village"),
        ("date_from", "preferred_from__gte"), ("date_to", "preferred_from__lte"),
    ]:
        if value := data.get(field):
            bookings = bookings.filter(**{lookup: value})
    return list_page(request, "bookings/list", bookings, form, heading="Bookings",
                     introduction="Find rental requests and plan the work.",
                     action_url=reverse("bookings:new"), action_label="New booking",
                     has_page_booking_action=True, open_bookings=not status,
                     empty_message="No bookings match these filters." if request.GET else "No open bookings.")


def preview_context(params):
    preview = AcresPreview(params)
    preview.is_valid()
    data = preview.cleaned_data
    acres = None
    if data.get("area_value") and data.get("area_unit") and (data.get("village") or data["area_unit"] == "ACRE"):
        acres = calculate_acres(data)
    return {"acres": acres, "needs_rain": bool(data.get("machine_type") and data["machine_type"].needs_rain_to_open)}


@login_required
@require_safe
def acres_preview(request):
    return render(request, "bookings/acres_preview.html", preview_context(request.GET))


@login_required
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


@login_required
@require_http_methods(["GET", "POST"])
def booking_edit(request, pk=None):
    if request.method == "POST":
        with transaction.atomic():
            booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk) if pk is not None else Booking()
            previous_type = booking.machine_type_id
            form = BookingForm(request.POST, instance=booking,
                               locked_type=bool(booking.pk and booking.active_assignment))
            if form.is_valid():
                if previous_type and previous_type != booking.machine_type_id:
                    booking.requires_rain = booking.machine_type.needs_rain_to_open
                form.save()
                messages.success(request, f"Booking saved for {booking.farmer}.")
                return redirect("bookings:detail", pk=booking.pk)
        preview = preview_context(request.POST)
    else:
        booking = get_object_or_404(Booking, pk=pk) if pk is not None else Booking()
        today = timezone.localdate()
        initial = {} if pk is not None else {"preferred_from": today, "preferred_to": today + timedelta(days=3)}
        farmer_id = request.GET.get("farmer", "")
        if pk is None and farmer_id.isascii() and farmer_id.isdigit() and len(farmer_id) <= 18:
            farmer = Farmer.objects.filter(pk=farmer_id).first()
            if farmer:
                initial.update(farmer=farmer.pk, village=farmer.village_id)
        form = BookingForm(instance=booking, initial=initial, locked_type=bool(pk and booking.active_assignment))
        preview = {"acres": booking.area_acres, "needs_rain": bool(pk and booking.machine_type.needs_rain_to_open)}
    if pk is not None and form.fields["machine_type"].disabled:
        preview["needs_rain"] = booking.machine_type.needs_rain_to_open
    return render(request, "bookings/edit.html", {
        "form": form, "heading": "Edit booking" if pk else "New booking",
        "introduction": "Enter the farmer’s request and preferred dates.", "save_label": "Save booking",
        "cancel_url": reverse("bookings:detail", args=[pk]) if pk else reverse("bookings:list"), **preview,
    })


def detail_response(request, booking, form=None):
    assignment = booking.active_assignment
    job = Job.objects.filter(assignment__booking=booking).order_by("-assignment__is_active", "-created_at", "-pk").first()
    bills = Bill.objects.filter(lines__job=job).distinct() if job else Bill.objects.none()
    if form is None and not assignment and booking.status != Booking.Status.CANCELLED:
        form = AssignmentForm(booking=booking)
    return render(request, "bookings/detail.html", {
        "booking": booking, "assignment": assignment, "job": job, "bills": bills, "form": form,
    })


@login_required
@require_safe
def booking_detail(request, pk):
    return detail_response(request, get_object_or_404(Booking, pk=pk))


def add_clash_error(form, error):
    constraint = getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
    field = {"no_machine_double_booking": "machine", "no_operator_double_booking": "operator"}.get(constraint)
    if not field:
        if constraint == "one_active_assignment_per_booking":
            form.add_error(None, "This booking already has an assignment. Re-plan it to choose a new slot.")
            return
        raise error
    resource = form.cleaned_data[field]
    clash = Assignment.objects.filter(
        is_active=True, slot__overlap=form.instance.slot, **{field: resource},
    ).first()
    period = "during that time"
    if clash and clash.slot.lower and clash.slot.upper:
        start = timezone.localtime(clash.slot.lower)
        end = timezone.localtime(clash.slot.upper)
        start_time = start.strftime("%-I:%M %p") if start.date() != end.date() or start.strftime("%p") != end.strftime("%p") else start.strftime("%-I:%M")
        if start.date() == end.date():
            period = f"from {start_time} to {end:%-I:%M %p} on {start:%-d %b}"
        else:
            period = f"from {start:%-I:%M %p on %-d %b} to {end:%-I:%M %p on %-d %b}"
    form.add_error(field, f"{resource} is already booked {period}. Pick another time or {field}.")


@login_required
@require_POST
def assign(request, pk):
    with transaction.atomic():
        booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
        if booking.active_assignment or booking.status == Booking.Status.CANCELLED:
            return redirect("bookings:detail", pk=pk)
        form = AssignmentForm(request.POST, booking=booking, instance=Assignment(booking=booking))
        if form.is_valid():
            try:
                with transaction.atomic():
                    form.save()
            except IntegrityError as error:
                add_clash_error(form, error)
            else:
                booking.status = Booking.Status.SCHEDULED
                booking.save(update_fields=["status", "updated_at"])
                messages.success(request, f"Machine and operator assigned for {booking.farmer}.")
                return redirect("bookings:detail", pk=pk)
    return detail_response(request, booking, form)


@login_required
@require_POST
def replan(request, pk):
    with transaction.atomic():
        booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
        if booking.status != Booking.Status.CANCELLED and (assignment := booking.active_assignment):
            assignment.is_active = False
            assignment.save(update_fields=["is_active"])
            booking.status = Booking.Status.QUEUED
            booking.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Previous assignment kept. Choose a new slot for {booking.farmer}.")
    return redirect("bookings:detail", pk=pk)


@login_required
@require_http_methods(["GET", "POST"])
def cancel(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            booking = get_object_or_404(Booking.objects.select_for_update(), pk=pk)
            if booking.status != Booking.Status.CANCELLED:
                booking.assignments.filter(is_active=True).update(is_active=False)
                booking.status = Booking.Status.CANCELLED
                booking.save(update_fields=["status", "updated_at"])
                messages.success(request, f"Booking cancelled for {booking.farmer}.")
        return redirect("bookings:detail", pk=pk)
    return render(request, "bookings/cancel.html", {"booking": get_object_or_404(Booking, pk=pk)})
