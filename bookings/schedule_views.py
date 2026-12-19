from collections import defaultdict
from datetime import timedelta
from itertools import groupby
from math import ceil, floor

from django import forms
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, ExpressionWrapper, F, Func, OuterRef, Q, Subquery
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from core.machine_status import machine_row
from core.models import Machine, Operator
from core.roles import staff_required
from operations.models import Breakdown
from .models import Assignment, Booking
from .queue import unassigned_bookings
from .scheduling import (
    CLOSE_HOUR, HOUR, OPEN_HOUR, UNAVAILABLE, day_window,
    day_label, free_gaps, machine_available, range_label, schedule_bar, slot_windows, time_label, week_days,
)


class ScheduleParams(forms.Form):
    start = forms.DateField(required=False)
    date = forms.DateField(required=False)


class PickParams(forms.Form):
    machine = forms.ModelChoiceField(queryset=Machine.objects.select_related("machine_type"))
    start = forms.DateTimeField()


def schedule_url(**query):
    return reverse("schedule:board", query=query)


def assign_here(machine, start):
    return reverse("schedule:assign", query={"machine": machine.pk, "start": start.isoformat()})


def assignment_url(booking, machine, start, end, **extra):
    return reverse(
        "bookings:detail", args=[booking.pk], fragment="assignment",
        query={"machine": machine.pk, "start": start.isoformat(), "end": end.isoformat(), **extra},
    )


def assignments_in_window(left, right):
    travel_start = ExpressionWrapper(
        Func("slot", function="lower", output_field=DateTimeField())
        - F("travel_minutes") * timedelta(minutes=1),
        output_field=DateTimeField(),
    )
    return Assignment.objects.alias(travel_start=travel_start).filter(
        Q(travel_start__lt=right) | Q(slot__lower_inf=True),
        is_active=True, slot__overlap=DateTimeTZRange(left, None),
    )


def timeline_position(start, end, window):
    left, right = window
    first = (max(start or left, left) - left) / (HOUR / 2)
    last = (min(end or right, right) - left) / (HOUR / 2)
    column = floor(first)
    span = ceil(last) - column
    # Grid columns define the span. Insets keep off-grid times aligned.
    return {
        "column": column + 1,
        "span": span,
        "before": round(100 * (first - column) / span, 6),
        "after": round(100 * (ceil(last) - last) / span, 6),
    }


def display_range(start, end, *, compact):
    if not start or not end:
        return "Open time"
    first, last = time_label(start), time_label(end)
    if compact:
        first, last = (value.replace(":00 ", " ") for value in (first, last))
    if first[-2:] == last[-2:]:
        first = first[:-3]
    return f"{first}–{last}"


def make_cell(day, assignments, machine, available, *, day_view):
    window = day_window(day)
    bars = []
    for assignment in assignments:
        bar = schedule_bar(assignment, window)
        if not bar:
            continue
        travel_start, start, end = slot_windows(assignment)
        booking = assignment.booking
        label = range_label(start, end) if start and end else "Open time"
        bar["label"] = label
        bar["display_time"] = display_range(start, end, compact=not day_view)
        bar["accessible"] = f"{booking.farmer}, {booking.village}, {label}, {booking.get_status_display()}"
        if assignment.travel_minutes:
            bar["accessible"] += f", +{assignment.travel_minutes} min travel"
        if day_view:
            if bar["position"]:
                bar["grid"] = timeline_position(start, end, window)
            if bar["travel"]:
                bar["travel_grid"] = timeline_position(travel_start, start, window)
        bars.append(bar)

    links = []
    mobile_gaps = []
    for start, end in free_gaps(window, assignments, available=available):
        link = assign_here(machine, start) if machine else None
        mobile_gaps.append({"start": start, "label": f"Free {time_label(start)} – {time_label(end)}", "url": link})
        if link and day_view and end - start >= HOUR:
            links.append({
                "url": link,
                "label": f"Assign {machine} from {time_label(start)} to {time_label(end)}",
                "grid": timeline_position(start, end, window),
            })
        elif link and not day_view and not links and end - start >= 2 * HOUR:
            links.append({"url": link, "label": f"Assign {machine} on {day:%a} {day_label(day)}"})
    mobile_entries = [{"start": bar["assignment"].slot.lower or window[0], "bar": bar} for bar in bars]
    mobile_entries.extend(mobile_gaps)
    return {"day": day, "bars": bars, "mobile_entries": sorted(mobile_entries, key=lambda entry: entry["start"]), "links": links}


