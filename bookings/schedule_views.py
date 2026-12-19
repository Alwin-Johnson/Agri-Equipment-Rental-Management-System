from collections import defaultdict
from datetime import timedelta

from django import forms
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import DateTimeField, ExpressionWrapper, F, Func, OuterRef, Q, Subquery
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from core.machine_status import machine_row
from config.page_views import filter_pills
from core.models import Machine, MachineType, Operator
from core.roles import staff_required
from operations.models import Breakdown
from .models import Assignment
from .public_queue import schedule_map_points
from .queue import unassigned_bookings
from .scheduling import (
    CLOSE_HOUR, HOUR, OPEN_HOUR, UNAVAILABLE, day_window,
    day_label, free_gaps, machine_available, range_label, time_label,
)


class ScheduleParams(forms.Form):
    date = forms.DateField(required=False)


class ScheduleFilters(forms.Form):
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All types", required=False)
    machine = forms.ModelChoiceField(
        queryset=Machine.objects.exclude(status=Machine.Status.RETIRED).order_by("name"), empty_label="All machines", required=False,
    )
    operator = forms.ModelChoiceField(queryset=Operator.objects.filter(is_active=True), empty_label="All operators", required=False)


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


def make_cell(day, assignments, machine, available):
    """Free gaps of an hour or more on one machine, as assign links."""
    links = [
        {"url": assign_here(machine, start), "start": start, "end": end,
         "label": f"Assign {machine} from {time_label(start)} to {time_label(end)}"}
        for start, end in free_gaps(day_window(day), assignments, available=available)
        if end - start >= HOUR
    ]
    return {"day": day, "links": links}


def filtered(assignments, data):
    for field, lookup in (("machine_type", "machine__machine_type"), ("machine", "machine"), ("operator", "operator")):
        if value := data.get(field):
            assignments = assignments.filter(**{lookup: value})
    return assignments


def lanes(events):
    """Side-by-side lanes for overlapping events, like a calendar day."""
    cluster, lane_ends = [], []

    def close():
        for item in cluster:
            item["lanes"] = len(lane_ends)

    for event in sorted(events, key=lambda event: (event["start"], event["end"])):
        if cluster and event["start"] >= max(lane_ends):
            close()
            cluster, lane_ends = [], []
        lane = next((index for index, end in enumerate(lane_ends) if end <= event["start"]), len(lane_ends))
        lane_ends[lane:lane + 1] = [event["end"]]
        event["lane"] = lane
        cluster.append(event)
    close()
    return events


def accessible_label(assignment, start, end):
    booking = assignment.booking
    label = f"{booking.farmer}, {booking.village}, {range_label(start, end) if start and end else 'Open time'}, {booking.get_status_display()}"
    if assignment.travel_minutes:
        label += f", +{assignment.travel_minutes} min travel"
    return label


def month_context(selected, today, data):
    first = selected.replace(day=1)
    last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    grid_start = first - timedelta(days=(first.weekday() + 1) % 7)
    grid_end = last + timedelta(days=(5 - last.weekday()) % 7)
    left, right = day_window(grid_start, working=False)[0], day_window(grid_end, working=False)[1]
    by_day = defaultdict(list)
    for assignment in filtered(assignments_in_window(left, right), data).filter(slot__lower_inf=False).select_related(
        "booking__farmer", "booking__village", "machine",
    ).order_by("slot"):
        start = timezone.localtime(assignment.slot.lower)
        if left <= start < right:
            by_day[start.date()].append({
                "assignment": assignment, "text": f"{start:%H:%M} {assignment.machine}",
                "label": accessible_label(assignment, assignment.slot.lower, assignment.slot.upper),
            })
    days = []
    day = grid_start
    while day <= grid_end:
        items = by_day[day]
        days.append({
            "day": day, "in_month": day.month == selected.month, "is_today": day == today, "items": items[:2],
            "more": len(items) - 2, "count": len(items),
        })
        day += timedelta(days=1)
    return {"days": days, "first": first}


