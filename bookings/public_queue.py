"""The public fair queue: a read-only page that farmers and sarpanches can open without signing in.

Nothing personal is shown: no phone numbers, notes or amounts, and farmers appear as first name plus last initial.
"""

from collections import Counter
from io import BytesIO

import segno
from django import forms
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.db.models import Prefetch
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views.decorators.http import require_safe
from urllib.parse import quote

from core.models import MachineType, Operator, OperatorUnavailability, Village
from .forms import ready_machines
from .models import Assignment, Booking
from .queue import OPEN_STATUSES as WAITING_STATUSES
from .rain import RAIN_THRESHOLD_MM, format_mm, rain_totals, season_start
from .scheduler import propose
from .scheduling import day_label, day_window, time_label

PUBLIC_STATUSES = (*WAITING_STATUSES, Booking.Status.SCHEDULED, Booking.Status.IN_PROGRESS)
WHATSAPP_TEXT = "Dharti Agri Rentals: see the live equipment queue and rain progress for your village: "


class QueueFilters(forms.Form):
    village = forms.ModelChoiceField(queryset=Village.objects.all(), empty_label="All villages", required=False)
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All machine types", required=False)


def public_name(farmer):
    """First name and the initial of the last name: 'Meera Patel' -> 'Meera P.'. One word stays as it is."""
    parts = farmer.name.split()
    if not parts:
        return "Farmer"
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][0]}."


def reference(booking):
    return f"KS-{booking.pk}"


def expected_window(booking, assignment):
    """(label, kind): the booked slot once assigned, otherwise the window the farmer asked for."""
    if assignment is not None and assignment.slot.lower and assignment.slot.upper:
        start, end = timezone.localtime(assignment.slot.lower), timezone.localtime(assignment.slot.upper)
        return f"{day_label(start)}, {time_label(start)} to {time_label(end)}", "slot"
    if booking.preferred_from == booking.preferred_to:
        return day_label(booking.preferred_from), "window"
    return f"{day_label(booking.preferred_from)} to {day_label(booking.preferred_to)}", "window"


def rain_info(mm):
    mm_value = min(mm, RAIN_THRESHOLD_MM)
    return {
        "mm": mm, "mm_label": format_mm(mm), "pct": int(mm_value * 100 / RAIN_THRESHOLD_MM),
        "ready": mm >= RAIN_THRESHOLD_MM,
    }


def waiting_reason(booking, rain, proposal, now, position):
    """Explain only conditions supported by the current scheduling data."""
    if rain and not rain["ready"]:
        return f"Rainfall: {rain['mm_label']} of {format_mm(RAIN_THRESHOLD_MM)} mm recorded."
    if position and position > 1:
        return "Earlier requests are ahead in this equipment queue."
    if proposal is not None:
        return "Awaiting staff confirmation of the available slot."
    if booking.preferred_to < timezone.localtime(now).date():
        return "Requested dates have passed; staff need to agree on new dates."
    required = booking.machine_type.requires_machine_type
    if not ready_machines(booking.machine_type).exists() or (required and not ready_machines(required).exists()):
        return "Required equipment is unavailable."
    operators = Operator.objects.filter(is_active=True, can_operate=booking.machine_type)
    if not operators.exists():
        return "No active operator is available for this equipment."
    first = max(timezone.localtime(now).date(), booking.preferred_from)
    leave = OperatorUnavailability.objects.filter(
        operator__in=operators, start_date__lte=first, end_date__gte=booking.preferred_to,
    ).values_list("operator_id", flat=True).distinct()
    if operators.exclude(pk__in=leave).exists():
        return "No free machine and operator slot within the requested dates."
    return "Operators are unavailable throughout the remaining requested dates."


def queue_rows(filters):
    """Open bookings in fair queue order (oldest first), with each unassigned booking's place in its machine's queue."""
    bookings = (
        Booking.objects.filter(status__in=PUBLIC_STATUSES)
        .select_related("farmer", "village__district", "machine_type")
        .prefetch_related(Prefetch("assignments", queryset=Assignment.objects.filter(is_active=True), to_attr="active_list"))
        .order_by("created_at", "pk")
    )
    if village := filters.get("village"):
        bookings = bookings.filter(village=village)
    if machine_type := filters.get("machine_type"):
        bookings = bookings.filter(machine_type=machine_type)
    bookings = list(bookings)
    # Positions count the whole queue per machine type, so a filter never changes anyone's place.
    positions, ahead = {}, Counter()
    everyone = Booking.objects.filter(status__in=WAITING_STATUSES).exclude(assignments__is_active=True)
    for pk, type_id in everyone.order_by("created_at", "pk").values_list("pk", "machine_type_id"):
        ahead[type_id] += 1
        positions[pk] = ahead[type_id]
    totals = rain_totals({booking.village_id for booking in bookings if booking.requires_rain})
    now = timezone.now()
    rows = []
    for booking in bookings:
        assignment = booking.active_list[0] if booking.active_list else None
        window, window_kind = expected_window(booking, assignment)
        rain = rain_info(totals[booking.village_id]) if booking.requires_rain else None
        waiting = assignment is None and booking.status in WAITING_STATUSES
        position = positions.get(booking.pk)
        proposal = propose(booking, now=now) if waiting and position == 1 and (rain is None or rain["ready"]) else None
        if proposal is not None:
            window = f"{day_label(proposal.start)}, {time_label(proposal.start)} to {time_label(proposal.end)}"
            window_kind = "proposal"
        rows.append({
            "reference": reference(booking), "name": public_name(booking.farmer),
            "position": position, "machine_type": booking.machine_type.name,
            "village": booking.village.name, "acres": booking.area_acres, "window": window, "window_kind": window_kind,
            "status": booking.status, "status_label": booking.get_status_display(),
            "rain": rain,
            "waiting_reason": waiting_reason(booking, rain, proposal, now, position) if waiting else "",
        })
    return rows