@staff_required
@require_safe
def board(request):
    params = ScheduleParams(request.GET)
    params.is_valid()
    now = timezone.localtime()
    today = now.date()
    mode = request.GET.get("view", "machines")
    operators = mode == "operators"
    day_view = mode == "day"
    inactive = operators and request.GET.get("inactive") == "1"
    start = params.cleaned_data.get("start") or today
    # Keep date arithmetic inside Python's supported date range.
    if not 2 < start.year < 9999:
        start = today
    days = week_days(start)
    selected = params.cleaned_data.get("date") or start
    if not 2 < selected.year < 9999:
        selected = start
    if selected not in days:
        start = selected
        days = week_days(start)
    columns = [selected] if day_view else days
    left, _ = day_window(columns[0])
    _, right = day_window(columns[-1])
    assignments = assignments_in_window(left, right).select_related(
        "booking__farmer", "booking__village", "booking__machine_type", "operator",
    )
    by_resource = defaultdict(list)
    for assignment in assignments:
        key = assignment.operator_id if operators else assignment.machine_id
        by_resource[key].append(assignment)
    if operators:
        resources = Operator.objects.all() if inactive else Operator.objects.filter(is_active=True)
        grouped = [("", resources)]
    else:
        last_breakdown = Breakdown.objects.filter(machine_id=OuterRef("pk"), resolved_at__isnull=True)
        resources = Machine.objects.select_related("machine_type").exclude(status=Machine.Status.RETIRED).annotate(
            broken_at=Subquery(last_breakdown.values("reported_at")[:1]),
        ).order_by("machine_type__name", "machine_type_id", "name", "pk")
        grouped = groupby(resources, key=lambda machine: machine.machine_type)
    groups = []
    for title, resources in grouped:
        rows = []
        for resource in resources:
            if operators:
                reason = "" if resource.is_active else "Inactive"
            else:
                status = machine_row(resource)["status"]
                reason = status if status in UNAVAILABLE else ""
                if reason == "Broken" and resource.broken_at:
                    reason += f" since {day_label(timezone.localtime(resource.broken_at))}"
            cells = [make_cell(day, by_resource[resource.pk], None if operators else resource, not reason, day_view=day_view) for day in columns]
            rows.append({"name": resource.name, "reason": reason, "cells": cells, "mobile": cells[columns.index(selected)]})
        groups.append((title, rows))
    mode_query = {"view": mode, **({"inactive": "1"} if inactive else {})}
    return render(request, "bookings/schedule.html", {
        "groups": groups, "start": start, "end": days[-1], "selected": selected, "columns": columns,
        "day_view": day_view, "operators": operators, "inactive": inactive,
        "hours": [f"{hour}:00" for hour in range(OPEN_HOUR, CLOSE_HOUR)],
        "colspan": 2 if day_view else 8,
        "today": today,
        "now_position": (100 * (now - left) / (right - left)
                         if day_view and selected == today and left <= now <= right else None),
        "day_links": [(day, schedule_url(**mode_query, start=start, date=day)) for day in days],
        "previous": schedule_url(**mode_query, start=start - timedelta(days=7)),
        "current": schedule_url(**mode_query),
        "next": schedule_url(**mode_query, start=start + timedelta(days=7)),
        "week_url": schedule_url(start=start, date=selected),
        "day_url": schedule_url(view="day", start=start, date=selected),
        "operators_url": schedule_url(view="operators", start=start, date=selected),
        "inactive_url": schedule_url(view="operators", start=start, date=selected, inactive="0" if inactive else "1"),
        "statuses": Booking.Status.choices,
    })


@staff_required
@require_safe
def pick_booking(request):
    params = PickParams(request.GET)
    choices = []
    machine = start = None
    empty_message = "That time is no longer available. Choose another time on the schedule."
    if params.is_valid():
        machine, start = params.cleaned_data["machine"], params.cleaned_data["start"]
        start = timezone.localtime(start)
        left, right = day_window(start.date())
        if left <= start < right and machine_available(machine):
            assignments = assignments_in_window(start, right).filter(machine=machine)
            gaps = free_gaps((start, right), assignments)
            if gaps and gaps[0][0] == start:
                # Rates supply a price, and the fleet has no acres-per-hour data.
                end = min(start + 2 * HOUR, gaps[0][1])
                choices = [
                    (booking, assignment_url(booking, machine, start, end))
                    for booking in unassigned_bookings(machine.machine_type_id).select_related("farmer", "village")
                ]
                empty_message = "No open bookings for this machine type."
    return render(request, "bookings/schedule_pick.html", {
        "machine": machine, "start": start, "choices": choices, "empty_message": empty_message,
    })