def day_context(selected, now, data):
    left, right = day_window(selected)
    events = []
    for assignment in filtered(assignments_in_window(left, right), data).filter(
        slot__lower_inf=False, slot__upper_inf=False,
    ).select_related("booking__farmer", "booking__village", "machine", "operator"):
        start, end = assignment.slot.lower, assignment.slot.upper
        shown_start, shown_end = max(start, left), min(end, right)
        if shown_end <= shown_start:
            continue
        events.append({
            "assignment": assignment, "booking": assignment.booking, "start": shown_start, "end": shown_end,
            "top": (shown_start - left) / HOUR, "length": (shown_end - shown_start) / HOUR,
            "time": f"{timezone.localtime(start):%H:%M}–{timezone.localtime(end):%H:%M}",
            "label": accessible_label(assignment, start, end),
        })
    machines = Machine.objects.select_related("machine_type").exclude(status=Machine.Status.RETIRED).order_by(
        "machine_type__name", "name", "pk",
    )
    if data.get("machine_type"):
        machines = machines.filter(machine_type=data["machine_type"])
    if data.get("machine"):
        machines = machines.filter(pk=data["machine"].pk)
    last_breakdown = Breakdown.objects.filter(machine_id=OuterRef("pk"), resolved_at__isnull=True)
    machines = machines.annotate(broken_at=Subquery(last_breakdown.values("reported_at")[:1]))
    busy = defaultdict(list)
    for assignment in assignments_in_window(left, right):
        busy[assignment.machine_id].append(assignment)
    rows = []
    for machine in machines:
        status = machine_row(machine)["status"]
        reason = status if status in UNAVAILABLE else ""
        if reason == "Broken" and machine.broken_at:
            reason += f" since {day_label(timezone.localtime(machine.broken_at))}"
        cell = make_cell(selected, busy[machine.pk], machine, not reason)
        rows.append({"name": machine.name, "machine": machine, "reason": reason, "cells": [cell]})
    return {
        "events": lanes(events), "groups": [("", rows)],
        "hours": [{"i": index, "label": f"{hour:02d}:00"} for index, hour in enumerate(range(OPEN_HOUR, CLOSE_HOUR))],
        "rows_count": CLOSE_HOUR - OPEN_HOUR,
        "now_top": (now - left) / HOUR if selected == now.date() and left <= now <= right else None,
    }


@staff_required
@require_safe
def board(request):
    params = ScheduleParams(request.GET)
    params.is_valid()
    filters = ScheduleFilters(request.GET, label_suffix="")
    filters.is_valid()
    data = filters.cleaned_data
    now = timezone.localtime()
    today = now.date()
    day_view = request.GET.get("view") == "day"
    selected = params.cleaned_data.get("date") or today
    # Keep date arithmetic inside Python's supported date range.
    if not 2 < selected.year < 9999:
        selected = today
    keep = {key: value for key, value in request.GET.items() if key in filters.fields and value}

    def link(**extra):
        return schedule_url(**keep, **extra)

    if day_view:
        context = day_context(selected, now, data)
        previous, following = selected - timedelta(days=1), selected + timedelta(days=1)
        title = f"{selected:%A}, {selected.day} {selected:%B}"
    else:
        context = month_context(selected, today, data)
        first = context["first"]
        previous = (first - timedelta(days=1)).replace(day=1)
        following = (first + timedelta(days=32)).replace(day=1)
        title = f"{first:%B %Y}"
        for day in context["days"]:
            day["url"] = link(view="day", date=day["day"])
    view = "day" if day_view else "month"
    return render(request, "bookings/schedule.html", {
        **context, "day_view": day_view, "selected": selected, "today": today, "title": title,
        "filters": filters, "pills": filter_pills(request, filters), 
        "previous": link(view=view, date=previous), "next": link(view=view, date=following),
        "today_url": link(view=view), "month_url": link(date=selected), "day_url": link(view="day", date=selected),
        "map_points": schedule_map_points(),
        "weekdays": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"],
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