def village_rain_progress(rows):
    """One entry per village that has a rain-rule booking in ``rows``: ``[(village name, rain info)]`` by name."""
    seen = {}
    waiting_counts = Counter()
    for row in rows:
        if row["rain"] is not None:
            seen[row["village"]] = row["rain"]
            if row["position"] and not row["rain"]["ready"]:
                waiting_counts[row["village"]] += 1
    return [(name, rain, waiting_counts[name]) for name, rain in sorted(seen.items())]


def map_points(villages_with_counts, totals, needs_rain):
    """Marker data for the Leaflet maps: villages with coordinates, coloured by rain readiness."""
    points = []
    for village, queued in villages_with_counts:
        if village.lat is None or village.lng is None:
            continue
        mm = totals.get(village.pk)
        if village.pk in needs_rain:
            state = "open" if mm >= RAIN_THRESHOLD_MM else "waiting"
        else:
            state = "neutral"
        points.append({
            "name": village.name, "lat": float(village.lat), "lng": float(village.lng), "state": state,
            "mm": format_mm(mm) if mm is not None else None, "queued": queued,
        })
    return points


def queue_map_points(rows_filters):
    bookings = Booking.objects.filter(status__in=PUBLIC_STATUSES).select_related("village")
    if village := rows_filters.get("village"):
        bookings = bookings.filter(village=village)
    if machine_type := rows_filters.get("machine_type"):
        bookings = bookings.filter(machine_type=machine_type)
    counts, needs_rain, villages = Counter(), set(), {}
    for booking in bookings:
        villages[booking.village_id] = booking.village
        if booking.status in WAITING_STATUSES and not booking.assignments.filter(is_active=True).exists():
            counts[booking.village_id] += 1
        if booking.requires_rain:
            needs_rain.add(booking.village_id)
    totals = rain_totals(list(villages))
    return map_points([(village, counts[pk]) for pk, village in villages.items()], totals, needs_rain)


def share_qr(url):
    output = BytesIO()
    segno.make_qr(url).save(
        output, kind="svg", xmldecl=False, scale=4, light="white", title="QR code for the public queue page", svgns=False,
    )
    return mark_safe(output.getvalue().decode("utf-8"))


def filter_query(request):
    return "&".join(f"{key}={quote(value)}" for key, value in request.GET.items() if key in QueueFilters.base_fields and value)


@require_safe
def public_queue(request):
    filters = QueueFilters(request.GET, label_suffix="")
    filters.is_valid()
    data = filters.cleaned_data
    rows = queue_rows(data)
    partial = request.headers.get("HX-Request") == "true" and request.headers.get("HX-Target") == "queue-results"
    context = {
        "rows": rows, "rain_progress": village_rain_progress(rows), "filters": filters, "filter_query": filter_query(request),
        "threshold": format_mm(RAIN_THRESHOLD_MM), "season_start": day_label(season_start(timezone.localdate())),
        "updated_at": timezone.localtime(), "filtered": bool(request.GET),
    }
    if partial:
        return render(request, "bookings/public_queue_results.html", context)
    url = request.build_absolute_uri(reverse("public-queue"))
    context.update({
        "share_url": url, "share_qr": share_qr(url), "whatsapp_url": f"https://wa.me/?text={quote(WHATSAPP_TEXT + url)}",
        "map_points": {"villages": queue_map_points(data), "machines": []},
    })
    return render(request, "bookings/public_queue.html", context)


def schedule_map_points(today=None):
    """Map data for the staff schedule: village rain markers plus machines working today, shown at their job village."""
    today = today or timezone.localdate()
    left, right = day_window(today, working=False)
    live = Assignment.objects.filter(
        is_active=True, booking__status__in=(Booking.Status.SCHEDULED, Booking.Status.IN_PROGRESS),
        slot__overlap=DateTimeTZRange(left, right),
    ).select_related("machine", "booking__village")
    machines = []
    for assignment in live.order_by("slot", "pk"):
        village = assignment.booking.village
        if village.lat is None or village.lng is None:
            continue
        machines.append({
            "name": assignment.machine.name, "lat": float(village.lat), "lng": float(village.lng),
            "village": village.name, "status": assignment.booking.get_status_display(),
        })
    return {"villages": queue_map_points({}), "machines": machines}
